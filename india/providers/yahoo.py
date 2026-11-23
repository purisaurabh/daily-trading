"""Yahoo Finance chart client for NSE (.NS) and BSE (.BO) cash symbols.

The chart endpoint is an unofficial delayed feed. This module never marks a
series live, including when the vendor delay field is 0.
"""

import datetime as dt
import json
import time
import urllib.error
import urllib.parse
import urllib.request

from india.market.calendar import IST, clock, ensure_ist, previous_trading_day, session_on
from india.market.symbols import split_yahoo_symbol, yahoo_symbol

UA = "Mozilla/5.0 (compatible; day-trader-skill-india/0.1)"
HOSTS = ("query2.finance.yahoo.com", "query1.finance.yahoo.com")
RANGES = {"1m": "5d", "5m": "60d", "1d": "2y"}
SECONDS = {"1m": 60, "5m": 300, "15m": 900, "30m": 1800, "60m": 3600, "1d": 86400}
DELAY_NOTE = (
    "Yahoo Finance chart data is unofficial. It is delayed or end-of-day research data, "
    "not a live NSE or BSE feed. A vendor delay of 0 does not make it live."
)


class MarketDataError(RuntimeError):
    pass


class RateLimited(MarketDataError):
    pass


class StaleData(MarketDataError):
    pass


class MissingData(MarketDataError):
    pass


class Bar(object):
    def __init__(self, ts, open_, high, low, close, volume):
        self.ts = ts
        self.open = float(open_)
        self.high = float(high)
        self.low = float(low)
        self.close = float(close)
        self.volume = int(volume)

    def as_dict(self):
        return {
            "ts": self.ts.isoformat(),
            "open": self.open,
            "high": self.high,
            "low": self.low,
            "close": self.close,
            "volume": self.volume,
        }


class UrllibTransport(object):
    def __init__(self, timeout=20):
        self.timeout = timeout

    def get(self, url):
        request = urllib.request.Request(url, headers={"User-Agent": UA})
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                return response.status, response.read()
        except urllib.error.HTTPError as exc:
            body = exc.read() if exc.fp else b""
            return exc.code, body


def chart_url(host, yahoo, interval, range_name=None, period1=None, period2=None):
    """Chart URL. period1 and period2 select a window. Otherwise range_name is used.

    Existing scanner calls pass range_name only, so their query string stays range=...
    """
    encoded = urllib.parse.quote(yahoo, safe=".-")
    if period1 is not None and period2 is not None:
        query = "period1=%s&period2=%s&interval=%s&includePrePost=false" % (
            int(period1), int(period2), interval)
    else:
        query = "range=%s&interval=%s&includePrePost=false" % (range_name, interval)
    return "https://%s/v8/finance/chart/%s?%s" % (host, encoded, query)


def _epoch_ist(epoch):
    return dt.datetime.fromtimestamp(int(epoch), tz=IST)


def parse_chart(payload, interval):
    """Return (bars, dropped_epochs, meta). Null OHLC or volume is missing data."""
    try:
        chart = payload["chart"]
        result = chart.get("result")
    except (TypeError, KeyError, AttributeError):
        raise MarketDataError("Yahoo returned something that is not a chart")
    if not result:
        err = (chart or {}).get("error") or {}
        raise MissingData(err.get("description") or "Yahoo returned no chart")
    block = result[0]
    meta = block.get("meta") or {}
    stamps = block.get("timestamp") or []
    try:
        quote = block["indicators"]["quote"][0]
    except (KeyError, IndexError, TypeError):
        raise MarketDataError("Yahoo chart has no quote")
    bars = []
    dropped = []
    for i, epoch in enumerate(stamps):
        try:
            open_ = quote["open"][i]
            high = quote["high"][i]
            low = quote["low"][i]
            close = quote["close"][i]
            volume = quote["volume"][i]
        except (KeyError, IndexError, TypeError):
            dropped.append(epoch)
            continue
        if None in (open_, high, low, close, volume):
            dropped.append(epoch)
            continue
        bars.append(Bar(_epoch_ist(epoch), open_, high, low, close, volume))
    bars.sort(key=lambda bar: bar.ts)
    return bars, dropped, meta


