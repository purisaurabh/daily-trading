"""Intraday and swing scans for NSE and BSE cash equities.

The scan reports indicator values and, when the rules agree, a long setup.
It does not size an order and it does not send one. Short setups are never emitted.
"""

import datetime as dt
import json
import time

from india.market.calendar import IST, ensure_ist, session_on
from india.market.symbols import assert_cash_equity, resolve_list
from india.providers.yahoo import bars_from_series
from india.scanner.indicators import (
    ema_crossover,
    macd,
    momentum,
    opening_range,
    orb_state,
    relative_volume,
    rsi,
    support_resistance,
    volume_breakout,
    vwap,
)


def _dt(moment):
    if isinstance(moment, dt.datetime):
        return ensure_ist(moment)
    parsed = dt.datetime.fromisoformat(moment)
    return ensure_ist(parsed)


def _session_bounds(session):
    start = dt.datetime.combine(session.date, session.opening_range_start, IST)
    end = dt.datetime.combine(session.date, session.opening_range_end, IST)
    return start, end


def _last(values):
    for value in reversed(values):
        if value is not None:
            return value
    return None


def scan_bars(bars, style, session, settings=None):
    """Scan one symbol's completed bars. `session` must be that bar date's session."""
    settings = settings or {}
    style = style or "intraday"
    if style not in ("intraday", "swing"):
        raise ValueError("style must be intraday or swing")
    if session.kind == "closed":
        return _result(style, session, None, "market is closed", {})
    if not bars:
        return _result(style, session, None, "no completed bars", {})
    closes = [bar.close for bar in bars]
    volumes = [bar.volume for bar in bars]
    rsi_period = int(settings.get("rsi_period", 14))
    fast = int(settings.get("ema_fast", 9))
    slow = int(settings.get("ema_slow", 21))
    mom_n = int(settings.get("momentum_lookback", 10))
    rvol_n = int(settings.get("relative_volume_lookback", 20))
    rvol_min = float(settings.get("relative_volume_min", 1.5))
    vol_mult = float(settings.get("volume_breakout_multiple", 2.0))
    macd_fast = int(settings.get("macd_fast", 12))
    macd_slow = int(settings.get("macd_slow", 26))
    macd_signal = int(settings.get("macd_signal", 9))
    levels = support_resistance(bars, wing=int(settings.get("swing_wing", 2)))
    indicator_values = {
        "rsi": _last(rsi(closes, rsi_period)),
        "ema_cross": _last(ema_crossover(closes, fast, slow)),
        "macd_histogram": _last(macd(closes, macd_fast, macd_slow, macd_signal)[2]),
        "momentum": _last(momentum(closes, mom_n)),
        "relative_volume": _last(relative_volume(volumes, rvol_n)),
        "volume_breakout": _last(volume_breakout(volumes, rvol_n, vol_mult)),
        "vwap": _last(vwap(bars)),
        "support": levels["support"],
        "resistance": levels["resistance"],
        "close": closes[-1],
    }
    if style == "swing":
        return _swing(indicator_values, style, session, settings)
    return _intraday(bars, indicator_values, style, session, settings, rvol_min)


def _intraday(bars, values, style, session, settings, rvol_min):
    if session.opening_range_start is None:
        return _result(style, session, None, "session has no opening range", values)
    start, end = _session_bounds(session)
    window = opening_range(bars, start, end)
    values = dict(values)
    values["opening_range_high"] = window["high"]
    values["opening_range_low"] = window["low"]
    state = orb_state(bars, window["high"], window["low"], end)
    values["orb"] = state["signal"]
    values["orb_broke_below"] = state["broke_below"]
    if state["signal"] != "long":
        return _result(style, session, None, state["reason"], values)
    if values["vwap"] is None or values["close"] <= values["vwap"]:
        return _result(style, session, None, "close is not above VWAP", values)
    if values["relative_volume"] is None or values["relative_volume"] < rvol_min:
        return _result(style, session, None, "relative volume is below %s" % rvol_min, values)
    return _result(style, session, "opening_range_breakout", "long: close above the opening range and VWAP", values)


def _swing(values, style, session, settings):
    cross = values["ema_cross"]
    hist = values["macd_histogram"]
    rsi_value = values["rsi"]
    low = float(settings.get("swing_rsi_min", 40))
    high = float(settings.get("swing_rsi_max", 70))
    if cross not in ("bullish_cross", "above"):
        return _result(style, session, None, "EMA fast is not above EMA slow", values)
    if hist is None or hist <= 0:
        return _result(style, session, None, "MACD histogram is not positive", values)
    if rsi_value is None or not (low <= rsi_value <= high):
        return _result(style, session, None, "RSI is outside %s-%s" % (low, high), values)
    if values["momentum"] is None or values["momentum"] <= 0:
        return _result(style, session, None, "momentum is not positive", values)
    if values["support"] is not None and values["close"] < values["support"]:
        return _result(style, session, None, "close is below support", values)
    return _result(style, session, "swing_trend", "long: EMA, MACD, RSI, and momentum agree", values)


def _result(style, session, setup, reason, values):
    return {
        "style": style,
        "setup": setup,
        "reason": reason,
        "live": False,
        "session": session.as_dict(),
        "indicators": values,
    }


