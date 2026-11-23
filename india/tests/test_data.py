import datetime as dt
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

from india.market.calendar import IST  # noqa: E402
from india.providers.announcements import (  # noqa: E402
    bse_request_url,
    fetch_both,
    fetch_bse,
    fetch_nse,
    nse_request_url,
)
from india.providers.yahoo import (  # noqa: E402
    Bar,
    MissingData,
    RateLimited,
    StaleData,
    chart_url,
    load_history,
)

HERE = os.path.dirname(os.path.abspath(__file__))
FIX = os.path.join(HERE, "fixtures")


class Scripted(object):
    def __init__(self, responses):
        self.responses = list(responses)
        self.urls = []

    def get(self, url):
        self.urls.append(url)
        return self.responses.pop(0)


def chart(stamps, highs):
    return {
        "chart": {
            "result": [{
                "meta": {"symbol": "RELIANCE.NS", "delay": 0, "exchangeTimezoneName": "Asia/Kolkata"},
                "timestamp": stamps,
                "indicators": {"quote": [{
                    "open": [100.0] * len(stamps),
                    "high": highs,
                    "low": [99.0] * len(stamps),
                    "close": [101.0] * len(stamps),
                    "volume": [1000] * len(stamps),
                }]},
            }],
            "error": None,
        }
    }


class YahooData(unittest.TestCase):
    def test_symbol_encoding_and_delay_zero_is_not_live(self):
        url = chart_url("query2.finance.yahoo.com", "M&M.NS", "5m", "60d")
        self.assertIn("M%26M.NS", url)
        self.assertNotIn("M&M", url.split("/chart/")[1])
        with open(os.path.join(FIX, "yahoo_reliance_5m.json"), encoding="utf-8") as fh:
            payload = json.load(fh)
        now = dt.datetime(2026, 11, 23, 9, 25, tzinfo=IST)
        series = load_history(
            "RELIANCE", "NSE", "5m", now, max_age_seconds=900,
            offline_payload=payload, reject_stale=False,
        )
        self.assertFalse(series["live"])
        self.assertTrue(series["delayed"])
        self.assertEqual(series["source"], "offline-fixture")
        self.assertEqual(series["yahoo_symbol"], "RELIANCE.NS")
        self.assertEqual(series["missing"]["null_during_session"], 1)
        self.assertTrue(series["data_quality"]["blocks_signal"])
        self.assertIn("09:20", series["data_quality"]["reason"])
        self.assertEqual(len(series["bars"]), 1)
        self.assertEqual(series["bars"][0]["ts"], "2026-11-23T09:15:00+05:30")
        self.assertEqual(series["vendor_delay_field"], 0)
        self.assertIn("delay 0", series["note"])

    def test_stale_and_missing_bars_are_rejected(self):
        stale_now = dt.datetime(2026, 11, 23, 10, 0, tzinfo=IST)
        stale_payload = chart([1795405500], [102.0])
        with self.assertRaises(StaleData):
            load_history("RELIANCE", "NSE", "5m", stale_now, max_age_seconds=900, offline_payload=stale_payload)
        held = load_history(
            "RELIANCE", "NSE", "5m", stale_now, max_age_seconds=900,
            offline_payload=stale_payload, reject_stale=False,
        )
        self.assertTrue(held["stale"])
        self.assertFalse(held["live"])
        fresh_now = dt.datetime(2026, 11, 23, 9, 40, tzinfo=IST)
        gapped = chart([1795405500, 1795406400], [102.0, 103.0])
        with self.assertRaises(MissingData) as caught:
            load_history(
                "RELIANCE", "NSE", "5m", fresh_now, max_age_seconds=900,
                offline_payload=gapped, reject_stale=True, require_complete=True,
            )
        self.assertIn("09:20", str(caught.exception))

    def test_rate_limit_falls_across_hosts_and_never_returns_live_bars(self):
        body = json.dumps(chart([1795407600], [102.0])).encode("utf-8")
        transport = Scripted([(429, b""), (429, b""), (200, body)])
        waits = []
        now = dt.datetime(2026, 11, 23, 10, 0, tzinfo=IST)
        series = load_history(
            "RELIANCE", "NSE", "5m", now, max_age_seconds=900,
            transport=transport, sleeper=lambda _seconds: waits.append(_seconds), reject_stale=False,
        )
        self.assertEqual(waits, [1.0])
        self.assertTrue(transport.urls[0].startswith("https://query2.finance.yahoo.com/"))
        self.assertTrue(transport.urls[-1].startswith("https://query1.finance.yahoo.com/"))
        self.assertFalse(series["live"])
        blocked = Scripted([(429, b""), (429, b""), (429, b""), (429, b"")])
        with self.assertRaises(RateLimited):
            load_history(
                "RELIANCE", "NSE", "5m", now, transport=blocked, sleeper=lambda _seconds: None,
            )

    def test_daily_bar_older_than_the_last_session_is_stale(self):
        now = dt.datetime(2026, 11, 23, 10, 0, tzinfo=IST)
        friday = Bar(dt.datetime(2026, 11, 20, 9, 15, tzinfo=IST), 1, 1, 1, 1, 1)
        thursday = Bar(dt.datetime(2026, 11, 19, 9, 15, tzinfo=IST), 1, 1, 1, 1, 1)
        from india.providers.yahoo import assess_staleness, completed_bars
        fresh, _partial = completed_bars([friday], "1d", now)
        stale, reason = assess_staleness(fresh, "1d", now, None)
        self.assertFalse(stale, reason)
        old, _partial = completed_bars([thursday], "1d", now)
        self.assertTrue(assess_staleness(old, "1d", now, None)[0])
        monday = Bar(dt.datetime(2026, 11, 23, 9, 15, tzinfo=IST), 1, 1, 1, 1, 1)
        kept, partial = completed_bars([friday, monday], "1d", now)
        self.assertEqual(len(kept), 1)
        self.assertIs(partial, monday)


