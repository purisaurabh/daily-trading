"""Stage 5 checkpoints A and B. Synthetic membership observations only."""

import datetime as dt
import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

from india.data.provider import FetchRequest  # noqa: E402
from india.data.store import HistoryStore, StoreError  # noqa: E402
from india.data.synthetic import SyntheticProvider  # noqa: E402
from india.data.universe import historical_range, snapshot_as_of  # noqa: E402
from india.market.calendar import IST  # noqa: E402


def listing(**overrides):
    row = {
        "observation_id": "sec-list-1",
        "event_id": "sec-syn1-list",
        "security_id": "sec-syn1",
        "kind": "listing",
        "symbol": "syn1",
        "exchange": "NSE",
        "effective_from": "2026-01-02",
        "known_from": "2026-01-02",
        "source": "fixture-notice",
    }
    row.update(overrides)
    return row


def spell(**overrides):
    row = {
        "observation_id": "mem-spell-1",
        "event_id": "mem-syn1-spell",
        "index_id": "syn-index",
        "security_id": "sec-syn1",
        "record_kind": "spell",
        "published_symbol": "syn1",
        "published_exchange": "NSE",
        "effective_from": "2026-01-06",
        "effective_to": "2026-01-08",
        "known_from": "2026-01-05",
        "source": "fixture-notice",
    }
    row.update(overrides)
    return row


def coverage(**overrides):
    row = {
        "observation_id": "mem-cover-1",
        "event_id": "mem-syn-cover",
        "index_id": "syn-index",
        "record_kind": "coverage",
        "coverage_from": "2026-01-01",
        "coverage_to": "2026-02-01",
        "known_from": "2026-01-01",
        "source": "fixture-notice",
    }
    row.update(overrides)
    return row


