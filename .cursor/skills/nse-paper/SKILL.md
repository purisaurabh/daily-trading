---
name: nse-paper
description: >-
  Paper trading ledger for NSE and BSE cash equities. Starts at 50000 INR,
  keeps paper mode on, and refuses every live order. Records entry, exit,
  quantity, stop, target, brokerage, slippage, and P&L in a separate Indian
  ledger. Use when the user wants to paper buy or sell an Indian stock,
  mark a fill, check paper P&L, or asks to send a real NSE or BSE order.
---

# nse-paper

Live trading is disabled. If the user asks to send a real order, run the live command so the refusal is on record, and do not invent a broker call.

```bash
python -m india.paper_trading live
```

That command raises before any network call. There is no API key and no broker client in this module.

Paper buy and sell use a quote the user supplies, or a delayed print already labeled not live. The ledger applies slippage and brokerage locally.

```bash
python -m india.paper_trading --ledger india/state/ledger.json buy --symbol RELIANCE --exchange NSE --qty 10 --price 2500 --stop 2450 --target 2600 --style intraday --now 2026-11-23T10:00:00+05:30
python -m india.paper_trading --ledger india/state/ledger.json sell --id 1 --price 2550 --now 2026-11-23T14:00:00+05:30
python -m india.paper_trading --ledger india/state/ledger.json ledger
```

`--now` is required so a test or a replay does not use the machine clock by accident. A naive timestamp is read as Asia/Kolkata. Buys and sells outside that session's continuous hours are rejected. Intraday buys at or after 14:45 are rejected. Swing buys can be recorded until the close. Short selling is rejected. A second open long in the same symbol and exchange is rejected. Quantity must be a whole number of shares, and the cash check does not lend money.

The ledger file is `india/state/ledger.json` unless `--ledger` points somewhere else under `india/`. It is not `trader/state/`. Each trade stores symbol, exchange, style, quantity, entry quote and fill, stop, target, exit quote and fill, costs, and P&L. `order_sent` is always false.

Do not change `paper` to false or `live_trading` to true in `india/config.json`. The process exits if those values are edited.