class CandleQuality(unittest.TestCase):
    def _bar(self, moment, close=100.0):
        return Bar(moment, close, close - 1, close, close + 1, 1000)

    def test_epoch_normalizes_to_ist(self):
        from india.providers.yahoo import _epoch_ist
        self.assertEqual(_epoch_ist(1795405500).isoformat(), "2026-11-23T09:15:00+05:30")

    def test_duplicate_null_gap_and_calendar_breaks(self):
        from india.providers.yahoo import build_series
        from india.scanner.scan import scan_series
        now = dt.datetime(2026, 11, 23, 9, 35, tzinfo=IST)
        monday = [
            self._bar(dt.datetime(2026, 11, 23, 9, 15, tzinfo=IST), 100),
            self._bar(dt.datetime(2026, 11, 23, 9, 20, tzinfo=IST), 101),
            self._bar(dt.datetime(2026, 11, 23, 9, 25, tzinfo=IST), 102),
            self._bar(dt.datetime(2026, 11, 23, 9, 30, tzinfo=IST), 103),
            self._bar(dt.datetime(2026, 11, 23, 9, 33, 10, tzinfo=IST), 104),
        ]
        friday_close = dt.datetime(2026, 11, 20, 15, 15, tzinfo=IST)
        series = build_series(
            "RELIANCE", "NSE", "5m",
            [self._bar(friday_close, 99)] + monday,
            [dt.datetime(2026, 11, 20, 15, 20, tzinfo=IST), dt.datetime(2026, 11, 21, 10, 0, tzinfo=IST)],
            {"delay": 0}, now, 900, source="offline-fixture",
        )
        quality = series["data_quality"]
        self.assertFalse(quality["blocks_signal"])
        self.assertEqual(quality["null_during_session"], 1)
        self.assertEqual(quality["null_outside_session"], 1)
        self.assertGreaterEqual(quality["incomplete_current"], 1)
        self.assertGreaterEqual(quality["expected_calendar_breaks"], 1)
        self.assertEqual(series["partial_bar"]["ts"], "2026-11-23T09:33:10+05:30")
        self.assertNotIn("2026-11-23T09:33:10+05:30", [row["ts"] for row in series["bars"]])
        scanned = scan_series(series, "intraday", {"relative_volume_lookback": 2, "ema_fast": 2, "ema_slow": 3})
        self.assertFalse(scanned["data_quality"]["blocks_signal"])
        self.assertIn("close", scanned["indicators"])
        self.assertIsNotNone(scanned["indicators"]["close"])
        self.assertIn("not filled", scanned["data_note"])

        hole = build_series(
            "RELIANCE", "NSE", "5m",
            [self._bar(dt.datetime(2026, 11, 23, 9, 15, tzinfo=IST)),
             self._bar(dt.datetime(2026, 11, 23, 9, 30, tzinfo=IST))],
            [], {}, dt.datetime(2026, 11, 23, 9, 40, tzinfo=IST), 900,
        )
        self.assertTrue(hole["data_quality"]["blocks_signal"])
        self.assertIn("09:20", hole["data_quality"]["reason"])
        blocked = scan_series(hole, "intraday")
        self.assertIsNone(blocked["setup"])
        self.assertEqual(blocked["indicators"], {})
        self.assertIn("09:20", blocked["reason"])

        duplicated = build_series(
            "RELIANCE", "NSE", "5m",
            [self._bar(dt.datetime(2026, 11, 23, 9, 15, tzinfo=IST)),
             self._bar(dt.datetime(2026, 11, 23, 9, 15, tzinfo=IST)),
             self._bar(dt.datetime(2026, 11, 23, 9, 20, tzinfo=IST))],
            [], {}, dt.datetime(2026, 11, 23, 9, 25, tzinfo=IST), 900,
        )
        self.assertTrue(duplicated["data_quality"]["blocks_signal"])
        self.assertIn("duplicate", duplicated["data_quality"]["reason"])

    def test_holiday_break_is_expected_and_muhurat_is_not_a_regular_gap(self):
        from india.providers.yahoo import classify_bars
        friday = self._bar(dt.datetime(2026, 11, 6, 15, 15, tzinfo=IST))
        monday = self._bar(dt.datetime(2026, 11, 9, 9, 15, tzinfo=IST))
        now = dt.datetime(2026, 11, 9, 9, 20, tzinfo=IST)
        quality = classify_bars([friday, monday], [], "5m", now)
        self.assertIn("2026-11-08", quality["skipped_trading_sessions"])
        self.assertFalse(quality["blocks_signal"])
        self.assertEqual(quality["review_missing"], [])


