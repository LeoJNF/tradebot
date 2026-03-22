Voce vai fazer um robo (agente) de trade para Binance Spot, rodando 24/7 no seu PC com Windows, escrito em Python, que pode operar em modo simulado (paper) ou modo real (live). Ele foi desenhado para misturar longo prazo (DCA) com um intraday simples (EMA), com limites de risco.

O que foi decidido
Plataforma / corretora
Corretora/Exchange: Binance
Mercado: Spot (nao Futures)
Motivo: Futures tem alavancagem, risco de liquidacao e e bem mais perigoso, especialmente com pouco capital.
Moeda / par de trade
Moeda base para "caixa": USDT
Par operado: BTCUSDT
Voce compra/vende BTC usando USDT.
Capital / "carteira"
Voce comentou R$ 50 de capital (pequeno).
No codigo, eu deixei um saldo "virtual" (paper) inicial de 50 USDT apenas para simulacao (voce pode ajustar).
Importante: no modo live, a "carteira" e o seu saldo real da Binance; no modo paper, e uma carteira simulada dentro do programa.
Como o agente opera (estrategias)
1) Longo prazo: DCA (Dollar Cost Averaging)
Compra um valor fixo em USDT de BTC em intervalo fixo.
Decidido no exemplo:
amount_usdt: 1.0
interval_hours: 24 (1x por dia)
Objetivo: acumular BTC aos poucos com pouca tomada de decisao.
2) Intraday (day trade "leve"): EMA 9/21 com filtro EMA 200
Timeframe: 15 minutos
Entrada (compra) quando:
EMA rapida (9) cruza para cima da EMA lenta (21)
e o preco esta acima da EMA 200 (filtro de tendencia)
Saida (venda) quando:
bate stop loss (ex.: -0,6%)
ou bate take profit (ex.: +0,8%)
ou ocorre cruzamento contrario (EMA 9 cruza para baixo da EMA 21)
Regras de risco (o "freio" do robo)
Maximo de trades por dia: 2 (configuravel)
Perda maxima diaria: 1 USDT (configuravel)
Cooldown: 30 min apos um trade (evita overtrading)
Se atingir a perda diaria, ele para de operar intraday ate virar o dia (UTC).
Execucao e seguranca
Modo paper: simula compras/vendas (nao manda ordem para a Binance).
Modo live: manda ordens a mercado (market) para a Binance Spot via API.
Chaves da Binance ficam no arquivo .env no seu PC.
Recomendado: API com saques desativados e, se possivel, IP whitelist.
O que ficou "em aberto" (para ajustar certo)
Valores minimos de ordem do BTCUSDT na Binance: com pouco USDT, algumas ordens podem falhar por minimo ("min notional/lot size").
Ajustar amount_usdt e trade_amount_usdt ao seu saldo real em USDT.
