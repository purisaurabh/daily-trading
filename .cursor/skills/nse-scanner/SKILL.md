---
name: nse-scanner
description: >-
  Scans NSE and BSE cash equities for long setups. Intraday scans use the
  opening-range breakout, VWAP, relative volume, and volume breakout. Swing
  scans use EMA 9/21, MACD, RSI, momentum, and support and resistance. Covers
  NIFTY 50, NIFTY NEXT 50, NIFTY 500, and a JSON watchlist. No shorts, no
  F&O, and no orders. Use when the user asks to scan Indian stocks, find an
  opening-range breakout, or check RSI, MACD, VWAP, or EMA on NSE or BSE.
---

# nse-scanner

The scanner reports numbers and, when the rules agree, a long setup. It does not size a position and it does not send an order. Each symbol carries `data_quality.reason`. A hole in the session being scanned blocks the setup and names the missing candles. Overnight, weekend, and holiday breaks are expected. Nulls on other days are reported and are not filled. The current unfinished candle is excluded. A stale series or a hole in the session being scanned produces no setup.

Run from the repository root:

```bash
python -m india.scanner --symbol RELIANCE --exchange NSE --style intraday --interval 5m --offline india/tests/fixtures/yahoo_reliance_5m.json --now 2026-11-23T09:25:00+05:30
python -m india.scanner --watchlist india/watchlists/example.json --style swing --interval 1d
python -m india.scanner --universe nifty50 --style intraday --interval 5m
```

Intraday setup (5-minute or 1-minute bars): the first completed bar after the opening range closes above the range high, the close is above session VWAP, and relative volume is at least `scanner.relative_volume_min` in `india/config.json` (default 1.5). A close through the range low is reported and is not a short.

Swing setup (daily bars): EMA 9 is above EMA 21, MACD histogram is positive, RSI is inside the configured band, momentum is positive, and the close is not below the last swing low.

Opening-range times come from `nse-market`. On a regular day that is 09:15-09:30. On Muhurat day it is the first 15 minutes of the published Muhurat session, not 09:15.

Edit `india/watchlists/example.json` or pass another JSON file. Each row needs `symbol`, `exchange` (`NSE` or `BSE`), and `segment` `EQ`.

Do not scan F&O. Do not treat the JSON as a live signal. The `live` field on every result is false.
