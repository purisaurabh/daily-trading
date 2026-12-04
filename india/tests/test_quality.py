"""Stage 3 quality severities. Offline fixtures only. No network."""

import datetime as dt
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

from india.backtesting.data import assess_window, default_asof, load_symbol  # noqa: E402
from india.data.normalize import load_defaults, normalize_points  # noqa: E402
from india.data.quality import assess_series, classify_phase2_window  # noqa: E402
from india.market.calendar import IST, session_on  # noqa: E402
from india.providers.yahoo import _epoch_ist  # noqa: E402
from india.backtesting.data import expected_intraday_starts  # noqa: E402

FIX = os.path.join(os.path.dirname(__file__), "fixtures", "backtesting")


def point(day, close=100, volume=1000, open_=None, high=None, low=None, clock="09:15:00"):
    text = day if isinstance(day, str) else day.isoformat()
    open_ = close if open_ is None else open_
    high = close if high is None else high
    low = close if low is None else low
    return {
        "ts_original": "%sT%s+05:30" % (text, clock),
        "open": open_,
        "high": high,
        "low": low,
        "close": close,
        "volume": volume,
    }


def candles_for(points, symbol="SYN1", interval="1d"):
    rows, defects = normalize_points(points, symbol, "NSE", interval, "synthetic_unadjusted", "synthetic")
    return rows, defects


def daily(day, close=100, volume=1000, **kwargs):
    rows, _defects = candles_for([point(day, close=close, volume=volume, **kwargs)])
    return rows[0]


def kinds(findings):
    return {item["defect_type"] for item in findings}


