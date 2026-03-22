import os
import time
import math
import sys
import csv
import threading
import yaml
import datetime as dt
from dataclasses import dataclass

import numpy as np
import pandas as pd
from dotenv import load_dotenv
from binance.client import Client
from flask import Flask


# ----------------------------
# Config / Utilities
# ----------------------------
def now_utc():
	return dt.datetime.now(dt.UTC)

def utc_min():
	return dt.datetime.min.replace(tzinfo=dt.UTC)

def today_utc_date():
	return now_utc().date()

def log(msg: str):
	ts = now_utc().strftime("%Y-%m-%d %H:%M:%S")
	print(f"[{ts} UTC] {msg}", flush=True)

def load_config(path="config.yaml") -> dict:
	with open(path, "r", encoding="utf-8") as f:
		return yaml.safe_load(f)

def ema(series: pd.Series, span: int) -> pd.Series:
	return series.ewm(span=span, adjust=False).mean()

def base_asset(symbol: str, quote: str = "USDT") -> str:
	if symbol.endswith(quote):
		return symbol[: -len(quote)]
	return symbol


# ----------------------------
# Paper portfolio
# ----------------------------
@dataclass
class PaperPortfolio:
	usdt: float
	assets: dict
	avg_costs: dict

	def value_usdt(self, prices: dict) -> float:
		total = self.usdt
		for asset, qty in self.assets.items():
			price = prices.get(asset)
			if price is not None:
				total += qty * price
		return total

	def buy(self, asset: str, quote_usdt: float, price: float) -> bool:
		if self.usdt < quote_usdt:
			return False
		qty = quote_usdt / price
		prev_qty = self.assets.get(asset, 0.0)
		new_qty = prev_qty + qty
		if new_qty > 0:
			prev_cost = self.avg_costs.get(asset, 0.0)
			self.avg_costs[asset] = ((prev_qty * prev_cost) + (qty * price)) / new_qty
		self.assets[asset] = new_qty
		self.usdt -= quote_usdt
		return True

	def sell(self, asset: str, qty: float, price: float) -> bool:
		prev_qty = self.assets.get(asset, 0.0)
		if prev_qty < qty:
			return False
		self.assets[asset] = prev_qty - qty
		self.usdt += qty * price
		return True


# ----------------------------
# Binance wrapper (Spot)
# ----------------------------
class BinanceSpot:
	def __init__(self):
		load_dotenv()
		api_key = os.getenv("BINANCE_API_KEY")
		api_secret = os.getenv("BINANCE_API_SECRET")
		if not api_key or not api_secret:
			raise RuntimeError("Missing BINANCE_API_KEY / BINANCE_API_SECRET in .env")
		self.client = Client(api_key, api_secret)

	def verify_connection(self, symbol: str):
		self.client.ping()
		self.client.get_symbol_ticker(symbol=symbol)

	def top_volume_symbols(self, quote_asset: str, top_n: int, exclude_symbols: list, exclude_contains: list) -> list:
		tickers = self.client.get_ticker()
		candidates = []
		for t in tickers:
			symbol = t.get("symbol", "")
			if not symbol.endswith(quote_asset):
				continue
			if symbol in exclude_symbols:
				continue
			skip = False
			for needle in exclude_contains:
				if needle in symbol:
					skip = True
					break
			if skip:
				continue
			try:
				quote_volume = float(t.get("quoteVolume", 0))
			except ValueError:
				continue
			candidates.append((symbol, quote_volume))
		candidates.sort(key=lambda x: x[1], reverse=True)
		return [s for s, _ in candidates[:top_n]]

	def klines(self, symbol: str, interval: str, limit: int = 500) -> pd.DataFrame:
		raw = self.client.get_klines(symbol=symbol, interval=interval, limit=limit)
		cols = [
			"open_time","open","high","low","close","volume",
			"close_time","quote_asset_volume","number_of_trades",
			"taker_buy_base_asset_volume","taker_buy_quote_asset_volume","ignore"
		]
		df = pd.DataFrame(raw, columns=cols)
		for c in ["open","high","low","close","volume"]:
			df[c] = df[c].astype(float)
		df["open_time"] = pd.to_datetime(df["open_time"], unit="ms", utc=True)
		df["close_time"] = pd.to_datetime(df["close_time"], unit="ms", utc=True)
		return df

	def last_price(self, symbol: str) -> float:
		t = self.client.get_symbol_ticker(symbol=symbol)
		return float(t["price"])

	def market_buy_quote(self, symbol: str, quote_qty_usdt: float) -> dict:
		# MARKET buy specifying quoteOrderQty (USDT amount)
		return self.client.create_order(
			symbol=symbol,
			side="BUY",
			type="MARKET",
			quoteOrderQty=f"{quote_qty_usdt:.8f}",
		)

	def market_sell_base(self, symbol: str, base_qty: float) -> dict:
		return self.client.create_order(
			symbol=symbol,
			side="SELL",
			type="MARKET",
			quantity=f"{base_qty:.8f}",
		)


