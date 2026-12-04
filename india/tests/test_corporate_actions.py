"""Stage 4 adjusted views. Synthetic candles only. No network."""

import datetime as dt
import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

from india.backtesting.data import expected_intraday_starts  # noqa: E402
from india.data.actions import bonus_factors, rational_text, split_factors  # noqa: E402
from india.data.provider import FetchRequest, FetchResult  # noqa: E402
from india.data.store import HistoryStore  # noqa: E402
from india.data.synthetic import SyntheticProvider, synthetic_capability  # noqa: E402
from india.market.calendar import IST, session_on  # noqa: E402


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


def opens(day, interval):
    session = session_on(day)
    asof = dt.datetime.combine(day, session.close, IST)
    return expected_intraday_starts(session, interval, asof)


def bars(day, close=100, volume=1000, interval="5m", through=None):
    points = []
    for opened in opens(day, interval):
        if through is not None and opened > through:
            continue
        points.append({
            "ts_original": opened.isoformat(),
            "open": close,
            "high": close,
            "low": close,
            "close": close,
            "volume": volume,
        })
    return points


def at(day, hour, minute):
    return dt.datetime.combine(day, dt.time(hour, minute), IST)


class AdjustedView(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.store = HistoryStore(self.root)

    def tearDown(self):
        self.store.close()
        shutil.rmtree(self.root)

    def load(self, points, start, end, interval="1d"):
        provider = SyntheticProvider(points=points)
        request = FetchRequest("SYN1", "NSE", interval, start, end)
        self.store.put(provider.fetch(request))

    def act(self, **overrides):
        record = {
            "event_id": "syn1-split-2026-01-06",
            "symbol": "SYN1",
            "exchange": "NSE",
            "method": "split",
            "old_shares": 1,
            "new_shares": 2,
            "ex_date": "2026-01-06",
            "known_from": "2026-01-05",
            "known_at": "2026-01-05T16:00:00+05:30",
            "source": "fixture-notice",
        }
        record.update(overrides)
        return self.store.add_adjustment_action(record)

    def view(self, start, end, as_of, mode, interval="1d", lookback=None, warning_rules=None):
        return self.store.build_adjusted_dataset(
            "adjusted", "SYN1", "NSE", interval, start, end, as_of, mode,
            lookback_start=lookback, warning_rules=warning_rules,
        )

    def put_points(self, points, start, end, interval="1d", price_basis="synthetic_unadjusted",
                   retrieved_at="2026-01-07T16:00:00+05:30"):
        request = FetchRequest("SYN1", "NSE", interval, start, end)
        result = FetchResult(
            synthetic_capability(), request, retrieved_at, price_basis, points,
            limitations=["synthetic fixture is not market data"],
        )
        return self.store.put(result)

    def raw_snapshot(self):
        files = {}
        for name in sorted(os.listdir(self.store.raw_dir)):
            if name.endswith(".json"):
                with open(os.path.join(self.store.raw_dir, name), "rb") as handle:
                    files[name] = handle.read()
        closes = [row["close"] for row in self.store.candles_for("SYN1", "1d")]
        return files, closes

    def test_rational_factors_for_split_and_bonus(self):
        self.assertEqual(tuple(rational_text(item) for item in split_factors(1, 2)), ("1/2", "2/1"))
        self.assertEqual(tuple(rational_text(item) for item in split_factors(2, 3)), ("2/3", "3/2"))
        self.assertEqual(tuple(rational_text(item) for item in bonus_factors(1, 1)), ("1/2", "2/1"))
        self.load([
            point("2026-01-05", close=300, volume=1000),
            point("2026-01-06", close=200, volume=1000),
        ], "2026-01-05", "2026-01-06")
        self.act(old_shares=2, new_shares=3, known_from="2026-01-06", known_at="2026-01-06T09:15:00+05:30")
        built = self.view("2026-01-05", "2026-01-06", "2026-01-06", "session_date")
        self.assertTrue(built["complete"], built["defects"])
        monday = built["adjusted"][0]
        self.assertEqual(monday["close"], "200/1")
        self.assertEqual(monday["volume"], "1500/1")
        self.assertEqual(built["adjusted"][1]["close"], "200/1")

    def test_three_for_two_keeps_a_repeating_ratio(self):
        self.load([point("2026-01-05", close=100, volume=1000), point("2026-01-06", close=80)], "2026-01-05", "2026-01-06")
        self.act(old_shares=2, new_shares=3, known_from="2026-01-06", known_at="2026-01-06T09:15:00+05:30")
        built = self.view("2026-01-05", "2026-01-06", "2026-01-06", "session_date")
        self.assertTrue(built["complete"], built["defects"])
        self.assertEqual(built["adjusted"][0]["close"], "200/3")
        self.assertEqual(built["adjusted"][0]["volume"], "1500/1")
        again = self.view("2026-01-05", "2026-01-06", "2026-01-06", "session_date")
        self.assertEqual(again["content_hash"], built["content_hash"])
        self.assertEqual(again["adjusted"][0]["close"], "200/3")

    def test_two_for_one_and_bonus_leave_raw_data_unchanged(self):
        self.load([
            point("2026-01-02", close=200, volume=1000),
            point("2026-01-05", close=210, volume=1100),
            point("2026-01-06", close=100, volume=2400),
        ], "2026-01-02", "2026-01-06")
        files, closes = self.raw_snapshot()
        self.act()
        built = self.view("2026-01-02", "2026-01-06", "2026-01-06", "session_date")
        self.assertTrue(built["complete"], built["defects"])
        self.assertEqual([row["close"] for row in built["adjusted"]], ["100/1", "105/1", "100/1"])
        self.assertEqual(built["adjusted"][0]["volume"], "2000/1")
        self.assertEqual(built["adjusted"][1]["volume"], "2200/1")
        self.assertEqual(built["adjusted"][2]["volume"], "2400/1")
        self.assertEqual(self.raw_snapshot(), (files, closes))
        self.store.add_adjustment_action({
            "action_id": "bonus-1",
            "event_id": "syn1-bonus-2026-01-08",
            "symbol": "SYN1",
            "exchange": "NSE",
            "method": "bonus",
            "old_shares": 1,
            "bonus_shares": 1,
            "ex_date": "2026-01-08",
            "known_from": "2026-01-08",
            "known_at": "2026-01-08T09:15:00+05:30",
            "source": "fixture-bonus",
        })
        self.load([point("2026-01-07", close=102), point("2026-01-08", close=104)], "2026-01-07", "2026-01-08")
        # January 7 was not in the first fetch. A second fetch adds it.
        compounded = self.view("2026-01-02", "2026-01-08", "2026-01-08", "session_date")
        self.assertTrue(compounded["complete"], compounded["defects"])
        by_day = {row["session_date"]: row for row in compounded["adjusted"]}
        self.assertEqual(by_day["2026-01-02"]["close"], "50/1")
        self.assertEqual(by_day["2026-01-02"]["volume"], "4000/1")
        self.assertEqual(by_day["2026-01-06"]["price_factor"], "1/2")
        self.assertEqual(by_day["2026-01-08"]["price_factor"], "1/1")
        self.assertEqual([row["close"] for row in self.store.candles_for("SYN1", "1d") if row["session_date"] == "2026-01-02"], ["200"])

    def test_point_in_time_visibility_across_sessions(self):
        self.load([
            point("2026-01-02", close=200, volume=1000),
            point("2026-01-05", close=210, volume=1000),
            point("2026-01-06", close=100, volume=1000),
        ], "2026-01-02", "2026-01-06")
        self.act(known_from="2026-01-06", known_at="2026-01-06T14:30:00+05:30")
        train = self.view("2026-01-02", "2026-01-06", "2026-01-02", "session_date")
        validation = self.view("2026-01-02", "2026-01-06", "2026-01-05", "session_date")
        morning = self.view("2026-01-02", "2026-01-06", at(dt.date(2026, 1, 6), 11, 0), "session_date")
        afternoon = self.view("2026-01-02", "2026-01-06", at(dt.date(2026, 1, 6), 15, 0), "session_date")
        self.assertEqual(train["adjusted"][0]["close"], "200/1")
        self.assertEqual(validation["adjusted"][0]["close"], "200/1")
        self.assertEqual(validation["adjusted"][1]["close"], "210/1")
        self.assertEqual(morning["content_hash"], afternoon["content_hash"])
        self.assertEqual(morning["point_in_time"], "session_date")
        self.assertEqual([row["close"] for row in morning["adjusted"]], ["100/1", "105/1", "100/1"])
        early = self.view("2026-01-02", "2026-01-06", at(dt.date(2026, 1, 6), 11, 0), "timestamp")
        later = self.view("2026-01-02", "2026-01-06", at(dt.date(2026, 1, 6), 15, 0), "timestamp")
        closed = self.view("2026-01-02", "2026-01-06", at(dt.date(2026, 1, 6), 15, 30), "timestamp")
        self.assertTrue(early["complete"], early["defects"])
        self.assertEqual([row["close"] for row in early["adjusted"]], ["200/1", "210/1"])
        self.assertNotIn("2026-01-06", [row["session_date"] for row in early["adjusted"]])
        self.assertEqual([row["close"] for row in later["adjusted"]], ["100/1", "105/1"])
        self.assertEqual([row["session_date"] for row in closed["adjusted"]], ["2026-01-02", "2026-01-05", "2026-01-06"])
        self.assertEqual(closed["adjusted"][-1]["close"], "100/1")
        self.assertEqual(early["point_in_time"], "timestamp")

    def test_intraday_candle_is_included_only_after_it_ends(self):
        day = dt.date(2026, 1, 5)
        self.load(bars(day, interval="5m"), day, day, interval="5m")
        at_eleven = self.view(day, day, at(day, 11, 0), "timestamp", interval="5m")
        at_eleven_five = self.view(day, day, at(day, 11, 5), "timestamp", interval="5m")
        at_three = self.view(day, day, at(day, 15, 0), "timestamp", interval="5m")
        at_twenty_five = self.view(day, day, at(day, 15, 25), "timestamp", interval="5m")
        at_close = self.view(day, day, at(day, 15, 30), "timestamp", interval="5m")
        self.assertTrue(at_eleven["complete"], at_eleven["defects"])
        self.assertIn(at(day, 10, 55).isoformat(), at_eleven["eligible_timestamps"])
        self.assertNotIn(at(day, 11, 0).isoformat(), at_eleven["eligible_timestamps"])
        self.assertIn(at(day, 11, 0).isoformat(), at_eleven_five["eligible_timestamps"])
        self.assertIn(at(day, 14, 55).isoformat(), at_three["eligible_timestamps"])
        self.assertNotIn(at(day, 15, 0).isoformat(), at_three["eligible_timestamps"])
        self.assertIn(at(day, 15, 20).isoformat(), at_twenty_five["eligible_timestamps"])
        self.assertNotIn(at(day, 15, 25).isoformat(), at_twenty_five["eligible_timestamps"])
        self.assertIn(at(day, 15, 25).isoformat(), at_close["eligible_timestamps"])
        self.assertIsNotNone(at_close["adjusted"])

    def test_sixty_minute_bar_ends_at_the_session_close(self):
        day = dt.date(2026, 1, 5)
        self.load(bars(day, interval="60m"), day, day, interval="60m")
        before = self.view(day, day, at(day, 15, 15), "timestamp", interval="60m")
        after = self.view(day, day, at(day, 15, 30), "timestamp", interval="60m")
        self.assertIn(at(day, 14, 15).isoformat(), before["eligible_timestamps"])
        self.assertNotIn(at(day, 15, 15).isoformat(), before["eligible_timestamps"])
        self.assertIn(at(day, 15, 15).isoformat(), after["eligible_timestamps"])
        self.assertTrue(after["complete"], after["defects"])

    def test_daily_and_muhurat_candles_wait_for_the_session_close(self):
        day = dt.date(2026, 1, 6)
        self.load([point(day, close=100)], day, day)
        before = self.view(day, day, at(day, 15, 0), "timestamp")
        after = self.view(day, day, at(day, 15, 30), "timestamp")
        self.assertEqual(before["eligible_timestamps"], [])
        self.assertEqual(before["adjusted"], [])
        self.assertTrue(before["complete"], before["defects"])
        self.assertEqual(after["adjusted"][0]["close"], "100/1")
        muhurat = dt.date(2026, 11, 8)
        session = session_on(muhurat)
        self.load([point(muhurat, clock=session.open.strftime("%H:%M:%S"))], muhurat, muhurat)
        early = dt.datetime.combine(muhurat, session.close, IST) - dt.timedelta(minutes=1)
        done = dt.datetime.combine(muhurat, session.close, IST)
        hidden = self.view(muhurat, muhurat, early, "timestamp")
        shown = self.view(muhurat, muhurat, done, "timestamp")
        self.assertEqual(hidden["eligible_timestamps"], [])
        self.assertEqual(shown["adjusted"][0]["session_date"], muhurat.isoformat())
        first = opens(muhurat, "5m")[0]
        self.load(bars(muhurat, interval="5m", through=first), muhurat, muhurat, interval="5m")
        forming = self.view(muhurat, muhurat, first, "timestamp", interval="5m")
        formed = self.view(muhurat, muhurat, first + dt.timedelta(minutes=5), "timestamp", interval="5m")
        self.assertNotIn(first.isoformat(), forming["eligible_timestamps"])
        self.assertIn(first.isoformat(), formed["eligible_timestamps"])
        self.assertTrue(formed["complete"], formed["defects"])

    def test_missing_known_at_blocks_timestamp_mode_only(self):
        self.load([point("2026-01-05", close=210), point("2026-01-06", close=100)], "2026-01-05", "2026-01-06")
        self.act(known_from="2026-01-06", known_at=None, action_id="same-day")
        blocked = self.view("2026-01-05", "2026-01-06", at(dt.date(2026, 1, 6), 11, 0), "timestamp")
        self.assertFalse(blocked["complete"])
        self.assertIsNone(blocked["adjusted"])
        self.assertIn("known_at_required", [item["defect_type"] for item in blocked["defects"]])
        session = self.view("2026-01-05", "2026-01-06", "2026-01-06", "session_date")
        self.assertTrue(session["complete"], session["defects"])
        self.assertEqual(session["adjusted"][0]["close"], "105/1")
        self.act(
            action_id="later-notice",
            event_id="syn1-later",
            known_from="2026-01-08",
            known_at=None,
            ex_date="2026-01-08",
            source="later-source",
        )
        later = self.view("2026-01-05", "2026-01-06", at(dt.date(2026, 1, 6), 15, 30), "timestamp")
        self.assertFalse(later["complete"])
        self.assertIsNone(later["adjusted"])
        self.assertTrue(any(item["action_id"] == "later-notice" for item in later["defects"]))
        naive = self.view("2026-01-05", "2026-01-06", "2026-01-06T11:00:00", "timestamp")
        self.assertFalse(naive["complete"])
        self.assertIn("naive_as_of", [item["defect_type"] for item in naive["defects"]])

    def test_off_grid_timestamp_blocks_the_timestamp_view(self):
        self.load([point("2026-01-05", clock="09:16:00")], "2026-01-05", "2026-01-05", interval="5m")
        built = self.view("2026-01-05", "2026-01-05", at(dt.date(2026, 1, 5), 15, 30), "timestamp", interval="5m")
        self.assertFalse(built["complete"])
        self.assertIsNone(built["adjusted"])
        self.assertIn("off_grid_timestamp", [item["defect_type"] for item in built["defects"]])
        refused = self.view("2026-01-05", "2026-01-05", at(dt.date(2026, 1, 5), 15, 30), "timestamp", interval="2m")
        self.assertIn("unsupported_interval", [item["defect_type"] for item in refused["defects"]])

    def test_corrections_duplicates_and_distinct_events(self):
        self.load([
            point("2026-01-05", close=300, volume=1000),
            point("2026-01-06", close=200, volume=1000),
        ], "2026-01-05", "2026-01-06")
        self.act(action_id="original", known_from="2026-01-05", known_at="2026-01-05T16:00:00+05:30")
        self.act(
            action_id="copy",
            source="second-notice",
            known_from="2026-01-05",
            known_at="2026-01-05T16:10:00+05:30",
        )
        duplicated = self.view("2026-01-05", "2026-01-06", "2026-01-06", "session_date")
        self.assertTrue(duplicated["complete"], duplicated["defects"])
        self.assertEqual(duplicated["adjusted"][0]["close"], "150/1")
        self.assertEqual(duplicated["adjusted"][0]["applied_action_ids"], ["copy", "original"])
        self.act(
            action_id="correction",
            corrects_action_id="original",
            old_shares=2,
            new_shares=3,
            known_from="2026-01-07",
            known_at="2026-01-07T10:00:00+05:30",
            source="correction-notice",
        )
        before = self.view("2026-01-05", "2026-01-06", "2026-01-06", "session_date")
        # A second identical original is still the active record on Jan 6, so the
        # correction is hidden and the duplicate originals still scale once.
        self.assertEqual(before["adjusted"][0]["close"], "150/1")
        after = self.view("2026-01-05", "2026-01-06", "2026-01-07", "session_date")
        self.assertTrue(after["complete"], after["defects"])
        self.assertEqual(after["adjusted"][0]["close"], "200/1")
        self.assertIn("correction", after["adjusted"][0]["applied_action_ids"])
        self.assertNotIn("original", after["adjusted"][0]["applied_action_ids"])
        self.assertEqual(len(self.store.corporate_actions_as_of("SYN1", "NSE", "2026-01-07")), 3)
        self.assertIn("not-applied", self.store.corporate_actions_as_of("SYN1", "NSE", "2026-01-07")[0]["methodology_version"])

    def test_competing_corrections_and_ambiguous_identities_block_the_view(self):
        self.load([point("2026-01-05", close=200), point("2026-01-06", close=100)], "2026-01-05", "2026-01-06")
        self.act(action_id="original")
        self.act(
            action_id="correction-a",
            corrects_action_id="original",
            old_shares=2,
            new_shares=3,
            known_from="2026-01-07",
            known_at="2026-01-07T10:00:00+05:30",
            source="correction-a",
        )
        self.act(
            action_id="correction-b",
            corrects_action_id="original",
            old_shares=1,
            new_shares=4,
            known_from="2026-01-07",
            known_at="2026-01-07T11:00:00+05:30",
            source="correction-b",
        )
        held = self.view("2026-01-05", "2026-01-06", "2026-01-06", "session_date")
        self.assertEqual(held["adjusted"][0]["close"], "100/1")
        blocked = self.view("2026-01-05", "2026-01-06", "2026-01-07", "session_date")
        self.assertFalse(blocked["complete"])
        self.assertIsNone(blocked["adjusted"])
        self.assertIn("competing_corrections", [item["defect_type"] for item in blocked["defects"]])
        self.act(
            action_id="other-split",
            event_id="syn1-other-split",
            source="other-source",
            known_from="2026-01-06",
            known_at="2026-01-06T09:15:00+05:30",
        )
        ambiguous = self.view("2026-01-05", "2026-01-06", "2026-01-06", "session_date")
        self.assertFalse(ambiguous["complete"])
        self.assertIsNone(ambiguous["adjusted"])
        self.assertIn("ambiguous_event_identity", [item["defect_type"] for item in ambiguous["defects"]])
        self.act(
            action_id="same-day-bonus",
            event_id="syn1-bonus-same-day",
            method="bonus",
            old_shares=1,
            bonus_shares=1,
            source="bonus-notice",
            known_from="2026-01-06",
            known_at="2026-01-06T09:20:00+05:30",
        )
        # The ambiguous split pair still blocks, including when a genuine bonus shares the ex-date.
        still = self.view("2026-01-05", "2026-01-06", "2026-01-06", "session_date")
        self.assertIsNone(still["adjusted"])

    def test_split_and_bonus_on_one_ex_date_both_apply(self):
        self.load([point("2026-01-05", close=200, volume=1000), point("2026-01-06", close=50)], "2026-01-05", "2026-01-06")
        self.act(known_from="2026-01-06", known_at="2026-01-06T09:15:00+05:30")
        self.act(
            action_id="bonus",
            event_id="syn1-bonus-2026-01-06",
            method="bonus",
            old_shares=1,
            bonus_shares=1,
            known_from="2026-01-06",
            known_at="2026-01-06T09:20:00+05:30",
            source="bonus-notice",
        )
        built = self.view("2026-01-05", "2026-01-06", "2026-01-06", "session_date")
        self.assertTrue(built["complete"], built["defects"])
        self.assertEqual(built["adjusted"][0]["close"], "50/1")
        self.assertEqual(built["adjusted"][0]["volume"], "4000/1")
        self.assertEqual(built["adjusted"][0]["price_factor"], "1/4")
        self.assertEqual(built["adjusted"][1]["close"], "50/1")

    def test_unsupported_missing_and_mismatched_terms_block_without_changing_raw_prices(self):
        self.load([point("2026-01-05", close=200), point("2026-01-06", close=100)], "2026-01-05", "2026-01-06")
        closes = [row["close"] for row in self.store.candles_for("SYN1", "1d")]
        self.act(action_id="dividend", event_id="syn1-dividend", method="dividend", known_from="2026-01-06", known_at="2026-01-06T09:15:00+05:30")
        blocked = self.view("2026-01-05", "2026-01-06", "2026-01-06", "session_date")
        self.assertIsNone(blocked["adjusted"])
        self.assertIn("unsupported_corporate_action", [item["defect_type"] for item in blocked["defects"]])
        self.assertEqual([row["close"] for row in self.store.candles_for("SYN1", "1d")], closes)

    def test_missing_and_invalid_factors_are_not_inferred(self):
        self.load([point("2026-01-05"), point("2026-01-06")], "2026-01-05", "2026-01-06")
        self.act(action_id="bare", event_id="syn1-bare", old_shares=None, new_shares=None, known_from="2026-01-06", known_at="2026-01-06T09:15:00+05:30")
        missing = self.view("2026-01-05", "2026-01-06", "2026-01-06", "session_date")
        self.assertIn("adjustment_terms_missing", [item["defect_type"] for item in missing["defects"]])
        self.assertIsNone(missing["adjusted"])
        self.act(
            action_id="zero",
            event_id="syn1-zero",
            old_shares=0,
            new_shares=2,
            known_from="2026-01-06",
            known_at="2026-01-06T09:16:00+05:30",
            source="zero-notice",
        )
        invalid = self.view("2026-01-05", "2026-01-06", "2026-01-06", "session_date")
        self.assertIn("invalid_adjustment_factor", [item["defect_type"] for item in invalid["defects"]])
        self.act(
            action_id="mismatch",
            event_id="syn1-mismatch",
            old_shares=1,
            new_shares=2,
            price_factor="1/1",
            known_from="2026-01-06",
            known_at="2026-01-06T09:17:00+05:30",
            source="mismatch-notice",
        )
        mismatched = self.view("2026-01-05", "2026-01-06", "2026-01-06", "session_date")
        self.assertIn("factor_terms_mismatch", [item["defect_type"] for item in mismatched["defects"]])
        self.assertEqual(self.store.candles_for("SYN1", "1d")[0]["close"], "100")

    def test_hash_survives_rebuild_and_ignores_later_records(self):
        self.load([
            point("2026-01-05", close=210, volume=1000),
            point("2026-01-06", close=100, volume=1000),
        ], "2026-01-05", "2026-01-06")
        self.act(known_from="2026-01-06", known_at="2026-01-06T09:15:00+05:30")
        first = self.view("2026-01-05", "2026-01-06", "2026-01-06", "session_date")
        self.assertEqual(first["identity"]["methodology_version"], "corporate-actions-v1-split-bonus")
        self.assertEqual(first["identity"]["factor_policy"]["rounding"], "none")
        self.assertEqual(first["identity"]["factor_policy"]["arithmetic"], "rational")
        repeat = self.view("2026-01-05", "2026-01-06", "2026-01-06", "session_date")
        self.assertEqual(repeat["content_hash"], first["content_hash"])
        self.store.conn.execute("UPDATE candles SET close = '1' WHERE session_date = '2026-01-05'")
        rebuilt = self.view("2026-01-05", "2026-01-06", "2026-01-06", "session_date")
        self.assertEqual(rebuilt["content_hash"], first["content_hash"])
        self.assertEqual(rebuilt["adjusted"][0]["close"], "105/1")
        self.assertEqual(self.store.candles_for("SYN1", "1d")[0]["close"], "210")
        stamped_before = self.view("2026-01-05", "2026-01-06", at(dt.date(2026, 1, 6), 15, 30), "timestamp")
        self.act(
            action_id="future",
            event_id="syn1-future",
            ex_date="2026-02-02",
            known_from="2026-02-02",
            known_at="2026-02-02T10:00:00+05:30",
            source="future-notice",
        )
        self.load([point("2026-02-02", close=140)], "2026-02-02", "2026-02-02")
        isolated = self.view("2026-01-05", "2026-01-06", "2026-01-06", "session_date")
        stamped = self.view("2026-01-05", "2026-01-06", at(dt.date(2026, 1, 6), 15, 30), "timestamp")
        stamped_again = self.view("2026-01-05", "2026-01-06", at(dt.date(2026, 1, 6), 15, 30), "timestamp")
        self.assertEqual(isolated["content_hash"], first["content_hash"])
        self.assertEqual(stamped["content_hash"], stamped_before["content_hash"])
        self.assertEqual(stamped_again["content_hash"], stamped["content_hash"])
        self.assertNotIn("future", [row["action_id"] for row in stamped["identity"]["actions"]])
        self.assertNotIn("future", [row["action_id"] for row in stamped["identity"]["corporate_action_records"]])

    def test_warning_threshold_changes_the_hash_when_warnings_do_not(self):
        self.load([
            point("2026-01-05", close=100, volume=1000),
            point("2026-01-06", close=100, volume=1000),
        ], "2026-01-05", "2026-01-06")
        base = self.view("2026-01-05", "2026-01-06", "2026-01-06", "session_date")
        shifted = self.view(
            "2026-01-05", "2026-01-06", "2026-01-06", "session_date",
            warning_rules={"discontinuity_pct": "50"},
        )
        self.assertEqual(base["warnings"], shifted["warnings"])
        self.assertEqual(base["identity"]["quality_rules"]["zero_volume_run"], 3)
        self.assertEqual(base["identity"]["quality_rules"]["discontinuity_pct"], "20")
        self.assertEqual(shifted["identity"]["quality_rules"]["discontinuity_pct"], "50")
        self.assertNotEqual(shifted["content_hash"], base["content_hash"])

    def test_malformed_point_blocks_the_adjusted_view(self):
        self.put_points([
            point("2026-01-05", close=100),
            {"ts_original": "not-a-timestamp", "open": 1, "high": 1, "low": 1, "close": 1, "volume": 1},
        ], "2026-01-05", "2026-01-05")
        built = self.view("2026-01-05", "2026-01-05", "2026-01-05", "session_date")
        self.assertFalse(built["complete"])
        self.assertIsNone(built["adjusted"])
        self.assertIn("malformed_timestamp", [item["defect_type"] for item in built["defects"]])
        self.assertEqual(self.store.candles_for("SYN1", "1d")[0]["close"], "100")
        self.put_points(
            [{"ts_original": "also-not-a-timestamp", "open": 1, "high": 1, "low": 1, "close": 1, "volume": 1}],
            "2026-02-02", "2026-02-02", retrieved_at="2026-02-02T16:00:00+05:30",
        )
        isolated = self.view("2026-01-05", "2026-01-05", "2026-01-05", "session_date")
        self.assertEqual(isolated["content_hash"], built["content_hash"])

    def test_rejected_action_terms_are_in_the_hash(self):
        left = self._competing_hash("4")
        right = self._competing_hash("5")
        self.assertIsNone(left["adjusted"])
        self.assertIsNone(right["adjusted"])
        self.assertIn("competing_corrections", [item["defect_type"] for item in left["defects"]])
        self.assertNotEqual(left["content_hash"], right["content_hash"])
        left_terms = {
            row["action_id"]: row["terms"] for row in left["identity"]["corporate_action_records"]
        }
        right_terms = {
            row["action_id"]: row["terms"] for row in right["identity"]["corporate_action_records"]
        }
        self.assertEqual(left_terms["correction-b"]["new_shares"], "4")
        self.assertEqual(right_terms["correction-b"]["new_shares"], "5")
        missing = self._invalid_terms_hash(None, None)
        zero = self._invalid_terms_hash(0, 2)
        self.assertIsNone(missing["adjusted"])
        self.assertIsNone(zero["adjusted"])
        self.assertEqual(missing["identity"]["corporate_action_records"][0]["terms"], {})
        self.assertEqual(zero["identity"]["corporate_action_records"][0]["terms"]["old_shares"], "0")
        self.assertNotEqual(missing["content_hash"], zero["content_hash"])
        self.assertIn("adjustment_terms_missing", [item["defect_type"] for item in missing["defects"]])
        self.assertIn("invalid_adjustment_factor", [item["defect_type"] for item in zero["defects"]])

    def test_ineligible_price_basis_does_not_change_the_hash(self):
        day = dt.date(2026, 1, 5)
        self.load(bars(day, interval="5m", through=at(day, 10, 55)), day, day, interval="5m")
        before = self.view(day, day, at(day, 11, 0), "timestamp", interval="5m")
        self.put_points(
            [point(day, close=111, clock="11:00:00")], day, day, interval="5m",
            price_basis="alternate_unadjusted", retrieved_at="2026-01-07T18:00:00+05:30",
        )
        after = self.view(day, day, at(day, 11, 0), "timestamp", interval="5m")
        self.assertEqual(after["content_hash"], before["content_hash"])
        self.assertEqual(after["identity"]["price_basis"], ["synthetic_unadjusted"])
        self.assertNotIn(at(day, 11, 0).isoformat(), after["eligible_timestamps"])

    def test_conflict_records_change_only_the_snapshot_they_belong_to(self):
        self.load([point("2026-01-05", close=100)], "2026-01-05", "2026-01-05")
        clean = self.view("2026-01-05", "2026-01-05", "2026-01-05", "session_date")
        self.put_points(
            [point("2026-01-05", close=130)], "2026-01-05", "2026-01-05",
            retrieved_at="2026-01-07T18:00:00+05:30",
        )
        conflicted = self.view("2026-01-05", "2026-01-05", "2026-01-05", "session_date")
        self.assertNotEqual(conflicted["content_hash"], clean["content_hash"])
        self.assertIsNone(conflicted["adjusted"])
        self.assertEqual(len(conflicted["identity"]["conflicts"]), 1)
        self.assertEqual(conflicted["identity"]["conflicts"][0]["session_date"], "2026-01-05")
        self.assertEqual(conflicted["identity"]["conflicts"][0]["resolution"], "unresolved")
        self.put_points(
            [point("2026-02-02", close=100)], "2026-02-02", "2026-02-02",
            retrieved_at="2026-02-02T16:00:00+05:30",
        )
        self.put_points(
            [point("2026-02-02", close=140)], "2026-02-02", "2026-02-02",
            retrieved_at="2026-02-02T17:00:00+05:30",
        )
        isolated = self.view("2026-01-05", "2026-01-05", "2026-01-05", "session_date")
        self.assertEqual(isolated["content_hash"], conflicted["content_hash"])
        self.assertEqual(
            [row["session_date"] for row in isolated["identity"]["conflicts"]],
            ["2026-01-05"],
        )

    def test_invalid_known_at_blocks_timestamp_mode(self):
        self.load([point("2026-01-05", close=200), point("2026-01-06", close=100)], "2026-01-05", "2026-01-06")
        self.act(action_id="naive-clock", known_at="2026-01-05T16:00:00")
        naive = self.view("2026-01-05", "2026-01-06", at(dt.date(2026, 1, 6), 15, 30), "timestamp")
        self.assertFalse(naive["complete"])
        self.assertIsNone(naive["adjusted"])
        self.assertIn("known_at_invalid", [item["defect_type"] for item in naive["defects"]])
        session = self.view("2026-01-05", "2026-01-06", "2026-01-06", "session_date")
        self.assertTrue(session["complete"], session["defects"])
        self.assertEqual(session["adjusted"][0]["close"], "100/1")
        self.act(action_id="unparsed-clock", known_at="not-a-timestamp", source="unparsed-notice")
        self.act(action_id="invalid-clock", known_at="2026-01-05T25:00:00+05:30", source="invalid-notice")
        blocked = self.view("2026-01-05", "2026-01-06", at(dt.date(2026, 1, 6), 15, 30), "timestamp")
        invalid = [
            item["action_id"] for item in blocked["defects"] if item["defect_type"] == "known_at_invalid"
        ]
        self.assertEqual(sorted(invalid), ["invalid-clock", "naive-clock", "unparsed-clock"])
        self.assertIsNone(blocked["adjusted"])

    def test_timestamp_correction_waits_for_known_at(self):
        self.load([
            point("2026-01-05", close=300, volume=1000),
            point("2026-01-06", close=200, volume=1000),
        ], "2026-01-05", "2026-01-06")
        self.act(action_id="original", known_from="2026-01-05", known_at="2026-01-05T16:00:00+05:30")
        self.act(
            action_id="correction",
            corrects_action_id="original",
            old_shares=2,
            new_shares=3,
            known_from="2026-01-07",
            known_at="2026-01-07T10:00:00+05:30",
            source="correction-notice",
        )
        before = self.view("2026-01-05", "2026-01-06", at(dt.date(2026, 1, 7), 9, 59), "timestamp")
        after = self.view("2026-01-05", "2026-01-06", at(dt.date(2026, 1, 7), 10, 0), "timestamp")
        self.assertTrue(before["complete"], before["defects"])
        self.assertTrue(after["complete"], after["defects"])
        self.assertEqual(before["adjusted"][0]["close"], "150/1")
        self.assertEqual(before["adjusted"][0]["applied_action_ids"], ["original"])
        self.assertEqual(after["adjusted"][0]["close"], "200/1")
        self.assertEqual(after["adjusted"][0]["applied_action_ids"], ["correction"])
        self.assertNotIn("correction", [row["action_id"] for row in before["identity"]["corporate_action_records"]])
        self.assertIn("correction", [row["action_id"] for row in after["identity"]["corporate_action_records"]])

    def test_lookback_is_adjusted_and_rebuilt(self):
        self.load([
            point("2026-01-02", close=200, volume=1000),
            point("2026-01-05", close=210, volume=1000),
            point("2026-01-06", close=100, volume=1000),
        ], "2026-01-02", "2026-01-06")
        self.act(known_from="2026-01-06", known_at="2026-01-06T09:15:00+05:30")
        first = self.view("2026-01-05", "2026-01-06", "2026-01-06", "session_date", lookback="2026-01-02")
        self.assertEqual(first["identity"]["lookback_start"], "2026-01-02")
        self.assertEqual([row["session_date"] for row in first["lookback_adjusted"]], ["2026-01-02"])
        self.assertEqual(first["lookback_adjusted"][0]["close"], "100/1")
        self.assertEqual([row["session_date"] for row in first["adjusted"]], ["2026-01-05", "2026-01-06"])
        self.assertEqual(first["adjusted"][0]["close"], "105/1")
        self.store.conn.execute("UPDATE candles SET close = '1' WHERE session_date = '2026-01-02'")
        rebuilt = self.view("2026-01-05", "2026-01-06", "2026-01-06", "session_date", lookback="2026-01-02")
        self.assertEqual(rebuilt["content_hash"], first["content_hash"])
        self.assertEqual(rebuilt["lookback_adjusted"][0]["close"], "100/1")
        self.assertEqual(self.store.candles_for("SYN1", "1d")[0]["close"], "200")

    def _competing_hash(self, other_new_shares):
        root = tempfile.mkdtemp()
        store = HistoryStore(root)
        try:
            self._seed_competing(store, other_new_shares)
            return store.build_adjusted_dataset(
                "adjusted", "SYN1", "NSE", "1d", "2026-01-05", "2026-01-06", "2026-01-07", "session_date",
            )
        finally:
            store.close()
            shutil.rmtree(root)

    def _seed_competing(self, store, other_new_shares):
        provider = SyntheticProvider(points=[
            point("2026-01-05", close=200),
            point("2026-01-06", close=100),
        ])
        store.put(provider.fetch(FetchRequest("SYN1", "NSE", "1d", "2026-01-05", "2026-01-06")))
        store.add_adjustment_action(self._split("original", None, "1", "2", "2026-01-05", "2026-01-05T16:00:00+05:30", "fixture-notice"))
        store.add_adjustment_action(self._split("correction-a", "original", "2", "3", "2026-01-07", "2026-01-07T10:00:00+05:30", "correction-a"))
        store.add_adjustment_action(self._split("correction-b", "original", "1", other_new_shares, "2026-01-07", "2026-01-07T11:00:00+05:30", "correction-b"))

    def _invalid_terms_hash(self, old_shares, new_shares):
        root = tempfile.mkdtemp()
        store = HistoryStore(root)
        try:
            provider = SyntheticProvider(points=[point("2026-01-05"), point("2026-01-06")])
            store.put(provider.fetch(FetchRequest("SYN1", "NSE", "1d", "2026-01-05", "2026-01-06")))
            store.add_adjustment_action({
                "action_id": "bare",
                "event_id": "syn1-bare",
                "symbol": "SYN1",
                "exchange": "NSE",
                "method": "split",
                "old_shares": old_shares,
                "new_shares": new_shares,
                "ex_date": "2026-01-06",
                "known_from": "2026-01-06",
                "known_at": "2026-01-06T09:15:00+05:30",
                "source": "bare-notice",
            })
            return store.build_adjusted_dataset(
                "adjusted", "SYN1", "NSE", "1d", "2026-01-05", "2026-01-06", "2026-01-06", "session_date",
            )
        finally:
            store.close()
            shutil.rmtree(root)

    def _split(self, action_id, corrects, old_shares, new_shares, known_from, known_at, source):
        return {
            "action_id": action_id,
            "event_id": "syn1-split-2026-01-06",
            "symbol": "SYN1",
            "exchange": "NSE",
            "method": "split",
            "old_shares": old_shares,
            "new_shares": new_shares,
            "ex_date": "2026-01-06",
            "known_from": known_from,
            "known_at": known_at,
            "source": source,
            "corrects_action_id": corrects,
        }


if __name__ == "__main__":
    unittest.main()
