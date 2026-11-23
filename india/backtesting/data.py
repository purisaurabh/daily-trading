"""Historical OHLCV windows for backtests.

The raw Yahoo timestamp array is read before parser filtering. Null candles
keep those timestamps. Daily candles are mapped by their IST calendar date.
Nothing in this module invents a candle.
"""

import datetime as dt
import json

from india.market.calendar import IST, ensure_ist, load_calendar, session_on
from india.market.symbols import yahoo_symbol
from india.providers.yahoo import (
    Bar,
    MarketDataError,
    MissingData,
    UrllibTransport,
    _epoch_ist,
    fetch_chart,
    parse_chart,
)

INTERVAL_SECONDS = {
    "1m": 60,
    "5m": 300,
    "15m": 900,
    "30m": 1800,
    "60m": 3600,
    "1d": 86400,
}
INTERVAL_MINUTES = {
    "1m": 1,
    "5m": 5,
    "15m": 15,
    "30m": 30,
    "60m": 60,
    "1d": 1440,
}
ORB_NATIVE = ("1m", "5m", "15m")
ORB_COARSE = ("30m", "60m")


class DataError(ValueError):
    pass


def interval_seconds(interval):
    if interval not in INTERVAL_SECONDS:
        raise DataError("interval must be 1m, 5m, 15m, 30m, 60m, or 1d")
    return INTERVAL_SECONDS[interval]


def parse_date(value):
    if isinstance(value, dt.datetime):
        return ensure_ist(value).date()
    if isinstance(value, dt.date):
        return value
    return dt.date.fromisoformat(str(value))


def assert_calendar_covers(start, end):
    calendar = load_calendar()
    year = int(calendar["year"])
    if start.year != year or end.year != year:
        raise DataError(
            "the shipped calendar covers %s only; refusing %s to %s"
            % (year, start.isoformat(), end.isoformat())
        )
    if end < start:
        raise DataError("end date is before the start date")
    return calendar


def read_raw_points(payload):
    """Every raw timestamp, including null OHLC, before parse_chart drops them."""
    try:
        chart = payload["chart"]
        result = chart.get("result")
    except (TypeError, KeyError, AttributeError):
        raise MarketDataError("Yahoo returned something that is not a chart")
    if not result:
        err = (chart or {}).get("error") or {}
        raise MissingData(err.get("description") or "Yahoo returned no chart")
    block = result[0]
    stamps = list(block.get("timestamp") or [])
    try:
        quote = block["indicators"]["quote"][0]
    except (KeyError, IndexError, TypeError):
        raise MarketDataError("Yahoo chart has no quote")
    meta = block.get("meta") or {}
    points = []
    for index, epoch in enumerate(stamps):
        values = {}
        null_fields = []
        for name in ("open", "high", "low", "close", "volume"):
            column = quote.get(name) or []
            value = column[index] if index < len(column) else None
            values[name] = value
            if value is None:
                null_fields.append(name)
        points.append({
            "epoch": int(epoch),
            "ts": _epoch_ist(epoch).replace(microsecond=0),
            "open": values["open"],
            "high": values["high"],
            "low": values["low"],
            "close": values["close"],
            "volume": values["volume"],
            "null_fields": null_fields,
        })
    # parse_chart remains the scanner's filter. The backtest does not use its
    # dropped list as the source of null timestamps.
    parse_chart(payload, "1d" if meta.get("dataGranularity") in (None, "1d") else "5m")
    return points, meta


def _try_parse(payload):
    """Call the shared parser when the interval is one it already accepts."""
    granularity = None
    try:
        granularity = payload["chart"]["result"][0].get("meta", {}).get("dataGranularity")
    except (TypeError, KeyError, IndexError):
        granularity = None
    if granularity in ("1m", "5m", "1d"):
        try:
            parse_chart(payload, granularity)
        except (MarketDataError, MissingData):
            return
    elif granularity is None:
        try:
            parse_chart(payload, "1d")
        except (MarketDataError, MissingData):
            return


