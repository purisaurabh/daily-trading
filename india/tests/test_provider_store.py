"""Stage 1 and Stage 2. Offline synthetic data only. No network."""

import datetime as dt
import json
import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

from india.backtesting.data import DataError, expected_intraday_starts  # noqa: E402
from india.data.provider import (  # noqa: E402
    FetchRequest,
    FetchResult,
    ProviderCapability,
    ProviderContractError,
    StorageNotPermitted,
    YAHOO_CHART_CAPABILITY,
    default_retrieved_at,
)
from india.data.store import HistoryStore, StoreError  # noqa: E402
from india.data.normalize import load_defaults  # noqa: E402
from india.data.synthetic import SyntheticProvider, load_fixture  # noqa: E402
from india.market.calendar import IST, session_on  # noqa: E402

FIX = os.path.join(os.path.dirname(__file__), "fixtures", "synthetic", "syn1_daily.json")


def point(day, close=100, volume=1000, open_=None, high=None, low=None, clock="09:15:00"):
    text = day if isinstance(day, str) else day.isoformat()
    open_ = close if open_ is None else open_
    high = close if high is None else high
    low = close if low is None else low
    if None not in (open_, high, low, close):
        if high < max(open_, close):
            high = max(open_, close)
        if low > min(open_, close):
            low = min(open_, close)
    return {
        "ts_original": "%sT%s+05:30" % (text, clock),
        "open": open_,
        "high": high,
        "low": low,
        "close": close,
        "volume": volume,
    }


def fetch_result(points, start, end, symbol="SYN1", interval="1d", error=None, retrieved_at=None):
    provider = SyntheticProvider(points=points, error=error, retrieved_at=retrieved_at)
    request = FetchRequest(symbol, "NSE", interval, start, end)
    return provider.fetch(request)