def _as_ist(value):
    if isinstance(value, dt.datetime):
        return ensure_ist(value).replace(microsecond=0)
    return _epoch_ist(value).replace(microsecond=0)


def _aligned(ts, seconds):
    midnight = dt.datetime.combine(ts.date(), dt.time(0), IST)
    return int((ts - midnight).total_seconds()) % seconds == 0


def _bar_in_session(ts):
    """A candle belongs to the continuous session when it starts inside [open, close)."""
    sess = session_on(ts.date())
    if sess.kind == "closed" or sess.open is None:
        return False, sess
    wall = ts.time().replace(tzinfo=None)
    return sess.open <= wall < sess.close, sess


def _incomplete(ts, interval, now):
    """The forming candle, including Yahoo's off-grid 'now' stamp. Daily bars use the session close."""
    if interval == "1d":
        today = session_on(now.date())
        return ts.date() == now.date() and today.kind != "closed" and clock(now) < today.close
    seconds = SECONDS[interval]
    if not _aligned(ts, seconds):
        return True
    return ts + dt.timedelta(seconds=seconds) > now


def review_session(now):
    """The session whose completed candles decide whether a signal is allowed."""
    now = ensure_ist(now)
    today = session_on(now.date())
    if today.kind != "closed" and today.open is not None and clock(now) >= today.open:
        return today
    return session_on(previous_trading_day(now.date()))


def expected_starts(session, interval, now):
    """Completed candle-open times for one session. Later candles are not expected yet."""
    if session.kind == "closed" or session.open is None:
        return []
    seconds = SECONDS[interval]
    start = dt.datetime.combine(session.date, session.open, IST)
    close = dt.datetime.combine(session.date, session.close, IST)
    now = ensure_ist(now)
    opens = []
    cursor = start
    while cursor < close and cursor + dt.timedelta(seconds=seconds) <= now:
        opens.append(cursor)
        cursor += dt.timedelta(seconds=seconds)
    return opens


def completed_bars(bars, interval, now):
    """Drop the candle that has not finished. It is returned separately and is not a bar."""
    now = ensure_ist(now)
    kept = []
    partial = None
    for bar in bars:
        ts = bar.ts.astimezone(IST).replace(microsecond=0)
        if ts.date() > now.date():
            continue
        if _incomplete(ts, interval, now):
            partial = bar
            continue
        kept.append(bar)
    return kept, partial


def _cap(rows, limit=8):
    return list(rows[:limit])


