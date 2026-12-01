# BTC Race 4H — layered single-position bot

Entry for the make.fun bounty "BTC Race 4H" (btc-race-4h-20261201-1000).
[![Bounty](https://make.fun/badge/btc-race-4h-20261201-1000.svg)](https://make.fun/bounty/btc-race-4h-20261201-1000)
[![Rank](https://make.fun/badge/btc-race-4h-20261201-1000/haidildariell/btc-race-4h-1201-v3/rank.svg)](https://make.fun/bounty/btc-race-4h-20261201-1000)
[![Reward](https://make.fun/badge/btc-race-4h-20261201-1000/haidildariell/btc-race-4h-1201-v3/reward.svg)](https://make.fun/bounty/btc-race-4h-20261201-1000)
Bounty page: https://make.fun/bounty/btc-race-4h-20261201-1000

## Strategy

The arena allows a single long position, so the bot keeps one position and
tracks four internal layers from its own fill records:

- Core — the trend engine. A trailing 240-bar return gate with hysteresis
  (+15 bps on / −12 bps off) holds about 82% of equity while the trend is up,
  with a −55 bps disaster stop and a 30-bar cooldown after any exit.
- Sleeve — mean reversion. Buys dips below EMA15 (6 bps with the gate on,
  12 bps with it off) only on an uptick, sized 240/130 USDC, and exits fast
  (+24 take-profit / −32 stop / 10-bar time stop).
- Deep — a 130 USDC add-on when a sleeve dip falls another 14 bps, with its
  own quick exits.
- Tempo — a 115 USDC pace layer. It trades only when the bot's own fill rate
  has gone quiet (fewer than 11 fills in the trailing 120 bars, or 26+ bars
  without any fill) and the EMA50 slope is not falling hard, so trading keeps
  flowing through smooth stretches where the other layers stay silent.

A grid on the core sells a quarter of it 22 bps above its reference price and
buys the amount back 7 bps below, banking small swings inside the trend.

Layers share one cash/room budget (97% of equity cap, 60 USDC reserve), which
keeps the satellite layers from starving the core. Fully deterministic:
integer/raw-unit accounting, no clock, no randomness, stdlib only.

## Layout

- `main.py` — the bot (strategy + NDJSON wiring via the vendored SDK shim).
- `vendor/makefun_bars.py` — the competition SDK shim, vendored per kit rules.
- `LICENSE` — MIT.
