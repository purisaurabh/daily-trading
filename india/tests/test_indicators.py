import datetime as dt
import os
import sys
import unittest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

from india.market.calendar import IST, session_on  # noqa: E402
from india.scanner.indicators import (  # noqa: E402
    ema,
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
from india.scanner.scan import scan_bars  # noqa: E402


class Bar(object):
    def __init__(self, ts, high, low, close, volume, open_=None):
        self.ts = ts
        self.open = close if open_ is None else open_
        self.high = high
        self.low = low
        self.close = close
        self.volume = volume


def at(hour, minute, second=0):
    return dt.datetime(2026, 11, 23, hour, minute, second, tzinfo=IST)


class Indicators(unittest.TestCase):
    def test_ema_seed_and_crossover(self):
        values = [float(i) for i in range(1, 11)]
        self.assertEqual(ema(values, 3)[:2], [None, None])
        self.assertAlmostEqual(ema(values, 3)[2], 2.0)
        self.assertAlmostEqual(ema(values, 3)[3], 3.0)
        self.assertAlmostEqual(ema(values, 3)[4], 4.0)
        signals = ema_crossover([5, 5, 5, 5, 6, 7], fast=2, slow=3)
        self.assertEqual(signals[4], "bullish_cross")

    def test_wilder_rsi(self):
        values = rsi([10, 11, 12, 11, 13], period=3)
        self.assertIsNone(values[2])
        self.assertAlmostEqual(values[3], 100.0 - (100.0 / 3.0))
        self.assertAlmostEqual(values[4], 100.0 - (100.0 / 6.0))

    def test_macd_histogram_is_line_minus_signal(self):
        closes = [float(i) for i in range(1, 40)]
        line, signal, hist = macd(closes, fast=3, slow=5, signal=3)
        for i, value in enumerate(hist):
            if value is None:
                self.assertTrue(line[i] is None or signal[i] is None)
            else:
                self.assertAlmostEqual(value, line[i] - signal[i])
        self.assertIsNotNone(hist[-1])

    def test_vwap_resets_by_day(self):
        bars = [
            Bar(at(9, 15), 10, 8, 9, 100),
            Bar(at(9, 20), 12, 10, 11, 100),
        ]
        self.assertAlmostEqual(vwap(bars)[0], 9.0)
        self.assertAlmostEqual(vwap(bars)[1], 10.0)

    def test_orb_volume_momentum_and_levels(self):
        start = at(9, 15)
        end = at(9, 30)
        bars = [
            Bar(at(9, 15), 10, 9, 9.5, 100),
            Bar(at(9, 20), 11, 9.5, 10.5, 100),
            Bar(at(9, 30), 12, 10, 11.5, 400),
        ]
        window = opening_range(bars, start, end)
        self.assertEqual(window["high"], 11)
        self.assertEqual(window["low"], 9)
        state = orb_state(bars, window["high"], window["low"], end)
        self.assertEqual(state["signal"], "long")
        below = [
            Bar(at(9, 15), 10, 9, 9.5, 100),
            Bar(at(9, 30), 9.4, 8, 8.5, 100),
        ]
        blocked = orb_state(below, 10, 9, end)
        self.assertIsNone(blocked["signal"])
        self.assertTrue(blocked["broke_below"])
        self.assertAlmostEqual(momentum([10, 11, 12], 2)[2], 0.2)
        self.assertAlmostEqual(relative_volume([10, 10, 30], 2)[2], 3.0)
        self.assertEqual(volume_breakout([10, 10, 30], 2, 2)[2], True)
        swings = [
            Bar(at(9, 15), 1, 5, 3, 1),
            Bar(at(9, 20), 5, 1, 3, 1),
            Bar(at(9, 25), 1, 5, 3, 1),
        ]
        levels = support_resistance(swings, wing=1)
        self.assertEqual(levels["resistance"], 5)
        self.assertEqual(levels["support"], 1)

    def test_intraday_scan_and_swing_scan(self):
        bars = [
            Bar(at(9, 15), 10, 9, 9.5, 100),
            Bar(at(9, 20), 11, 9.5, 10.0, 100),
            Bar(at(9, 25), 11.2, 10, 10.5, 100),
            Bar(at(9, 30), 12, 10.4, 11.5, 400),
        ]
        result = scan_bars(bars, "intraday", session_on("2026-11-23"), {
            "relative_volume_lookback": 2,
            "relative_volume_min": 1.5,
            "ema_fast": 2,
            "ema_slow": 3,
            "swing_wing": 1,
        })
        self.assertEqual(result["setup"], "opening_range_breakout")
        self.assertFalse(result["live"])
        self.assertGreater(result["indicators"]["close"], result["indicators"]["vwap"])
        rising = []
        for i in range(40):
            price = 100.0 * (1.02 ** i)
            stamp = dt.datetime(2026, 11, 20, tzinfo=IST) + dt.timedelta(days=i)
            rising.append(Bar(stamp, price + 1, price - 1, price, 1000))
        swing = scan_bars(rising, "swing", session_on("2026-11-20"), {
            "ema_fast": 2,
            "ema_slow": 4,
            "macd_fast": 3,
            "macd_slow": 6,
            "macd_signal": 3,
            "rsi_period": 3,
            "momentum_lookback": 1,
            "relative_volume_lookback": 2,
            "swing_rsi_min": 0,
            "swing_rsi_max": 100,
            "swing_wing": 1,
        })
        self.assertEqual(swing["setup"], "swing_trend")
        self.assertIsNone(scan_bars(bars, "intraday", session_on("2026-11-22"))["setup"])


if __name__ == "__main__":
    unittest.main()
