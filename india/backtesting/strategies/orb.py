"""Opening-range breakout. The range uses only candles that fit inside the window."""

import datetime as dt

from india.backtesting.data import INTERVAL_MINUTES, ORB_COARSE
from india.backtesting.strategies.base import stop_target_fields, volume_ok, Strategy
from india.market.calendar import IST
from india.scanner.indicators import vwap


def opening_range_bounds(bars, session, duration_minutes, candle_minutes):
    """High and low of the candles that sit entirely inside the opening window.

    A missing candle returns None. A larger candle is never split or substituted.
    """
    start = dt.datetime.combine(session.date, session.open, IST)
    end = start + dt.timedelta(minutes=int(duration_minutes))
    step = dt.timedelta(minutes=int(candle_minutes))
    expected = []
    cursor = start
    while cursor + step <= end:
        expected.append(cursor)
        cursor += step
    if not expected:
        return None
    by_ts = {}
    for bar in bars:
        if start <= bar.ts < end:
            by_ts[bar.ts] = bar
    if any(ts not in by_ts for ts in expected):
        return None
    window = [by_ts[ts] for ts in expected]
    return {
        "high": max(bar.high for bar in window),
        "low": min(bar.low for bar in window),
        "end": end,
        "bars": len(window),
    }


def range_source(ctx):
    config = ctx["config"]
    finer = config.get("opening_range_interval")
    trade_interval = ctx["interval"]
    if finer and trade_interval in ORB_COARSE:
        return ctx.get("opening_range_bars") or [], INTERVAL_MINUTES[finer]
    return ctx["bars"], INTERVAL_MINUTES[trade_interval]


def orb_signal(ctx, require_vwap):
    config = ctx["config"]
    bars = ctx["bars"]
    bar = bars[-1]
    session = ctx["session"]
    if session.kind == "closed" or session.open is None:
        return []
    source, candle_minutes = range_source(ctx)
    window = opening_range_bounds(
        source, session, int(config.get("opening_range_minutes", 15)), candle_minutes)
    if window is None:
        return []
    if bar.ts < window["end"]:
        return []
    first = None
    for candidate in bars:
        if candidate.ts < window["end"]:
            continue
        if candidate.close > window["high"]:
            first = candidate
            break
    if first is None or first.ts != bar.ts:
        return []
    if require_vwap:
        values = vwap(bars)
        if values[-1] is None or bar.close <= values[-1]:
            return []
    if not volume_ok(bars, config):
        return []
    signal = stop_target_fields(config, window["low"], window["high"])
    signal.update({
        "action": "enter_long",
        "reason": "orb_vwap" if require_vwap else "orb",
    })
    return [signal]


class OrbStrategy(Strategy):
    name = "orb"

    def warmup_bars(self, config):
        minutes = int(config.get("opening_range_minutes", 15))
        candle = INTERVAL_MINUTES[config.get("_candle_interval", "5m")]
        return max(1, int(minutes / candle))

    def on_bar(self, ctx):
        return orb_signal(ctx, require_vwap=False)