class QualitySeverity(unittest.TestCase):
    def test_missing_session_and_missing_intraday_candle_are_blocking(self):
        rows, _defects = candles_for([point("2026-01-05"), point("2026-01-07")])
        quality = assess_series("SYN1", "NSE", "1d", rows, "2026-01-05", "2026-01-07", "synthetic")
        self.assertFalse(quality["complete"])
        self.assertIn("skipped_trading_session", kinds(quality["defects"]))
        self.assertTrue(any(item["session_date"] == "2026-01-06" for item in quality["defects"]))
        self.assertIn("coverage_shortfall", kinds(quality["defects"]))
        self.assertEqual(quality["warnings"], [])

        day = dt.date(2026, 1, 5)
        session = session_on(day)
        asof = dt.datetime.combine(day, session.close, IST)
        expected = expected_intraday_starts(session, "60m", asof)
        kept = [stamp for stamp in expected if stamp.hour != 11]
        points = [point(stamp.date(), clock=stamp.strftime("%H:%M:%S")) for stamp in kept]
        intraday, _defects = candles_for(points, interval="60m")
        quality = assess_series(
            "SYN1", "NSE", "60m", intraday, "2026-01-05", "2026-01-05", "synthetic", asof=asof,
        )
        self.assertFalse(quality["complete"])
        missing = [item for item in quality["defects"] if item["defect_type"] == "missing_candle"]
        self.assertTrue(any("T11:15:00" in item["timestamp"] for item in missing))

    def test_duplicate_invalid_negative_null_and_malformed_are_blocking(self):
        first = daily("2026-01-05", close=100)
        second = dict(first)
        second["close"] = "130"
        quality = assess_series("SYN1", "NSE", "1d", [first, second], "2026-01-05", "2026-01-05", "synthetic")
        self.assertFalse(quality["complete"])
        self.assertIn("duplicate_timestamp", kinds(quality["defects"]))

        broken = dict(first)
        broken["high"] = "90"
        broken["low"] = "110"
        quality = assess_series("SYN1", "NSE", "1d", [broken], "2026-01-05", "2026-01-05", "synthetic")
        self.assertIn("invalid_ohlc", kinds(quality["defects"]))
        self.assertFalse(quality["complete"])

        negative = dict(first)
        negative["volume"] = "-1"
        quality = assess_series("SYN1", "NSE", "1d", [negative], "2026-01-05", "2026-01-05", "synthetic")
        self.assertIn("negative_volume", kinds(quality["defects"]))

        null_row, defects = candles_for([{
            "ts_original": "2026-01-05T09:15:00+05:30",
            "open": 100, "high": 101, "low": 99, "close": None, "volume": 1000,
        }])
        self.assertEqual(null_row[0]["null_fields"], ["close"])
        quality = assess_series("SYN1", "NSE", "1d", null_row, "2026-01-05", "2026-01-05", "synthetic")
        self.assertEqual(kinds(quality["defects"]), {"null_ohlcv"})
        self.assertNotIn("skipped_trading_session", kinds(quality["defects"]))
        self.assertFalse(quality["complete"])

        _rows, defects = candles_for([
            {"ts_original": "2026-01-05T09:15:00", "open": 1, "high": 1, "low": 1, "close": 1, "volume": 1},
        ])
        self.assertEqual(defects[0]["defect_type"], "malformed_timestamp")
        self.assertEqual(defects[0]["severity"], "blocking")
        self.assertEqual(_rows, [])

    def test_closed_session_candle_is_blocking_and_calendar_breaks_are_information(self):
        holiday = daily("2026-01-26")
        quality = assess_series("SYN1", "NSE", "1d", [holiday], "2026-01-26", "2026-01-26", "synthetic")
        self.assertIn("unexpected_candle", kinds(quality["defects"]))
        self.assertFalse(quality["complete"])

        friday, _defects = candles_for([point("2026-01-23")])
        quality = assess_series("SYN1", "NSE", "1d", friday, "2026-01-23", "2026-01-26", "synthetic")
        self.assertTrue(quality["complete"], quality["defects"])
        self.assertIn("weekend", kinds(quality["information"]))
        self.assertIn("holiday", kinds(quality["information"]))
        self.assertEqual(quality["warnings"], [])

        empty = assess_series("SYN1", "NSE", "1d", [], "2026-01-03", "2026-01-04", "synthetic")
        self.assertTrue(empty["complete"])
        self.assertEqual(kinds(empty["information"]), {"weekend"})

    def test_warnings_do_not_make_the_series_incomplete(self):
        quiet, _defects = candles_for([
            point("2026-01-05", close=100, volume=0),
            point("2026-01-06", close=100, volume=0),
        ])
        short = assess_series("SYN1", "NSE", "1d", quiet, "2026-01-05", "2026-01-06", "synthetic")
        self.assertTrue(short["complete"])
        self.assertEqual(short["warnings"], [])

        zeros, _defects = candles_for([
            point("2026-01-05", close=100, volume=0),
            point("2026-01-06", close=100, volume=0),
            point("2026-01-07", close=100, volume=0),
        ])
        quality = assess_series("SYN1", "NSE", "1d", zeros, "2026-01-05", "2026-01-07", "synthetic")
        self.assertTrue(quality["complete"], quality["defects"])
        self.assertEqual(kinds(quality["warnings"]), {"zero_volume_run"})
        self.assertEqual(quality["warnings"][0]["severity"], "warning")

        jump, _defects = candles_for([point("2026-01-05", close=100), point("2026-01-06", close=130)])
        quality = assess_series("SYN1", "NSE", "1d", jump, "2026-01-05", "2026-01-06", "synthetic")
        self.assertTrue(quality["complete"])
        self.assertIn("unexplained_price_discontinuity", kinds(quality["warnings"]))
        self.assertIn("No adjustment factor was inferred", quality["warnings"][0]["explanation"])

        small, _defects = candles_for([point("2026-01-05", close=100), point("2026-01-06", close=110)])
        quality = assess_series("SYN1", "NSE", "1d", small, "2026-01-05", "2026-01-06", "synthetic")
        self.assertEqual(quality["warnings"], [])
        self.assertTrue(quality["complete"])

    def test_known_action_is_information_and_a_future_action_does_not_explain_the_jump(self):
        jump, _defects = candles_for([point("2026-01-05", close=100), point("2026-01-06", close=130)])
        future = [{
            "symbol": "SYN1",
            "effective_date": "2026-01-07",
            "known_from": "2026-01-07",
            "source": "fixture-notice",
            "method": "split_new_shares_per_old",
        }]
        hidden = assess_series(
            "SYN1", "NSE", "1d", jump, "2026-01-05", "2026-01-06", "synthetic",
            corporate_actions=future,
        )
        self.assertIn("unexplained_price_discontinuity", kinds(hidden["warnings"]))
        self.assertNotIn("known_corporate_action", kinds(hidden["information"]))

        known = [{
            "symbol": "SYN1",
            "effective_date": "2026-01-06",
            "known_from": "2026-01-06",
            "source": "fixture-notice",
            "method": "bonus_shares_a_for_b",
        }]
        shown = assess_series(
            "SYN1", "NSE", "1d", jump, "2026-01-05", "2026-01-06", "synthetic",
            corporate_actions=known,
        )
        self.assertEqual(shown["warnings"], [])
        self.assertTrue(shown["complete"])
        self.assertIn("known_corporate_action", kinds(shown["information"]))
        self.assertIn("were not adjusted", shown["information"][-1]["explanation"])
        self.assertEqual(jump[0]["close"], "100")
        self.assertEqual(jump[1]["close"], "130")

    def test_provider_limits_special_sessions_and_requested_adjustments(self):
        rows, _defects = candles_for([point("2026-01-05")])
        quality = assess_series(
            "SYN1", "NSE", "1d", rows, "2026-01-05", "2026-01-05", "synthetic",
            provider_limitations=["synthetic fixture is not market data"],
        )
        self.assertTrue(quality["complete"])
        self.assertIn("provider_limitation", kinds(quality["information"]))

        day = dt.date(2026, 11, 8)
        session = session_on(day)
        asof = dt.datetime.combine(day, session.close, IST)
        stamps = expected_intraday_starts(session, "5m", asof)
        points = [point(stamp.date(), clock=stamp.strftime("%H:%M:%S")) for stamp in stamps]
        candles, _defects = candles_for(points, interval="5m")
        quality = assess_series(
            "SYN1", "NSE", "5m", candles, "2026-11-08", "2026-11-08", "synthetic", asof=asof,
        )
        self.assertTrue(quality["complete"], quality["defects"])
        self.assertIn("special_session", kinds(quality["information"]))

        adjusted = assess_series(
            "SYN1", "NSE", "1d", rows, "2026-01-05", "2026-01-05", "synthetic",
            adjustments_required=True,
        )
        self.assertFalse(adjusted["complete"])
        self.assertIn("adjustment_information_missing", kinds(adjusted["defects"]))
        self.assertEqual(rows[0]["close"], "100")

    def test_off_grid_intraday_timestamp_is_blocking(self):
        bad, _defects = candles_for([point("2026-01-05", clock="09:16:00")], interval="60m")
        quality = assess_series("SYN1", "NSE", "60m", bad, "2026-01-05", "2026-01-05", "synthetic")
        self.assertIn("session_misaligned", kinds(quality["defects"]))
        self.assertIn("missing_candle", kinds(quality["defects"]))
        self.assertFalse(quality["complete"])

    def test_warning_thresholds_change_warnings_only(self):
        self.assertEqual(load_defaults()["zero_volume_run"], 3)
        self.assertEqual(load_defaults()["discontinuity_pct"], "20")
        quiet, _defects = candles_for([
            point("2026-01-05", close=100, volume=0),
            point("2026-01-06", close=100, volume=0),
        ])
        base = assess_series("SYN1", "NSE", "1d", quiet, "2026-01-05", "2026-01-06", "synthetic")
        lowered = assess_series(
            "SYN1", "NSE", "1d", quiet, "2026-01-05", "2026-01-06", "synthetic",
            warning_rules={"zero_volume_run": 2, "skipped_trading_session": "information"},
        )
        self.assertNotIn("zero_volume_run", kinds(base["warnings"]))
        self.assertIn("zero_volume_run", kinds(lowered["warnings"]))
        self.assertEqual(kinds(base["defects"]), kinds(lowered["defects"]))
        self.assertTrue(base["complete"])
        self.assertTrue(lowered["complete"])

        moved, _defects = candles_for([
            point("2026-01-05", close=100),
            point("2026-01-06", close=110),
        ])
        wide = assess_series("SYN1", "NSE", "1d", moved, "2026-01-05", "2026-01-06", "synthetic")
        tight = assess_series(
            "SYN1", "NSE", "1d", moved, "2026-01-05", "2026-01-06", "synthetic",
            warning_rules={"discontinuity_pct": "10"},
        )
        self.assertNotIn("unexplained_price_discontinuity", kinds(wide["warnings"]))
        self.assertIn("unexplained_price_discontinuity", kinds(tight["warnings"]))
        self.assertEqual(kinds(wide["defects"]), kinds(tight["defects"]))

        gap, _defects = candles_for([point("2026-01-05"), point("2026-01-07")])
        left = assess_series(
            "SYN1", "NSE", "1d", gap, "2026-01-05", "2026-01-07", "synthetic",
            warning_rules={"zero_volume_run": 2, "discontinuity_pct": "1"},
        )
        right = assess_series(
            "SYN1", "NSE", "1d", gap, "2026-01-05", "2026-01-07", "synthetic",
            warning_rules={"zero_volume_run": 9, "discontinuity_pct": "90"},
        )
        self.assertIn("skipped_trading_session", kinds(left["defects"]))
        self.assertEqual(kinds(left["defects"]), kinds(right["defects"]))
        self.assertFalse(left["complete"])
        self.assertFalse(right["complete"])

        broken, _defects = candles_for([point("2026-01-05", close=100, high=90)])
        strict = assess_series(
            "SYN1", "NSE", "1d", broken, "2026-01-05", "2026-01-05", "synthetic",
            warning_rules={"zero_volume_run": 1, "discontinuity_pct": "1"},
        )
        loose = assess_series(
            "SYN1", "NSE", "1d", broken, "2026-01-05", "2026-01-05", "synthetic",
            warning_rules={"zero_volume_run": 99, "discontinuity_pct": "99"},
        )
        self.assertIn("invalid_ohlc", kinds(strict["defects"]))
        self.assertEqual(kinds(strict["defects"]), kinds(loose["defects"]))
        self.assertFalse(strict["complete"])
        self.assertFalse(loose["complete"])
        self.assertEqual(load_defaults()["zero_volume_run"], 3)
        self.assertEqual(load_defaults()["discontinuity_pct"], "20")


