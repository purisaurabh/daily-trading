---
name: nse-data
description: >-
  Delayed NSE and BSE market data for cash equities. Maps symbols to Yahoo
  Finance .NS and .BO tickers, loads daily, 5-minute, and 1-minute OHLCV,
  records timestamps and the source, and rejects missing or stale bars.
  Handles Yahoo HTTP 429 by waiting once and trying the second host. Reads
  NSE and BSE corporate announcements as two separate feeds. Never calls
  delayed or unavailable data live. Use for Indian historical research,
  Reliance or any NSE/BSE quote, Yahoo bars, or exchange announcements.
---

# nse-data

Yahoo Finance is an unofficial delayed feed. Every series this skill prints has `"live": false`. If a download fails or is rate limited, say the feed is unavailable. Do not fill a missing candle with a guessed price or volume, and do not call an empty feed "no news" as if it were live. `data_quality.reason` names the defect: a hole in the session being scanned, a duplicate timestamp, a null bar, or the unfinished current candle. Overnight, weekend, and holiday breaks are expected and are not filled.

Run from the repository root:

```bash
python -m india.providers history RELIANCE --exchange NSE --interval 5m --offline india/tests/fixtures/yahoo_reliance_5m.json --now 2026-11-23T09:25:00+05:30
python -m india.providers history RELIANCE --exchange NSE --interval 1d
python -m india.providers history RELIANCE --exchange BSE --interval 5m
python -m india.providers history 500325 --exchange BSE --interval 1d
python -m india.providers announcements RELIANCE --bse-code 500325 --nse-offline india/tests/fixtures/nse_announcements.json --bse-offline india/tests/fixtures/bse_announcements.json
```

Omit `--offline` only when the user wants a fresh Yahoo or announcement request. Still label the result delayed. `--allow-stale` prints a stale series and must not be used as a trade signal.

Symbol rules: NSE cash symbols become `SYMBOL.NS`. BSE symbols become `SYMBOL.BO`. A numeric BSE scrip such as `500325` becomes `500325.BO`. BSE announcements need that numeric scrip code.

Intervals are `1m`, `5m`, and `1d`. One-minute history on Yahoo only goes back about a week. Null prices, duplicate timestamps, and holes inside a session are missing data. During the session, 1-minute bars older than 180 seconds and 5-minute bars older than 900 seconds are stale. Those limits are `data.max_age_seconds` in `india/config.json`.

Keep NSE and BSE announcements in their own lists. Do not merge them into one live tape.
