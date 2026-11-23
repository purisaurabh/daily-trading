"""Shared long-only strategy helpers. Each strategy reads its own config object."""

from india.backtesting.data import INTERVAL_MINUTES, ORB_COARSE, ORB_NATIVE, DataError
from india.scanner.indicators import relative_volume


def validate_strategy_interval(name, interval, config):
    """Refuse an opening range that a candle cannot represent exactly."""
    if name not in ("orb", "orb_vwap"):
        if name == "vwap" and interval == "1d" and not config.get("allow_daily_vwap"):
            raise DataError("daily_vwap_refused")
        return
    minutes = int(config.get("opening_range_minutes", 15))
    finer = config.get("opening_range_interval")
    if interval == "1d":
        raise DataError("daily_candle_overlaps_opening_range")
    if interval in ORB_COARSE:
        if finer not in ORB_NATIVE:
            raise DataError("opening_range_interval_too_coarse")
        if minutes % INTERVAL_MINUTES[finer] != 0 or INTERVAL_MINUTES[finer] > minutes:
            raise DataError("opening_range_not_representable")
        return
    if interval not in ORB_NATIVE:
        raise DataError("opening_range_interval_too_coarse")
    if minutes % INTERVAL_MINUTES[interval] != 0 or INTERVAL_MINUTES[interval] > minutes:
        raise DataError("opening_range_not_representable")


def volume_ok(bars, config):
    if not config.get("volume_confirmation"):
        return True
    lookback = int(config.get("relative_volume_lookback", 20))
    minimum = float(config.get("relative_volume_min", 1.5))
    values = relative_volume([bar.volume for bar in bars], lookback)
    last = values[-1] if values else None
    return last is not None and last >= minimum


def stop_target_fields(config, range_low=None, range_high=None):
    mode = config.get("stop_mode", "pct")
    if mode == "range_low":
        stop_value = range_low
    elif mode == "range_mid":
        if range_low is None or range_high is None:
            stop_value = None
        else:
            stop_value = (float(range_low) + float(range_high)) / 2.0
    elif mode == "points":
        stop_value = config.get("stop_points")
    elif mode == "price":
        stop_value = config.get("stop_price")
    else:
        mode = "pct"
        stop_value = config.get("stop_pct")
    target_mode = config.get("target_mode", "rr")
    if target_mode == "pct":
        target_value = config.get("target_pct")
    elif target_mode == "price":
        target_value = config.get("target_price")
    else:
        target_mode = "rr"
        target_value = config.get("target_rr", 2)
    return {
        "stop_mode": mode,
        "stop_value": stop_value,
        "target_mode": target_mode,
        "target_value": target_value,
    }


class Strategy(object):
    name = ""

    def __init__(self):
        self.fired = set()

    def warmup_bars(self, config):
        return 1

    def on_bar(self, ctx):
        return []