def _quality_view(series):
    quality = series.get("data_quality") or {}
    examples = quality.get("examples") or {}
    return {
        "blocks_signal": bool(quality.get("blocks_signal")),
        "reason": quality.get("reason") or "",
        "review_session": quality.get("review_session"),
        "complete_through": quality.get("complete_through"),
        "incomplete_current": quality.get("incomplete_current", 0),
        "null_during_session": quality.get("null_during_session", 0),
        "null_outside_session": quality.get("null_outside_session", 0),
        "duplicate_count": len(quality.get("duplicate_timestamps") or []),
        "gaps_during_session": len(quality.get("gaps_during_session") or []),
        "expected_calendar_breaks": quality.get("expected_calendar_breaks", 0),
        "review_missing": quality.get("review_missing") or [],
        "examples": examples,
    }


def scan_series(series, style, settings=None, require_complete=True):
    """Scan a provider series. A hole in the session being scanned does not become a setup."""
    quality = _quality_view(series)
    base = {
        "style": style,
        "setup": None,
        "live": False,
        "symbol": series.get("symbol"),
        "exchange": series.get("exchange"),
        "yahoo_symbol": series.get("yahoo_symbol"),
        "source": series.get("source"),
        "data_quality": quality,
        "indicators": {},
    }
    if series.get("live") is not False or series.get("delayed") is not True:
        base["reason"] = "refusing to treat this series as live"
        return base
    if require_complete and quality["blocks_signal"]:
        base["reason"] = quality["reason"] or "the session being scanned is missing candles"
        return base
    if series.get("stale"):
        base["reason"] = series.get("stale_reason") or "stale data"
        return base
    bars = bars_from_series(series)
    review = quality.get("review_session")
    if review:
        bars = [bar for bar in bars if bar.ts.astimezone(IST).date().isoformat() == review]
    if not bars:
        base["reason"] = "no completed bars"
        return base
    day = bars[-1].ts.astimezone(IST).date()
    session = session_on(day)
    scanned = scan_bars(bars, style, session, settings)
    scanned["symbol"] = base["symbol"]
    scanned["exchange"] = base["exchange"]
    scanned["yahoo_symbol"] = base["yahoo_symbol"]
    scanned["source"] = base["source"]
    scanned["live"] = False
    scanned["data_quality"] = quality
    scanned["data_note"] = quality.get("reason") or ""
    return scanned


def scan_symbols(entries, style, history_loader, settings=None):
    """history_loader(entry) returns a series dict. One bad symbol does not invent a setup."""
    rows = []
    for entry in entries:
        assert_cash_equity(entry)
        try:
            series = history_loader(entry)
            rows.append(scan_series(series, style, settings))
        except Exception as exc:
            rows.append({
                "symbol": entry.get("symbol"),
                "exchange": entry.get("exchange"),
                "style": style,
                "setup": None,
                "live": False,
                "reason": str(exc),
            })
    return rows


def _main(argv):
    import argparse
    parser = argparse.ArgumentParser(description="Scan NSE/BSE cash bars. Paper research only.")
    parser.add_argument("--universe", choices=["nifty50", "nifty_next50", "nifty500"])
    parser.add_argument("--watchlist")
    parser.add_argument("--symbol")
    parser.add_argument("--exchange", default="NSE")
    parser.add_argument("--style", choices=["intraday", "swing"], default="intraday")
    parser.add_argument("--interval", default=None, choices=["1m", "5m", "1d"])
    parser.add_argument("--offline", help="one Yahoo chart JSON for --symbol")
    parser.add_argument("--now")
    args = parser.parse_args(argv)
    from india.config import load_config
    from india.providers.yahoo import load_history
    cfg = load_config()
    interval = args.interval or ("1d" if args.style == "swing" else "5m")
    now = _dt(args.now) if args.now else dt.datetime.now(IST)
    if args.symbol:
        entries = [{"symbol": args.symbol, "exchange": args.exchange, "segment": "EQ"}]
    elif args.watchlist:
        entries = resolve_list(args.watchlist)
    elif args.universe:
        entries = resolve_list(args.universe)
    else:
        parser.error("pass --symbol, --watchlist, or --universe")
        return 2
    offline = None
    if args.offline:
        with open(args.offline, encoding="utf-8") as fh:
            offline = json.load(fh)
        if len(entries) != 1:
            parser.error("--offline is for a single --symbol")
            return 2

    fetched = {"n": 0}

    def loader(entry):
        if offline is None and fetched["n"]:
            time.sleep(0.35)
        fetched["n"] += 1
        return load_history(
            entry["symbol"], entry["exchange"], interval, now,
            max_age_seconds=(cfg.get("data") or {}).get("max_age_seconds", {}).get(interval),
            offline_payload=offline,
            reject_stale=False,
            require_complete=False,
        )

    rows = scan_symbols(entries, args.style, loader, cfg.get("scanner"))
    blocked = [row for row in rows if (row.get("data_quality") or {}).get("blocks_signal")]
    setups = [row for row in rows if row.get("setup")]
    print(json.dumps({
        "live": False,
        "count": len(rows),
        "setups": len(setups),
        "blocked": len(blocked),
        "results": rows,
    }, indent=2))
    return 0


def main(argv=None):
    return _main(argv)


if __name__ == "__main__":
    raise SystemExit(main())