class ProviderContract(unittest.TestCase):
    def test_capability_fields_are_required(self):
        with self.assertRaises(ProviderContractError):
            ProviderCapability("synthetic", "yes", "keep", "none", "terms")
        with self.assertRaises(ProviderContractError):
            ProviderCapability("synthetic", True, "  ", "none", "terms")
        capability = ProviderCapability("synthetic", True, "keep", "none", "terms")
        self.assertTrue(capability.storage_permitted)
        self.assertEqual(
            set(capability.as_dict()),
            {
                "provider", "storage_permitted", "retention_restrictions",
                "redistribution_restrictions", "source_terms",
            },
        )

    def test_yahoo_capability_refuses_permanent_storage(self):
        self.assertFalse(YAHOO_CHART_CAPABILITY.storage_permitted)
        self.assertIn("not been established", YAHOO_CHART_CAPABILITY.retention_restrictions)
        self.assertIn("not been established", YAHOO_CHART_CAPABILITY.redistribution_restrictions)
        self.assertTrue(YAHOO_CHART_CAPABILITY.source_terms)

    def test_yahoo_result_is_rejected_before_any_file_is_written(self):
        root = tempfile.mkdtemp()
        try:
            store = HistoryStore(root)
            request = FetchRequest("SYN1", "NSE", "1d", "2026-01-05", "2026-01-05")
            result = FetchResult(
                YAHOO_CHART_CAPABILITY, request, default_retrieved_at(),
                "yahoo_quote_unverified", [point("2026-01-05")],
            )
            with self.assertRaises(StorageNotPermitted):
                store.put(result)
            self.assertEqual(os.listdir(os.path.join(root, "raw")), [])
            self.assertEqual(store.list_fetches(), [])
            self.assertEqual(store.candle_count(), 0)
        finally:
            store.close()
            shutil.rmtree(root)

    def test_update_does_not_call_a_provider_without_storage_permission(self):
        root = tempfile.mkdtemp()
        try:
            store = HistoryStore(root)
            called = []

            class YahooLike(object):
                capability = YAHOO_CHART_CAPABILITY

                def fetch(self, request):
                    called.append(request)
                    raise AssertionError("Yahoo fetch must not run")

            with self.assertRaises(StorageNotPermitted):
                store.update(YahooLike(), "SYN1", "NSE", "1d", "2026-01-05", "2026-01-05")
            self.assertEqual(called, [])
            self.assertEqual(os.listdir(os.path.join(root, "raw")), [])
        finally:
            store.close()
            shutil.rmtree(root)

    def test_fixture_provider_normalizes_to_ist_and_keeps_the_original_stamp(self):
        root = tempfile.mkdtemp()
        try:
            store = HistoryStore(root)
            provider = load_fixture(FIX)
            self.assertTrue(provider.capability.storage_permitted)
            outcome = store.update(provider, "SYN1", "NSE", "1d", "2026-01-05", "2026-01-06")
            self.assertEqual(outcome["fetched"], 1)
            self.assertEqual(len(provider.calls), 1)
            rows = store.candles_for("SYN1", "1d")
            self.assertEqual(rows[0]["ts_original"], "2026-01-05T09:15:00+05:30")
            self.assertEqual(rows[0]["ts_ist"], "2026-01-05T09:15:00+05:30")
            self.assertEqual(rows[0]["session_date"], "2026-01-05")
            self.assertEqual(rows[0]["price_basis"], "synthetic_unadjusted")
            self.assertEqual(rows[0]["close"], "100")
        finally:
            store.close()
            shutil.rmtree(root)

    def test_utc_midnight_maps_to_the_ist_session_date(self):
        root = tempfile.mkdtemp()
        try:
            store = HistoryStore(root)
            stamp = {
                "ts_original": "2026-01-05T00:00:00+00:00",
                "open": 10, "high": 11, "low": 9, "close": 10, "volume": 5,
            }
            store.put(fetch_result([stamp], "2026-01-05", "2026-01-05"))
            row = store.candles_for("SYN1", "1d")[0]
            self.assertEqual(row["ts_original"], "2026-01-05T00:00:00+00:00")
            self.assertEqual(row["ts_ist"], "2026-01-05T05:30:00+05:30")
            self.assertEqual(row["session_date"], "2026-01-05")
        finally:
            store.close()
            shutil.rmtree(root)

    def test_provider_error_is_stored_without_a_second_source(self):
        root = tempfile.mkdtemp()
        try:
            store = HistoryStore(root)
            provider = SyntheticProvider(error="synthetic source failed")
            outcome = store.update(provider, "SYN1", "NSE", "1d", "2026-01-05", "2026-01-07")
            self.assertEqual(len(provider.calls), 1)
            self.assertEqual(outcome["statuses"], ["error"])
            self.assertEqual(store.candle_count(), 0)
            fetches = store.list_fetches()
            self.assertEqual([row["provider"] for row in fetches], ["synthetic"])
            self.assertEqual(fetches[0]["error"], "synthetic source failed")
            with open(os.path.join(root, "raw", fetches[0]["raw_sha256"] + ".json"), encoding="utf-8") as handle:
                raw = json.load(handle)
            self.assertEqual(raw["points"], [])
            self.assertEqual(raw["error"], "synthetic source failed")
        finally:
            store.close()
            shutil.rmtree(root)

    def test_dates_outside_the_shipped_calendar_are_refused(self):
        root = tempfile.mkdtemp()
        try:
            store = HistoryStore(root)
            with self.assertRaises(DataError):
                store.put(fetch_result([point("2025-01-06")], "2025-01-06", "2025-01-06"))
            self.assertEqual(store.list_fetches(), [])
            self.assertEqual(os.listdir(os.path.join(root, "raw")), [])
        finally:
            store.close()
            shutil.rmtree(root)


