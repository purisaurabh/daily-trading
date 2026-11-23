"""Independently testable cash-equity indicators.

EMA is the standard recursive average seeded with an SMA.
RSI is Wilder's smoothing.
MACD is EMA(fast) - EMA(slow), with an EMA signal line.
VWAP resets each calendar day and uses the typical price (high + low + close) / 3.
No function here places an order or reads the network.
"""


def _none(n):
    return [None] * n


def ema(values, period):
    """EMA seeded with the SMA of the first `period` values. Earlier slots are None."""
    period = int(period)
    if period < 1:
        raise ValueError("period must be >= 1")
    out = _none(len(values))
    if len(values) < period:
        return out
    seed = sum(values[:period]) / float(period)
    out[period - 1] = seed
    k = 2.0 / (period + 1.0)
    prev = seed
    for i in range(period, len(values)):
        prev = (values[i] * k) + (prev * (1.0 - k))
        out[i] = prev
    return out


def ema_crossover(values, fast=9, slow=21):
    """bullish_cross, bearish_cross, above, below, or equal. None until both EMAs exist."""
    if int(fast) >= int(slow):
        raise ValueError("fast period must be shorter than slow period")
    fast_line = ema(values, fast)
    slow_line = ema(values, slow)
    signals = _none(len(values))
    for i, _value in enumerate(values):
        fast_now = fast_line[i]
        slow_now = slow_line[i]
        if fast_now is None or slow_now is None:
            continue
        if i == 0 or fast_line[i - 1] is None or slow_line[i - 1] is None:
            signals[i] = _side(fast_now, slow_now)
            continue
        fast_prev = fast_line[i - 1]
        slow_prev = slow_line[i - 1]
        if fast_prev <= slow_prev and fast_now > slow_now:
            signals[i] = "bullish_cross"
        elif fast_prev >= slow_prev and fast_now < slow_now:
            signals[i] = "bearish_cross"
        else:
            signals[i] = _side(fast_now, slow_now)
    return signals


def _side(left, right):
    if left > right:
        return "above"
    if left < right:
        return "below"
    return "equal"


def rsi(closes, period=14):
    """Wilder RSI. The first value sits at index `period` (needs `period` changes)."""
    period = int(period)
    if period < 1:
        raise ValueError("period must be >= 1")
    out = _none(len(closes))
    if len(closes) <= period:
        return out
    gains = []
    losses = []
    for i in range(1, len(closes)):
        change = closes[i] - closes[i - 1]
        gains.append(change if change > 0 else 0.0)
        losses.append(-change if change < 0 else 0.0)
    avg_gain = sum(gains[:period]) / float(period)
    avg_loss = sum(losses[:period]) / float(period)
    out[period] = _rsi_value(avg_gain, avg_loss)
    for i in range(period, len(gains)):
        avg_gain = ((avg_gain * (period - 1)) + gains[i]) / float(period)
        avg_loss = ((avg_loss * (period - 1)) + losses[i]) / float(period)
        out[i + 1] = _rsi_value(avg_gain, avg_loss)
    return out


def _rsi_value(avg_gain, avg_loss):
    if avg_loss == 0:
        return 100.0 if avg_gain > 0 else 0.0
    rs = avg_gain / avg_loss
    return 100.0 - (100.0 / (1.0 + rs))


def macd(closes, fast=12, slow=26, signal=9):
    """Return (macd_line, signal_line, histogram). None until each piece is defined."""
    fast_line = ema(closes, fast)
    slow_line = ema(closes, slow)
    line = _none(len(closes))
    for i, _value in enumerate(closes):
        if fast_line[i] is None or slow_line[i] is None:
            continue
        line[i] = fast_line[i] - slow_line[i]
    defined = [value for value in line if value is not None]
    signal_on_defined = ema(defined, signal)
    signal_line = _none(len(closes))
    histogram = _none(len(closes))
    start = next((i for i, value in enumerate(line) if value is not None), None)
    if start is None:
        return line, signal_line, histogram
    for offset, value in enumerate(signal_on_defined):
        if value is None:
            continue
        index = start + offset
        signal_line[index] = value
        histogram[index] = line[index] - value
    return line, signal_line, histogram


