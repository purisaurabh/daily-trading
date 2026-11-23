---
name: nse-backtest
description: >-
  Historical backtests for NSE and BSE cash equities. Runs opening-range
  breakout, VWAP cross, EMA 9/21, RSI recovery, and opening-range plus VWAP
  on delayed Yahoo candles, with separate books, costs, and data-quality
  defects. Paper research only. No broker and no live orders. Use when the
  user asks to backtest an Indian stock, compare those strategies, or check
  a walk-forward split.
---

# nse-backtest

Backtests are simulations. A profitable result is not evidence that the strategy will make money live. Before discussing a profit number, read `complete`, the defect list, the cost schedule, the fill assumptions, and whether the window is the same one the parameters were chosen on.

Nothing this skill does sends an order. `paper` stays true and `live_trading` stays false. Do not connect to a broker. Do not fill a missing candle. Do not change the US trading skills, scripts, or tests. Do not route fills through the paper ledger.

Run from the repository root. Details and the report layout are in `india/backtesting/README.md`.

```bash
python -m india.backtesting run --strategy ema_crossover --symbol RELIANCE --exchange NSE --start 2026-01-02 --end 2026-01-30 --interval 1d --style swing
python -m india.backtesting compare --strategies orb,vwap,ema_crossover,rsi,orb_vwap --symbol RELIANCE --start 2026-11-16 --end 2026-11-20 --interval 5m --style intraday
python -m india.backtesting split --strategy rsi --symbol INFY --interval 1d --style swing --train 2026-01-02:2026-01-16 --validate 2026-01-19:2026-01-23 --test 2026-01-27:2026-01-30
```

Rules that must stay intact:

- Long only, whole shares, no leverage, no shorts. One position per symbol.
- Signal at the candle close. Fill at the next candle's open after one slippage adjustment. No next candle means unfilled.
- Stop, target, and reward:risk are checked on that fill. Reject a stop that is not below the fill.
- Gross P&L is price movement after slippage and before charges. Net P&L subtracts entry and exit charges once each. Open positions are marked, not closed.
- `orb` and `orb_vwap` need a 1m, 5m, or 15m range that fits the opening window exactly. A daily candle is refused. Do not approximate a 15-minute range from a larger candle.
- RSI enters only after a later cross back above the entry level, not merely because it is oversold.
- The calendar year is 2026. Weekends and holidays are expected breaks. A missing weekday is a defect. `complete` stays false when any defect remains, including under `--allow-incomplete`.

Offline tests, with no Yahoo call:

```bash
python -m unittest india.tests.test_backtesting
```