def load_raw_points(payload):
    try:
        chart = payload["chart"]
        result = chart.get("result")
    except (TypeError, KeyError, AttributeError):
        raise MarketDataError("Yahoo returned something that is not a chart")
    if not result:
        err = (chart or {}).get("error") or {}
        raise MissingData(err.get("description") or "Yahoo returned no chart")
    block = result[0]
    stamps = list(block.get("timestamp") or [])
    try:
        quote = block["indicators"]["quote"][0]
    except (KeyError, IndexError, TypeError):
        raise MarketDataError("Yahoo chart has no quote")
    meta = block.get("meta") or {}
    _try_parse(payload)
    points = []
    for index, epoch in enumerate(stamps):
        null_fields = []
        values = {}
        for name in ("open", "high", "low", "close", "volume"):
            column = quote.get(name) or []
            value = column[index] if index < len(column) else None
            values[name] = value
            if value is None:
                null_fields.append(name)
        points.append({
            "epoch": int(epoch),
            "ts": _epoch_ist(epoch).replace(microsecond=0),
            "open": values["open"],
            "high": values["high"],
            "low": values["low"],
            "close": values["close"],
            "volume": values["volume"],
            "null_fields": null_fields,
        })
    return points, meta


def _stamp(moment):
    if moment is None:
        return None
    if isinstance(moment, dt.datetime):
        return ensure_ist(moment).isoformat()
    return str(moment)


def _defect(symbol, exchange, interval, session_date, kind, timestamp, epoch, detail, null_fields=None):
    return {
        "symbol": symbol,
        "exchange": exchange,
        "interval": interval,
        "session_date": None if session_date is None else session_date.isoformat(),
        "kind": kind,
        "timestamp": _stamp(timestamp),
        "original_epoch": epoch,
        "detail": detail,
        "null_fields": list(null_fields or []),
    }


def _break(symbol, kind, day, name):
    return {
        "symbol": symbol,
        "kind": kind,
        "session_date": day.isoformat(),
        "name": name,
    }


def iter_days(start, end):
    day = start
    while day <= end:
        yield day
        day += dt.timedelta(days=1)


def classify_closed(day):
    session = session_on(day)
    if session.kind != "closed":
        return None
    if day.weekday() >= 5 and not session.source:
        kind = "weekend"
    elif day.weekday() >= 5:
        kind = "weekend"
    else:
        kind = "holiday"
    return kind, session.name


def expected_intraday_starts(session, interval, asof):
    """Candle opens on the session grid. A candle is expected once it has closed."""
    step = dt.timedelta(seconds=interval_seconds(interval))
    start = dt.datetime.combine(session.date, session.open, IST)
    close = dt.datetime.combine(session.date, session.close, IST)
    asof = ensure_ist(asof)
    opens = []
    cursor = start
    while cursor < close:
        end = cursor + step
        done = close if end > close else end
        if asof >= done:
            opens.append(cursor)
        cursor = end
    return opens


def default_asof(start, end, now=None):
    if now is not None:
        return ensure_ist(now)
    last = None
    for day in iter_days(start, end):
        session = session_on(day)
        if session.kind != "closed":
            last = session
    if last is None:
        return dt.datetime.combine(end, dt.time(23, 59), IST)
    return dt.datetime.combine(last.date, last.close, IST)