def vwap(bars):
    """Session VWAP. `bars` need high, low, close, volume, and ts. Resets each IST date."""
    out = []
    cum_pv = 0.0
    cum_volume = 0.0
    current = None
    for bar in bars:
        day = bar.ts.date()
        if day != current:
            cum_pv = 0.0
            cum_volume = 0.0
            current = day
        typical = (bar.high + bar.low + bar.close) / 3.0
        cum_pv += typical * bar.volume
        cum_volume += bar.volume
        out.append(None if cum_volume == 0 else cum_pv / cum_volume)
    return out


def opening_range(bars, start, end):
    """High and low of bars with start <= ts < end. `complete` is False when no bar falls inside."""
    window = [bar for bar in bars if start <= bar.ts < end]
    if not window:
        return {"high": None, "low": None, "complete": False, "bars": 0}
    return {
        "high": max(bar.high for bar in window),
        "low": min(bar.low for bar in window),
        "complete": True,
        "bars": len(window),
    }


def orb_state(bars, range_high, range_low, range_end):
    """Long breakout above the high. A close through the low is information, not a short."""
    if range_high is None or range_low is None:
        return {"signal": None, "broke_below": False, "reason": "opening range is incomplete"}
    broke_below = False
    for bar in bars:
        if bar.ts < range_end:
            continue
        if bar.close < range_low:
            broke_below = True
        if bar.close > range_high:
            return {
                "signal": "long",
                "broke_below": broke_below,
                "reason": "close above the opening-range high",
                "time": bar.ts.isoformat(),
                "close": bar.close,
            }
    reason = "no close above the opening-range high"
    if broke_below:
        reason = "price closed below the opening-range low; short signals are not used"
    return {"signal": None, "broke_below": broke_below, "reason": reason}


def momentum(closes, lookback):
    """Rate of change over `lookback` bars: (now - then) / then."""
    lookback = int(lookback)
    if lookback < 1:
        raise ValueError("lookback must be >= 1")
    out = _none(len(closes))
    for i in range(lookback, len(closes)):
        base = closes[i - lookback]
        if base == 0:
            continue
        out[i] = (closes[i] - base) / float(base)
    return out


def relative_volume(volumes, lookback):
    """Current volume divided by the mean of the previous `lookback` volumes."""
    lookback = int(lookback)
    if lookback < 1:
        raise ValueError("lookback must be >= 1")
    out = _none(len(volumes))
    for i in range(lookback, len(volumes)):
        window = volumes[i - lookback:i]
        average = sum(window) / float(lookback)
        if average == 0:
            continue
        out[i] = volumes[i] / average
    return out


def volume_breakout(volumes, lookback, multiple):
    """True when relative volume is at least `multiple`."""
    rel = relative_volume(volumes, lookback)
    return [None if value is None else value >= float(multiple) for value in rel]


def support_resistance(bars, wing=2):
    """Last swing low is support. Last swing high is resistance.

    A swing high is greater than `wing` bars on each side. The same rule, inverted, is support.
    """
    wing = int(wing)
    if wing < 1:
        raise ValueError("wing must be >= 1")
    highs = []
    lows = []
    for i in range(wing, len(bars) - wing):
        high = bars[i].high
        low = bars[i].low
        left = bars[i - wing:i]
        right = bars[i + 1:i + 1 + wing]
        if all(high > bar.high for bar in left) and all(high > bar.high for bar in right):
            highs.append({"index": i, "price": high, "ts": bars[i].ts.isoformat()})
        if all(low < bar.low for bar in left) and all(low < bar.low for bar in right):
            lows.append({"index": i, "price": low, "ts": bars[i].ts.isoformat()})
    return {
        "support": None if not lows else lows[-1]["price"],
        "resistance": None if not highs else highs[-1]["price"],
        "swing_lows": lows,
        "swing_highs": highs,
    }