def utc_midnight(day):
    moment = dt.datetime(day.year, day.month, day.day, tzinfo=dt.timezone.utc)
    return int(moment.timestamp())


class Phase2Compatibility(unittest.TestCase):
    def test_null_daily_fixture_stays_blocking(self):
        with open(os.path.join(FIX, "yahoo_null_daily.json"), encoding="utf-8") as handle:
            payload = json.load(handle)
        now = dt.datetime(2026, 1, 5, 16, 0, tzinfo=IST)
        window = load_symbol(
            "RELIANCE", "NSE", "1d", "2026-01-02", "2026-01-05",
            offline_payload=payload, now=now,
        )
        before = json.dumps(window["defects"], sort_keys=True)
        classified = classify_phase2_window(window)
        self.assertFalse(window["complete"])
        self.assertFalse(classified["complete"])
        self.assertEqual(classified["phase2_complete"], window["complete"])
        self.assertEqual(json.dumps(window["defects"], sort_keys=True), before)
        self.assertTrue(any(
            item["defect_type"] == "null_ohlcv" and item["severity"] == "blocking"
            for item in classified["defects"]
        ))
        self.assertEqual(classified["warnings"], [])
        self.assertTrue(all(item["severity"] == "blocking" for item in classified["defects"]))

    def test_missing_weekday_stays_blocking_and_weekend_stays_information(self):
        def daily_point(day):
            epoch = utc_midnight(day)
            return {
                "epoch": epoch,
                "ts": _epoch_ist(epoch).replace(microsecond=0),
                "open": 10, "high": 11, "low": 9, "close": 10, "volume": 5, "null_fields": [],
            }

        points = [daily_point(dt.date(2026, 1, 5)), daily_point(dt.date(2026, 1, 7))]
        window = assess_window(
            "RELIANCE", "NSE", "1d", points, "2026-01-05", "2026-01-10",
            default_asof(dt.date(2026, 1, 5), dt.date(2026, 1, 10)),
            "offline-fixture", "2026-01-10T16:00:00+05:30",
        )
        classified = classify_phase2_window(window)
        self.assertFalse(window["complete"])
        self.assertFalse(classified["complete"])
        self.assertTrue(any(
            item["defect_type"] == "skipped_trading_session" and item["session_date"] == "2026-01-06"
            for item in classified["defects"]
        ))
        self.assertTrue(any(
            item["defect_type"] == "weekend" and item["severity"] == "information"
            and item["session_date"] == "2026-01-10"
            for item in classified["information"]
        ))
        self.assertEqual(classified["warnings"], [])


if __name__ == "__main__":
    unittest.main()
