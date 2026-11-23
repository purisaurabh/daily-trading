---
name: nse-market
description: >-
  Indian cash-market calendar and symbol universes for NSE and BSE. Knows
  Asia/Kolkata, the regular session 09:15-15:30, the 09:15-09:30 opening
  range, no new intraday entries at 14:45, and flat-by 15:20. Uses the 2026
  NSE holiday list and the 8 November 2026 Muhurat session at its own
  published hours. Lists NIFTY 50, NIFTY NEXT 50, NIFTY 500, and a JSON
  watchlist. Use when the user asks if the Indian market is open, about NSE
  or BSE holidays, Muhurat trading, Nifty constituents, or a watchlist.
---

# nse-market

Paper research only. This skill does not place orders. Live trading is disabled.

Run from the repository root. On this machine `python` may not be on PATH. Use:

`%LOCALAPPDATA%\Programs\Python\Python312\python.exe`

```bash
python -m india.market calendar --date 2026-11-23
python -m india.market calendar --now 2026-11-08T14:20:00+05:30
python -m india.market calendar --date 2026-11-08 --cas
python -m india.market symbols --universe nifty50
python -m india.market symbols --universe nifty_next50
python -m india.market symbols --universe nifty500
python -m india.market symbols --watchlist india/watchlists/example.json
python -m india.market symbols --symbol RELIANCE --exchange NSE
```

Rules the tools already enforce:

- Timezone is Asia/Kolkata, UTC+05:30, with no daylight saving.
- A regular weekday session is 09:15-15:30. The opening range is the first 15 minutes of that session.
- Intraday entries stop at 14:45. Intraday positions are due flat at 15:20. Swing entries may continue until the session close and are not forced flat at 15:20.
- Muhurat on 8 November 2026 is a Sunday session, continuous trading 14:20-15:30 for non-CAS securities and until 15:15 for CAS securities (NSE/CMTR/76941, 19 October 2026). Do not describe it as a 09:15 open.
- Holiday dates come from NSE/CMTR/71775 (12 December 2025). The same file is used for BSE cash equities until a separate BSE notice is added.
- NIFTY lists are the offline CSVs in `india/market/universes/`, downloaded 2026-11-23. The Nifty 500 file has 501 symbols. Refresh those CSVs from the URLs in `manifest.json` after an index rebalance.
- F&O is not implemented. A watchlist entry with a segment other than EQ is rejected.

State stays under `india/`. Do not write into `trader/` and do not edit the US `trader-*` skills.
