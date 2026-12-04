"""Shared long-only strategy helpers. Each strategy reads its own config object."""

from decimal import Decimal
from fractions import Fraction

from india.backtesting.corporate_restatement import as_fraction
from india.backtesting.data import INTERVAL_MINUTES, ORB_COARSE, ORB_NATIVE, DataError
from india.scanner.indicators import relative_volume


def range_midpoint(range_low, range_high):
    """(low + high) / 2 without converting exact prices to float.

    Fraction inputs stay Fraction. Decimal inputs stay Decimal. Integer pairs use
    an exact Fraction half. Legacy float (and other) inputs keep float midpoints.
    """
    if isinstance(range_low, bool) or isinstance(range_high, bool):
        raise TypeError("boolean is not a price")
    if isinstance(range_low, Fraction) or isinstance(range_high, Fraction):
        return (as_fraction(range_low) + as_fraction(range_high)) / 2
    if isinstance(range_low, Decimal) or isinstance(range_high, Decimal):
        def _to_decimal(value):
            if isinstance(value, Decimal):
                return value
            if isinstance(value, int):
                return Decimal(value)
            if isinstance(value, float):
                return Decimal(str(value))
            return Decimal(str(value))

        return (_to_decimal(range_low) + _to_decimal(range_high)) / Decimal(2)
    if isinstance(range_low, int) and isinstance(range_high, int):
        return Fraction(range_low + range_high, 2)
    return (float(range_low) + float(range_high)) / 2.0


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
            stop_value = range_midpoint(range_low, range_high)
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