# ----------------------------
# Strategy logic
# ----------------------------
@dataclass
class IntradayState:
	position_qty: float = 0.0
	entry_price: float = 0.0
	trades_today: int = 0
	day: dt.date = today_utc_date()
	cooldown_until: dt.datetime = utc_min()


def compute_signal(df: pd.DataFrame, fast: int, slow: int, trend: int):
	"""
	Returns:
	  - trend_ok (bool)
	  - cross_up (bool)
	  - cross_down (bool)
	  - last_close (float)
	  - ema_fast_last, ema_slow_last, ema_trend_last
	"""
	close = df["close"]
	ef = ema(close, fast)
	es = ema(close, slow)
	et = ema(close, trend)

	# last two points to detect cross
	if len(df) < max(fast, slow, trend) + 5:
		return None

	cross_up = (ef.iloc[-2] <= es.iloc[-2]) and (ef.iloc[-1] > es.iloc[-1])
	cross_down = (ef.iloc[-2] >= es.iloc[-2]) and (ef.iloc[-1] < es.iloc[-1])

	trend_ok = close.iloc[-1] > et.iloc[-1]
	last_close = float(close.iloc[-1])

	return trend_ok, cross_up, cross_down, last_close, float(ef.iloc[-1]), float(es.iloc[-1]), float(et.iloc[-1])


