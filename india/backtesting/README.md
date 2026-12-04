# Indian cash-equity backtests

This package replays long-only NSE and BSE cash setups on historical candles. It is paper research. It does not connect to a broker, it does not send orders, and it does not write the paper-trading ledger.

`india/config.json` must keep `paper` true and `live_trading` false. The runner calls the same paper check as the rest of the Indian module. Turning live trading on raises `LiveTradingDisabled` before any simulation.

A finished run can be profitable on the supplied candles and still be a poor guide to live trading. Read `complete` in `summary.json` first. Then check the defect list, the cost schedule, the fill rules in `assumptions.json`, and a window the parameters were not chosen on. `DISCLAIMER` in that file is part of the result.

## What a run does

1. Load candles for the requested symbols, interval, and dates.
2. Record data defects before any strategy sees a bar. Missing, null, duplicate, and invalid bars are kept. They are not filled in.
3. Walk each closed candle in time order. Books that share a timestamp are handled in `book_key` order (usually `security_id`). Shared cash and `max_open_positions` are applied sequentially, so an earlier key can win when both would otherwise fill.
4. A signal is known at that candle's close. The earliest fill is the next candle's open, after slippage. If there is no next candle, the order is unfilled and no price is invented.
5. Size whole shares from the fill, then reject the order if the stop, the target, the cash, or a risk limit fails.
6. Write reports. Open positions stay open. They are not copied into the closed-trade list.

On `historical_pit`, membership is resolved per session. Leaving the index blocks new entries that session; an already-open position is not force-flattened solely for that removal. Stops, targets, strategy exits, square-off, and max-holding still apply. Missing listings or prices still leave `complete` false. Delisting and suspension observations are informational: they do not by themselves end index membership, and they do not prove the name stays tradable.

Each strategy has its own settings. `defaults.json` is the base. A `--config` JSON object overrides those keys. `--opening-range-interval` and `--allow-daily-vwap` override those two fields after that. Risk limits and costs come from `india/config.json`, not from the strategy file. Default research capital is ₹50,000, with at most 3 open positions and at most 100% of the starting capital allocated. Per-trade loss, daily loss, trades per day, and minimum reward:risk stay the values in `india/config.json` (₹500, ₹1,500, 3, and 1.5 unless you edit that file).

## Strategies

All five are long only. One open position per symbol. No shorts and no leverage.

| Name | Entry | Exit the strategy adds | Default stop and target |
| --- | --- | --- | --- |
| `orb` | First close above the opening-range high. Default range is the first 15 minutes of that session's published open. Volume confirmation is on (20-bar lookback, minimum 1.5). | Intraday square-off, or the stop/target. | Stop at the range low. Target at 2R from the fill. |
| `vwap` | Close crosses from at or below session VWAP to above it. VWAP resets each session. | Stop/target, and intraday square-off when style is intraday. | 0.5% stop from the fill. Target 2R. Volume confirmation is off. |
| `ema_crossover` | Bullish EMA 9/21 cross. The first bar where both averages exist is not a cross. | Bearish cross, plus stop/target. | 1% stop. Target 2R. |
| `rsi` | RSI(14) must print below 30 first. A later cross back above 30 is the entry. A bar that is only oversold is not a buy. | Cross above 70, plus stop/target. | 1% stop. Target 2R. |
| `orb_vwap` | Same candle closes above the opening-range high and above VWAP. | Stop/target, and intraday square-off when style is intraday. | Same range stop and 2R target as `orb`. |

`orb` and `orb_vwap` accept 1m, 5m, and 15m candles when the range length is an exact multiple of that candle. A 30m or 60m series can be traded only when `--opening-range-interval` is 1m, 5m, or 15m and that finer series is loaded. The first trade candle must start at or after the range ends. A daily candle is always rejected (`daily_candle_overlaps_opening_range`) because it contains the opening range. A hole inside the opening window means that session has no range. Daily VWAP is refused unless `--allow-daily-vwap` is set.

## Data

Symbols use the existing Yahoo map (`.NS` / `.BO`). Universes are NIFTY 50, NIFTY Next 50, and NIFTY 500 from the snapshot shipped with this repository, plus a JSON watchlist. Membership is that snapshot, not the membership on each historical date.

The calendar is the 2026 NSE holiday list, including the 8 November 2026 Muhurat session at its published hours. Dates outside 2026 are refused. Weekends, holidays, and the Muhurat gap are expected breaks. A weekday with no candle is a defect. A request that ends on a Saturday still expects Friday's session. A weekend-only range has no sessions and is complete.

Yahoo daily bars are timestamped at 00:00 UTC, which is 05:30 IST on the session date. The backtester maps them by that IST date. It does not require the clock to read 09:15. The price used is the daily open, high, low, or close. The execution clock written on a daily order is the session's published open. Intraday timestamps are the candle opens.

Null OHLC stays a `null_ohlcv` defect with the original timestamp. It is not rewritten as a missing candle. The simulator never synthesizes a bar. `--allow-incomplete` may run on the valid bars only. `complete` stays false and every defect is still listed.

