"""Stage 5 checkpoint C. Unadjusted dataset membership cutoffs. Synthetic only."""

import datetime as dt
import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

from india.data.actions import METHODOLOGY  # noqa: E402
from india.data.provider import FetchRequest  # noqa: E402
from india.data.store import HistoryStore, _dataset_membership_observations  # noqa: E402
from india.data.synthetic import SyntheticProvider  # noqa: E402
from india.market.calendar import IST  # noqa: E402


def point(day, close=100, volume=1000, clock="09:15:00"):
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


class DatasetMembershipCutoff(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.store = HistoryStore(self.root)
        self.spec = [{"symbol": "SYN1", "exchange": "NSE", "interval": "1d"}]
        provider = SyntheticProvider(points=[
            point("2026-01-05"), point("2026-01-06"),
        ])
        self.store.put(provider.fetch(FetchRequest("SYN1", "NSE", "1d", "2026-01-05", "2026-01-06")))

    def tearDown(self):
        self.store.close()
        shutil.rmtree(self.root)

    def build(self, **kwargs):
        return self.store.build_dataset("snap", self.spec, "2026-01-05", "2026-01-06", **kwargs)

    def add_spell(self, **overrides):
        row = {
            "observation_id": "mem-spell-1",
            "event_id": "mem-syn1-spell",
            "index_id": "syn-index",
            "security_id": "sec-syn1",
            "record_kind": "spell",
            "published_symbol": "SYN1",
            "published_exchange": "NSE",
            "effective_from": "2026-01-05",
            "effective_to": "2026-01-20",
            "known_from": "2026-01-05",
            "known_at": "2026-01-05T16:00:00+05:30",
            "source": "fixture-notice",
        }
        row.update(overrides)
        return self.store.add_membership_observation(row)

    def test_no_cutoff_excludes_v1_membership_observations(self):
        self.add_spell()
        built = self.build()
        self.assertEqual(built["identity"]["membership_observations"], [])
        self.assertIsNone(built["identity"]["membership_as_of"])
        self.assertIsNone(built["identity"]["membership_visibility_mode"])
        self.assertTrue(built["complete"], built["defects"])

    def test_session_date_cutoff_includes_visible_overlapping_spell(self):
        base = self.build()
        self.add_spell(known_from="2026-01-05")
        with_cutoff = self.build(
            membership_as_of="2026-01-05", membership_visibility_mode="session_date",
        )
        self.assertNotEqual(with_cutoff["content_hash"], base["content_hash"])
        self.assertEqual(
            [row["observation_id"] for row in with_cutoff["identity"]["membership_observations"]],
            ["mem-spell-1"],
        )
        self.assertEqual(with_cutoff["identity"]["membership_as_of"], "2026-01-05")
        self.assertEqual(with_cutoff["identity"]["membership_visibility_mode"], "session_date")
        self.assertTrue(with_cutoff["complete"], with_cutoff["defects"])
        for field in (
            "observation_id", "event_id", "source", "published_symbol", "published_exchange",
            "effective_from", "effective_to", "known_from", "known_at",
            "corrects_observation_id", "record_kind",
        ):
            self.assertIn(field, with_cutoff["identity"]["membership_observations"][0])

    def test_future_session_date_observation_does_not_change_earlier_hash(self):
        early = self.build(
            membership_as_of="2026-01-06", membership_visibility_mode="session_date",
        )
        self.add_spell(
            observation_id="future-spell",
            event_id="future-spell",
            known_from="2026-01-20",
            known_at="2026-01-20T10:00:00+05:30",
        )
        again = self.build(
            membership_as_of="2026-01-06", membership_visibility_mode="session_date",
        )
        self.assertEqual(again["content_hash"], early["content_hash"])
        self.assertEqual(again["identity"]["membership_observations"], [])

    def test_timestamp_cutoff_includes_visible_known_at(self):
        base = self.build(
            membership_as_of=at(dt.date(2026, 1, 5), 15, 0),
            membership_visibility_mode="timestamp",
        )
        self.add_spell(known_at="2026-01-05T16:00:00+05:30")
        before = self.build(
            membership_as_of=at(dt.date(2026, 1, 5), 15, 0),
            membership_visibility_mode="timestamp",
        )
        self.assertEqual(before["content_hash"], base["content_hash"])
        after = self.build(
            membership_as_of=at(dt.date(2026, 1, 5), 16, 0),
            membership_visibility_mode="timestamp",
        )
        self.assertNotEqual(after["content_hash"], base["content_hash"])
        self.assertEqual(
            [row["observation_id"] for row in after["identity"]["membership_observations"]],
            ["mem-spell-1"],
        )

    def test_future_known_at_does_not_change_earlier_timestamp_hash(self):
        early = self.build(
            membership_as_of=at(dt.date(2026, 1, 6), 15, 30),
            membership_visibility_mode="timestamp",
        )
        self.add_spell(
            observation_id="late-spell",
            event_id="late-spell",
            known_from="2026-01-06",
            known_at="2026-01-07T10:00:00+05:30",
        )
        again = self.build(
            membership_as_of=at(dt.date(2026, 1, 6), 15, 30),
            membership_visibility_mode="timestamp",
        )
        self.assertEqual(again["content_hash"], early["content_hash"])

    def test_missing_naive_and_invalid_timestamp_availability_block(self):
        self.add_spell(known_at=None, known_from="2026-01-05")
        missing = self.build(
            membership_as_of=at(dt.date(2026, 1, 6), 15, 30),
            membership_visibility_mode="timestamp",
        )
        self.assertFalse(missing["complete"])
        self.assertIn("known_at_required", [item["defect_type"] for item in missing["defects"]])
        self.assertEqual(missing["identity"]["membership_observations"], [])
        naive = self.build(
            membership_as_of="2026-01-06T15:30:00",
            membership_visibility_mode="timestamp",
        )
        self.assertFalse(naive["complete"])
        self.assertIn("naive_as_of", [item["defect_type"] for item in naive["defects"]])
        # Store insert rejects invalid known_at. Filter branch uses in-memory rows.
        docs, defects, _text, _mode = _dataset_membership_observations(
            [{
                "observation_id": "bad-known-at",
                "event_id": "bad-known-at",
                "index_id": "syn-index",
                "security_id": "sec-syn1",
                "record_kind": "spell",
                "published_symbol": "SYN1",
                "published_exchange": "NSE",
                "effective_from": "2026-01-05",
                "effective_to": "2026-01-20",
                "known_from": "2026-01-05",
                "known_at": "not-a-timestamp",
                "source": "memory",
                "corrects_observation_id": None,
            }],
            [("SYN1", "NSE")],
            dt.date(2026, 1, 5),
            dt.date(2026, 1, 6),
            at(dt.date(2026, 1, 6), 15, 30),
            "timestamp",
        )
        self.assertEqual(docs, [])
        self.assertIn("known_at_invalid", [item["defect_type"] for item in defects])

    def test_out_of_window_observation_does_not_change_hash(self):
        early = self.build(
            membership_as_of="2026-01-06", membership_visibility_mode="session_date",
        )
        self.add_spell(
            observation_id="outside",
            event_id="outside",
            effective_from="2026-02-02",
            effective_to="2026-02-10",
            known_from="2026-01-05",
        )
        again = self.build(
            membership_as_of="2026-01-06", membership_visibility_mode="session_date",
        )
        self.assertEqual(again["content_hash"], early["content_hash"])

    def test_other_symbol_or_exchange_does_not_change_hash(self):
        early = self.build(
            membership_as_of="2026-01-06", membership_visibility_mode="session_date",
        )
        self.add_spell(
            observation_id="other-symbol",
            event_id="other-symbol",
            published_symbol="OTHER",
            security_id="sec-other",
            known_from="2026-01-05",
        )
        self.add_spell(
            observation_id="other-exchange",
            event_id="other-exchange",
            published_exchange="BSE",
            security_id="sec-syn1-bse",
            known_from="2026-01-05",
        )
        again = self.build(
            membership_as_of="2026-01-06", membership_visibility_mode="session_date",
        )
        self.assertEqual(again["content_hash"], early["content_hash"])

    def test_correction_before_and_after_cutoff(self):
        self.add_spell()
        early = self.build(
            membership_as_of="2026-01-06", membership_visibility_mode="session_date",
        )
        self.store.add_membership_observation({
            "observation_id": "corr-spell",
            "event_id": "mem-syn1-spell",
            "index_id": "syn-index",
            "security_id": "sec-syn1",
            "record_kind": "spell",
            "published_symbol": "SYN1",
            "published_exchange": "NSE",
            "effective_from": "2026-01-05",
            "effective_to": "2026-01-31",
            "known_from": "2026-01-20",
            "known_at": "2026-01-20T10:00:00+05:30",
            "source": "correction-notice",
            "corrects_observation_id": "mem-spell-1",
        })
        before = self.build(
            membership_as_of="2026-01-06", membership_visibility_mode="session_date",
        )
        self.assertEqual(before["content_hash"], early["content_hash"])
        self.assertEqual(
            [row["observation_id"] for row in before["identity"]["membership_observations"]],
            ["mem-spell-1"],
        )
        after = self.build(
            membership_as_of="2026-01-20", membership_visibility_mode="session_date",
        )
        self.assertNotEqual(after["content_hash"], early["content_hash"])
        self.assertEqual(
            sorted(row["observation_id"] for row in after["identity"]["membership_observations"]),
            ["corr-spell", "mem-spell-1"],
        )

    def test_repeated_builds_match_and_store_identity_is_deterministic(self):
        self.add_spell()
        first = self.build(
            membership_as_of="2026-01-06", membership_visibility_mode="session_date",
        )
        second = self.build(
            membership_as_of="2026-01-06", membership_visibility_mode="session_date",
        )
        self.assertEqual(second["content_hash"], first["content_hash"])
        store_first = self.store.store_identity()
        store_again = self.store.store_identity()
        self.assertEqual(store_again["store_hash"], store_first["store_hash"])
        self.assertIn("datasets", store_first["document"])
        self.assertIn("dataset_findings", store_first["document"])
        self.assertIn("membership_observations", store_first["document"])
        self.assertIn("security_observations", store_first["document"])
        self.store.add_security_observation({
            "observation_id": "sec-list-1",
            "event_id": "sec-syn1-list",
            "security_id": "sec-syn1",
            "kind": "listing",
            "symbol": "SYN1",
            "exchange": "NSE",
            "effective_from": "2026-01-02",
            "known_from": "2026-01-02",
            "source": "fixture-notice",
        })
        self.assertNotEqual(self.store.store_identity()["store_hash"], store_first["store_hash"])

    def test_stage4_adjusted_hash_behavior_remains_unchanged(self):
        self.store.add_adjustment_action({
            "event_id": "syn1-split-2026-01-06",
            "symbol": "SYN1",
            "exchange": "NSE",
            "method": "split",
            "old_shares": 1,
            "new_shares": 2,
            "ex_date": "2026-01-06",
            "known_from": "2026-01-06",
            "known_at": "2026-01-06T09:15:00+05:30",
            "source": "fixture-notice",
        })
        first = self.store.build_adjusted_dataset(
            "adjusted", "SYN1", "NSE", "1d", "2026-01-05", "2026-01-06",
            "2026-01-06", "session_date",
        )
        self.assertEqual(first["identity"]["methodology_version"], METHODOLOGY)
        self.assertNotIn("membership_observations", first["identity"])
        self.assertNotIn("membership_as_of", first["identity"])
        self.add_spell(
            known_from="2026-02-02",
            known_at="2026-02-02T10:00:00+05:30",
            effective_from="2026-02-02",
            effective_to="2026-02-20",
            observation_id="future-member",
            event_id="future-member",
        )
        again = self.store.build_adjusted_dataset(
            "adjusted", "SYN1", "NSE", "1d", "2026-01-05", "2026-01-06",
            "2026-01-06", "session_date",
        )
        self.assertEqual(again["content_hash"], first["content_hash"])
        self.assertEqual(again["adjusted"][0]["close"], "50/1")


if __name__ == "__main__":
    unittest.main()
