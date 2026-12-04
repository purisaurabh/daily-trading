"""Session coverage for the historical store.

Daily coverage is one slot per open session date. Intraday coverage uses
the existing exchange session grid: a session is complete only when every
expected open has a usable candle. A null, invalid, or missing timestamp
keeps the session incomplete. An error or empty response is a failed
attempt and is distinct from a session that was never requested.
"""

import datetime as dt

from india.backtesting.data import (
    assert_calendar_covers,
    expected_intraday_starts,
    interval_seconds,
    parse_date,
)
from india.data.quality import candle_issue, candle_usable
from india.market.calendar import IST, ensure_ist, session_on


def session_coverage(interval, start, end, candles, fetches):
    """Classify each open session in the range.

    Closed days are omitted. Unsupported intervals fail through
    interval_seconds. The as-of instant for a past session is that
    session's own close, so the full grid is expected.
    """
    interval_seconds(interval)
    start = parse_date(start)
    end = parse_date(end)
    assert_calendar_covers(start, end)
    by_day = {}
    for candle in candles:
        by_day.setdefault(candle["session_date"], []).append(candle)
    reports = []
    day = start
    while day <= end:
        session = session_on(day)
        if session.kind == "closed":
            day += dt.timedelta(days=1)
            continue
        expected = _expected(interval, session)
        rows = by_day.get(day.isoformat(), [])
        attempt, failed_fetches, empty_fetches = _attempt(fetches, day)
        usable = []
        unusable = []
        filled = set()
        for row in rows:
            stamp = ensure_ist(dt.datetime.fromisoformat(row["ts_ist"])).replace(microsecond=0)
            if interval != "1d" and stamp not in expected:
                unusable.append({"timestamp": stamp.isoformat(), "reason": "session_misaligned"})
                continue
            if candle_usable(row):
                usable.append(stamp.isoformat())
                filled.add(stamp)
                continue
            unusable.append({
                "timestamp": stamp.isoformat(),
                "reason": candle_issue(row) or "invalid_ohlc",
            })
        if interval == "1d":
            missing = [] if filled else [expected[0].isoformat()]
        else:
            missing = [stamp.isoformat() for stamp in expected if stamp not in filled]
        if not missing:
            status = "complete"
        elif rows:
            status = "partial"
        elif attempt in ("failed", "empty"):
            status = "failed"
        else:
            status = "missing"
        reports.append({
            "session_date": day.isoformat(),
            "interval": interval,
            "status": status,
            "attempt": attempt,
            "expected": [stamp.isoformat() for stamp in expected],
            "usable": sorted(set(usable)),
            "missing": missing,
            "unusable": unusable,
            "failed_fetches": failed_fetches,
            "empty_fetches": empty_fetches,
        })
        day += dt.timedelta(days=1)
    return reports


def _expected(interval, session):
    if interval == "1d":
        return [dt.datetime.combine(session.date, session.open, IST)]
    asof = dt.datetime.combine(session.date, session.close, IST)
    return expected_intraday_starts(session, interval, asof)


def _attempt(fetches, day):
    key = day.isoformat()
    matched = [
        fetch for fetch in fetches
        if fetch["requested_start"] <= key <= fetch["requested_end"]
    ]
    failed = 0
    empty = 0
    data = 0
    for fetch in matched:
        status = fetch.get("status")
        if status == "error":
            failed += 1
        elif status == "empty":
            empty += 1
        elif status != "pending":
            data += 1
    if not matched:
        attempt = "none"
    elif data:
        attempt = "data"
    elif failed:
        attempt = "failed"
    elif empty:
        attempt = "empty"
    else:
        attempt = "none"
    return attempt, failed, empty