# ----------------------------
# Bot
# ----------------------------
class TradeBot:
	def __init__(self, cfg: dict):
		self.cfg = cfg
		self.mode = cfg["mode"].lower()
		self.base_symbol = cfg.get("symbol", "BTCUSDT")
		self.universe_cfg = cfg.get("universe", {})
		self.ui_cfg = cfg.get("ui", {})

		self.dca_cfg = cfg.get("dca", {})
		self.intra_cfg = cfg.get("intraday", {})
		self.risk_cfg = cfg.get("risk", {})
		self.max_open_positions = int(self.intra_cfg.get("max_open_positions", 5))
		self.max_symbols = int(self.intra_cfg.get("max_symbols", 10))
		self.universe_refresh_minutes = int(self.intra_cfg.get("refresh_universe_minutes", 60))

		self.binance = BinanceSpot()
		log("Verifying Binance connection...")
		self.binance.verify_connection(self.base_symbol)
		log("Binance connection OK.")

		# Paper account starts with current free USDT (you can set manually here if you want)
		# For simplicity, we start with 0 and only simulate trades with "virtual" USDT if you set it.
		self.paper = PaperPortfolio(usdt=50.0, assets={}, avg_costs={})  # adjust if you want

		self.intra_states = {}
		self.last_dca_at = {}
		self.symbols = self._load_universe()
		self.last_prices = {}
		self.realized_pnl_today_usdt = 0.0
		self.universe_refresh_at = now_utc()
		self.current_day = today_utc_date()

		self.log_path = os.path.join("logs", "bot.log")
		self.trades_csv_path = os.path.join("logs", "trades.csv")
		os.makedirs("logs", exist_ok=True)
		self._init_trade_csv()

		log(f"Bot initialized. mode={self.mode}, symbols={len(self.symbols)}")
		self._log_file(f"Bot initialized. mode={self.mode}, symbols={len(self.symbols)}")
		self._start_ui_if_enabled()

	def _load_universe(self) -> list:
		mode = self.universe_cfg.get("mode", "top_volume")
		if mode == "list":
			symbols = self.universe_cfg.get("symbols", [])
			return symbols[: self.max_symbols]
		quote_asset = self.universe_cfg.get("quote_asset", "USDT")
		top_n = int(self.universe_cfg.get("top_n", 10))
		exclude_symbols = self.universe_cfg.get("exclude_symbols", [])
		exclude_contains = self.universe_cfg.get("exclude_contains", [])
		symbols = self.binance.top_volume_symbols(quote_asset, top_n, exclude_symbols, exclude_contains)
		return symbols[: self.max_symbols]

	def _refresh_universe_if_needed(self):
		if (now_utc() - self.universe_refresh_at).total_seconds() < self.universe_refresh_minutes * 60:
			return
		self.symbols = self._load_universe()
		self.universe_refresh_at = now_utc()
		log(f"Universe refreshed. symbols={len(self.symbols)}")
		self._log_file(f"Universe refreshed. symbols={len(self.symbols)}")

	def _get_state(self, symbol: str) -> IntradayState:
		state = self.intra_states.get(symbol)
		if state is None:
			state = IntradayState()
			self.intra_states[symbol] = state
		return state

	def _start_ui_if_enabled(self):
		if not self.ui_cfg.get("enabled", False):
			return
		app = Flask(__name__)

		@app.route("/")
		def index():
			status = self._status_snapshot()
			rows = "".join([
				f"<tr><td>{s['symbol']}</td><td>{s['position_qty']}</td><td>{s['entry_price']}</td><td>{s['trades_today']}</td><td>{s['cooldown_until']}</td></tr>"
				for s in status["positions"]
			])
			html = f"""
			<html><head><title>Trade Bot</title><meta http-equiv='refresh' content='5'></head>
			<body>
			<h2>Trade Bot Status</h2>
			<p>Mode: {status['mode']}</p>
			<p>Symbols: {status['symbols_count']}</p>
			<p>Paper USDT: {status['paper_usdt']}</p>
			<p>Paper Value: {status['paper_value']}</p>
			<p>Realized PnL Today: {status['realized_pnl_today']}</p>
			<h3>Positions</h3>
			<table border='1' cellpadding='4' cellspacing='0'>
			<tr><th>Symbol</th><th>Qty</th><th>Entry</th><th>Trades Today</th><th>Cooldown Until</th></tr>
			{rows}
			</table>
			</body></html>
			"""
			return html

		host = self.ui_cfg.get("host", "127.0.0.1")
		port = int(self.ui_cfg.get("port", 8000))
		threading.Thread(target=lambda: app.run(host=host, port=port, debug=False, use_reloader=False), daemon=True).start()
		log(f"UI started on http://{host}:{port}")
		self._log_file(f"UI started on http://{host}:{port}")

	def _status_snapshot(self) -> dict:
		positions = []
		for symbol, state in self.intra_states.items():
			if state.position_qty > 0:
				positions.append({
					"symbol": symbol,
					"position_qty": f"{state.position_qty:.8f}",
					"entry_price": f"{state.entry_price:.2f}",
					"trades_today": state.trades_today,
					"cooldown_until": state.cooldown_until.strftime("%Y-%m-%d %H:%M:%S"),
				})
		prices = self.last_prices.copy()
		paper_value = self.paper.value_usdt(prices)
		return {
			"mode": self.mode,
			"symbols_count": len(self.symbols),
			"paper_usdt": f"{self.paper.usdt:.2f}",
			"paper_value": f"{paper_value:.2f}",
			"realized_pnl_today": f"{self.realized_pnl_today_usdt:.4f}",
			"positions": positions,
		}

	def _log_file(self, msg: str):
		ts = now_utc().strftime("%Y-%m-%d %H:%M:%S")
		with open(self.log_path, "a", encoding="utf-8") as f:
			f.write(f"[{ts} UTC] {msg}\n")

	def _init_trade_csv(self):
		if os.path.exists(self.trades_csv_path):
			return
		with open(self.trades_csv_path, "w", newline="", encoding="utf-8") as f:
			writer = csv.writer(f)
			writer.writerow([
				"timestamp_utc",
				"mode",
				"symbol",
				"side",
				"qty_asset",
				"price",
				"quote_usdt",
				"reason",
				"strategy",
			])

	def _record_trade(self, symbol: str, side: str, qty_btc: float, price: float, quote_usdt: float, reason: str, strategy: str):
		with open(self.trades_csv_path, "a", newline="", encoding="utf-8") as f:
			writer = csv.writer(f)
			writer.writerow([
				now_utc().strftime("%Y-%m-%d %H:%M:%S"),
				self.mode,
				symbol,
				side,
				f"{qty_btc:.8f}",
				f"{price:.2f}",
				f"{quote_usdt:.2f}",
				reason,
				strategy,
			])

	def reset_daily_counters_if_needed(self):
		if self.current_day != today_utc_date():
			log("New UTC day -> resetting daily counters.")
			self.current_day = today_utc_date()
			for state in self.intra_states.values():
				state.day = today_utc_date()
				state.trades_today = 0
			self.realized_pnl_today_usdt = 0.0

	def risk_blocked(self, state: IntradayState) -> bool:
		max_loss = float(self.risk_cfg.get("max_daily_loss_usdt", 0))
		if max_loss > 0 and self.realized_pnl_today_usdt <= -max_loss:
			log(f"Risk: daily loss limit reached ({self.realized_pnl_today_usdt:.2f} USDT). Blocking trades.")
			return True
		if now_utc() < state.cooldown_until:
			return True
		return False

	def paper_buy(self, symbol: str, quote_usdt: float, price: float):
		asset = base_asset(symbol)
		if not self.paper.buy(asset, quote_usdt, price):
			log(f"[PAPER] Not enough USDT. Have {self.paper.usdt:.2f}, need {quote_usdt:.2f}")
			self._log_file(f"[PAPER] Not enough USDT. Have {self.paper.usdt:.2f}, need {quote_usdt:.2f}")
			return False
		qty = quote_usdt / price
		log(f"[PAPER] BUY {qty:.8f} {asset} @ {price:.2f} (spent {quote_usdt:.2f} USDT). Portfolio: {self.paper.usdt:.2f} USDT")
		self._log_file(f"[PAPER] BUY {qty:.8f} {asset} @ {price:.2f} (spent {quote_usdt:.2f} USDT). Portfolio: {self.paper.usdt:.2f} USDT")
		return True

	def paper_sell(self, symbol: str, qty: float, price: float):
		asset = base_asset(symbol)
		if not self.paper.sell(asset, qty, price):
			log(f"[PAPER] Not enough {asset}. Have {self.paper.assets.get(asset, 0.0):.8f}, need {qty:.8f}")
			self._log_file(f"[PAPER] Not enough {asset}. Have {self.paper.assets.get(asset, 0.0):.8f}, need {qty:.8f}")
			return False
		usdt_got = qty * price
		log(f"[PAPER] SELL {qty:.8f} {asset} @ {price:.2f} (got {usdt_got:.2f} USDT). Portfolio: {self.paper.usdt:.2f} USDT")
		self._log_file(f"[PAPER] SELL {qty:.8f} {asset} @ {price:.2f} (got {usdt_got:.2f} USDT). Portfolio: {self.paper.usdt:.2f} USDT")
		return True

	def execute_buy(self, symbol: str, quote_usdt: float, price_hint: float, reason: str, strategy: str):
		if self.mode == "paper":
			ok = self.paper_buy(symbol, quote_usdt, price_hint)
			if ok:
				self._record_trade(symbol, "BUY", quote_usdt / price_hint, price_hint, quote_usdt, reason, strategy)
			return ok
		else:
			log(f"[LIVE] Sending MARKET BUY for {quote_usdt:.2f} USDT on {symbol}")
			self._log_file(f"[LIVE] Sending MARKET BUY for {quote_usdt:.2f} USDT on {symbol}")
			order = self.binance.market_buy_quote(symbol, quote_usdt)
			log(f"[LIVE] Order response: {order}")
			self._log_file(f"[LIVE] Order response: {order}")
			self._record_trade(symbol, "BUY", quote_usdt / price_hint, price_hint, quote_usdt, reason, strategy)
			return True

	def execute_sell(self, symbol: str, qty: float, price_hint: float, reason: str, strategy: str):
		if self.mode == "paper":
			ok = self.paper_sell(symbol, qty, price_hint)
			if ok:
				self._record_trade(symbol, "SELL", qty, price_hint, qty * price_hint, reason, strategy)
			return ok
		else:
			log(f"[LIVE] Sending MARKET SELL for {qty:.8f} on {symbol}")
			self._log_file(f"[LIVE] Sending MARKET SELL for {qty:.8f} on {symbol}")
			order = self.binance.market_sell_base(symbol, qty)
			log(f"[LIVE] Order response: {order}")
			self._log_file(f"[LIVE] Order response: {order}")
			self._record_trade(symbol, "SELL", qty, price_hint, qty * price_hint, reason, strategy)
			return True

	def maybe_run_dca(self):
		if not self.dca_cfg.get("enabled", False):
			return
		interval_h = float(self.dca_cfg.get("interval_hours", 24))
		amount_usdt = float(self.dca_cfg.get("amount_usdt", 0))

		if amount_usdt <= 0:
			return

		for symbol in self.symbols:
			last_at = self.last_dca_at.get(symbol, utc_min())
			if (now_utc() - last_at).total_seconds() < interval_h * 3600:
				continue
			price = self.binance.last_price(symbol)
			self.last_prices[base_asset(symbol)] = price
			log(f"DCA trigger: buying {amount_usdt:.2f} USDT of {symbol} at ~{price:.2f}")
			self._log_file(f"DCA trigger: buying {amount_usdt:.2f} USDT of {symbol} at ~{price:.2f}")
			ok = self.execute_buy(symbol, amount_usdt, price, "DCA", "dca")
			if ok:
				self.last_dca_at[symbol] = now_utc()

	def maybe_run_intraday(self):
		if not self.intra_cfg.get("enabled", False):
			return

		self.reset_daily_counters_if_needed()

		max_trades = int(self.intra_cfg.get("max_trades_per_day", 1))
		amount_usdt = float(self.intra_cfg.get("trade_amount_usdt", 0))
		if amount_usdt <= 0:
			return
		use_trend_filter = bool(self.intra_cfg.get("use_trend_filter", True))
		stop_pct = float(self.intra_cfg.get("stop_loss_pct", 0.6)) / 100.0
		tp_pct = float(self.intra_cfg.get("take_profit_pct", 0.8)) / 100.0
		open_positions = sum(1 for s in self.intra_states.values() if s.position_qty > 0)
		if open_positions >= self.max_open_positions:
			return

		for symbol in self.symbols:
			state = self._get_state(symbol)
			if self.risk_blocked(state):
				continue
			if state.trades_today >= max_trades and state.position_qty == 0:
				continue
			tf = self.intra_cfg.get("timeframe", "15m")
			df = self.binance.klines(symbol, tf, limit=500)
			sig = compute_signal(
				df,
				int(self.intra_cfg.get("ema_fast", 9)),
				int(self.intra_cfg.get("ema_slow", 21)),
				int(self.intra_cfg.get("ema_trend", 200)),
			)
			if sig is None:
				continue

			trend_ok, cross_up, cross_down, price, ef, es, et = sig
			if not use_trend_filter:
				trend_ok = True
			self.last_prices[base_asset(symbol)] = price

			if state.position_qty > 0:
				entry = state.entry_price
				stop_price = entry * (1 - stop_pct)
				tp_price = entry * (1 + tp_pct)
				if price <= stop_price or price >= tp_price or cross_down:
					reason = "STOP" if price <= stop_price else ("TAKE_PROFIT" if price >= tp_price else "CROSS_DOWN")
					qty = state.position_qty
					log(f"Intraday exit signal ({reason}) {symbol}. price={price:.2f}, entry={entry:.2f}, ef={ef:.2f}, es={es:.2f}, trend_ema={et:.2f}")
					self._log_file(f"Intraday exit signal ({reason}) {symbol}. price={price:.2f}, entry={entry:.2f}, ef={ef:.2f}, es={es:.2f}, trend_ema={et:.2f}")
					ok = self.execute_sell(symbol, qty, price, reason, "intraday")
					if ok:
						pnl = (price - entry) * qty
						self.realized_pnl_today_usdt += pnl
						state.position_qty = 0.0
						state.entry_price = 0.0
						cd_min = int(self.risk_cfg.get("cooldown_minutes_after_trade", 30))
						state.cooldown_until = now_utc() + dt.timedelta(minutes=cd_min)
						log(f"Intraday realized PnL today: {self.realized_pnl_today_usdt:.4f} USDT")
						self._log_file(f"Intraday realized PnL today: {self.realized_pnl_today_usdt:.4f} USDT")
					continue

			if trend_ok and cross_up and state.trades_today < max_trades:
				if open_positions >= self.max_open_positions:
					break
				qty = amount_usdt / price
				log(f"Intraday entry signal. BUY {amount_usdt:.2f} USDT ({symbol}) qty={qty:.8f} price={price:.2f}, ef={ef:.2f}, es={es:.2f}, trend_ema={et:.2f}")
				self._log_file(f"Intraday entry signal. BUY {amount_usdt:.2f} USDT ({symbol}) qty={qty:.8f} price={price:.2f}, ef={ef:.2f}, es={es:.2f}, trend_ema={et:.2f}")
				ok = self.execute_buy(symbol, amount_usdt, price, "CROSS_UP", "intraday")
				if ok:
					state.position_qty = qty
					state.entry_price = price
					state.trades_today += 1
					open_positions += 1

	def run_forever(self):
		log("Starting main loop...")
		self._log_file("Starting main loop...")
		while True:
			try:
				self._refresh_universe_if_needed()
				self.maybe_run_dca()
				self.maybe_run_intraday()
			except Exception as e:
				log(f"ERROR: {type(e).__name__}: {e}")
				# backoff on errors to avoid API bans / spam
				time.sleep(10)
			time.sleep(20)  # main loop tick


if __name__ == "__main__":
	cfg = load_config("config.yaml")
	if "--test-connection" in sys.argv:
		log("Testing Binance connection only...")
		binance = BinanceSpot()
		binance.verify_connection(cfg["symbol"])
		log("Binance connection OK. Exiting.")
		sys.exit(0)
	bot = TradeBot(cfg)
	bot.run_forever()