def classify_bars(bars, dropped, interval, now):
    """Separate expected calendar breaks from defects in the session being scanned.

    Nothing in this report is filled in. A null or a hole stays missing.
    """
    now = ensure_ist(now)
    seconds = SECONDS[interval]
    finished, partial = completed_bars(bars, interval, now)
    review = review_session(now)
    duplicates = []
    seen = set()
    ordered = sorted(finished, key=lambda bar: bar.ts.astimezone(IST))
    for bar in ordered:
        key = bar.ts.astimezone(IST).replace(microsecond=0).isoformat()
        if key in seen:
            duplicates.append(key)
        seen.add(key)
    null_during = []
    null_outside = []
    incomplete = []
    for raw in dropped or []:
        ts = _as_ist(raw)
        if _incomplete(ts, interval, now):
            incomplete.append(ts.isoformat())
            continue
        inside, _sess = _bar_in_session(ts)
        if inside:
            null_during.append(ts.isoformat())
        else:
            null_outside.append(ts.isoformat())
    gaps_during = []
    skipped_sessions = []
    expected_breaks = 0
    for left, right in zip(ordered, ordered[1:]):
        left_ts = left.ts.astimezone(IST).replace(microsecond=0)
        right_ts = right.ts.astimezone(IST).replace(microsecond=0)
        if left_ts.date() != right_ts.date():
            day = left_ts.date() + dt.timedelta(days=1)
            skipped = []
            while day < right_ts.date():
                if session_on(day).kind != "closed":
                    skipped.append(day.isoformat())
                day += dt.timedelta(days=1)
            if skipped:
                skipped_sessions.extend(skipped)
            else:
                expected_breaks += 1
            continue
        cursor = left_ts + dt.timedelta(seconds=seconds)
        missing = []
        while cursor < right_ts:
            inside, _sess = _bar_in_session(cursor)
            if inside and not _incomplete(cursor, interval, now):
                missing.append(cursor.strftime("%H:%M"))
            cursor += dt.timedelta(seconds=seconds)
        if missing:
            gaps_during.append({
                "date": left_ts.date().isoformat(),
                "from": left_ts.isoformat(),
                "to": right_ts.isoformat(),
                "missing": missing,
            })
    expected = expected_starts(review, interval, now)
    have = set()
    for bar in ordered:
        ts = bar.ts.astimezone(IST).replace(microsecond=0)
        if ts.date() == review.date:
            have.add(ts)
    review_missing = [item.strftime("%H:%M") for item in expected if item not in have]
    review_duplicates = [item for item in duplicates if item.startswith(review.date.isoformat())]
    blocks = bool(review_missing or review_duplicates)
    through = expected[-1].strftime("%H:%M") if expected else None
    if review_duplicates:
        reason = "%s has duplicate timestamps (%s). No candle was filled." % (
            review.date.isoformat(), ", ".join(_cap(review_duplicates)))
    elif review_missing:
        reason = "%s is missing completed %s candles at %s. Missing candles were not filled." % (
            review.date.isoformat(), interval, ", ".join(_cap(review_missing, 12)))
    else:
        reason = "%s is complete through %s." % (review.date.isoformat(), through or "the session open")
        if partial is not None or incomplete:
            reason += " The current candle was excluded."
        if null_during or gaps_during or skipped_sessions:
            reason += " Other sessions have %d null bars and %d holes. Those candles were not filled." % (
                len(null_during), len(gaps_during))
    return {
        "blocks_signal": blocks,
        "reason": reason,
        "review_session": review.date.isoformat(),
        "complete_through": through,
        "incomplete_current": len(incomplete) + (1 if partial is not None else 0),
        "null_during_session": len(null_during),
        "null_outside_session": len(null_outside),
        "duplicate_timestamps": duplicates,
        "gaps_during_session": gaps_during,
        "expected_calendar_breaks": expected_breaks,
        "skipped_trading_sessions": skipped_sessions,
        "review_missing": review_missing,
        "examples": {
            "review_missing": _cap(review_missing, 12),
            "null_during_session": _cap(null_during, 5),
            "null_outside_session": _cap(null_outside, 5),
            "duplicates": _cap(duplicates, 5),
            "gaps_during_session": _cap(gaps_during, 5),
            "incomplete_current": None if partial is None else partial.ts.astimezone(IST).isoformat(),
        },
    }