Valid OHLC with volume zero is kept as a usable candle. Paper fills are not blocked by zero volume alone. Stage 3 HistoryStore quality may warn on a `zero_volume_run`; that warning does not invent volume and is not proof of executable liquidity.

Yahoo's own intraday history is short: about 7 days for 1-minute bars and about 60 days for 5, 15, 30, and 60-minute bars. This package does not stitch or resample those series into a longer history.

## Costs, fills, and P&L

Costs are the `costs` object in `india/config.json` (brokerage, STT, exchange, SEBI, stamp, GST, and slippage in basis points). They are assumptions for research, not a broker tariff and not tax advice.

- Buy slippage raises the fill. Sell slippage lowers it. Each fill is slipped once.
- Percent and point stops are measured from the fill. A reward-multiple target is placed from the fill. The order is rejected when the stop is not below the fill, the target is not above it, or the reward:risk on the fill is below the minimum.
- Gross P&L is `(exit fill - entry fill) * quantity` after slippage and before charges.
- Charges are the stored entry total plus the stored exit total. Each total is applied to cash once. Net P&L is gross minus those charges.
- A gross winner can be a net loser. Win rates and profit factors use closed trades only. If there is no losing trade, profit factor is null and the reason is `undefined_no_losing_trades`.
- Unrealized price P&L uses the last completed close and does not subtract a hypothetical exit charge. Entry charges on an open position are listed separately. Final equity is cash plus the mark times quantity.
- If one candle touches the stop and the target, the stop fills first (`stop_and_target_same_bar_stop_first`). A gap through the stop sells at the open. A gap through the target sells at the target.
- Intraday style squares off at the close of the last candle that closes at or before 15:20, and fills at the next open when that open is still before the session close. A 15-minute series has no such open, so the square-off stays unfilled and `complete` is false. Swing style may hold overnight. There is no trading on holidays.

## Commands

From the repository root, with the same Python that can import this tree:

```bash
python -m india.backtesting run --strategy orb --symbol RELIANCE --exchange NSE --start 2026-01-02 --end 2026-01-30 --interval 1d --style swing --output india/state/backtests/reliance-orb
```

Daily `orb` is rejected. Use `ema_crossover`, `rsi`, or `vwap --allow-daily-vwap` on a daily series. For an opening-range test, use 1m, 5m, or 15m.

```bash
python -m india.backtesting run --strategy orb --symbol RELIANCE --start 2026-11-16 --end 2026-11-20 --interval 5m --style intraday --offline path/to/RELIANCE.json --output india/state/backtests/reliance-orb

python -m india.backtesting compare --strategies orb,vwap,ema_crossover,rsi,orb_vwap --symbol RELIANCE --start 2026-11-16 --end 2026-11-20 --interval 5m --style intraday

python -m india.backtesting split --strategy ema_crossover --symbol RELIANCE --interval 1d --style swing --train 2026-01-02:2026-01-16 --validate 2026-01-19:2026-01-23 --test 2026-01-27:2026-01-30

python -m india.backtesting sensitivity --strategy ema_crossover --symbol RELIANCE --start 2026-01-02 --end 2026-01-30 --interval 1d --style swing --param fast=8,9,10 --param slow=21,26
```

`--offline` is one chart JSON file (with a single `--symbol`) or a directory of `SYMBOL_interval.json` / `SYMBOL.json` files. Without it, the runner requests Yahoo `period1`/`period2` for that window. The scanner's own chart URLs still use `range=`.

Add `--allow-incomplete` to simulate the valid bars of a window that has defects. The process exit code is 2 when `complete` is false, except `sensitivity`, which writes the grid and exits 0. A sensitivity row's best parameter is informational. `parameters_selected_from_test` is false. Split runs the same config on each window and does not pick parameters from the test window.

`--benchmark` on `run` also writes `benchmark.json`: equal capital slices, buy at the first open after slippage, mark at the last close after slippage, same cost schedule. Strategy runs do not close positions that way.

## Reports

The output directory contains:

- `summary.json`: paper flags, `complete`, metrics, open positions, the disclaimer, and short reproducibility hash references.
- `reproducibility.json`: versioned C.4 input/provenance manifest (schema, hashes, universe, price, adjusted, configuration, completion).
- `trades.csv` and `trades.json`: closed trades only.
- `equity_curve.csv`: cash, mark, and equity by timestamp.
- `data_quality.json`: every defect and every expected calendar break.
- `assumptions.json`: fill, cost, and calendar rules used for that run.

`compare` adds `comparison.csv` and `comparison.json`. `split` adds `split.json`. `sensitivity` adds `sensitivity.json`.

## Tests

Offline only. No network:

```bash
python -m unittest india.tests.test_backtesting
python -m unittest discover -s india/tests
python -m unittest discover -s tests
```

On this machine the interpreter is `C:\Users\saura\AppData\Local\Programs\Python\Python312\python.exe` when `python` is not on `PATH`.