class ObservationLedger(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.store = HistoryStore(self.root)

    def tearDown(self):
        self.store.close()
        shutil.rmtree(self.root)

    def test_observation_tables_are_created(self):
        names = {
            row[0]
            for row in self.store.conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
        self.assertIn("security_observations", names)
        self.assertIn("membership_observations", names)
        self.assertIn("membership_records", names)

    def test_valid_listing_spell_and_coverage_insert(self):
        self.store.add_security_observation(listing())
        self.store.add_membership_observation(spell())
        self.store.add_membership_observation(coverage())
        security = self.store.store_identity()["document"]["security_observations"]
        membership = self.store.store_identity()["document"]["membership_observations"]
        self.assertEqual(security[0]["symbol"], "SYN1")
        self.assertEqual(security[0]["exchange"], "NSE")
        self.assertIsNone(security[0]["known_at"])
        self.assertEqual(security[0]["known_from"], "2026-01-02")
        stored_spell = next(row for row in membership if row["record_kind"] == "spell")
        stored_coverage = next(row for row in membership if row["record_kind"] == "coverage")
        self.assertEqual(stored_spell["published_symbol"], "SYN1")
        self.assertEqual(stored_spell["effective_from"], "2026-01-06")
        self.assertEqual(stored_spell["effective_to"], "2026-01-08")
        self.assertIsNone(stored_spell["coverage_from"])
        self.assertEqual(stored_coverage["coverage_from"], "2026-01-01")
        self.assertEqual(stored_coverage["coverage_to"], "2026-02-01")
        self.assertIsNone(stored_coverage["security_id"])
        self.assertIsNone(stored_coverage["effective_from"])

    def test_correction_is_appended_and_the_original_stays(self):
        self.store.add_security_observation(listing())
        self.store.add_security_observation(listing(
            observation_id="sec-list-2",
            symbol="SYN2",
            known_from="2026-01-07",
            source="correction-notice",
            corrects_observation_id="sec-list-1",
        ))
        rows = self.store.store_identity()["document"]["security_observations"]
        self.assertEqual([row["observation_id"] for row in rows], ["sec-list-1", "sec-list-2"])
        self.assertEqual(rows[0]["symbol"], "SYN1")
        self.assertEqual(rows[0]["source"], "fixture-notice")
        self.assertIsNone(rows[0]["corrects_observation_id"])
        self.assertEqual(rows[1]["corrects_observation_id"], "sec-list-1")
        self.assertEqual(rows[1]["symbol"], "SYN2")

    def test_duplicate_observation_id_is_rejected_and_identical_rows_both_remain(self):
        self.store.add_membership_observation(spell())
        with self.assertRaises(StoreError):
            self.store.add_membership_observation(spell())
        self.store.add_membership_observation(spell(observation_id="mem-spell-2"))
        rows = self.store.store_identity()["document"]["membership_observations"]
        self.assertEqual([row["observation_id"] for row in rows], ["mem-spell-1", "mem-spell-2"])
        self.assertEqual(rows[0]["published_symbol"], "SYN1")
        self.assertEqual(rows[1]["published_symbol"], "SYN1")

    def test_invalid_kind_missing_fields_and_bad_intervals_are_rejected(self):
        with self.assertRaises(StoreError):
            self.store.add_security_observation(listing(kind="dividend"))
        with self.assertRaises(StoreError):
            self.store.add_security_observation(listing(event_id=""))
        with self.assertRaises(StoreError):
            self.store.add_membership_observation(spell(effective_to="2026-01-06"))
        with self.assertRaises(StoreError):
            self.store.add_membership_observation(spell(effective_to="2026-01-05"))
        with self.assertRaises(StoreError):
            self.store.add_membership_observation(coverage(coverage_to="2026-01-01"))
        with self.assertRaises(StoreError):
            self.store.add_security_observation(listing(effective_from="2026-01-32"))
        self.assertEqual(self.store.store_identity()["document"]["security_observations"], [])
        self.assertEqual(self.store.store_identity()["document"]["membership_observations"], [])

    def test_naive_and_unparseable_known_at_are_rejected(self):
        with self.assertRaises(StoreError):
            self.store.add_security_observation(listing(known_at="2026-01-02T16:00:00"))
        with self.assertRaises(StoreError):
            self.store.add_security_observation(listing(known_at="not-a-timestamp"))
        self.store.add_security_observation(listing(known_at="2026-01-02T16:00:00+05:30"))
        row = self.store.store_identity()["document"]["security_observations"][0]
        self.assertEqual(row["known_at"], "2026-01-02T16:00:00+05:30")
        self.assertNotEqual(row["known_at"], row["known_from"])

    def test_invalid_correction_references_are_rejected(self):
        self.store.add_security_observation(listing())
        self.store.add_membership_observation(spell())
        self.store.add_membership_observation(coverage())
        with self.assertRaises(StoreError):
            self.store.add_security_observation(listing(
                observation_id="sec-missing",
                corrects_observation_id="missing-row",
            ))
        with self.assertRaises(StoreError):
            self.store.add_security_observation(listing(
                observation_id="sec-other-security",
                security_id="sec-other",
                corrects_observation_id="sec-list-1",
            ))
        with self.assertRaises(StoreError):
            self.store.add_membership_observation(spell(
                observation_id="mem-wrong-kind",
                corrects_observation_id="mem-cover-1",
            ))
        with self.assertRaises(StoreError):
            self.store.add_security_observation(listing(
                observation_id="sec-other-event",
                event_id="other-event",
                corrects_observation_id="sec-list-1",
            ))
        self.store.add_security_observation(listing(
            observation_id="sec-list-2",
            known_from="2026-01-07",
            source="correction-notice",
            corrects_observation_id="sec-list-1",
        ))
        with self.assertRaises(StoreError):
            self.store.add_security_observation(listing(
                observation_id="sec-list-1",
                symbol="SYN9",
                known_from="2026-01-08",
                source="cycle-notice",
                corrects_observation_id="sec-list-2",
            ))
        security = self.store.store_identity()["document"]["security_observations"]
        membership = self.store.store_identity()["document"]["membership_observations"]
        self.assertEqual(
            [row["observation_id"] for row in security],
            ["sec-list-1", "sec-list-2"],
        )
        self.assertEqual(
            [row["observation_id"] for row in membership],
            ["mem-cover-1", "mem-spell-1"],
        )

    def test_store_identity_is_deterministic(self):
        self.store.add_security_observation(listing(observation_id="b-list"))
        self.store.add_security_observation(listing(observation_id="a-list"))
        first = self.store.store_identity()
        self.assertEqual(
            [row["observation_id"] for row in first["document"]["security_observations"]],
            ["a-list", "b-list"],
        )
        again = self.store.store_identity()
        self.assertEqual(again["store_hash"], first["store_hash"])
        other_root = tempfile.mkdtemp()
        other = HistoryStore(other_root)
        try:
            other.add_security_observation(listing(observation_id="a-list"))
            other.add_security_observation(listing(observation_id="b-list"))
            self.assertEqual(other.store_identity()["store_hash"], first["store_hash"])
        finally:
            other.close()
            shutil.rmtree(other_root)
        self.store.add_membership_observation(spell())
        self.assertNotEqual(self.store.store_identity()["store_hash"], first["store_hash"])

    def test_v0_membership_bounds_stay_inclusive_and_exclusive(self):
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


def candle_point(day, close=100, volume=1000, clock="09:15:00"):
    text = day if isinstance(day, str) else day.isoformat()
    return {
        "ts_original": "%sT%s+05:30" % (text, clock),
        "open": close,
        "high": close,
        "low": close,
        "close": close,
        "volume": volume,
    }


def at(day, hour, minute):
    return dt.datetime.combine(day, dt.time(hour, minute), IST)


class PointInTimeUniverse(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.store = HistoryStore(self.root)

    def tearDown(self):
        self.store.close()
        shutil.rmtree(self.root)

    def load_candles(self, points, start, end):
        provider = SyntheticProvider(points=points)
        self.store.put(provider.fetch(FetchRequest("SYN1", "NSE", "1d", start, end)))

    def load_symbol_candles(self, symbol, exchange, points, start, end):
        provider = SyntheticProvider(points=points)
        self.store.put(provider.fetch(FetchRequest(symbol, exchange, "1d", start, end)))

    def seed_base(self, with_member=True, with_listing=True, with_prices=True):
        self.store.add_membership_observation(coverage(
            known_from="2026-01-01",
            known_at="2026-01-01T09:00:00+05:30",
        ))
        if with_listing:
            self.store.add_security_observation(listing(
                known_from="2026-01-02",
                known_at="2026-01-02T09:00:00+05:30",
            ))
        if with_member:
            self.store.add_membership_observation(spell(
                known_from="2026-01-05",
                known_at="2026-01-05T16:00:00+05:30",
            ))
        if with_prices and with_member:
            self.load_candles(
                [candle_point("2026-01-05"), candle_point("2026-01-06"), candle_point("2026-01-07")],
                "2026-01-05", "2026-01-07",
            )

    def candles(self):
        import json
        rows = []
        for row in self.store.conn.execute("SELECT * FROM candles"):
            item = dict(row)
            if isinstance(item.get("null_fields"), str):
                item["null_fields"] = json.loads(item["null_fields"])
            rows.append(item)
        return rows

    def snap(self, as_of, mode="session_date"):
        return snapshot_as_of(
            "syn-index", as_of, mode,
            self.store.membership_observations("syn-index"),
            self.store.security_observations(),
            candles=self.candles(),
        )

    def ranged(self, start, end, mode="session_date"):
        return historical_range(
            "syn-index", start, end, mode,
            self.store.membership_observations("syn-index"),
            self.store.security_observations(),
            candles=self.candles(),
        )

    def test_complete_coverage_with_members_and_empty_coverage(self):
        self.seed_base()
        built = self.snap("2026-01-06")
        self.assertTrue(built["complete"], built["defects"])
        self.assertEqual([row["security_id"] for row in built["members"]], ["sec-syn1"])
        self.assertEqual(built["members"][0]["symbol"], "SYN1")
        empty = tempfile.mkdtemp()
        other = HistoryStore(empty)
        try:
            other.add_membership_observation(coverage(
                known_from="2026-01-01", known_at="2026-01-01T09:00:00+05:30",
            ))
            result = snapshot_as_of(
                "syn-index", "2026-01-06", "session_date",
                other.membership_observations("syn-index"),
                other.security_observations(),
                candles=[],
            )
            self.assertTrue(result["complete"], result["defects"])
            self.assertEqual(result["members"], [])
        finally:
            other.close()
            shutil.rmtree(empty)

    def test_missing_and_overlapping_coverage_block(self):
        self.store.add_security_observation(listing())
        self.store.add_membership_observation(spell())
        missing = self.snap("2026-01-06")
        self.assertFalse(missing["complete"])
        self.assertIsNone(missing["members"])
        self.assertIn("membership_history_missing", [item["defect_type"] for item in missing["defects"]])
        self.store.add_membership_observation(coverage(
            observation_id="cover-a",
            event_id="cover-a",
            coverage_from="2026-01-01",
            coverage_to="2026-01-20",
            known_from="2026-01-01",
        ))
        self.store.add_membership_observation(coverage(
            observation_id="cover-b",
            event_id="cover-b",
            coverage_from="2026-01-05",
            coverage_to="2026-02-01",
            known_from="2026-01-01",
        ))
        conflicted = self.snap("2026-01-06")
        self.assertFalse(conflicted["complete"])
        self.assertIn("conflicting_coverage", [item["defect_type"] for item in conflicted["defects"]])

    def test_spell_boundaries_and_pending_membership(self):
        self.seed_base()
        before = self.snap("2026-01-05")
        self.assertTrue(before["complete"], before["defects"])
        self.assertEqual(before["members"], [])
        self.assertIn("pending_membership", [item["defect_type"] for item in before["information"]])
        on_start = self.snap("2026-01-06")
        self.assertEqual([row["security_id"] for row in on_start["members"]], ["sec-syn1"])
        on_last = self.snap("2026-01-07")
        self.assertEqual([row["security_id"] for row in on_last["members"]], ["sec-syn1"])
        after = self.snap("2026-01-08")
        self.assertTrue(after["complete"], after["defects"])
        self.assertEqual(after["members"], [])

    def test_missing_and_ambiguous_listings(self):
        self.store.add_membership_observation(coverage(known_from="2026-01-01"))
        self.store.add_membership_observation(spell(known_from="2026-01-05"))
        missing = self.snap("2026-01-06")
        self.assertFalse(missing["complete"])
        self.assertIsNone(missing["members"])
        self.assertIn("missing_listing", [item["defect_type"] for item in missing["defects"]])
        self.store.add_security_observation(listing(
            observation_id="list-a", event_id="list-a", symbol="SYN1",
            known_from="2026-01-02",
        ))
        self.store.add_security_observation(listing(
            observation_id="list-b", event_id="list-b", symbol="SYN9",
            known_from="2026-01-02",
        ))
        ambiguous = self.snap("2026-01-06")
        self.assertFalse(ambiguous["complete"])
        self.assertIn("unresolved_security_identity", [item["defect_type"] for item in ambiguous["defects"]])

    def test_rename_reused_symbol_and_exchange_separation(self):
        self.store.add_membership_observation(coverage(
            coverage_from="2026-01-01", coverage_to="2026-02-01", known_from="2026-01-01",
        ))
        self.store.add_security_observation(listing(
            observation_id="old-list",
            event_id="sec-syn1-list",
            effective_from="2026-01-02",
            effective_to="2026-01-07",
            known_from="2026-01-02",
        ))
        self.store.add_security_observation(listing(
            observation_id="rename-list",
            event_id="sec-syn1-rename",
            kind="rename",
            symbol="SYN1B",
            effective_from="2026-01-07",
            known_from="2026-01-06",
        ))
        self.store.add_membership_observation(spell(
            effective_from="2026-01-05",
            effective_to="2026-01-20",
            known_from="2026-01-05",
        ))
        self.load_symbol_candles("SYN1", "NSE", [candle_point("2026-01-06")], "2026-01-06", "2026-01-06")
        self.load_symbol_candles("SYN1B", "NSE", [candle_point("2026-01-07")], "2026-01-07", "2026-01-07")
        early = self.snap("2026-01-06")
        late = self.snap("2026-01-07")
        self.assertEqual(early["members"][0]["symbol"], "SYN1")
        self.assertEqual(early["members"][0]["security_id"], "sec-syn1")
        self.assertEqual(late["members"][0]["symbol"], "SYN1B")
        self.assertEqual(late["members"][0]["security_id"], "sec-syn1")

        self.store.add_security_observation(listing(
            observation_id="other-list",
            event_id="sec-other-list",
            security_id="sec-other",
            symbol="SYN1",
            effective_from="2026-01-02",
            known_from="2026-01-02",
        ))
        self.store.add_membership_observation(spell(
            observation_id="other-spell",
            event_id="other-spell",
            security_id="sec-other",
            published_symbol="SYN1",
            effective_from="2026-01-05",
            effective_to="2026-01-20",
            known_from="2026-01-05",
        ))
        clash = self.snap("2026-01-06")
        self.assertFalse(clash["complete"])
        self.assertIn("unresolved_security_identity", [item["defect_type"] for item in clash["defects"]])

        root = tempfile.mkdtemp()
        other = HistoryStore(root)
        try:
            other.add_membership_observation(coverage(known_from="2026-01-01"))
            other.add_security_observation(listing(
                observation_id="nse-list", security_id="sec-nse", symbol="SYN1",
                exchange="NSE", known_from="2026-01-02",
            ))
            other.add_security_observation(listing(
                observation_id="bse-list", event_id="sec-bse-list", security_id="sec-bse",
                symbol="SYN1", exchange="BSE", known_from="2026-01-02",
            ))
            other.add_membership_observation(spell(
                observation_id="nse-spell", security_id="sec-nse",
                published_symbol="SYN1", published_exchange="NSE", known_from="2026-01-05",
                effective_from="2026-01-05", effective_to="2026-01-20",
            ))
            other.add_membership_observation(spell(
                observation_id="bse-spell", event_id="bse-spell", security_id="sec-bse",
                published_symbol="SYN1", published_exchange="BSE", known_from="2026-01-05",
                effective_from="2026-01-05", effective_to="2026-01-20",
            ))
            provider = SyntheticProvider(points=[candle_point("2026-01-06")])
            other.put(provider.fetch(FetchRequest("SYN1", "NSE", "1d", "2026-01-06", "2026-01-06")))
            provider_b = SyntheticProvider(points=[candle_point("2026-01-06")])
            other.put(provider_b.fetch(FetchRequest("SYN1", "BSE", "1d", "2026-01-06", "2026-01-06")))
            candles = [dict(row) for row in other.conn.execute("SELECT * FROM candles")]
            for row in candles:
                if isinstance(row.get("null_fields"), str):
                    import json
                    row["null_fields"] = json.loads(row["null_fields"])
            built = snapshot_as_of(
                "syn-index", "2026-01-06", "session_date",
                other.membership_observations("syn-index"),
                other.security_observations(),
                candles=candles,
            )
            self.assertTrue(built["complete"], built["defects"])
            exchanges = sorted(row["exchange"] for row in built["members"])
            self.assertEqual(exchanges, ["BSE", "NSE"])
        finally:
            other.close()
            shutil.rmtree(root)

    def test_missing_member_price_keeps_the_member(self):
        self.seed_base(with_prices=False)
        built = self.snap("2026-01-06")
        self.assertFalse(built["complete"])
        self.assertIsNotNone(built["members"])
        self.assertEqual(built["members"][0]["security_id"], "sec-syn1")
        self.assertIn("member_price_missing", [item["defect_type"] for item in built["defects"]])

    def test_duplicates_and_competing_corrections(self):
        self.seed_base()
        self.store.add_membership_observation(spell(observation_id="mem-spell-2"))
        duplicated = self.snap("2026-01-06")
        self.assertTrue(duplicated["complete"], duplicated["defects"])
        self.assertEqual(duplicated["members"][0]["membership_observation_ids"], ["mem-spell-1", "mem-spell-2"])
        self.store.add_membership_observation(spell(
            observation_id="corr-a",
            corrects_observation_id="mem-spell-1",
            effective_to="2026-01-10",
            known_from="2026-01-07",
            source="corr-a",
        ))
        self.store.add_membership_observation(spell(
            observation_id="corr-b",
            corrects_observation_id="mem-spell-1",
            effective_to="2026-01-12",
            known_from="2026-01-07",
            source="corr-b",
        ))
        blocked = self.snap("2026-01-07")
        self.assertFalse(blocked["complete"])
        self.assertIn("competing_membership_corrections", [item["defect_type"] for item in blocked["defects"]])

    def test_correction_visibility_before_and_after_cutoff(self):
        self.seed_base()
        self.store.add_membership_observation(spell(
            observation_id="corr-spell",
            corrects_observation_id="mem-spell-1",
            effective_from="2026-01-06",
            effective_to="2026-01-20",
            known_from="2026-01-07",
            known_at="2026-01-07T10:00:00+05:30",
            source="correction-notice",
        ))
        before = self.snap(at(dt.date(2026, 1, 7), 9, 59), "timestamp")
        after = self.snap(at(dt.date(2026, 1, 7), 10, 0), "timestamp")
        self.assertTrue(before["complete"], before["defects"])
        self.assertTrue(after["complete"], after["defects"])
        self.assertEqual(before["members"][0]["membership_observation_ids"], ["mem-spell-1"])
        self.assertEqual(after["members"][0]["membership_observation_ids"], ["corr-spell"])
        self.assertEqual(after["members"][0]["published_symbol"], "SYN1")

    def test_timestamp_mode_rejects_missing_naive_and_invalid_known_at(self):
        self.store.add_membership_observation(coverage(known_from="2026-01-01", known_at=None))
        self.store.add_security_observation(listing(known_at="2026-01-02T09:00:00+05:30"))
        self.store.add_membership_observation(spell(known_at="2026-01-05T16:00:00+05:30"))
        missing = self.snap(at(dt.date(2026, 1, 6), 15, 30), "timestamp")
        self.assertFalse(missing["complete"])
        self.assertIn("known_at_required", [item["defect_type"] for item in missing["defects"]])
        self.assertIsNone(missing["members"])
        naive = self.snap("2026-01-06T15:30:00", "timestamp")
        self.assertIn("naive_as_of", [item["defect_type"] for item in naive["defects"]])
        # The store rejects invalid known_at on insert. The resolver branch is tested
        # with in-memory rows that never enter SQLite.
        membership = [
            {
                "observation_id": "cover-bad",
                "event_id": "cover-bad",
                "index_id": "syn-index",
                "record_kind": "coverage",
                "coverage_from": "2026-01-01",
                "coverage_to": "2026-02-01",
                "known_from": "2026-01-01",
                "known_at": "not-a-timestamp",
                "source": "memory",
            },
            {
                "observation_id": "spell-ok",
                "event_id": "spell-ok",
                "index_id": "syn-index",
                "security_id": "sec-syn1",
                "record_kind": "spell",
                "published_symbol": "SYN1",
                "published_exchange": "NSE",
                "effective_from": "2026-01-06",
                "effective_to": "2026-01-08",
                "known_from": "2026-01-05",
                "known_at": "2026-01-05T16:00:00+05:30",
                "source": "memory",
            },
        ]
        security = [{
            "observation_id": "list-ok",
            "event_id": "list-ok",
            "security_id": "sec-syn1",
            "kind": "listing",
            "symbol": "SYN1",
            "exchange": "NSE",
            "effective_from": "2026-01-02",
            "known_from": "2026-01-02",
            "known_at": "2026-01-02T09:00:00+05:30",
            "source": "memory",
        }]
        invalid = snapshot_as_of(
            "syn-index", at(dt.date(2026, 1, 6), 15, 30), "timestamp",
            membership, security, candles=[],
        )
        self.assertFalse(invalid["complete"])
        self.assertIsNone(invalid["members"])
        self.assertIn("known_at_invalid", [item["defect_type"] for item in invalid["defects"]])

    def test_range_isolation_for_removal_and_corrections(self):
        self.store.add_membership_observation(coverage(
            coverage_from="2026-01-01", coverage_to="2026-02-01",
            known_from="2026-01-01", known_at="2026-01-01T09:00:00+05:30",
        ))
        self.store.add_security_observation(listing(
            known_from="2026-01-02", known_at="2026-01-02T09:00:00+05:30",
        ))
        self.store.add_membership_observation(spell(
            effective_from="2026-01-05",
            effective_to=None,
            known_from="2026-01-05",
            known_at="2026-01-05T09:00:00+05:30",
        ))
        self.load_candles(
            [candle_point("2026-01-05"), candle_point("2026-01-06"),
             candle_point("2026-01-07"), candle_point("2026-01-08"),
             candle_point("2026-01-09"), candle_point("2026-01-12"),
             candle_point("2026-01-13"), candle_point("2026-01-14")],
            "2026-01-05", "2026-01-14",
        )
        early_before = self.snap(at(dt.date(2026, 1, 5), 15, 30), "timestamp")
        early_hash = early_before["content_hash"]
        self.store.add_membership_observation(spell(
            observation_id="removal",
            corrects_observation_id="mem-spell-1",
            effective_from="2026-01-05",
            effective_to="2026-01-14",
            known_from="2026-01-14",
            known_at="2026-01-14T10:00:00+05:30",
            source="removal-notice",
        ))
        built = self.ranged("2026-01-05", "2026-01-14", "timestamp")
        by_day = {row["session_date"]: row for row in built["sessions"]}
        early_after = self.snap(at(dt.date(2026, 1, 5), 15, 30), "timestamp")
        self.assertEqual(early_after["content_hash"], early_hash)
        self.assertEqual(early_after["members"], early_before["members"])
        self.assertEqual(early_after["complete"], early_before["complete"])
        self.assertEqual(early_after["defects"], early_before["defects"])
        self.assertTrue(by_day["2026-01-05"]["complete"], by_day["2026-01-05"]["defects"])
        self.assertIn("sec-syn1", [item["security_id"] for item in by_day["2026-01-05"]["members"]])
        self.assertIn("sec-syn1", [item["security_id"] for item in by_day["2026-01-13"]["members"]])
        self.assertEqual(by_day["2026-01-05"]["members"][0]["membership_observation_ids"], ["mem-spell-1"])
        self.assertEqual(by_day["2026-01-14"]["members"], [])
        self.assertEqual(
            by_day["2026-01-13"]["members"][0]["membership_observation_ids"],
            ["mem-spell-1"],
        )

    def test_future_membership_listing_and_coverage_corrections_preserve_earlier_hashes(self):
        self.store.add_membership_observation(coverage(
            coverage_from="2026-01-01", coverage_to="2026-02-01",
            known_from="2026-01-01", known_at="2026-01-01T09:00:00+05:30",
        ))
        self.store.add_security_observation(listing(
            known_from="2026-01-02", known_at="2026-01-02T09:00:00+05:30",
        ))
        self.store.add_membership_observation(spell(
            effective_from="2026-01-06",
            effective_to="2026-01-31",
            known_from="2026-01-05",
            known_at="2026-01-05T16:00:00+05:30",
        ))
        self.load_candles(
            [candle_point("2026-01-06"), candle_point("2026-01-07"), candle_point("2026-01-20")],
            "2026-01-06", "2026-01-20",
        )
        early = self.snap("2026-01-06", "session_date")
        early_range = self.ranged("2026-01-06", "2026-01-07", "session_date")
        early_hash = early["content_hash"]
        early_range_hash = early_range["content_hash"]
        early_members = early["members"]
        early_defects = early["defects"]

        self.store.add_membership_observation(spell(
            observation_id="future-spell",
            corrects_observation_id="mem-spell-1",
            effective_from="2026-01-06",
            effective_to="2026-01-31",
            published_symbol="SYN1Z",
            known_from="2026-01-20",
            known_at="2026-01-20T10:00:00+05:30",
            source="future-spell",
        ))
        after_spell = self.snap("2026-01-06", "session_date")
        self.assertEqual(after_spell["content_hash"], early_hash)
        self.assertEqual(after_spell["members"], early_members)
        self.assertEqual(after_spell["complete"], early["complete"])
        self.assertEqual(after_spell["defects"], early_defects)
        later_spell = self.snap("2026-01-20", "session_date")
        self.assertNotEqual(later_spell["content_hash"], early_hash)
        self.assertEqual(later_spell["members"][0]["published_symbol"], "SYN1Z")
        self.assertEqual(later_spell["members"][0]["membership_observation_ids"], ["future-spell"])

        self.store.add_security_observation(listing(
            observation_id="future-list",
            event_id="sec-syn1-list",
            symbol="SYN9",
            corrects_observation_id="sec-list-1",
            known_from="2026-01-20",
            known_at="2026-01-20T11:00:00+05:30",
            source="future-list",
        ))
        after_list = self.snap("2026-01-06", "session_date")
        self.assertEqual(after_list["content_hash"], early_hash)
        self.assertEqual(after_list["members"][0]["symbol"], "SYN1")
        later_list = self.snap("2026-01-20", "session_date")
        self.assertEqual(later_list["members"][0]["symbol"], "SYN9")
        self.assertNotEqual(later_list["content_hash"], early_hash)

        self.store.add_membership_observation(coverage(
            observation_id="future-cover",
            event_id="mem-syn-cover",
            coverage_from="2026-01-01",
            coverage_to="2026-03-01",
            corrects_observation_id="mem-cover-1",
            known_from="2026-01-20",
            known_at="2026-01-20T12:00:00+05:30",
            source="future-cover",
        ))
        after_cover = self.ranged("2026-01-06", "2026-01-07", "session_date")
        self.assertEqual(after_cover["content_hash"], early_range_hash)
        self.assertEqual(after_cover["sessions"][0]["members"], early_range["sessions"][0]["members"])
        self.assertEqual(after_cover["sessions"][0]["complete"], early_range["sessions"][0]["complete"])
        self.assertEqual(after_cover["sessions"][0]["defects"], early_range["sessions"][0]["defects"])
        later_cover = self.snap("2026-01-20", "session_date")
        self.assertIn("future-cover", [row["observation_id"] for row in later_cover["coverage_observations"]])
        self.assertNotEqual(later_cover["content_hash"], early_hash)

        incomplete_root = tempfile.mkdtemp()
        other = HistoryStore(incomplete_root)
        try:
            other.add_security_observation(listing(known_from="2026-01-02"))
            other.add_membership_observation(spell(known_from="2026-01-05"))
            blocked = snapshot_as_of(
                "syn-index", "2026-01-06", "session_date",
                other.membership_observations("syn-index"),
                other.security_observations(),
                candles=[],
            )
            blocked_hash = blocked["content_hash"]
            self.assertFalse(blocked["complete"])
            other.add_membership_observation(coverage(
                observation_id="late-cover",
                coverage_from="2026-01-01",
                coverage_to="2026-02-01",
                known_from="2026-01-20",
                source="late-cover",
            ))
            still = snapshot_as_of(
                "syn-index", "2026-01-06", "session_date",
                other.membership_observations("syn-index"),
                other.security_observations(),
                candles=[],
            )
            self.assertEqual(still["content_hash"], blocked_hash)
            self.assertFalse(still["complete"])
            self.assertIsNone(still["members"])
        finally:
            other.close()
            shutil.rmtree(incomplete_root)

    def test_security_status_events_do_not_rewrite_membership_or_prices(self):
        self.seed_base()
        before = self.snap("2026-01-06")
        self.store.add_security_observation({
            "observation_id": "delist-1",
            "event_id": "sec-syn1-delist",
            "security_id": "sec-syn1",
            "kind": "delisting",
            "symbol": "SYN1",
            "exchange": "NSE",
            "effective_from": "2026-01-06",
            "known_from": "2026-01-06",
            "source": "delist-notice",
        })
        self.store.add_security_observation({
            "observation_id": "suspend-1",
            "event_id": "sec-syn1-suspend",
            "security_id": "sec-syn1",
            "kind": "suspension",
            "symbol": "SYN1",
            "exchange": "NSE",
            "effective_from": "2026-01-06",
            "known_from": "2026-01-06",
            "source": "suspend-notice",
        })
        self.store.add_security_observation({
            "observation_id": "resume-1",
            "event_id": "sec-syn1-resume",
            "security_id": "sec-syn1",
            "kind": "resumption",
            "symbol": "SYN1",
            "exchange": "NSE",
            "effective_from": "2026-01-06",
            "known_from": "2026-01-06",
            "source": "resume-notice",
        })
        self.store.add_security_observation({
            "observation_id": "merge-1",
            "event_id": "sec-syn1-merge",
            "security_id": "sec-syn1",
            "kind": "merger",
            "successor_security_id": "sec-other",
            "effective_from": "2026-01-06",
            "known_from": "2026-01-06",
            "source": "merge-notice",
        })
        self.store.add_security_observation({
            "observation_id": "isin-1",
            "event_id": "sec-syn1-isin",
            "security_id": "sec-syn1",
            "kind": "isin",
            "isin": "INE000000001",
            "effective_from": "2026-01-06",
            "known_from": "2026-01-06",
            "source": "isin-notice",
        })
        after = self.snap("2026-01-06")
        self.assertTrue(after["complete"], after["defects"])
        self.assertEqual([row["security_id"] for row in after["members"]], ["sec-syn1"])
        self.assertEqual(after["members"][0]["symbol"], "SYN1")
        self.assertEqual(after["members"][0]["listing_observation_ids"], before["members"][0]["listing_observation_ids"])
        status = [item["defect_type"] for item in after["information"]]
        self.assertIn("security_status", status)
        self.assertNotIn("sec-other", [row["security_id"] for row in after["members"]])
        listing_kinds = {row.get("kind") for row in after["security_observations"]}
        self.assertNotIn("merger", listing_kinds)
        self.assertNotIn("isin", listing_kinds)

        bad = snapshot_as_of(
            "syn-index", "2026-01-06", "session_date",
            self.store.membership_observations("syn-index"),
            self.store.security_observations() + [{
                "observation_id": "delist-bad",
                "event_id": "sec-syn1-delist-bad",
                "security_id": "sec-syn1",
                "kind": "delisting",
                "symbol": "SYN1",
                "exchange": "NSE",
                "effective_from": None,
                "known_from": "2026-01-06",
                "source": "bad-delist",
            }],
            candles=self.candles(),
        )
        self.assertFalse(bad["complete"])
        self.assertIsNone(bad["members"])
        self.assertIn("invalid_security_status_date", [item["defect_type"] for item in bad["defects"]])

    def test_snapshot_and_range_hashes_differ_and_are_deterministic(self):
        self.seed_base()
        snap = self.snap("2026-01-06")
        ranged = self.ranged("2026-01-06", "2026-01-06")
        self.assertEqual(snap["operation"], "snapshot_as_of")
        self.assertEqual(ranged["operation"], "historical_range")
        self.assertNotEqual(snap["content_hash"], ranged["content_hash"])
        again = self.ranged("2026-01-06", "2026-01-06")
        self.assertEqual(again["content_hash"], ranged["content_hash"])
        self.assertEqual(self.snap("2026-01-06")["content_hash"], snap["content_hash"])


if __name__ == "__main__":
    unittest.main()