def assess_staleness(bars, interval, now, max_age_seconds):
    """True when the series is too old to use. Fresh Yahoo data is still not live."""
    now = ensure_ist(now)
    if interval == "1d":
        if not bars:
            return True, "no completed daily bars"
        expected = _expected_daily_date(now)
        last_day = bars[-1].ts.astimezone(IST).date()
        if last_day < expected:
            return True, "last daily bar %s is older than the last completed session %s" % (
                last_day.isoformat(), expected.isoformat())
        return False, "daily bar matches the last completed session; delayed, not live"
    seconds = SECONDS[interval]
    limit = int(max_age_seconds if max_age_seconds is not None else (180 if interval == "1m" else 900))
    today = session_on(now.date())
    if today.kind != "closed" and today.open <= clock(now) < today.close:
        if not bars:
            return True, "no completed intraday bars"
        last = bars[-1]
        age = (now - (last.ts + dt.timedelta(seconds=seconds))).total_seconds()
        if age > limit:
            return True, "last completed %s bar is %.0f seconds old; limit is %s" % (interval, age, limit)
        return False, "within the stale-data limit; delayed, not live"
    if today.kind != "closed" and clock(now) >= today.close:
        target = today
    else:
        target = session_on(previous_trading_day(now.date()))
    day_bars = [bar for bar in bars if bar.ts.astimezone(IST).date() == target.date]
    if not day_bars:
        return True, "no %s bars for the last finished session %s" % (interval, target.date.isoformat())
    close_at = dt.datetime.combine(target.date, target.close, IST)
    last = day_bars[-1]
    if last.ts + dt.timedelta(seconds=seconds) < close_at:
        return True, "bars for %s stop before the session close %s" % (
            target.date.isoformat(), target.close.strftime("%H:%M"))
    return False, "last finished session is covered; delayed, not live"


def _expected_daily_date(now):
    today = session_on(now.date())
    if today.kind != "closed" and clock(now) >= today.close:
        return now.date()
    return previous_trading_day(now.date())


def _seal(payload):
    payload["live"] = False
    payload["delayed"] = True
    if payload["live"] is not False or payload["delayed"] is not True:
        raise MarketDataError("refusing to mark vendor data as live")
    return payload


def build_series(symbol, exchange, interval, bars, dropped, meta, now, max_age_seconds, source="yahoo"):
    if interval not in SECONDS:
        raise MarketDataError("interval must be 1m, 5m, 15m, 30m, 60m, or 1d")
    now = ensure_ist(now)
    yahoo = yahoo_symbol(symbol, exchange)
    base, parsed_exchange = split_yahoo_symbol(yahoo)
    finished, partial = completed_bars(bars, interval, now)
    quality = classify_bars(bars, dropped, interval, now)
    stale, reason = assess_staleness(finished, interval, now, max_age_seconds)
    vendor_delay = None if not meta else meta.get("delay")
    note = DELAY_NOTE
    if vendor_delay == 0:
        note += " The payload said delay 0. It is still marked delayed."
    return _seal({
        "symbol": base,
        "exchange": parsed_exchange,
        "yahoo_symbol": yahoo,
        "interval": interval,
        "source": source,
        "fetched_at": now.isoformat(),
        "timezone": "Asia/Kolkata",
        "vendor_delay_field": vendor_delay,
        "note": note,
        "bars": [bar.as_dict() for bar in finished],
        "partial_bar": None if partial is None else partial.as_dict(),
        "data_quality": quality,
        "missing": {
            "null_during_session": quality["null_during_session"],
            "null_outside_session": quality["null_outside_session"],
            "incomplete_current": quality["incomplete_current"],
            "duplicate_timestamps": quality["duplicate_timestamps"],
            "gaps_during_session": quality["gaps_during_session"],
            "review_missing": quality["review_missing"],
            "blocks_signal": quality["blocks_signal"],
            "reason": quality["reason"],
        },
        "stale": stale,
        "stale_reason": reason,
    })


def has_missing(series):
    """True only when the session being scanned is missing candles or has duplicates."""
    quality = series.get("data_quality") or series.get("missing") or {}
    return bool(quality.get("blocks_signal"))


def require_usable(series, require_complete=True):
    if series.get("live") is not False or series.get("delayed") is not True:
        raise MarketDataError("refusing to treat this series as live")
    if require_complete and has_missing(series):
        quality = series.get("data_quality") or {}
        raise MissingData(quality.get("reason") or "the session being scanned is missing candles")
    if series.get("stale"):
        raise StaleData(series.get("stale_reason") or "stale data")
    return series