class Announcements(unittest.TestCase):
    def test_nse_and_bse_fixtures_stay_separate_and_not_live(self):
        with open(os.path.join(FIX, "nse_announcements.json"), encoding="utf-8") as fh:
            nse = json.load(fh)
        with open(os.path.join(FIX, "bse_announcements.json"), encoding="utf-8") as fh:
            bse = json.load(fh)
        both = fetch_both("RELIANCE", bse_code="500325", nse_offline=nse, bse_offline=bse)
        self.assertFalse(both["live"])
        self.assertEqual(both["nse"]["source"], "nse")
        self.assertEqual(both["bse"]["source"], "bse")
        self.assertEqual(both["nse"]["availability"], "offline-fixture")
        self.assertFalse(both["nse"]["live"])
        self.assertFalse(both["bse"]["items"][0]["live"])
        self.assertEqual(both["nse"]["items"][0]["published_at"], "2026-11-23T10:15:00+05:30")
        self.assertIn("bseindia.com", both["bse"]["items"][0]["url"])
        self.assertNotEqual(both["nse"]["items"], both["bse"]["items"])

    def test_unavailable_is_not_an_empty_live_feed(self):
        missing = fetch_bse("RELIANCE")
        self.assertEqual(missing["availability"], "unavailable")
        self.assertFalse(missing["live"])
        self.assertEqual(missing["items"], [])
        self.assertIn("scrip code", missing["reason"])
        denied = fetch_nse("RELIANCE", transport=Scripted([(403, b"no")]))
        self.assertEqual(denied["availability"], "unavailable")
        self.assertFalse(denied["live"])
        self.assertEqual(denied["items"], [])
        limited = fetch_bse("500325", day=dt.date(2026, 11, 23), transport=Scripted([(429, b"")]))
        self.assertEqual(limited["availability"], "rate_limited")
        self.assertFalse(limited["live"])
        self.assertIn("500325", bse_request_url("500325", dt.date(2026, 11, 23)))
        self.assertIn("RELIANCE", nse_request_url("reliance"))


if __name__ == "__main__":
    unittest.main()