def _number(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _valid_ohlc(point):
    open_ = _number(point["open"])
    high = _number(point["high"])
    low = _number(point["low"])
    close = _number(point["close"])
    volume = _number(point["volume"])
    if None in (open_, high, low, close, volume):
        return False, "non-numeric OHLC"
    if min(open_, high, low, close) <= 0 or volume < 0:
        return False, "non-positive price or negative volume"
    if high < low or high < open_ or high < close or low > open_ or low > close:
        return False, "high/low does not contain open and close"
    return True, ""


def _bar_from_point(point):
    return Bar(
        point["ts"],
        point["open"],
        point["high"],
        point["low"],
        point["close"],
        int(point["volume"]),
    )


def _session_open_dt(session):
    return dt.datetime.combine(session.date, session.open, IST)


def assess_window(symbol, exchange, interval, points, start, end, asof, source, fetched_at):
    """Coverage against expected sessions. Closed days are breaks, not defects."""
    start = parse_date(start)
    end = parse_date(end)
    assert_calendar_covers(start, end)
    interval_seconds(interval)
    asof = ensure_ist(asof)
    defects = []
    expected_breaks = []
    usable = []
    sessions = []
    for day in iter_days(start, end):
        session = session_on(day)
        closed = classify_closed(day)
        if closed is not None:
            kind, name = closed
            expected_breaks.append(_break(symbol, kind, day, name))
            continue
        sessions.append(session)
    window_points = []
    warmup = []
    for point in points:
        day = point["ts"].date()
        if day < start:
            warmup.append(point)
        elif day <= end:
            window_points.append(point)
    if interval == "1d":
        usable = _assess_daily(
            symbol, exchange, interval, window_points, sessions, defects)
    else:
        usable = _assess_intraday(
            symbol, exchange, interval, window_points, sessions, asof, defects)
    for point in window_points:
        session = session_on(point["ts"].date())
        if session.kind == "closed" and not point["null_fields"]:
            defects.append(_defect(
                symbol, exchange, interval, point["ts"].date(), "unexpected_candle",
                point["ts"], point["epoch"],
                "a candle arrived on a closed session date",
            ))
    usable.sort(key=lambda bar: bar.ts)
    warmup_bars = []
    for point in warmup:
        if point["null_fields"] or session_on(point["ts"].date()).kind == "closed":
            continue
        ok, _why = _valid_ohlc(point)
        if ok:
            warmup_bars.append(_bar_from_point(point))
    warmup_bars.sort(key=lambda bar: bar.ts)
    complete = not defects
    note = ""
    if not sessions:
        note = "the requested range contains no trading sessions"
        complete = not defects
    first_ts = points[0]["ts"] if points else None
    last_ts = points[-1]["ts"] if points else None
    if sessions and not complete:
        defects.append(_defect(
            symbol, exchange, interval, None, "coverage_shortfall",
            first_ts, None if not points else points[0]["epoch"],
            "requested %s to %s; returned %s to %s"
            % (
                start.isoformat(),
                end.isoformat(),
                None if first_ts is None else first_ts.date().isoformat(),
                None if last_ts is None else last_ts.date().isoformat(),
            ),
        ))
        complete = False
    return {
        "symbol": symbol,
        "exchange": exchange,
        "interval": interval,
        "source": source,
        "fetched_at": fetched_at,
        "requested_start": start.isoformat(),
        "requested_end": end.isoformat(),
        "available_start": None if first_ts is None else first_ts.isoformat(),
        "available_end": None if last_ts is None else last_ts.isoformat(),
        "complete": complete,
        "note": note,
        "defects": defects,
        "expected_breaks": expected_breaks,
        "bars": usable,
        "warmup_bars": warmup_bars,
        "yahoo_symbol": yahoo_symbol(symbol, exchange),
        "live": False,
        "delayed": True,
    }


def _assess_daily(symbol, exchange, interval, points, sessions, defects):
    by_date = {}
    nulls = {}
    for point in points:
        day = point["ts"].date()
        if point["null_fields"]:
            nulls.setdefault(day, []).append(point)
        else:
            by_date.setdefault(day, []).append(point)
    usable = []
    open_dates = set()
    for session in sessions:
        day = session.date
        open_dates.add(day)
        found_nulls = nulls.get(day) or []
        found = by_date.get(day) or []
        for point in found_nulls:
            defects.append(_defect(
                symbol, exchange, interval, day, "null_ohlcv",
                point["ts"], point["epoch"],
                "null fields: %s" % ", ".join(point["null_fields"]),
                point["null_fields"],
            ))
        if found_nulls:
            continue
        if not found:
            defects.append(_defect(
                symbol, exchange, interval, day, "skipped_trading_session",
                _session_open_dt(session), None,
                "no daily candle for an open session",
            ))
            continue
        if len(found) > 1:
            for point in found:
                defects.append(_defect(
                    symbol, exchange, interval, day, "duplicate_timestamp",
                    point["ts"], point["epoch"],
                    "more than one daily candle maps to this session",
                ))
            continue
        point = found[0]
        ok, why = _valid_ohlc(point)
        if not ok:
            defects.append(_defect(
                symbol, exchange, interval, day, "invalid_ohlc",
                point["ts"], point["epoch"], why,
            ))
            continue
        usable.append(_bar_from_point(point))
    return usable


def _assess_intraday(symbol, exchange, interval, points, sessions, asof, defects):
    usable = []
    for session in sessions:
        expected = expected_intraday_starts(session, interval, asof)
        expected_set = set(expected)
        todays = [point for point in points if point["ts"].date() == session.date]
        if not todays and expected:
            defects.append(_defect(
                symbol, exchange, interval, session.date, "skipped_trading_session",
                _session_open_dt(session), None,
                "no candles for an open session",
            ))
            continue
        grouped = {}
        for point in todays:
            grouped.setdefault(point["ts"], []).append(point)
        for ts in expected:
            group = grouped.get(ts) or []
            nulls = [point for point in group if point["null_fields"]]
            valids = [point for point in group if not point["null_fields"]]
            for point in nulls:
                defects.append(_defect(
                    symbol, exchange, interval, session.date, "null_ohlcv",
                    point["ts"], point["epoch"],
                    "null fields: %s" % ", ".join(point["null_fields"]),
                    point["null_fields"],
                ))
            if nulls:
                continue
            if not valids:
                defects.append(_defect(
                    symbol, exchange, interval, session.date, "missing_candle",
                    ts, None, "expected candle was not in the response",
                ))
                continue
            if len(valids) > 1:
                for point in valids:
                    defects.append(_defect(
                        symbol, exchange, interval, session.date, "duplicate_timestamp",
                        point["ts"], point["epoch"], "duplicate candle open",
                    ))
                continue
            point = valids[0]
            ok, why = _valid_ohlc(point)
            if not ok:
                defects.append(_defect(
                    symbol, exchange, interval, session.date, "invalid_ohlc",
                    point["ts"], point["epoch"], why,
                ))
                continue
            usable.append(_bar_from_point(point))
        for ts, group in grouped.items():
            if ts in expected_set:
                continue
            for point in group:
                kind = "null_ohlcv" if point["null_fields"] else "unexpected_candle"
                defects.append(_defect(
                    symbol, exchange, interval, session.date, kind,
                    point["ts"], point["epoch"],
                    "timestamp is not an expected session-grid open",
                    point["null_fields"],
                ))
    return usable


def fetch_payload(symbol, exchange, interval, start, end, transport=None, hosts=None, sleeper=None):
    interval_seconds(interval)
    start = parse_date(start)
    end = parse_date(end)
    begin = dt.datetime.combine(start, dt.time(0, 0), IST)
    finish = dt.datetime.combine(end + dt.timedelta(days=1), dt.time(0, 0), IST)
    yahoo = yahoo_symbol(symbol, exchange)
    return fetch_chart(
        yahoo, interval, transport or UrllibTransport(), hosts=hosts, sleeper=sleeper,
        period1=int(begin.timestamp()), period2=int(finish.timestamp()),
    )


def load_symbol(symbol, exchange, interval, start, end, offline_payload=None,
                transport=None, now=None, source=None):
    start = parse_date(start)
    end = parse_date(end)
    assert_calendar_covers(start, end)
    fetched_at = ensure_ist(now) if now is not None else dt.datetime.now(IST)
    if offline_payload is not None:
        payload = offline_payload
        origin = source or "offline-fixture"
    else:
        payload = fetch_payload(symbol, exchange, interval, start, end, transport=transport)
        origin = source or "yahoo"
    points, _meta = load_raw_points(payload)
    asof = default_asof(start, end, now=now)
    quality = assess_window(
        symbol, exchange, interval, points, start, end, asof, origin, fetched_at.isoformat(),
    )
    return quality


def merge_quality(parts):
    defects = []
    breaks = []
    complete = True
    for part in parts:
        defects.extend(part["defects"])
        breaks.extend(part["expected_breaks"])
        if not part["complete"]:
            complete = False
    return {
        "complete": complete,
        "defects": defects,
        "expected_breaks": breaks,
        "symbols": [
            {
                "symbol": part["symbol"],
                "exchange": part["exchange"],
                "source": part["source"],
                "fetched_at": part["fetched_at"],
                "available_start": part["available_start"],
                "available_end": part["available_end"],
                "complete": part["complete"],
                "note": part["note"],
                "yahoo_symbol": part["yahoo_symbol"],
            }
            for part in parts
        ],
        "live": False,
        "delayed": True,
    }


def load_offline_file(path):
    with open(path, encoding="utf-8") as handle:
        return json.load(handle)