def fetch_chart(yahoo, interval, transport, hosts=None, sleeper=None, range_name=None,
                 period1=None, period2=None):
    """GET the chart. 429 waits once per host, then the next host. Never returns a live flag.

    A historical window passes period1 and period2. The scanner omits both and keeps
    the range query for 1m, 5m, and 1d.
    """
    hosts = list(hosts or HOSTS)
    sleeper = sleeper or time.sleep
    if period1 is None or period2 is None:
        if range_name is None and interval not in RANGES:
            raise MarketDataError("interval must be 1m, 5m, or 1d unless period1 and period2 are set")
        range_name = range_name or RANGES[interval]
    last_status = None
    for host in hosts:
        url = chart_url(host, yahoo, interval, range_name, period1=period1, period2=period2)
        for attempt in (1, 2):
            status, body = transport.get(url)
            last_status = status
            if status == 200:
                return json.loads(body.decode("utf-8"))
            if status == 429 and attempt == 1:
                sleeper(1.0)
                continue
            break
    if last_status == 429:
        raise RateLimited("Yahoo rate limited both hosts. No bars were marked live.")
    raise MarketDataError("Yahoo answered HTTP %s" % last_status)


def load_history(symbol, exchange, interval, now, max_age_seconds=None, offline_payload=None,
                 transport=None, hosts=None, sleeper=None, reject_stale=True, require_complete=False):
    if interval not in RANGES:
        raise MarketDataError("interval must be 1m, 5m, or 1d")
    yahoo = yahoo_symbol(symbol, exchange)
    if offline_payload is not None:
        payload = offline_payload
        source = "offline-fixture"
    else:
        payload = fetch_chart(yahoo, interval, transport or UrllibTransport(), hosts=hosts, sleeper=sleeper)
        source = "yahoo"
    bars, dropped, meta = parse_chart(payload, interval)
    series = build_series(symbol, exchange, interval, bars, dropped, meta, now, max_age_seconds, source=source)
    if reject_stale or require_complete:
        require_usable(series, require_complete=require_complete)
    return series


def bars_from_series(series):
    """Rebuild Bar objects from a sealed series. Timestamps stay in the stored offset."""
    out = []
    for row in series["bars"]:
        ts = dt.datetime.fromisoformat(row["ts"])
        if ts.tzinfo is None:
            raise MarketDataError("bar timestamp lost its timezone")
        out.append(Bar(ts, row["open"], row["high"], row["low"], row["close"], row["volume"]))
    return out


def _main(argv):
    import argparse
    parser = argparse.ArgumentParser(description="Delayed Yahoo OHLCV for NSE/BSE. Never live.")
    parser.add_argument("symbol")
    parser.add_argument("--exchange", default="NSE")
    parser.add_argument("--interval", default="5m", choices=["1m", "5m", "1d"])
    parser.add_argument("--offline", help="chart JSON fixture, no network")
    parser.add_argument("--now", help="ISO timestamp used for the stale check")
    parser.add_argument("--allow-stale", action="store_true")
    args = parser.parse_args(argv)
    now = dt.datetime.fromisoformat(args.now) if args.now else dt.datetime.now(IST)
    offline = None
    if args.offline:
        with open(args.offline, encoding="utf-8") as fh:
            offline = json.load(fh)
    try:
        series = load_history(
            args.symbol, args.exchange, args.interval, now,
            offline_payload=offline, reject_stale=not args.allow_stale,
        )
    except (StaleData, MissingData, RateLimited, MarketDataError) as exc:
        print(json.dumps({"live": False, "error": str(exc)}))
        return 2
    print(json.dumps({
        "live": series["live"],
        "delayed": series["delayed"],
        "source": series["source"],
        "yahoo_symbol": series["yahoo_symbol"],
        "interval": series["interval"],
        "bars": len(series["bars"]),
        "stale": series["stale"],
        "data_quality": series.get("data_quality"),
        "fetched_at": series["fetched_at"],
        "note": series["note"],
    }, indent=2))
    return 0


def main(argv=None):
    return _main(argv)


if __name__ == "__main__":
    raise SystemExit(main())