class StoreIntegrity(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.store = HistoryStore(self.root)

    def tearDown(self):
        self.store.close()
        shutil.rmtree(self.root)

    def test_failed_replace_leaves_no_row_and_no_temp_file(self):
        with self.assertRaises(StoreError):
            self.store.put(fetch_result([point("2026-01-05")], "2026-01-05", "2026-01-05"), inject="before-replace")
        self.assertEqual(self.store.list_fetches(), [])
        self.assertEqual(self.store.candle_count(), 0)
        self.assertEqual(os.listdir(os.path.join(self.root, "raw")), [])
        report = self.store.report_orphans()
        self.assertEqual(report["orphans"], [])
        self.assertEqual(report["uncommitted_temp_files"], [])

    def test_orphan_raw_file_is_reported_and_not_deleted(self):
        with self.assertRaises(StoreError):
            self.store.put(fetch_result([point("2026-01-05")], "2026-01-05", "2026-01-05"), inject="after-replace")
        self.assertEqual(self.store.list_fetches(), [])
        listed = sorted(os.listdir(os.path.join(self.root, "raw")))
        self.assertEqual(len(listed), 1)
        self.assertTrue(listed[0].endswith(".json"))
        report = self.store.report_orphans()
        self.assertEqual(len(report["orphans"]), 1)
        self.assertEqual(report["orphans"][0]["sha256"], listed[0][:-5])
        self.store.report_orphans()
        self.assertEqual(sorted(os.listdir(os.path.join(self.root, "raw"))), listed)
        self.assertEqual(self.store.list_fetches(), [])

    def test_cache_first_skips_a_covered_range(self):
        provider = SyntheticProvider(points=[point("2026-01-05"), point("2026-01-06"), point("2026-01-07")])
        self.store.update(provider, "SYN1", "NSE", "1d", "2026-01-05", "2026-01-07")
        self.store.update(provider, "SYN1", "NSE", "1d", "2026-01-05", "2026-01-07")
        self.assertEqual(len(provider.calls), 1)
        self.assertEqual(self.store.candle_count(), 3)

    def test_incremental_request_covers_only_the_gap(self):
        provider = SyntheticProvider(points=[point("2026-01-05"), point("2026-01-06"), point("2026-01-07", close=102)])
        self.store.update(provider, "SYN1", "NSE", "1d", "2026-01-05", "2026-01-05")
        self.store.update(provider, "SYN1", "NSE", "1d", "2026-01-05", "2026-01-07")
        self.assertEqual(len(provider.calls), 2)
        self.assertEqual(provider.calls[1].start, dt.date(2026, 1, 6))
        self.assertEqual(provider.calls[1].end, dt.date(2026, 1, 7))
        self.assertEqual(self.store.candle_count(), 3)

    def test_weekend_between_missing_sessions_is_one_gap(self):
        gaps = self.store.plan_gaps("synthetic", "SYN1", "NSE", "1d", "2026-01-02", "2026-01-05")
        self.assertEqual(gaps, [(dt.date(2026, 1, 2), dt.date(2026, 1, 5))])
        self.store.put(fetch_result([point("2026-01-02")], "2026-01-02", "2026-01-02"))
        gaps = self.store.plan_gaps("synthetic", "SYN1", "NSE", "1d", "2026-01-02", "2026-01-05")
        self.assertEqual(gaps, [(dt.date(2026, 1, 5), dt.date(2026, 1, 5))])

    def test_matching_overlap_keeps_one_candle_and_one_raw_file(self):
        payload = [point("2026-01-05")]
        first = self.store.put(fetch_result(payload, "2026-01-05", "2026-01-05"))
        second = self.store.put(fetch_result(payload, "2026-01-05", "2026-01-05", retrieved_at="2026-01-07T18:00:00+05:30"))
        self.assertEqual(second["status"], "duplicate")
        self.assertEqual(first["raw_sha256"], second["raw_sha256"])
        self.assertEqual(self.store.candle_count(), 1)
        names = [name for name in os.listdir(os.path.join(self.root, "raw")) if name.endswith(".json")]
        self.assertEqual(names, [first["raw_sha256"] + ".json"])
        self.assertEqual(len(self.store.list_fetches()), 2)

    def test_conflicting_overlap_keeps_both_raw_files_and_the_first_candle(self):
        first = self.store.put(fetch_result(
            [point("2026-01-05", close=100)], "2026-01-05", "2026-01-05",
            retrieved_at="2026-01-07T10:00:00+05:30",
        ))
        second = self.store.put(fetch_result(
            [point("2026-01-05", close=130)], "2026-01-05", "2026-01-05",
            retrieved_at="2026-01-07T11:00:00+05:30",
        ))
        self.assertEqual(second["status"], "conflict")
        self.assertNotEqual(first["raw_sha256"], second["raw_sha256"])
        self.assertTrue(os.path.isfile(first["raw_path"]))
        self.assertTrue(os.path.isfile(second["raw_path"]))
        self.assertEqual(self.store.candles_for("SYN1", "1d")[0]["close"], "100")
        self.assertEqual(self.store.report_orphans()["orphans"], [])
        built = self.store.build_dataset(
            "syn1", [{"symbol": "SYN1", "exchange": "NSE", "interval": "1d"}],
            "2026-01-05", "2026-01-05",
        )
        self.assertFalse(built["complete"])
        self.assertTrue(any(item["defect_type"] == "unresolved_conflict" for item in built["defects"]))
        self.assertEqual(self.store.candles_for("SYN1", "1d")[0]["close"], "100")
        self.assertTrue(os.path.isfile(first["raw_path"]))
        self.assertTrue(os.path.isfile(second["raw_path"]))

    def test_rebuild_restores_cached_candles_without_touching_raw_bytes(self):
        outcome = self.store.put(fetch_result([point("2026-01-05", close=100)], "2026-01-05", "2026-01-05"))
        with open(outcome["raw_path"], "rb") as handle:
            raw_before = handle.read()
        first = self.store.build_dataset(
            "syn1", [{"symbol": "SYN1", "exchange": "NSE", "interval": "1d"}],
            "2026-01-05", "2026-01-05",
        )
        self.store.conn.execute("UPDATE candles SET close = '999' WHERE symbol = 'SYN1'")
        self.store.rebuild_from_raw()
        self.assertEqual(self.store.candles_for("SYN1", "1d")[0]["close"], "100")
        with open(outcome["raw_path"], "rb") as handle:
            self.assertEqual(handle.read(), raw_before)
        second = self.store.build_dataset(
            "syn1", [{"symbol": "SYN1", "exchange": "NSE", "interval": "1d"}],
            "2026-01-05", "2026-01-05",
        )
        self.assertEqual(second["content_hash"], first["content_hash"])
        self.assertEqual(second["version"], 1)

    def test_null_and_malformed_points_remain_in_the_raw_file(self):
        raw_points = [
            {
                "ts_original": "2026-01-05T09:15:00+05:30",
                "open": 100, "high": 101, "low": 99, "close": None, "volume": 1000,
            },
            {"ts_original": "not-a-timestamp", "open": 1, "high": 1, "low": 1, "close": 1, "volume": 1},
        ]
        outcome = self.store.put(fetch_result(raw_points, "2026-01-05", "2026-01-06"))
        with open(outcome["raw_path"], encoding="utf-8") as handle:
            raw = json.load(handle)
        self.assertIsNone(raw["points"][0]["close"])
        self.assertEqual(raw["points"][1]["ts_original"], "not-a-timestamp")
        built = self.store.build_dataset(
            "syn1", [{"symbol": "SYN1", "exchange": "NSE", "interval": "1d"}],
            "2026-01-05", "2026-01-06",
        )
        kinds = {item["defect_type"] for item in built["defects"]}
        self.assertIn("null_ohlcv", kinds)
        self.assertIn("malformed_timestamp", kinds)
        self.assertIn("skipped_trading_session", kinds)
        self.assertFalse(built["complete"])
        self.assertFalse(any(
            item["defect_type"] == "skipped_trading_session" and item["session_date"] == "2026-01-05"
            for item in built["defects"]
        ))

    def test_dataset_hash_includes_versioned_metadata_and_ledger_reads_are_as_of(self):
        self.store.put(fetch_result(
            [point("2026-01-05", close=100), point("2026-01-06", close=130)],
            "2026-01-05", "2026-01-06",
        ))
        spec = [{"symbol": "SYN1", "exchange": "NSE", "interval": "1d"}]
        first = self.store.build_dataset("syn1", spec, "2026-01-05", "2026-01-06")
        identity = first["identity"]
        for key in (
            "schema_version", "normalizer_version", "calendar_version", "price_basis",
            "corporate_action_methodology_version", "corporate_action_ledger",
            "membership_version", "membership_ledger", "provenance", "defects", "warnings",
        ):
            self.assertIn(key, identity)
        self.assertTrue(identity["calendar_version"].startswith("calendar-2026-"))
        self.assertIn("not-applied", identity["corporate_action_methodology_version"])
        self.assertEqual(identity["membership_ledger"], [])
        self.assertEqual(identity["corporate_action_ledger"], [])
        self.assertTrue(identity["provenance"][0]["storage_permitted"])
        self.assertTrue(identity["provenance"][0]["raw_sha256"])
        self.assertTrue(identity["provenance"][0]["source_terms"])
        self.assertEqual(identity["price_basis"], ["synthetic_unadjusted"])
        self.assertTrue(first["complete"])
        self.assertTrue(any(item["defect_type"] == "unexplained_price_discontinuity" for item in first["warnings"]))
        close_before = [row["close"] for row in self.store.candles_for("SYN1", "1d")]
        store_before = self.store.store_identity()["store_hash"]

        self.store.add_corporate_action_record({
            "action_id": "future-split",
            "symbol": "SYN1",
            "exchange": "NSE",
            "effective_date": "2026-01-07",
            "known_from": "2026-01-07",
            "method": "split_new_shares_per_old",
            "price_factor": "0.5",
            "volume_factor": "2",
            "source": "fixture-notice",
        })
        hidden = self.store.build_dataset("syn1", spec, "2026-01-05", "2026-01-06")
        self.assertEqual(hidden["content_hash"], first["content_hash"])
        self.assertEqual(hidden["version"], 1)
        self.assertEqual(hidden["identity"]["corporate_action_ledger"], [])
        self.assertNotEqual(self.store.store_identity()["store_hash"], store_before)
        self.assertEqual(
            self.store.store_identity()["document"]["corporate_actions"][0]["price_factor"], "0.5",
        )
        self.assertTrue(any(item["defect_type"] == "unexplained_price_discontinuity" for item in hidden["warnings"]))
        self.assertFalse(any(item["defect_type"] == "known_corporate_action" for item in hidden["information"]))
        self.assertEqual([row["close"] for row in self.store.candles_for("SYN1", "1d")], close_before)
        self.assertEqual(self.store.corporate_actions_as_of("SYN1", "NSE", "2026-01-06"), [])
        self.assertEqual(len(self.store.corporate_actions_as_of("SYN1", "NSE", "2026-01-07")), 1)

        self.store.add_corporate_action_record({
            "action_id": "known-split",
            "symbol": "SYN1",
            "exchange": "NSE",
            "effective_date": "2026-01-06",
            "known_from": "2026-01-06",
            "method": "recorded-not-applied",
            "source": "fixture-notice",
        })
        visible = self.store.build_dataset("syn1", spec, "2026-01-05", "2026-01-06")
        self.assertNotEqual(visible["content_hash"], hidden["content_hash"])
        self.assertEqual(
            [row["action_id"] for row in visible["identity"]["corporate_action_ledger"]],
            ["known-split"],
        )
        self.assertFalse(any(item["defect_type"] == "unexplained_price_discontinuity" for item in visible["warnings"]))
        self.assertTrue(any(item["defect_type"] == "known_corporate_action" for item in visible["information"]))
        self.assertEqual([row["close"] for row in self.store.candles_for("SYN1", "1d")], close_before)
        self.assertTrue(visible["complete"])

        self.store.add_membership_record({
            "membership_id": "m1",
            "index_name": "nifty50",
            "symbol": "SYN1",
            "exchange": "NSE",
            "effective_from": "2026-01-06",
            "effective_to": "2026-01-08",
            "source": "fixture",
            "confidence": "test",
        })
        self.assertEqual(self.store.membership_as_of("2026-01-05", symbol="SYN1"), [])
        self.assertEqual(len(self.store.membership_as_of("2026-01-06", index_name="nifty50")), 1)
        self.assertEqual(len(self.store.membership_as_of("2026-01-07", symbol="SYN1")), 1)
        self.assertEqual(self.store.membership_as_of("2026-01-08", symbol="SYN1"), [])
        revised = self.store.build_dataset("syn1", spec, "2026-01-05", "2026-01-06")
        self.assertNotEqual(revised["content_hash"], visible["content_hash"])
        self.assertEqual(revised["identity"]["membership_ledger"][0]["symbol"], "SYN1")
        self.assertEqual([row["close"] for row in self.store.candles_for("SYN1", "1d")], close_before)
        self.assertIn("not a training-period snapshot", revised["identity"]["as_of_rule"])

    def test_partial_five_minute_session_is_repaired_without_overwriting_valid_candles(self):
        day = dt.date(2026, 1, 5)
        session = session_on(day)
        asof = dt.datetime.combine(day, session.close, IST)
        expected = expected_intraday_starts(session, "5m", asof)
        self.assertGreater(len(expected), 2)

        def bar(stamp, close=100):
            return point(day, close=close, clock=stamp.strftime("%H:%M:%S"))

        null_bar = point(
            day, close=None, open_=100, high=101, low=99, volume=1000,
            clock=expected[0].strftime("%H:%M:%S"),
        )
        valid = bar(expected[1], close=101)
        self.store.put(fetch_result([null_bar, valid], day, day, interval="5m"))
        before = self.store.coverage("synthetic", "SYN1", "NSE", "5m", day, day)[0]
        self.assertEqual(before["status"], "partial")
        self.assertEqual(before["attempt"], "data")
        self.assertIn(expected[0].isoformat(), before["missing"])
        self.assertNotIn(expected[1].isoformat(), before["missing"])

        provider = SyntheticProvider(points=[bar(stamp, close=100) for stamp in expected])
        self.store.update(provider, "SYN1", "NSE", "5m", day, day)
        self.assertEqual(len(provider.calls), 1)
        self.assertEqual(set(provider.calls[0].timestamps), set(before["missing"]))
        closes = {row["ts_ist"]: row["close"] for row in self.store.candles_for("SYN1", "5m")}
        self.assertEqual(closes[expected[0].isoformat()], "100")
        self.assertEqual(closes[expected[1].isoformat()], "101")
        first_stamp = [
            row for row in self.store.observations_for("SYN1", "5m")
            if row["ts_ist"] == expected[0].isoformat()
        ]
        self.assertEqual(sorted(row["usable"] for row in first_stamp), [False, True])
        self.assertEqual(first_stamp[0]["null_fields"] if not first_stamp[0]["usable"] else first_stamp[1]["null_fields"], ["close"])
        self.assertGreaterEqual(len([name for name in os.listdir(self.store.raw_dir) if name.endswith(".json")]), 2)
        done = self.store.coverage("synthetic", "SYN1", "NSE", "5m", day, day)[0]
        self.assertEqual(done["status"], "complete")
        self.store.update(provider, "SYN1", "NSE", "5m", day, day)
        self.assertEqual(len(provider.calls), 1)

        clash = fetch_result(
            [bar(expected[1], close=130)], day, day, interval="5m",
            retrieved_at="2026-01-07T18:00:00+05:30",
        )
        outcome = self.store.put(clash)
        self.assertEqual(outcome["status"], "conflict")
        closes = {row["ts_ist"]: row["close"] for row in self.store.candles_for("SYN1", "5m")}
        self.assertEqual(closes[expected[1].isoformat()], "101")
        self.assertGreaterEqual(len([name for name in os.listdir(self.store.raw_dir) if name.endswith(".json")]), 3)

    def test_failed_fetch_is_distinct_from_a_never_requested_session(self):
        down = SyntheticProvider(error="down")
        self.store.update(down, "SYN1", "NSE", "1d", "2026-01-05", "2026-01-05")
        blank = SyntheticProvider(points=[])
        self.store.update(blank, "SYN1", "NSE", "1d", "2026-01-07", "2026-01-07")
        report = {
            row["session_date"]: row
            for row in self.store.coverage("synthetic", "SYN1", "NSE", "1d", "2026-01-05", "2026-01-07")
        }
        self.assertEqual(report["2026-01-05"]["status"], "failed")
        self.assertEqual(report["2026-01-05"]["attempt"], "failed")
        self.assertEqual(report["2026-01-06"]["status"], "missing")
        self.assertEqual(report["2026-01-06"]["attempt"], "none")
        self.assertEqual(report["2026-01-07"]["status"], "failed")
        self.assertEqual(report["2026-01-07"]["attempt"], "empty")
        self.assertTrue(any(row["status"] == "error" for row in self.store.list_fetches()))
        repaired = SyntheticProvider(points=[point("2026-01-05")])
        self.store.update(repaired, "SYN1", "NSE", "1d", "2026-01-05", "2026-01-05")
        self.assertEqual(len(repaired.calls), 1)
        done = self.store.coverage("synthetic", "SYN1", "NSE", "1d", "2026-01-05", "2026-01-05")[0]
        self.assertEqual(done["status"], "complete")
        self.assertEqual(done["failed_fetches"], 1)

    def test_snapshot_ignores_records_that_start_after_the_window(self):
        self.store.put(fetch_result([point("2026-01-05", close=100)], "2026-01-05", "2026-01-05"))
        spec = [{"symbol": "SYN1", "exchange": "NSE", "interval": "1d"}]
        first = self.store.build_dataset("snap", spec, "2026-01-05", "2026-01-06")
        store_before = self.store.store_identity()["store_hash"]

        self.store.add_corporate_action_record({
            "action_id": "later-action",
            "symbol": "SYN1",
            "exchange": "NSE",
            "effective_date": "2026-02-02",
            "known_from": "2026-02-02",
            "method": "recorded-not-applied",
            "source": "fixture-notice",
        })
        after_action = self.store.build_dataset("snap", spec, "2026-01-05", "2026-01-06")
        self.assertEqual(after_action["content_hash"], first["content_hash"])
        self.assertNotEqual(self.store.store_identity()["store_hash"], store_before)

        self.store.add_membership_record({
            "membership_id": "later-member",
            "index_name": "nifty50",
            "symbol": "SYN1",
            "exchange": "NSE",
            "effective_from": "2026-02-02",
            "source": "fixture",
            "confidence": "test",
        })
        after_member = self.store.build_dataset("snap", spec, "2026-01-05", "2026-01-06")
        self.assertEqual(after_member["content_hash"], first["content_hash"])

        self.store.put(fetch_result(
            [point("2026-02-02", close=140)], "2026-02-02", "2026-02-02",
            retrieved_at="2026-02-02T16:00:00+05:30",
        ))
        after_fetch = self.store.build_dataset("snap", spec, "2026-01-05", "2026-01-06")
        self.assertEqual(after_fetch["content_hash"], first["content_hash"])
        self.assertNotEqual(self.store.store_identity()["store_hash"], store_before)

        self.store.put(fetch_result(
            [point("2026-01-06", close=101)], "2026-01-06", "2026-01-06",
            retrieved_at="2026-01-06T16:00:00+05:30",
        ))
        with_candle = self.store.build_dataset("snap", spec, "2026-01-05", "2026-01-06")
        self.assertNotEqual(with_candle["content_hash"], first["content_hash"])

        self.store.put(fetch_result(
            [point("2026-01-06", close=130)], "2026-01-06", "2026-01-06",
            retrieved_at="2026-01-06T18:00:00+05:30",
        ))
        with_conflict = self.store.build_dataset("snap", spec, "2026-01-05", "2026-01-06")
        self.assertNotEqual(with_conflict["content_hash"], with_candle["content_hash"])
        self.assertTrue(any(item["defect_type"] == "unresolved_conflict" for item in with_conflict["defects"]))
        closes = [row["close"] for row in self.store.candles_for("SYN1", "1d") if row["session_date"] == "2026-01-06"]
        self.assertEqual(closes, ["101"])
        again = self.store.build_dataset("snap", spec, "2026-01-05", "2026-01-06")
        self.assertEqual(again["content_hash"], with_conflict["content_hash"])

    def test_warning_override_changes_the_snapshot_hash_only(self):
        self.store.put(fetch_result(
            [point("2026-01-05", close=100), point("2026-01-06", close=110)],
            "2026-01-05", "2026-01-06",
        ))
        spec = [{"symbol": "SYN1", "exchange": "NSE", "interval": "1d"}]
        base = self.store.build_dataset("warn", spec, "2026-01-05", "2026-01-06")
        tight = self.store.build_dataset(
            "warn", spec, "2026-01-05", "2026-01-06", warning_rules={"discontinuity_pct": "10"},
        )
        self.assertNotEqual(base["content_hash"], tight["content_hash"])
        self.assertFalse(any(item["defect_type"] == "unexplained_price_discontinuity" for item in base["warnings"]))
        self.assertTrue(any(item["defect_type"] == "unexplained_price_discontinuity" for item in tight["warnings"]))
        self.assertEqual(
            [item["defect_type"] for item in base["defects"]],
            [item["defect_type"] for item in tight["defects"]],
        )
        self.assertEqual(load_defaults()["zero_volume_run"], 3)
        self.assertEqual(load_defaults()["discontinuity_pct"], "20")

    def test_unsupported_interval_is_refused(self):
        with self.assertRaises(DataError):
            FetchRequest("SYN1", "NSE", "2m", "2026-01-05", "2026-01-05")
        with self.assertRaises(DataError):
            self.store.plan_gaps("synthetic", "SYN1", "NSE", "2m", "2026-01-05", "2026-01-05")
        with self.assertRaises(ProviderContractError):
            FetchRequest(
                "SYN1", "NSE", "5m", "2026-01-05", "2026-01-05",
                timestamps=["2026-01-06T09:15:00+05:30"],
            )

    def test_missing_raw_row_is_reported_and_left_in_the_catalog(self):
        outcome = self.store.put(fetch_result([point("2026-01-05")], "2026-01-05", "2026-01-05"))
        os.remove(outcome["raw_path"])
        missing = self.store.report_missing_raw()
        self.assertEqual(len(missing), 1)
        self.assertEqual(self.store.list_fetches()[0]["fetch_id"], outcome["fetch_id"])
        self.assertFalse(os.path.exists(outcome["raw_path"]))
        with self.assertRaises(StoreError):
            self.store.rebuild_from_raw()
        self.assertEqual(len(self.store.list_fetches()), 1)


if __name__ == "__main__":
    unittest.main()
