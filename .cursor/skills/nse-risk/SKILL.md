---
name: nse-risk
description: >-
  Sizes NSE and BSE cash longs in INR. Computes a stop, a target, reward to
  risk, whole-share quantity, brokerage, and slippage. Blocks trades that
  exceed the per-trade loss, the daily loss, the daily trade count, or the
  cash on hand. No leverage and no short selling. Use when the user asks how
  many shares to buy in India, what the stop and target are, or whether a
  paper trade fits the daily loss limit.
---

# nse-risk

Nothing this skill prints is an order. The sized quantity is the most whole shares whose loss at the stop, including slippage and the configured round trip costs, fits both the per-trade cap and the cash. If one share does not fit, the answer is a refusal, not a fractional share and not a margin trade.

Run from the repository root:

```bash
python -m india.risk --entry 250 --stop 240 --target 270
python -m india.risk --entry 250 --stop-pct 4 --target-rr 2 --style swing --cash 50000
```

Defaults in `india/config.json`:

- Currency INR. Starting paper capital 50000.
- Max loss per trade 500. Max daily loss 1500. Max new trades per day 3. Minimum reward:risk 1.5.
- `allow_leverage`, `allow_margin`, and `allow_short` are false. The loader refuses to run if any of those are turned on, or if `paper` is not true, or if `live_trading` is not false.
- Brokerage, STT, exchange fees, stamp, GST, and slippage are the `costs` object. They are editable assumptions for paper P&L, not a broker tariff and not tax advice.

A stop at or above the entry is rejected. A target at or below the entry is rejected. Quantity is a positive integer.

Intraday risk times (no new entry 14:45, flat by 15:20) are enforced when the paper ledger records a trade. This command only sizes. Recording is `nse-paper`.
