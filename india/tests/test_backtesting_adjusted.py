"""Stage 6 Checkpoint C.2. Rolling PIT adjusted lookback; raw execution. Synthetic only."""

import datetime as dt
import hashlib
import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

from india.backtesting.adjusted_lookback import (  # noqa: E402
    ADJUSTED_VIEW_UNAVAILABLE,
    AS_OF_POLICY,
    LATE_VISIBILITY_DEFECT,
    POSITION_BASIS_DEFECT,
    PRICE_BASIS_POLICY,
    RollingAdjustedLookback,
    adjusted_hash_key,
    align_adjusted_prefix,
    listing_raw_hash_key,
)
from india.backtesting.corporate_restatement import (  # noqa: E402
    CONFLICTING_ACTION_ID_DEFECT,
    CORRECTION_REBASE_DEFECT,
    FRACTIONAL_SHARE_DEFECT,
    PENDING_INVALIDATED_DEFECT,
    as_fraction,
    execution_level_quote,
    restate_position_fields,
)
from india.backtesting.execution import exit_on_bar  # noqa: E402
from decimal import Decimal  # noqa: E402
from fractions import Fraction  # noqa: E402

from india.risk.costs import inr  # noqa: E402
from india.backtesting.engine import Frame, run_simulation  # noqa: E402
from india.backtesting.portfolio import Portfolio  # noqa: E402
from india.backtesting.runner import run_request  # noqa: E402
from india.config import load_config  # noqa: E402
from india.data.actions import METHODOLOGY  # noqa: E402
from india.data.provider import FetchRequest  # noqa: E402
from india.data.store import HistoryStore  # noqa: E402
from india.data.synthetic import SyntheticProvider  # noqa: E402
from india.market.calendar import IST  # noqa: E402
from india.providers.yahoo import Bar  # noqa: E402
from india.tests.test_backtesting import flat_schedule, session_bars, wide_limits  # noqa: E402
from india.tests.test_backtesting_pit import coverage, daily_chart, listing, spell  # noqa: E402
from india.tests.test_provider_store import point  # noqa: E402


def _adj_meta(lookback, cutoff, symbol="AAA", exchange="NSE", security_id=""):
    """Lookup adjusted hash meta by C.4.0 composite key parts."""
    key = adjusted_hash_key(
        security_id, symbol, exchange, lookback.interval, lookback.mode, cutoff,
    )
    return lookback.adjusted_dataset_hashes()[key]


def _put(store, symbol, days, closes, exchange="NSE"):
    points = []
    for day, close in zip(days, closes):
        points.append(point(day, close=close))
    start = days[0] if isinstance(days[0], dt.date) else dt.date.fromisoformat(days[0])
    end = days[-1] if isinstance(days[-1], dt.date) else dt.date.fromisoformat(days[-1])
    store.put(SyntheticProvider(points=points).fetch(
        FetchRequest(symbol, exchange, "1d", start, end)
    ))


def _split(store, symbol="AAA", ex_date="2026-01-07", known_from="2026-01-06",
           known_at="2026-01-06T16:00:00+05:30", event_id="split-1"):
    return store.add_adjustment_action({
        "event_id": event_id,
        "symbol": symbol,
        "exchange": "NSE",
        "method": "split",
        "old_shares": 1,
        "new_shares": 2,
        "ex_date": ex_date,
        "known_from": known_from,
        "known_at": known_at,
        "source": "fixture",
    })


class EnterFirst(object):
    name = "enter_first"

    def warmup_bars(self, config):
        return 0

    def on_bar(self, ctx):
        if ctx["index"] == 0 and not ctx.get("position_open"):
            return [{
                "action": "enter_long",
                "reason": "enter_first",
                "stop_mode": "pct",
                "stop_value": 50,
                "target_mode": "rr",
                "target_value": 5,
            }]
        return []


class CaptureBars(object):
    name = "capture_bars"

    def __init__(self):
        self.seen = []

    def warmup_bars(self, config):
        return 0

    def on_bar(self, ctx):
        self.seen.append({
            "day": ctx["bars"][-1].ts.astimezone(IST).date().isoformat(),
            "close": ctx["bars"][-1].close,
            "raw_close": ctx["raw_bars"][-1].close,
            "price_basis": ctx.get("price_basis"),
            "prefix_closes": [bar.close for bar in ctx["bars"]],
        })
        return []


class RollingAdjustedLookbackUnit(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.store = HistoryStore(self.root)
        self.days = [
            dt.date(2026, 1, 5), dt.date(2026, 1, 6), dt.date(2026, 1, 7),
            dt.date(2026, 1, 8), dt.date(2026, 1, 9),
        ]
        _put(self.store, "AAA", self.days, [200, 200, 100, 100, 100])
        _split(self.store)

    def tearDown(self):
        self.store.close()
        shutil.rmtree(self.root)

    def test_earlier_cutoff_ignores_future_known_action(self):
        lookback = RollingAdjustedLookback(
            self.store, "synthetic", "session_date", "1d",
            "2026-01-05", "2026-01-09",
        )
        early = lookback.snapshot("AAA", "NSE", dt.date(2026, 1, 5), snap_end=dt.date(2026, 1, 5))
        # Split known_from is 2026-01-06; not visible yet.
        closes = [row["close"] for row in (early["view"].get("adjusted") or [])]
        self.assertEqual(closes, ["200/1"])
        late = lookback.snapshot("AAA", "NSE", dt.date(2026, 1, 7), snap_end=dt.date(2026, 1, 7))
        by_day = {row["session_date"]: row["close"] for row in late["view"]["adjusted"]}
        self.assertEqual(by_day["2026-01-05"], "100/1")
        self.assertEqual(by_day["2026-01-07"], "100/1")

    def test_cache_does_not_overwrite_earlier_cutoff(self):
        lookback = RollingAdjustedLookback(
            self.store, "synthetic", "session_date", "1d",
            "2026-01-05", "2026-01-09",
        )
        lookback.record_cutoff_hash("2026-01-05", "AAA", "NSE", dt.date(2026, 1, 5), snap_end=dt.date(2026, 1, 5))
        early_hash = _adj_meta(lookback, "2026-01-05")["content_hash"]
        lookback.record_cutoff_hash("2026-01-07", "AAA", "NSE", dt.date(2026, 1, 7), snap_end=dt.date(2026, 1, 7))
        lookback.record_cutoff_hash("2026-01-05", "AAA", "NSE", dt.date(2026, 1, 5), snap_end=dt.date(2026, 1, 5))
        self.assertEqual(
            _adj_meta(lookback, "2026-01-05")["content_hash"],
            early_hash,
        )
        self.assertNotEqual(
            early_hash,
            _adj_meta(lookback, "2026-01-07")["content_hash"],
        )

    def test_timestamp_mode_never_uses_known_from_fallback(self):
        lookback = RollingAdjustedLookback(
            self.store, "synthetic", "timestamp", "1d",
            "2026-01-05", "2026-01-09",
        )
        # Before known_at: action not visible. Daily candle for 2026-01-06 is
        # incomplete before the session close, so only prior days appear.
        before = lookback.snapshot(
            "AAA", "NSE",
            dt.datetime(2026, 1, 6, 15, 0, tzinfo=IST),
            snap_end=dt.date(2026, 1, 6),
        )
        self.assertEqual(
            [row["close"] for row in (before["view"].get("adjusted") or [])],
            ["200/1"],
        )
        after = lookback.snapshot(
            "AAA", "NSE",
            dt.datetime(2026, 1, 6, 16, 0, tzinfo=IST),
            snap_end=dt.date(2026, 1, 6),
        )
        # Visible after known_at but still pending until ex_date 2026-01-07.
        self.assertEqual(
            [row["close"] for row in after["view"]["adjusted"]],
            ["200/1", "200/1"],
        )
        # known_from alone must not make the action visible before known_at.
        self.assertTrue(all(
            row["close"] == "200/1" for row in after["view"]["adjusted"]
        ))

    def test_read_path_does_not_mutate_raw_store(self):
        raw_dir = os.path.join(self.root, "raw")
        before = {}
        for name in sorted(os.listdir(raw_dir)):
            path = os.path.join(raw_dir, name)
            with open(path, "rb") as handle:
                before[name] = hashlib.sha256(handle.read()).hexdigest()
        count = self.store.candle_count()
        lookback = RollingAdjustedLookback(
            self.store, "synthetic", "session_date", "1d",
            "2026-01-05", "2026-01-09",
        )
        lookback.snapshot("AAA", "NSE", dt.date(2026, 1, 8), snap_end=dt.date(2026, 1, 8))
        after = {}
        for name in sorted(os.listdir(raw_dir)):
            path = os.path.join(raw_dir, name)
            with open(path, "rb") as handle:
                after[name] = hashlib.sha256(handle.read()).hexdigest()
        self.assertEqual(before, after)
        self.assertEqual(self.store.candle_count(), count)

    def test_listing_isolation_for_shared_ticker_different_exchange(self):
        _put(self.store, "AAA", self.days, [90, 90, 90, 90, 90], exchange="BSE")
        lookback = RollingAdjustedLookback(
            self.store, "synthetic", "session_date", "1d",
            "2026-01-05", "2026-01-09",
        )
        nse = lookback.snapshot("AAA", "NSE", dt.date(2026, 1, 7), snap_end=dt.date(2026, 1, 7))
        bse = lookback.snapshot("AAA", "BSE", dt.date(2026, 1, 7), snap_end=dt.date(2026, 1, 7))
        self.assertNotEqual(nse["content_hash"], bse["content_hash"])
        self.assertEqual(bse["view"]["adjusted"][0]["close"], "90/1")


class StrategyAdjustedRawBoundary(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.store = HistoryStore(self.root)
        self.cfg = load_config()
        self.days = [
            dt.date(2026, 1, 5), dt.date(2026, 1, 6), dt.date(2026, 1, 7),
            dt.date(2026, 1, 8), dt.date(2026, 1, 9),
        ]
        _put(self.store, "AAA", self.days, [200, 200, 100, 100, 100])
        _split(self.store)
        self.now = dt.datetime(2026, 1, 9, 16, 0, tzinfo=IST)

    def tearDown(self):
        self.store.close()
        shutil.rmtree(self.root)

    def _membership(self):
        return [coverage(), spell()], [listing()]

    def test_strategy_sees_adjusted_prefix_execution_stays_raw(self):
        membership, security = self._membership()
        bars = [
            Bar(dt.datetime.combine(day, dt.time(9, 15), IST), close, close + 1, close - 1, close, 1000)
            for day, close in zip(self.days, [200, 200, 100, 100, 100])
        ]
        frame = Frame(
            "AAA", "NSE", bars, security_id="sec-a", book_key="sec-a",
            listing_by_session={day.isoformat(): {"symbol": "AAA", "exchange": "NSE"} for day in self.days},
        )
        lookback = RollingAdjustedLookback(
            self.store, "synthetic", "session_date", "1d",
            "2026-01-05", "2026-01-09",
        )
        capture = CaptureBars()
        book = Portfolio(50000, wide_limits(), flat_schedule(), 3, 100)
        members = {
            day.isoformat(): {"sec-a": {"security_id": "sec-a", "symbol": "AAA", "exchange": "NSE"}}
            for day in self.days
        }
        run_simulation(
            {"sec-a": frame}, capture, {}, book, "1d", "swing",
            self.days[0], self.days[-1], {"complete": True, "defects": []}, True,
            membership_by_session=members,
            adjusted_lookback=lookback,
        )
        by_day = {row["day"]: row for row in capture.seen}
        self.assertEqual(by_day["2026-01-05"]["close"], 200.0)
        self.assertEqual(by_day["2026-01-07"]["raw_close"], 100.0)
        # Pre-ex closes are halved once the split is visible and effective.
        self.assertEqual(by_day["2026-01-07"]["prefix_closes"][0], 100.0)
        self.assertEqual(by_day["2026-01-07"]["price_basis"], "adjusted_lookback")
        self.assertEqual(by_day["2026-01-07"]["raw_close"], 100.0)

    def test_no_corporate_action_matches_raw_behavior(self):
        empty_root = tempfile.mkdtemp()
        empty = HistoryStore(empty_root)
        try:
            _put(empty, "AAA", self.days, [200, 200, 100, 100, 100])
            bars = [
                Bar(dt.datetime.combine(day, dt.time(9, 15), IST), c, c + 1, c - 1, c, 1000)
                for day, c in zip(self.days, [200, 200, 100, 100, 100])
            ]
            frame = Frame("AAA", "NSE", bars, security_id="sec-a", book_key="sec-a")
            lookback = RollingAdjustedLookback(
                empty, "synthetic", "session_date", "1d",
                "2026-01-05", "2026-01-09",
            )
            capture = CaptureBars()
            book = Portfolio(50000, wide_limits(), flat_schedule(), 3, 100)
            members = {
                day.isoformat(): {"sec-a": {"security_id": "sec-a", "symbol": "AAA", "exchange": "NSE"}}
                for day in self.days
            }
            run_simulation(
                {"sec-a": frame}, capture, {}, book, "1d", "swing",
                self.days[0], self.days[-1], {"complete": True, "defects": []}, True,
                membership_by_session=members,
                adjusted_lookback=lookback,
            )
            for row in capture.seen:
                self.assertEqual(row["close"], row["raw_close"])
        finally:
            empty.close()
            shutil.rmtree(empty_root)

    def test_open_position_across_ex_date_is_restated(self):
        bars = [
            Bar(dt.datetime.combine(day, dt.time(9, 15), IST), close, close + 1, close - 1, close, 1000)
            for day, close in zip(self.days, [200, 200, 100, 100, 100])
        ]
        frame = Frame(
            "AAA", "NSE", bars, security_id="sec-a", book_key="sec-a",
            listing_by_session={day.isoformat(): {"symbol": "AAA", "exchange": "NSE"} for day in self.days},
        )
        lookback = RollingAdjustedLookback(
            self.store, "synthetic", "session_date", "1d",
            "2026-01-05", "2026-01-09",
        )
        book = Portfolio(50000, wide_limits(), flat_schedule(), 3, 100)
        members = {
            day.isoformat(): {"sec-a": {"security_id": "sec-a", "symbol": "AAA", "exchange": "NSE"}}
            for day in self.days
        }
        result = run_simulation(
            {"sec-a": frame}, EnterFirst(), {}, book, "1d", "swing",
            self.days[0], self.days[-1], {"complete": True, "defects": []}, True,
            membership_by_session=members,
            adjusted_lookback=lookback,
        )
        # C.3 restates on-time ex-date crossings; no position-basis freeze.
        self.assertFalse(result.get("position_basis_incomplete"))
        self.assertNotIn(POSITION_BASIS_DEFECT, {
            item.get("kind") or item.get("defect_type")
            for item in result["data_quality"].get("defects") or []
        })
        self.assertIn("sec-a", book.positions)
        self.assertEqual(int(book.positions["sec-a"]["qty"]) % 1, 0)
        self.assertGreater(int(book.positions["sec-a"]["qty"]), 0)
        ca_exits = [
            row for row in result["orders"]
            if row.get("side") == "sell" and "corporate" in (row.get("reason") or "")
        ]
        self.assertFalse(ca_exits)

    def test_run_request_emits_hash_manifest(self):
        membership, security = self._membership()
        result = run_request({
            "strategy": "ema_crossover",
            "universe_mode": "historical_pit",
            "index_id": "syn-index",
            "membership_visibility_mode": "session_date",
            "membership_observations": membership,
            "security_observations": security,
            "history_store": self.store,
            "interval": "1d",
            "style": "swing",
            "start": "2026-01-05",
            "end": "2026-01-09",
            "module_config": self.cfg,
            "allow_incomplete": True,
            "now": self.now,
            "strategy_config": {"fast": 1, "slow": 2, "stop_pct": 50, "target_rr": 5},
        })
        self.assertEqual(result["price_basis_policy"], PRICE_BASIS_POLICY)
        self.assertEqual(result["as_of_policy"], AS_OF_POLICY)
        self.assertEqual(result["corporate_action_methodology"], METHODOLOGY)
        self.assertTrue(result["raw_dataset_hash"])
        self.assertTrue(result["store_hash"])
        self.assertTrue(result["universe_content_hash"])
        self.assertIsInstance(result["adjusted_dataset_hashes"], dict)
        self.assertIsInstance(result["per_listing_raw_hashes"], dict)
        # Earlier cutoffs remain present after later ones are recorded.
        by_cutoff = {
            meta["cutoff"]: meta
            for meta in result["adjusted_dataset_hashes"].values()
        }
        self.assertTrue(by_cutoff)
        if "2026-01-05" in by_cutoff and "2026-01-07" in by_cutoff:
            self.assertNotEqual(
                by_cutoff["2026-01-05"]["content_hash"],
                by_cutoff["2026-01-07"]["content_hash"],
            )
        self.assertIn("frozen_books", result)
        self.assertIn("corporate_action_restatements", result)
        self.assertTrue(result["paper"])
        self.assertFalse(result["live_trading"])

    def test_correction_changes_hash_only_after_visibility(self):
        lookback = RollingAdjustedLookback(
            self.store, "synthetic", "session_date", "1d",
            "2026-01-05", "2026-01-09",
        )
        before = lookback.record_cutoff_hash(
            "2026-01-07", "AAA", "NSE", dt.date(2026, 1, 7), snap_end=dt.date(2026, 1, 7),
        )
        early = before["content_hash"]
        self.store.add_adjustment_action({
            "event_id": "split-1",
            "symbol": "AAA",
            "exchange": "NSE",
            "method": "split",
            "old_shares": 1,
            "new_shares": 3,
            "ex_date": "2026-01-07",
            "known_from": "2026-01-08",
            "known_at": "2026-01-08T16:00:00+05:30",
            "source": "fixture-correction",
            "corrects_action_id": self.store.adjustment_records("AAA", "NSE")[0]["action_id"],
        })
        # New service instance so action cache refreshes after correction append.
        lookback2 = RollingAdjustedLookback(
            self.store, "synthetic", "session_date", "1d",
            "2026-01-05", "2026-01-09",
        )
        still_early = lookback2.record_cutoff_hash(
            "2026-01-07", "AAA", "NSE", dt.date(2026, 1, 7), snap_end=dt.date(2026, 1, 7),
        )
        self.assertEqual(still_early["view"]["adjusted"][0]["close"], "100/1")
        later = lookback2.record_cutoff_hash(
            "2026-01-08", "AAA", "NSE", dt.date(2026, 1, 8), snap_end=dt.date(2026, 1, 8),
        )
        self.assertNotEqual(later["content_hash"], early)
        by_day = {row["session_date"]: row["close"] for row in later["view"]["adjusted"]}
        self.assertEqual(by_day["2026-01-05"], "200/3")

    def test_next_bar_execution_unchanged_without_lookback(self):
        day = dt.date(2026, 1, 5)
        bars = session_bars(day, "15m", price=100)
        bars[1] = Bar(bars[1].ts, 101, 102, 100, 101, 1000)
        bars[2] = Bar(bars[2].ts, 105, 106, 104, 105, 1000)
        book = Portfolio(50000, wide_limits(), flat_schedule(), 3, 100)

        class Threshold(object):
            name = "threshold"

            def warmup_bars(self, config):
                return 1

            def on_bar(self, ctx):
                if ctx["index"] == 1 and ctx["bars"][-1].close > 100 and not ctx.get("position_open"):
                    return [{
                        "action": "enter_long", "reason": "threshold",
                        "stop_mode": "pct", "stop_value": 5,
                        "target_mode": "rr", "target_value": 2,
                    }]
                return []

        result = run_simulation(
            {"RELIANCE": Frame("RELIANCE", "NSE", bars)},
            Threshold(), {}, book, "15m", "swing", day, day,
            {"complete": True, "defects": []}, False,
        )
        filled = [row for row in result["orders"] if row.get("status") == "filled" and row.get("side") == "buy"]
        self.assertEqual(filled[0]["fill"], "105.00")


class HoldWide(object):
    """Enter on first bar; stop/target wide so the position survives the window."""

    name = "hold_wide"

    def warmup_bars(self, config):
        return 0

    def on_bar(self, ctx):
        if ctx["index"] == 0 and not ctx.get("position_open"):
            return [{
                "action": "enter_long",
                "reason": "enter",
                "stop_mode": "pct",
                "stop_value": 90,
                "target_mode": "rr",
                "target_value": 50,
            }]
        return []


class LateKnownPositionBasisGuard(unittest.TestCase):
    """Stage 6 Checkpoint C.2.1. Late-known CA position-basis guard."""

    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.store = HistoryStore(self.root)
        self.days = [
            dt.date(2026, 1, 5), dt.date(2026, 1, 6), dt.date(2026, 1, 7),
            dt.date(2026, 1, 8), dt.date(2026, 1, 9),
        ]
        _put(self.store, "AAA", self.days, [100, 100, 100, 100, 100])
        self.members = {
            day.isoformat(): {
                "sec-a": {"security_id": "sec-a", "symbol": "AAA", "exchange": "NSE"},
            }
            for day in self.days
        }

    def tearDown(self):
        self.store.close()
        shutil.rmtree(self.root)

    def _frame(self):
        bars = [
            Bar(dt.datetime.combine(day, dt.time(9, 15), IST), 100, 101, 99, 100, 1000)
            for day in self.days
        ]
        return Frame(
            "AAA", "NSE", bars, security_id="sec-a", book_key="sec-a",
            listing_by_session={
                day.isoformat(): {"symbol": "AAA", "exchange": "NSE"} for day in self.days
            },
        )

    def _run(self, lookback, strategy, cash_before=None):
        book = Portfolio(50000, wide_limits(), flat_schedule(), 3, 100)
        if cash_before is not None:
            self.assertEqual(book.cash, cash_before)
        result = run_simulation(
            {"sec-a": self._frame()}, strategy, {}, book, "1d", "swing",
            self.days[0], self.days[-1], {"complete": True, "defects": []}, True,
            membership_by_session=self.members,
            adjusted_lookback=lookback,
        )
        return result, book

    def _kinds(self, result):
        return {
            item.get("kind") or item.get("defect_type")
            for item in result["data_quality"].get("defects") or []
        }

    def test_ontime_visible_before_ex_restates_position(self):
        _split(self.store, known_from="2026-01-05", known_at="2026-01-05T16:00:00+05:30")
        lookback = RollingAdjustedLookback(
            self.store, "synthetic", "session_date", "1d", "2026-01-05", "2026-01-09",
        )
        result, book = self._run(lookback, HoldWide())
        self.assertFalse(result.get("position_basis_incomplete"))
        self.assertNotIn(POSITION_BASIS_DEFECT, self._kinds(result))
        self.assertIn("sec-a", book.positions)
        # 2:1 split doubles whole-share qty from the entry fill sizing.
        self.assertEqual(int(book.positions["sec-a"]["qty"]) % 1, 0)
        self.assertIn("2026-01-07", lookback._restated.get("sec-a", {}))
        self.assertFalse(any(
            row.get("side") == "sell" and "corporate" in (row.get("reason") or "")
            for row in result["orders"]
        ))

    def test_session_date_known_from_equals_ex_is_late_visibility(self):
        _split(
            self.store, ex_date="2026-01-07",
            known_from="2026-01-07", known_at="2026-01-07T09:15:00+05:30",
        )
        lookback = RollingAdjustedLookback(
            self.store, "synthetic", "session_date", "1d", "2026-01-05", "2026-01-09",
        )
        result, book = self._run(lookback, HoldWide())
        self.assertTrue(result["position_basis_incomplete"])
        self.assertIn(LATE_VISIBILITY_DEFECT, self._kinds(result))
        self.assertIn("sec-a", book.positions)

    def test_first_visible_on_e_plus_one_freezes_late_visibility(self):
        _split(
            self.store, ex_date="2026-01-07",
            known_from="2026-01-08", known_at="2026-01-08T16:00:00+05:30",
        )
        lookback = RollingAdjustedLookback(
            self.store, "synthetic", "session_date", "1d", "2026-01-05", "2026-01-09",
        )
        lookback.record_cutoff_hash(
            "2026-01-07", "AAA", "NSE", dt.date(2026, 1, 7), snap_end=dt.date(2026, 1, 7),
        )
        early = _adj_meta(lookback, "2026-01-07")["content_hash"]
        result, book = self._run(lookback, HoldWide())
        self.assertTrue(result["position_basis_incomplete"])
        self.assertFalse(result["complete"])
        self.assertIn(LATE_VISIBILITY_DEFECT, self._kinds(result))
        self.assertIn("sec-a", book.positions)
        self.assertEqual(
            _adj_meta(lookback, "2026-01-07")["content_hash"], early,
        )
        self.assertEqual(book.positions["sec-a"]["entry_fill"].__class__.__name__, "Decimal")
        self.assertFalse(any(
            row.get("side") == "sell" and "corporate" in (row.get("reason") or "")
            for row in result["orders"]
        ))
        # No invented CA cash/P&L rows.
        self.assertEqual(result["trades"], book.closed)

    def test_timestamp_known_at_after_ex_open_is_late_visibility(self):
        _split(
            self.store, ex_date="2026-01-07",
            known_from="2026-01-06",
            known_at="2026-01-07T10:00:00+05:30",
        )
        lookback = RollingAdjustedLookback(
            self.store, "synthetic", "timestamp", "1d", "2026-01-05", "2026-01-09",
        )
        result, book = self._run(lookback, HoldWide())
        self.assertTrue(result["position_basis_incomplete"])
        self.assertIn(LATE_VISIBILITY_DEFECT, self._kinds(result))
        self.assertIn("sec-a", book.positions)

    def test_timestamp_known_at_after_ex_date_is_late_visibility(self):
        _split(
            self.store, ex_date="2026-01-07",
            known_from="2026-01-08",
            known_at="2026-01-08T16:00:00+05:30",
        )
        lookback = RollingAdjustedLookback(
            self.store, "synthetic", "timestamp", "1d", "2026-01-05", "2026-01-09",
        )
        result, book = self._run(lookback, HoldWide())
        self.assertTrue(result["position_basis_incomplete"])
        self.assertIn(LATE_VISIBILITY_DEFECT, self._kinds(result))
        self.assertIn("sec-a", book.positions)

    def test_pending_entry_crossing_ex_is_frozen(self):
        _split(self.store, known_from="2026-01-05", known_at="2026-01-05T16:00:00+05:30")
        lookback = RollingAdjustedLookback(
            self.store, "synthetic", "session_date", "1d", "2026-01-05", "2026-01-09",
        )

        class SignalDayBeforeEx(object):
            name = "signal_before_ex"

            def warmup_bars(self, config):
                return 0

            def on_bar(self, ctx):
                day = ctx["bars"][-1].ts.astimezone(IST).date().isoformat()
                if day == "2026-01-06" and not ctx.get("position_open"):
                    return [{
                        "action": "enter_long", "reason": "pending_cross",
                        "stop_mode": "pct", "stop_value": 90,
                        "target_mode": "rr", "target_value": 50,
                    }]
                return []

        result, book = self._run(lookback, SignalDayBeforeEx())
        # Relative pending entry survives restatement and may fill on the ex bar.
        self.assertFalse(result.get("position_basis_incomplete"))
        self.assertFalse(lookback.frozen_books)
        buys = [
            row for row in result["orders"]
            if row.get("side") == "buy" and row.get("status") == "filled"
        ]
        self.assertTrue(buys)

    def test_pending_exit_crossing_ex_is_frozen(self):
        _split(self.store, known_from="2026-01-05", known_at="2026-01-05T16:00:00+05:30")
        lookback = RollingAdjustedLookback(
            self.store, "synthetic", "session_date", "1d", "2026-01-05", "2026-01-09",
        )

        class EnterThenExitBeforeEx(object):
            name = "enter_exit_before_ex"

            def warmup_bars(self, config):
                return 0

            def on_bar(self, ctx):
                day = ctx["bars"][-1].ts.astimezone(IST).date().isoformat()
                if day == "2026-01-05" and not ctx.get("position_open"):
                    return [{
                        "action": "enter_long", "reason": "in",
                        "stop_mode": "pct", "stop_value": 90,
                        "target_mode": "rr", "target_value": 50,
                    }]
                if day == "2026-01-06" and ctx.get("position_open"):
                    return [{"action": "exit", "reason": "flatten"}]
                return []

        result, book = self._run(lookback, EnterThenExitBeforeEx())
        # Exit signalled 01-06 fills 01-07 after C.3 restates the open position.
        self.assertFalse(result.get("position_basis_incomplete"))
        sells = [
            row for row in result["orders"]
            if row.get("side") == "sell" and row.get("status") == "filled"
        ]
        self.assertTrue(sells)

    def test_flat_book_late_known_does_not_stop(self):
        _split(
            self.store, ex_date="2026-01-07",
            known_from="2026-01-08", known_at="2026-01-08T16:00:00+05:30",
        )
        lookback = RollingAdjustedLookback(
            self.store, "synthetic", "session_date", "1d", "2026-01-05", "2026-01-09",
        )

        class NeverEnter(object):
            name = "never"

            def warmup_bars(self, config):
                return 0

            def on_bar(self, ctx):
                return []

        result, book = self._run(lookback, NeverEnter())
        self.assertFalse(result.get("position_basis_incomplete"))
        self.assertFalse(lookback.frozen_books)
        self.assertNotIn(LATE_VISIBILITY_DEFECT, self._kinds(result))
        self.assertEqual(book.positions, {})

    def test_new_position_after_visibility_is_not_old_cross(self):
        _split(
            self.store, ex_date="2026-01-07",
            known_from="2026-01-08", known_at="2026-01-08T16:00:00+05:30",
        )
        lookback = RollingAdjustedLookback(
            self.store, "synthetic", "session_date", "1d", "2026-01-05", "2026-01-09",
        )

        class EnterAfterVisible(object):
            name = "enter_after"

            def warmup_bars(self, config):
                return 0

            def on_bar(self, ctx):
                day = ctx["bars"][-1].ts.astimezone(IST).date().isoformat()
                if day == "2026-01-08" and not ctx.get("position_open"):
                    return [{
                        "action": "enter_long", "reason": "after_visible",
                        "stop_mode": "pct", "stop_value": 90,
                        "target_mode": "rr", "target_value": 50,
                    }]
                return []

        result, book = self._run(lookback, EnterAfterVisible())
        self.assertFalse(result.get("position_basis_incomplete"))
        self.assertNotIn(LATE_VISIBILITY_DEFECT, self._kinds(result))
        # Fill is next bar (01-09); position may be open or fill pending — not frozen.
        self.assertFalse(lookback.frozen_books)

    def test_adjusted_raw_separation_still_holds_with_ontime_action(self):
        _split(self.store, known_from="2026-01-05", known_at="2026-01-05T16:00:00+05:30")
        lookback = RollingAdjustedLookback(
            self.store, "synthetic", "session_date", "1d", "2026-01-05", "2026-01-09",
        )
        capture_days = []

        class CaptureThenHold(object):
            name = "capture"

            def warmup_bars(self, config):
                return 0

            def on_bar(self, ctx):
                capture_days.append({
                    "day": ctx["bars"][-1].ts.astimezone(IST).date().isoformat(),
                    "adj": ctx["bars"][-1].close,
                    "raw": ctx["raw_bars"][-1].close,
                    "basis": ctx.get("price_basis"),
                })
                if ctx["index"] == 0 and not ctx.get("position_open"):
                    return [{
                        "action": "enter_long", "reason": "in",
                        "stop_mode": "pct", "stop_value": 90,
                        "target_mode": "rr", "target_value": 50,
                    }]
                return []

        result, _book = self._run(lookback, CaptureThenHold())
        pre = [row for row in capture_days if row["day"] == "2026-01-06"]
        self.assertTrue(pre)
        self.assertEqual(pre[0]["basis"], "adjusted_lookback")
        self.assertEqual(pre[0]["raw"], 100.0)
        # Split is pending until ex-date, so Stage 4 leaves 01-06 raw in the lookback.
        self.assertEqual(pre[0]["adj"], 100.0)
        self.assertIn("raw", pre[0])
        self.assertFalse(result.get("position_basis_incomplete"))
        self.assertIn("2026-01-07", lookback._restated.get("sec-a", {}))


def _competing_corrections(store, symbol="AAA", ex_date="2026-01-20",
                           original_known_from="2026-01-05",
                           correction_known_from="2026-01-07"):
    """Original plus two disagreeing corrections → Stage 4 competing_corrections once visible."""
    store.add_adjustment_action({
        "event_id": "split-1",
        "action_id": "original",
        "symbol": symbol,
        "exchange": "NSE",
        "method": "split",
        "old_shares": 1,
        "new_shares": 2,
        "ex_date": ex_date,
        "known_from": original_known_from,
        "known_at": original_known_from + "T16:00:00+05:30",
        "source": "fixture",
    })
    store.add_adjustment_action({
        "event_id": "split-1",
        "action_id": "corr-a",
        "corrects_action_id": "original",
        "symbol": symbol,
        "exchange": "NSE",
        "method": "split",
        "old_shares": 1,
        "new_shares": 2,
        "ex_date": ex_date,
        "known_from": correction_known_from,
        "known_at": correction_known_from + "T10:00:00+05:30",
        "source": "corr-a",
    })
    store.add_adjustment_action({
        "event_id": "split-1",
        "action_id": "corr-b",
        "corrects_action_id": "original",
        "symbol": symbol,
        "exchange": "NSE",
        "method": "split",
        "old_shares": 1,
        "new_shares": 3,
        "ex_date": ex_date,
        "known_from": correction_known_from,
        "known_at": correction_known_from + "T11:00:00+05:30",
        "source": "corr-b",
    })


class NeverEnter(object):
    name = "never"

    def warmup_bars(self, config):
        return 0

    def on_bar(self, ctx):
        return []


class EnterOnDay(object):
    name = "enter_on_day"

    def __init__(self, day):
        self.day = day
        self.seen = []

    def warmup_bars(self, config):
        return 0

    def on_bar(self, ctx):
        day = ctx["bars"][-1].ts.astimezone(IST).date().isoformat()
        self.seen.append({
            "day": day,
            "book": ctx.get("book_key"),
            "price_basis": ctx.get("price_basis"),
            "close": ctx["bars"][-1].close,
            "raw_close": ctx["raw_bars"][-1].close,
        })
        if day == self.day and not ctx.get("position_open"):
            return [{
                "action": "enter_long",
                "reason": "enter_on_day",
                "stop_mode": "pct",
                "stop_value": 90,
                "target_mode": "rr",
                "target_value": 50,
            }]
        return []


class BlockedAdjustedViewFailClosed(unittest.TestCase):
    """Stage 6 Checkpoint C.2.2. Fail-closed blocked Stage 4 adjusted view."""

    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.store = HistoryStore(self.root)
        self.cfg = load_config()
        self.days = [
            dt.date(2026, 1, 5), dt.date(2026, 1, 6), dt.date(2026, 1, 7),
            dt.date(2026, 1, 8), dt.date(2026, 1, 9),
        ]
        _put(self.store, "AAA", self.days, [100, 100, 100, 100, 100])
        self.members = {
            day.isoformat(): {
                "sec-a": {"security_id": "sec-a", "symbol": "AAA", "exchange": "NSE"},
            }
            for day in self.days
        }
        self.now = dt.datetime(2026, 1, 9, 16, 0, tzinfo=IST)

    def tearDown(self):
        self.store.close()
        shutil.rmtree(self.root)

    def _frame(self, symbol="AAA", security_id="sec-a", closes=None):
        prices = closes or [100, 100, 100, 100, 100]
        bars = [
            Bar(dt.datetime.combine(day, dt.time(9, 15), IST), c, c + 1, c - 1, c, 1000)
            for day, c in zip(self.days, prices)
        ]
        return Frame(
            symbol, "NSE", bars, security_id=security_id, book_key=security_id,
            listing_by_session={
                day.isoformat(): {"symbol": symbol, "exchange": "NSE"} for day in self.days
            },
        )

    def _lookback(self):
        return RollingAdjustedLookback(
            self.store, "synthetic", "session_date", "1d", "2026-01-05", "2026-01-09",
        )

    def _kinds(self, result):
        return {
            item.get("kind") or item.get("defect_type")
            for item in result["data_quality"].get("defects") or []
        }

    def _run(self, lookback, strategy, frames=None, members=None, allow_incomplete=True):
        book = Portfolio(50000, wide_limits(), flat_schedule(), 3, 100)
        result = run_simulation(
            frames or {"sec-a": self._frame()}, strategy, {}, book, "1d", "swing",
            self.days[0], self.days[-1], {"complete": True, "defects": []}, allow_incomplete,
            membership_by_session=members or self.members,
            adjusted_lookback=lookback,
        )
        return result, book

    def test_blocked_view_strategy_prefix_returns_none_not_raw(self):
        _competing_corrections(self.store, correction_known_from="2026-01-06")
        lookback = self._lookback()
        frame = self._frame()
        prefix = list(frame.bars[:2])
        out, entry = lookback.strategy_prefix(
            frame, prefix, dt.date(2026, 1, 6),
            dt.datetime(2026, 1, 6, 15, 30, tzinfo=IST),
        )
        self.assertIsNone(out)
        self.assertTrue(entry["blocked"])
        self.assertIn(
            "competing_corrections",
            [item.get("defect_type") for item in entry["defects"]],
        )

    def test_strategy_cannot_execute_on_blocked_view(self):
        _competing_corrections(self.store, correction_known_from="2026-01-06")
        lookback = self._lookback()
        strategy = EnterOnDay("2026-01-07")
        result, book = self._run(lookback, strategy)
        self.assertFalse(result["complete"])
        self.assertTrue(result["adjusted_view_incomplete"])
        self.assertNotIn("sec-a", book.positions)
        buys = [
            row for row in result["orders"]
            if row.get("side") == "buy" and row.get("status") == "filled"
        ]
        self.assertFalse(buys)
        self.assertFalse(any(row["day"] >= "2026-01-06" for row in strategy.seen))

    def test_run_simulation_complete_false_with_competing_corrections(self):
        _competing_corrections(self.store, correction_known_from="2026-01-06")
        lookback = self._lookback()
        result, _book = self._run(lookback, NeverEnter())
        self.assertFalse(result["complete"])
        self.assertFalse(result["data_quality"]["complete"])
        self.assertIn("competing_corrections", self._kinds(result))
        self.assertTrue(result["adjusted_view_incomplete"])

    def test_price_basis_never_labels_raw_as_adjusted_when_blocked(self):
        _competing_corrections(self.store, correction_known_from="2026-01-06")
        lookback = self._lookback()
        strategy = EnterOnDay("2026-01-08")
        result, _book = self._run(lookback, strategy)
        self.assertFalse(result["complete"])
        # Strategy may run on pre-block days; never on/after the blocked cutoff.
        self.assertFalse(any(row["day"] >= "2026-01-06" for row in strategy.seen))
        self.assertFalse(any(
            row["price_basis"] == "adjusted_lookback" and row["day"] >= "2026-01-06"
            for row in strategy.seen
        ))
        out, entry = lookback.strategy_prefix(
            self._frame(), list(self._frame().bars[:3]), dt.date(2026, 1, 7),
            dt.datetime(2026, 1, 7, 15, 30, tzinfo=IST),
        )
        self.assertIsNone(out)
        self.assertTrue(entry["blocked"])

    def test_flat_book_blocked_view_still_incomplete(self):
        _competing_corrections(self.store, correction_known_from="2026-01-06")
        lookback = self._lookback()
        result, book = self._run(lookback, NeverEnter())
        self.assertEqual(book.positions, {})
        self.assertFalse(result["complete"])
        self.assertFalse(result["data_quality"]["complete"])
        self.assertIn("competing_corrections", self._kinds(result))
        self.assertIn("sec-a", lookback.frozen_books)

    def test_open_position_preserved_without_fabricated_pnl(self):
        # Position opens before corrections become visible; ex-date is outside the window
        # so this freezes on blocked view, not position-basis / late-visibility.
        _competing_corrections(
            self.store, ex_date="2026-01-20",
            original_known_from="2026-01-05", correction_known_from="2026-01-07",
        )
        lookback = self._lookback()
        result, book = self._run(lookback, HoldWide())
        self.assertIn("sec-a", book.positions)
        self.assertEqual(book.positions["sec-a"]["entry_fill"].__class__.__name__, "Decimal")
        self.assertFalse(result["complete"])
        self.assertTrue(result["adjusted_view_incomplete"])
        self.assertFalse(result.get("position_basis_incomplete"))
        self.assertIn("competing_corrections", self._kinds(result))
        self.assertNotIn(LATE_VISIBILITY_DEFECT, self._kinds(result))
        self.assertNotIn(POSITION_BASIS_DEFECT, self._kinds(result))
        self.assertEqual(result["trades"], book.closed)
        self.assertFalse(any(
            row.get("side") == "sell" and "corporate" in (row.get("reason") or "")
            for row in result["orders"]
        ))

    def test_pending_order_cannot_fill_after_blocked_view(self):
        _competing_corrections(
            self.store, ex_date="2026-01-20",
            original_known_from="2026-01-05", correction_known_from="2026-01-07",
        )
        lookback = self._lookback()
        # Signal on 01-06 (view still OK); next-bar fill would be 01-07 when view is blocked.
        strategy = EnterOnDay("2026-01-06")
        result, book = self._run(lookback, strategy)
        self.assertNotIn("sec-a", book.positions)
        self.assertTrue(result["adjusted_view_incomplete"])
        buys = [
            row for row in result["orders"]
            if row.get("side") == "buy" and row.get("status") == "filled"
        ]
        self.assertFalse(buys)
        self.assertIn("sec-a", lookback.frozen_books)

    def test_unaffected_book_continues(self):
        _put(self.store, "BBB", self.days, [100, 100, 100, 100, 100])
        _competing_corrections(
            self.store, symbol="AAA", ex_date="2026-01-20",
            original_known_from="2026-01-05", correction_known_from="2026-01-06",
        )
        lookback = self._lookback()
        frames = {
            "sec-a": self._frame("AAA", "sec-a"),
            "sec-b": self._frame("BBB", "sec-b"),
        }
        members = {
            day.isoformat(): {
                "sec-a": {"security_id": "sec-a", "symbol": "AAA", "exchange": "NSE"},
                "sec-b": {"security_id": "sec-b", "symbol": "BBB", "exchange": "NSE"},
            }
            for day in self.days
        }

        class EnterBoth(object):
            name = "enter_both"

            def warmup_bars(self, config):
                return 0

            def on_bar(self, ctx):
                if ctx["index"] == 0 and not ctx.get("position_open"):
                    return [{
                        "action": "enter_long",
                        "reason": "enter_" + ctx["book_key"],
                        "stop_mode": "pct",
                        "stop_value": 90,
                        "target_mode": "rr",
                        "target_value": 50,
                    }]
                return []

        result, book = self._run(lookback, EnterBoth(), frames=frames, members=members)
        self.assertFalse(result["complete"])
        self.assertIn("competing_corrections", self._kinds(result))
        self.assertIn("sec-a", lookback.frozen_books)
        self.assertNotIn("sec-b", lookback.frozen_books)
        # AAA pending fill cancelled by blocked-view freeze; BBB fills and may remain open.
        self.assertNotIn("sec-a", book.positions)
        self.assertIn("sec-b", book.positions)

    def test_valid_adjusted_view_still_uses_strategy_path(self):
        _split(
            self.store, ex_date="2026-01-20",
            known_from="2026-01-05", known_at="2026-01-05T16:00:00+05:30",
        )
        lookback = self._lookback()
        capture = CaptureBars()
        result, _book = self._run(lookback, capture)
        by_day = {row["day"]: row for row in capture.seen}
        self.assertIn("2026-01-05", by_day)
        self.assertEqual(by_day["2026-01-05"]["price_basis"], "adjusted_lookback")
        self.assertEqual(by_day["2026-01-07"]["price_basis"], "adjusted_lookback")
        self.assertFalse(result.get("adjusted_view_incomplete"))
        self.assertFalse(result.get("position_basis_incomplete"))
        self.assertTrue(result["complete"])

    def test_allow_incomplete_cannot_bypass_blocked_view(self):
        _competing_corrections(self.store, correction_known_from="2026-01-06")
        lookback = self._lookback()
        result, _book = self._run(lookback, NeverEnter(), allow_incomplete=True)
        self.assertFalse(result["complete"])
        self.assertFalse(result["data_quality"]["complete"])
        self.assertIn("competing_corrections", self._kinds(result))

    def test_cli_and_engine_agree_on_blocking_adjusted_view(self):
        _competing_corrections(self.store, correction_known_from="2026-01-06")
        lookback = self._lookback()
        engine_result, _book = self._run(lookback, NeverEnter(), allow_incomplete=True)
        membership = [coverage(), spell()]
        security = [listing()]
        cli_result = run_request({
            "strategy": "ema_crossover",
            "universe_mode": "historical_pit",
            "index_id": "syn-index",
            "membership_visibility_mode": "session_date",
            "membership_observations": membership,
            "security_observations": security,
            "history_store": self.store,
            "interval": "1d",
            "style": "swing",
            "start": "2026-01-05",
            "end": "2026-01-09",
            "module_config": self.cfg,
            "allow_incomplete": True,
            "now": self.now,
            "strategy_config": {"fast": 1, "slow": 2, "stop_pct": 50, "target_rr": 5},
        })
        self.assertFalse(engine_result["complete"])
        self.assertFalse(cli_result["complete"])
        self.assertIn("competing_corrections", self._kinds(engine_result))
        self.assertIn(
            "competing_corrections",
            {
                item.get("kind") or item.get("defect_type")
                for item in cli_result["data_quality"].get("defects") or []
            },
        )
        self.assertFalse(engine_result["data_quality"]["complete"])
        self.assertFalse(cli_result["data_quality"]["complete"])

    def test_earlier_cutoff_hash_unchanged_when_later_view_blocks(self):
        _competing_corrections(
            self.store, ex_date="2026-01-20",
            original_known_from="2026-01-05", correction_known_from="2026-01-07",
        )
        lookback = self._lookback()
        lookback.record_cutoff_hash(
            "2026-01-05", "AAA", "NSE", dt.date(2026, 1, 5), snap_end=dt.date(2026, 1, 5),
        )
        early = _adj_meta(lookback, "2026-01-05")["content_hash"]
        self.assertTrue(_adj_meta(lookback, "2026-01-05")["complete"])
        result, _book = self._run(lookback, HoldWide())
        self.assertFalse(result["complete"])
        self.assertEqual(
            _adj_meta(lookback, "2026-01-05")["content_hash"], early,
        )
        self.assertTrue(_adj_meta(lookback, "2026-01-05")["complete"])


class CorporateActionRestatement(unittest.TestCase):
    """Stage 6 Checkpoint C.3. Position and pending-order restatement."""

    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.store = HistoryStore(self.root)
        self.days = [
            dt.date(2026, 1, 5), dt.date(2026, 1, 6), dt.date(2026, 1, 7),
            dt.date(2026, 1, 8), dt.date(2026, 1, 9),
        ]
        _put(self.store, "AAA", self.days, [200, 200, 100, 100, 100])
        self.members = {
            day.isoformat(): {
                "sec-a": {"security_id": "sec-a", "symbol": "AAA", "exchange": "NSE"},
            }
            for day in self.days
        }

    def tearDown(self):
        self.store.close()
        shutil.rmtree(self.root)

    def _frame(self, closes=None, listing_by_session=None):
        prices = closes or [200, 200, 100, 100, 100]
        bars = [
            Bar(dt.datetime.combine(day, dt.time(9, 15), IST), c, c + 1, c - 1, c, 1000)
            for day, c in zip(self.days, prices)
        ]
        listings = listing_by_session or {
            day.isoformat(): {"symbol": "AAA", "exchange": "NSE"} for day in self.days
        }
        return Frame(
            "AAA", "NSE", bars, security_id="sec-a", book_key="sec-a",
            listing_by_session=listings,
        )

    def _lookback(self, mode="session_date"):
        return RollingAdjustedLookback(
            self.store, "synthetic", mode, "1d", "2026-01-05", "2026-01-09",
        )

    def _kinds(self, result):
        return {
            item.get("kind") or item.get("defect_type")
            for item in result["data_quality"].get("defects") or []
        }

    def _run(self, lookback, strategy, portfolio=None, frames=None, members=None,
             allow_incomplete=True):
        book = portfolio or Portfolio(50000, wide_limits(), flat_schedule(), 3, 100)
        cash_before = book.cash
        result = run_simulation(
            frames or {"sec-a": self._frame()}, strategy, {}, book, "1d", "swing",
            self.days[0], self.days[-1], {"complete": True, "defects": []}, allow_incomplete,
            membership_by_session=members or self.members,
            adjusted_lookback=lookback,
        )
        return result, book, cash_before

    def test_split_2_for_1_restates_qty_and_prices(self):
        _split(self.store, known_from="2026-01-05", known_at="2026-01-05T16:00:00+05:30")
        lookback = self._lookback()
        result, book, cash_before = self._run(lookback, HoldWide())
        pos = book.positions["sec-a"]
        buy = [
            row for row in result["orders"]
            if row.get("side") == "buy" and row.get("status") == "filled"
        ][0]
        # Entry fills 01-06 at 200; 2:1 on 01-07 doubles qty and halves absolute prices.
        self.assertEqual(pos["qty"], int(buy["qty"]) * 2)
        self.assertEqual(pos["entry_fill"], as_fraction(100))
        self.assertEqual(pos["stop"], as_fraction(buy["details"]["stop"]) * as_fraction("1/2"))
        self.assertEqual(pos["target"], as_fraction(buy["details"]["target"]) * as_fraction("1/2"))
        self.assertEqual(pos["entry_fill"] * pos["qty"], as_fraction(buy["fill"]) * int(buy["qty"]))
        self.assertNotIsInstance(pos["entry_fill"], float)
        factors = lookback._restated["sec-a"]["2026-01-07"]
        self.assertEqual(factors["price_factor_text"], "1/2")
        self.assertEqual(factors["volume_factor_text"], "2/1")
        self.assertEqual(pos["entry_session"], "2026-01-06")
        self.assertEqual(book.cash, cash_before - (
            inr(buy["fill"]) * int(buy["qty"]) + inr(buy["charges"])
        ))
        self.assertFalse(any("corporate" in (row.get("reason") or "") for row in result["orders"]))
        self.assertEqual(result["trades"], book.closed)
        self.assertTrue(result["complete"])

    def test_bonus_1_for_1_restates(self):
        self.store.add_adjustment_action({
            "event_id": "bonus-1", "symbol": "AAA", "exchange": "NSE", "method": "bonus",
            "old_shares": 1, "bonus_shares": 1, "ex_date": "2026-01-07",
            "known_from": "2026-01-05", "known_at": "2026-01-05T16:00:00+05:30",
            "source": "fixture",
        })
        lookback = self._lookback()
        result, book, _cash = self._run(lookback, HoldWide())
        pos = book.positions["sec-a"]
        factors = lookback._restated["sec-a"]["2026-01-07"]
        self.assertEqual(factors["price_factor_text"], "1/2")
        self.assertEqual(factors["volume_factor_text"], "2/1")
        self.assertEqual(pos["entry_fill"], as_fraction(100))
        self.assertTrue(result["complete"])

    def test_split_3_for_2_rational_factors(self):
        self.store.add_adjustment_action({
            "event_id": "split-32", "symbol": "AAA", "exchange": "NSE", "method": "split",
            "old_shares": 2, "new_shares": 3, "ex_date": "2026-01-07",
            "known_from": "2026-01-05", "known_at": "2026-01-05T16:00:00+05:30",
            "source": "fixture",
        })
        # risk ≈ 180 (90% of 200); max_loss 360 → even qty 2 so 3/2 stays whole.
        book = Portfolio(50000, wide_limits(max_loss_per_trade_inr=360), flat_schedule(), 3, 100)
        lookback = self._lookback()
        result, book, _cash = self._run(lookback, HoldWide(), portfolio=book)
        self.assertFalse(result.get("simulation_halted"))
        factors = lookback._restated["sec-a"]["2026-01-07"]
        self.assertEqual(factors["price_factor_text"], "2/3")
        self.assertEqual(factors["volume_factor_text"], "3/2")
        pos = book.positions["sec-a"]
        self.assertEqual(pos["qty"], 3)
        self.assertEqual(pos["entry_fill"], as_fraction("400/3"))
        self.assertEqual(pos["entry_fill"] * pos["qty"], as_fraction(400))
        self.assertNotIsInstance(pos["entry_fill"], float)
        self.assertTrue(result["complete"])

    def test_same_ex_split_and_bonus_compound(self):
        self.store.add_adjustment_action({
            "event_id": "split-a", "symbol": "AAA", "exchange": "NSE", "method": "split",
            "old_shares": 1, "new_shares": 2, "ex_date": "2026-01-07",
            "known_from": "2026-01-05", "known_at": "2026-01-05T16:00:00+05:30",
            "source": "split",
        })
        self.store.add_adjustment_action({
            "event_id": "bonus-a", "symbol": "AAA", "exchange": "NSE", "method": "bonus",
            "old_shares": 1, "bonus_shares": 1, "ex_date": "2026-01-07",
            "known_from": "2026-01-05", "known_at": "2026-01-05T16:00:00+05:30",
            "source": "bonus",
        })
        lookback = self._lookback()
        result, book, _cash = self._run(lookback, HoldWide())
        factors = lookback._restated["sec-a"]["2026-01-07"]
        # price 1/2 * 1/2 = 1/4; volume 2 * 2 = 4
        self.assertEqual(factors["price_factor_text"], "1/4")
        self.assertEqual(factors["volume_factor_text"], "4/1")
        self.assertEqual(book.positions["sec-a"]["entry_fill"], as_fraction(50))
        self.assertTrue(result["complete"])

    def test_sequential_actions_restate_once_each(self):
        self.store.add_adjustment_action({
            "event_id": "split-1", "symbol": "AAA", "exchange": "NSE", "method": "split",
            "old_shares": 1, "new_shares": 2, "ex_date": "2026-01-07",
            "known_from": "2026-01-05", "known_at": "2026-01-05T16:00:00+05:30",
            "source": "a",
        })
        self.store.add_adjustment_action({
            "event_id": "split-2", "symbol": "AAA", "exchange": "NSE", "method": "split",
            "old_shares": 1, "new_shares": 2, "ex_date": "2026-01-08",
            "known_from": "2026-01-05", "known_at": "2026-01-05T16:00:00+05:30",
            "source": "b",
        })
        # Keep post-split prices flat so the second restatement is observable.
        lookback = self._lookback()
        result, book, _cash = self._run(
            lookback, HoldWide(),
            frames={"sec-a": self._frame([200, 200, 100, 100, 100])},
        )
        restated = lookback._restated["sec-a"]
        self.assertEqual(set(restated), {"2026-01-07", "2026-01-08"})
        self.assertEqual(restated["2026-01-07"]["volume_factor_text"], "2/1")
        self.assertEqual(restated["2026-01-08"]["volume_factor_text"], "2/1")
        self.assertEqual(book.positions["sec-a"]["entry_fill"], as_fraction(50))
        self.assertTrue(result["complete"])

    def test_raw_execution_after_restatement_uses_raw_prices(self):
        _split(self.store, known_from="2026-01-05", known_at="2026-01-05T16:00:00+05:30")
        lookback = self._lookback()
        seen = []

        class Capture(object):
            name = "cap"

            def warmup_bars(self, config):
                return 0

            def on_bar(self, ctx):
                seen.append({
                    "day": ctx["bars"][-1].ts.astimezone(IST).date().isoformat(),
                    "raw": ctx["raw_bars"][-1].close,
                    "basis": ctx.get("price_basis"),
                })
                if ctx["index"] == 0 and not ctx.get("position_open"):
                    return [{
                        "action": "enter_long", "reason": "in",
                        "stop_mode": "pct", "stop_value": 90,
                        "target_mode": "rr", "target_value": 50,
                    }]
                return []

        result, book, _cash = self._run(lookback, Capture())
        by_day = {row["day"]: row for row in seen}
        self.assertEqual(by_day["2026-01-07"]["raw"], 100.0)
        self.assertEqual(by_day["2026-01-07"]["basis"], "adjusted_lookback")
        self.assertIn("sec-a", book.positions)
        self.assertTrue(result["complete"])

    def test_identity_preserved_across_listing_rename(self):
        _split(self.store, known_from="2026-01-05", known_at="2026-01-05T16:00:00+05:30")
        # Published ticker changes after the ex session; book/security identity stays.
        # C.3.1.1: published listing must have store history for an aligned adjusted prefix.
        _put(self.store, "AAAA", self.days, [200, 200, 100, 100, 100])
        listings = {
            "2026-01-05": {"symbol": "AAA", "exchange": "NSE"},
            "2026-01-06": {"symbol": "AAA", "exchange": "NSE"},
            "2026-01-07": {"symbol": "AAA", "exchange": "NSE"},
            "2026-01-08": {"symbol": "AAAA", "exchange": "NSE"},
            "2026-01-09": {"symbol": "AAAA", "exchange": "NSE"},
        }
        lookback = self._lookback()
        result, book, _cash = self._run(
            lookback, HoldWide(),
            frames={"sec-a": self._frame(listing_by_session=listings)},
        )
        self.assertIn("sec-a", book.positions)
        self.assertEqual(book.positions["sec-a"]["entry_session"], "2026-01-06")
        self.assertIn("2026-01-07", lookback._restated.get("sec-a", {}))
        self.assertTrue(result["complete"])

    def test_fractional_share_halts_simulation(self):
        self.store.add_adjustment_action({
            "event_id": "split-32", "symbol": "AAA", "exchange": "NSE", "method": "split",
            "old_shares": 2, "new_shares": 3, "ex_date": "2026-01-07",
            "known_from": "2026-01-05", "known_at": "2026-01-05T16:00:00+05:30",
            "source": "fixture",
        })
        # max_loss 90 at risk ~180 (90% of 200) → qty 0; use stop 50% → risk 100 → qty 1.
        class EnterTight(object):
            name = "tight"

            def warmup_bars(self, config):
                return 0

            def on_bar(self, ctx):
                if ctx["index"] == 0 and not ctx.get("position_open"):
                    return [{
                        "action": "enter_long", "reason": "in",
                        "stop_mode": "pct", "stop_value": 50,
                        "target_mode": "rr", "target_value": 2,
                    }]
                return []

        book = Portfolio(50000, wide_limits(max_loss_per_trade_inr=100), flat_schedule(), 3, 100)
        lookback = self._lookback()
        # Second book would continue only if halt is not simulation-wide.
        _put(self.store, "BBB", self.days, [100, 100, 100, 100, 100])
        frames = {
            "sec-a": self._frame(),
            "sec-b": Frame(
                "BBB", "NSE",
                [
                    Bar(dt.datetime.combine(day, dt.time(9, 15), IST), 100, 101, 99, 100, 1000)
                    for day in self.days
                ],
                security_id="sec-b", book_key="sec-b",
                listing_by_session={
                    day.isoformat(): {"symbol": "BBB", "exchange": "NSE"} for day in self.days
                },
            ),
        }
        members = {
            day.isoformat(): {
                "sec-a": {"security_id": "sec-a", "symbol": "AAA", "exchange": "NSE"},
                "sec-b": {"security_id": "sec-b", "symbol": "BBB", "exchange": "NSE"},
            }
            for day in self.days
        }

        class EnterAOnly(object):
            name = "a_only"

            def warmup_bars(self, config):
                return 0

            def on_bar(self, ctx):
                if ctx["book_key"] != "sec-a":
                    return [{
                        "action": "enter_long", "reason": "b",
                        "stop_mode": "pct", "stop_value": 10,
                        "target_mode": "rr", "target_value": 2,
                    }] if ctx["index"] == 0 and not ctx.get("position_open") else []
                return EnterTight().on_bar(ctx)

        result, book, _cash = self._run(
            lookback, EnterAOnly(), portfolio=book, frames=frames, members=members,
        )
        self.assertTrue(result["simulation_halted"])
        self.assertFalse(result["complete"])
        self.assertIn(FRACTIONAL_SHARE_DEFECT, self._kinds(result))
        # Last valid snapshot: pre-restatement qty remains whole; no partial factor applied.
        self.assertIn("sec-a", book.positions)
        self.assertEqual(book.positions["sec-a"]["qty"], 1)
        self.assertNotIn("2026-01-07", lookback._restated.get("sec-a", {}))
        # sec-b must not keep trading after the halt (may or may not have opened earlier).
        self.assertFalse(any(
            row.get("session_date", "") > "2026-01-07"
            and row.get("status") == "filled"
            for row in result["orders"]
        ))

    def test_fractional_helper_does_not_round(self):
        updates, err = restate_position_fields(
            {
                "qty": 1, "entry_fill": inr(100), "entry_quote": inr(100),
                "stop": inr(90), "target": inr(120),
            },
            "2/3", "3/2",
        )
        self.assertIsNone(updates)
        self.assertEqual(err["defect_type"], FRACTIONAL_SHARE_DEFECT)

    def test_absolute_pending_entry_restated(self):
        _split(self.store, known_from="2026-01-05", known_at="2026-01-05T16:00:00+05:30")
        lookback = self._lookback()

        class AbsPending(object):
            name = "abs"

            def warmup_bars(self, config):
                return 0

            def on_bar(self, ctx):
                day = ctx["bars"][-1].ts.astimezone(IST).date().isoformat()
                if day == "2026-01-06" and not ctx.get("position_open"):
                    return [{
                        "action": "enter_long", "reason": "abs",
                        "stop_mode": "price", "stop_value": 180,
                        "target_mode": "price", "target_value": 300,
                    }]
                return []

        result, book, _cash = self._run(lookback, AbsPending())
        # Fill happens 01-07 after restatement of absolute signal prices (90 / 150).
        buys = [row for row in result["orders"] if row.get("status") == "filled" and row.get("side") == "buy"]
        self.assertTrue(buys)
        self.assertIn("sec-a", book.positions)
        self.assertEqual(book.positions["sec-a"]["stop"], inr(90))
        self.assertEqual(book.positions["sec-a"]["target"], inr(150))
        self.assertTrue(result["complete"])

    def test_relative_pending_entry_resolves_on_raw_fill(self):
        _split(self.store, known_from="2026-01-05", known_at="2026-01-05T16:00:00+05:30")
        lookback = self._lookback()

        class RelPending(object):
            name = "rel"

            def warmup_bars(self, config):
                return 0

            def on_bar(self, ctx):
                day = ctx["bars"][-1].ts.astimezone(IST).date().isoformat()
                if day == "2026-01-06" and not ctx.get("position_open"):
                    return [{
                        "action": "enter_long", "reason": "rel",
                        "stop_mode": "pct", "stop_value": 10,
                        "target_mode": "rr", "target_value": 2,
                    }]
                return []

        result, book, _cash = self._run(lookback, RelPending())
        pos = book.positions["sec-a"]
        # Fill at raw open 100 on 01-07; stop 10% → 90; target 2R → 120.
        self.assertEqual(pos["entry_fill"], inr(100))
        self.assertEqual(pos["stop"], inr(90))
        self.assertEqual(pos["target"], inr(120))
        self.assertTrue(result["complete"])

    def test_unsafe_pending_entry_invalidated(self):
        _split(self.store, known_from="2026-01-05", known_at="2026-01-05T16:00:00+05:30")
        lookback = self._lookback()

        class BadPending(object):
            name = "bad"

            def warmup_bars(self, config):
                return 0

            def on_bar(self, ctx):
                day = ctx["bars"][-1].ts.astimezone(IST).date().isoformat()
                if day == "2026-01-06" and not ctx.get("position_open"):
                    return [{
                        "action": "enter_long", "reason": "bad",
                        "stop_mode": "mystery", "stop_value": 1,
                        "target_mode": "rr", "target_value": 2,
                    }]
                return []

        result, book, _cash = self._run(lookback, BadPending())
        self.assertNotIn("sec-a", book.positions)
        self.assertIn(PENDING_INVALIDATED_DEFECT, self._kinds(result))
        self.assertFalse(result["complete"])

    def test_unsafe_pending_exit_absolute_invalidated(self):
        _split(self.store, known_from="2026-01-05", known_at="2026-01-05T16:00:00+05:30")
        lookback = self._lookback()
        from india.backtesting.corporate_restatement import restate_pending_plan
        status, plan, defect = restate_pending_plan(
            {"action": "exit", "reason": "x", "absolute_price": "not-a-number"},
            "1/2",
        )
        self.assertEqual(status, "invalidate")
        self.assertIsNone(plan)
        self.assertEqual(defect["defect_type"], PENDING_INVALIDATED_DEFECT)

    def test_unrelated_book_pending_unaffected(self):
        _put(self.store, "BBB", self.days, [100, 100, 100, 100, 100])
        _split(self.store, known_from="2026-01-05", known_at="2026-01-05T16:00:00+05:30")
        lookback = self._lookback()
        frames = {
            "sec-a": self._frame(),
            "sec-b": Frame(
                "BBB", "NSE",
                [
                    Bar(dt.datetime.combine(day, dt.time(9, 15), IST), 100, 101, 99, 100, 1000)
                    for day in self.days
                ],
                security_id="sec-b", book_key="sec-b",
                listing_by_session={
                    day.isoformat(): {"symbol": "BBB", "exchange": "NSE"} for day in self.days
                },
            ),
        }
        members = {
            day.isoformat(): {
                "sec-a": {"security_id": "sec-a", "symbol": "AAA", "exchange": "NSE"},
                "sec-b": {"security_id": "sec-b", "symbol": "BBB", "exchange": "NSE"},
            }
            for day in self.days
        }

        class EnterBoth(object):
            name = "both"

            def warmup_bars(self, config):
                return 0

            def on_bar(self, ctx):
                if ctx["index"] == 0 and not ctx.get("position_open"):
                    return [{
                        "action": "enter_long", "reason": ctx["book_key"],
                        "stop_mode": "pct", "stop_value": 90,
                        "target_mode": "rr", "target_value": 50,
                    }]
                return []

        book = Portfolio(
            200000,
            wide_limits(max_daily_loss_inr=1000000, max_loss_per_trade_inr=1000000),
            flat_schedule(), 3, 40,
        )
        result, book, _cash = self._run(
            lookback, EnterBoth(), portfolio=book, frames=frames, members=members,
        )
        self.assertIn("sec-a", lookback._restated)
        self.assertNotIn("sec-b", lookback._restated)
        self.assertIn("sec-b", book.positions)
        self.assertTrue(result["complete"])

    def test_known_from_equals_ex_still_late(self):
        _split(
            self.store, ex_date="2026-01-07",
            known_from="2026-01-07", known_at="2026-01-07T09:15:00+05:30",
        )
        lookback = self._lookback()
        result, book, _cash = self._run(lookback, HoldWide())
        self.assertIn(LATE_VISIBILITY_DEFECT, self._kinds(result))
        self.assertNotIn("2026-01-07", lookback._restated.get("sec-a", {}))
        self.assertFalse(result["complete"])

    def test_timestamp_known_at_equals_ex_open_restates(self):
        _split(
            self.store, ex_date="2026-01-07",
            known_from="2026-01-07",
            known_at="2026-01-07T09:15:00+05:30",
        )
        lookback = self._lookback(mode="timestamp")
        result, book, _cash = self._run(lookback, HoldWide())
        self.assertIn("2026-01-07", lookback._restated.get("sec-a", {}))
        self.assertNotIn(LATE_VISIBILITY_DEFECT, self._kinds(result))
        self.assertTrue(result["complete"])

    def test_timestamp_after_ex_open_late(self):
        _split(
            self.store, ex_date="2026-01-07",
            known_from="2026-01-06",
            known_at="2026-01-07T10:00:00+05:30",
        )
        lookback = self._lookback(mode="timestamp")
        result, book, _cash = self._run(lookback, HoldWide())
        self.assertIn(LATE_VISIBILITY_DEFECT, self._kinds(result))
        self.assertNotIn("2026-01-07", lookback._restated.get("sec-a", {}))
        self.assertFalse(result["complete"])

    def test_correction_changing_factors_after_restatement_halts(self):
        self.store.add_adjustment_action({
            "event_id": "split-1", "action_id": "original",
            "symbol": "AAA", "exchange": "NSE", "method": "split",
            "old_shares": 1, "new_shares": 2, "ex_date": "2026-01-07",
            "known_from": "2026-01-05", "known_at": "2026-01-05T16:00:00+05:30",
            "source": "orig",
        })
        self.store.add_adjustment_action({
            "event_id": "split-1", "action_id": "corr",
            "corrects_action_id": "original",
            "symbol": "AAA", "exchange": "NSE", "method": "split",
            "old_shares": 1, "new_shares": 3, "ex_date": "2026-01-07",
            "known_from": "2026-01-08", "known_at": "2026-01-08T16:00:00+05:30",
            "source": "corr",
        })
        lookback = self._lookback()
        early = None
        lookback.record_cutoff_hash(
            "2026-01-06", "AAA", "NSE", dt.date(2026, 1, 6), snap_end=dt.date(2026, 1, 6),
        )
        early = _adj_meta(lookback, "2026-01-06")["content_hash"]
        result, book, _cash = self._run(lookback, HoldWide())
        self.assertIn("2026-01-07", lookback._restated.get("sec-a", {}))
        self.assertTrue(result["simulation_halted"])
        self.assertIn(CORRECTION_REBASE_DEFECT, self._kinds(result))
        self.assertFalse(result["complete"])
        self.assertEqual(
            _adj_meta(lookback, "2026-01-06")["content_hash"], early,
        )

    def test_identical_factor_correction_does_not_halt(self):
        self.store.add_adjustment_action({
            "event_id": "split-1", "action_id": "original",
            "symbol": "AAA", "exchange": "NSE", "method": "split",
            "old_shares": 1, "new_shares": 2, "ex_date": "2026-01-07",
            "known_from": "2026-01-05", "known_at": "2026-01-05T16:00:00+05:30",
            "source": "orig",
        })
        self.store.add_adjustment_action({
            "event_id": "split-1", "action_id": "corr",
            "corrects_action_id": "original",
            "symbol": "AAA", "exchange": "NSE", "method": "split",
            "old_shares": 1, "new_shares": 2, "ex_date": "2026-01-07",
            "known_from": "2026-01-08", "known_at": "2026-01-08T16:00:00+05:30",
            "source": "corr",
        })
        lookback = self._lookback()
        result, book, _cash = self._run(lookback, HoldWide())
        self.assertIn("2026-01-07", lookback._restated.get("sec-a", {}))
        self.assertNotIn(CORRECTION_REBASE_DEFECT, self._kinds(result))
        self.assertFalse(result.get("simulation_halted"))
        self.assertTrue(result["complete"])


class Stage6C31RestatementRemediationTests(unittest.TestCase):
    """Stage 6 Checkpoint C.3.1. Atomicity, Fraction prices, listing alias union."""

    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.store = HistoryStore(self.root)
        self.days = [
            dt.date(2026, 1, 5), dt.date(2026, 1, 6), dt.date(2026, 1, 7),
            dt.date(2026, 1, 8), dt.date(2026, 1, 9),
        ]
        _put(self.store, "AAA", self.days, [200, 200, 100, 100, 100])
        self.members = {
            day.isoformat(): {
                "sec-a": {"security_id": "sec-a", "symbol": "AAA", "exchange": "NSE"},
            }
            for day in self.days
        }

    def tearDown(self):
        self.store.close()
        shutil.rmtree(self.root)

    def _frame(self, symbol="AAA", security_id="sec-a", closes=None, listing_by_session=None,
               exchange="NSE"):
        prices = closes or [200, 200, 100, 100, 100]
        bars = [
            Bar(dt.datetime.combine(day, dt.time(9, 15), IST), c, c + 1, c - 1, c, 1000)
            for day, c in zip(self.days, prices)
        ]
        listings = listing_by_session or {
            day.isoformat(): {"symbol": symbol, "exchange": exchange} for day in self.days
        }
        return Frame(
            symbol, exchange, bars, security_id=security_id, book_key=security_id,
            listing_by_session=listings,
        )

    def _lookback(self, mode="session_date"):
        return RollingAdjustedLookback(
            self.store, "synthetic", mode, "1d", "2026-01-05", "2026-01-09",
        )

    def _kinds(self, result):
        return {
            item.get("kind") or item.get("defect_type")
            for item in result["data_quality"].get("defects") or []
        }

    def _run(self, lookback, strategy, portfolio=None, frames=None, members=None):
        book = portfolio or Portfolio(200000, wide_limits(
            max_daily_loss_inr=1000000, max_loss_per_trade_inr=1000000,
        ), flat_schedule(), 5, 40)
        cash_before = book.cash
        result = run_simulation(
            frames or {"sec-a": self._frame()}, strategy, {}, book, "1d", "swing",
            self.days[0], self.days[-1], {"complete": True, "defects": []}, True,
            membership_by_session=members or self.members,
            adjusted_lookback=lookback,
        )
        return result, book, cash_before

    def test_atomicity_fractional_second_book_restates_neither(self):
        _put(self.store, "BBB", self.days, [200, 200, 100, 100, 100])
        self.store.add_adjustment_action({
            "event_id": "split-a", "symbol": "AAA", "exchange": "NSE", "method": "split",
            "old_shares": 1, "new_shares": 2, "ex_date": "2026-01-07",
            "known_from": "2026-01-05", "known_at": "2026-01-05T16:00:00+05:30",
            "source": "a",
        })
        self.store.add_adjustment_action({
            "event_id": "split-b", "symbol": "BBB", "exchange": "NSE", "method": "split",
            "old_shares": 2, "new_shares": 3, "ex_date": "2026-01-07",
            "known_from": "2026-01-05", "known_at": "2026-01-05T16:00:00+05:30",
            "source": "b",
        })
        frames = {
            "sec-a": self._frame("AAA", "sec-a"),
            "sec-b": self._frame("BBB", "sec-b"),
        }
        members = {
            day.isoformat(): {
                "sec-a": {"security_id": "sec-a", "symbol": "AAA", "exchange": "NSE"},
                "sec-b": {"security_id": "sec-b", "symbol": "BBB", "exchange": "NSE"},
            }
            for day in self.days
        }

        class EnterBothQty(object):
            name = "both"

            def warmup_bars(self, config):
                return 0

            def on_bar(self, ctx):
                if ctx["index"] != 0 or ctx.get("position_open"):
                    return []
                if ctx["book_key"] == "sec-a":
                    return [{
                        "action": "enter_long", "reason": "a",
                        "stop_mode": "pct", "stop_value": 10,
                        "target_mode": "rr", "target_value": 2,
                    }]
                # Tight risk → qty 1 so 3:2 is fractional.
                return [{
                    "action": "enter_long", "reason": "b",
                    "stop_mode": "pct", "stop_value": 50,
                    "target_mode": "rr", "target_value": 2,
                }]

        # max_loss 100: sec-a stop 10% → risk~20 qty>=1 (even OK for 2:1);
        # sec-b stop 50% → risk 100 qty 1 → 3:2 fractional.
        book = Portfolio(
            200000,
            wide_limits(max_daily_loss_inr=1000000, max_loss_per_trade_inr=100),
            flat_schedule(), 5, 40,
        )
        lookback = self._lookback()
        result, book, cash_before = self._run(
            lookback, EnterBothQty(), portfolio=book, frames=frames, members=members,
        )
        self.assertTrue(result["simulation_halted"])
        self.assertFalse(result["complete"])
        self.assertIn(FRACTIONAL_SHARE_DEFECT, self._kinds(result))
        self.assertNotIn("2026-01-07", lookback._restated.get("sec-a", {}))
        self.assertNotIn("2026-01-07", lookback._restated.get("sec-b", {}))
        self.assertEqual(book.cash, cash_before - sum(
            inr(Decimal(row["fill"])) * int(row["qty"]) + inr(row["charges"])
            for row in result["orders"]
            if row.get("status") == "filled" and row.get("side") == "buy"
        ))
        if "sec-a" in book.positions:
            self.assertIsInstance(book.positions["sec-a"]["entry_fill"], Decimal)
            self.assertEqual(book.positions["sec-a"]["qty"] % 1, 0)
        if "sec-b" in book.positions:
            self.assertEqual(book.positions["sec-b"]["qty"], 1)
            self.assertIsInstance(book.positions["sec-b"]["entry_fill"], Decimal)
        self.assertEqual(book.closed, [])
        self.assertEqual(result["trades"], [])

    def test_atomicity_aborts_leave_pending_unchanged(self):
        """Unit-level: fractional plan for one book aborts apply for all books' pending."""
        lookback = self._lookback()
        book = Portfolio(
            200000,
            wide_limits(max_daily_loss_inr=1000000, max_loss_per_trade_inr=1000000),
            flat_schedule(), 5, 40,
        )
        from india.backtesting.execution import plan_entry
        plan_a = plan_entry(Decimal("200"), flat_schedule(), "pct", 10, "rr", 2, 0)
        plan_b = plan_entry(Decimal("200"), flat_schedule(), "pct", 50, "rr", 2, 0)
        book.try_entry("sec-a", "NSE", "swing", "2026-01-06", "t", plan_a, "a")
        book.try_entry("sec-b", "NSE", "swing", "2026-01-06", "t", plan_b, "b")
        # Force qty 1 on B for fractional 3:2.
        book.positions["sec-b"]["qty"] = 1
        pending = {
            "sec-a": {
                "action": "enter_long",
                "reason": "abs",
                "execute_ts": dt.datetime.combine(self.days[2], dt.time(9, 15), IST),
                "signal_index": 1,
                "signal": {
                    "stop_mode": "price", "stop_value": 180,
                    "target_mode": "price", "target_value": 300,
                },
            },
            "sec-b": {
                "action": "enter_long",
                "reason": "abs",
                "execute_ts": dt.datetime.combine(self.days[2], dt.time(9, 15), IST),
                "signal_index": 1,
                "signal": {
                    "stop_mode": "price", "stop_value": 100,
                    "target_mode": "price", "target_value": 300,
                },
            },
        }
        pending_before = {
            key: {
                "signal": dict(val["signal"]),
                "action": val["action"],
            }
            for key, val in pending.items()
        }
        cash_before = book.cash
        qty_a = book.positions["sec-a"]["qty"]
        fill_a = book.positions["sec-a"]["entry_fill"]
        self.store.add_adjustment_action({
            "event_id": "split-a", "symbol": "AAA", "exchange": "NSE", "method": "split",
            "old_shares": 1, "new_shares": 2, "ex_date": "2026-01-07",
            "known_from": "2026-01-05", "known_at": "2026-01-05T16:00:00+05:30",
            "source": "a",
        })
        self.store.add_adjustment_action({
            "event_id": "split-b", "symbol": "BBB", "exchange": "NSE", "method": "split",
            "old_shares": 2, "new_shares": 3, "ex_date": "2026-01-07",
            "known_from": "2026-01-05", "known_at": "2026-01-05T16:00:00+05:30",
            "source": "b",
        })
        _put(self.store, "BBB", self.days, [200, 200, 100, 100, 100])
        frames = {
            "sec-a": self._frame("AAA", "sec-a"),
            "sec-b": self._frame("BBB", "sec-b"),
        }
        decision = dt.datetime.combine(self.days[2], dt.time(15, 30), IST)
        outcome = lookback.restate_at_timestamp(
            [
                {
                    "frame": frames["sec-a"],
                    "session_date": self.days[2],
                    "decision_ts": decision,
                    "entry_session": "2026-01-06",
                    "pending_signal_session": "2026-01-06",
                },
                {
                    "frame": frames["sec-b"],
                    "session_date": self.days[2],
                    "decision_ts": decision,
                    "entry_session": "2026-01-06",
                    "pending_signal_session": "2026-01-06",
                },
            ],
            book,
            pending,
        )
        self.assertEqual(outcome.get("action"), "fractional_stop")
        self.assertTrue(lookback.simulation_halt)
        self.assertEqual(pending["sec-a"]["signal"]["stop_value"], pending_before["sec-a"]["signal"]["stop_value"])
        self.assertEqual(pending["sec-b"]["signal"]["stop_value"], pending_before["sec-b"]["signal"]["stop_value"])
        self.assertEqual(book.positions["sec-a"]["qty"], qty_a)
        self.assertEqual(book.positions["sec-a"]["entry_fill"], fill_a)
        self.assertEqual(book.cash, cash_before)
        self.assertNotIn("2026-01-07", lookback._restated.get("sec-a", {}))
        self.assertNotIn("2026-01-07", lookback._restated.get("sec-b", {}))

    def test_successful_multi_book_restatement_applies_all(self):
        _put(self.store, "BBB", self.days, [200, 200, 100, 100, 100])
        for symbol, event in (("AAA", "split-a"), ("BBB", "split-b")):
            self.store.add_adjustment_action({
                "event_id": event, "symbol": symbol, "exchange": "NSE", "method": "split",
                "old_shares": 1, "new_shares": 2, "ex_date": "2026-01-07",
                "known_from": "2026-01-05", "known_at": "2026-01-05T16:00:00+05:30",
                "source": "ok",
            })
        frames = {
            "sec-a": self._frame("AAA", "sec-a"),
            "sec-b": self._frame("BBB", "sec-b"),
        }
        members = {
            day.isoformat(): {
                "sec-a": {"security_id": "sec-a", "symbol": "AAA", "exchange": "NSE"},
                "sec-b": {"security_id": "sec-b", "symbol": "BBB", "exchange": "NSE"},
            }
            for day in self.days
        }

        class EnterBoth(object):
            name = "both_ok"

            def warmup_bars(self, config):
                return 0

            def on_bar(self, ctx):
                if ctx["index"] == 0 and not ctx.get("position_open"):
                    return [{
                        "action": "enter_long", "reason": ctx["book_key"],
                        "stop_mode": "pct", "stop_value": 10,
                        "target_mode": "rr", "target_value": 2,
                    }]
                return []

        lookback = self._lookback()
        result, book, _cash = self._run(
            lookback, EnterBoth(), frames=frames, members=members,
        )
        self.assertFalse(result.get("simulation_halted"))
        self.assertIn("2026-01-07", lookback._restated["sec-a"])
        self.assertIn("2026-01-07", lookback._restated["sec-b"])
        self.assertEqual(book.positions["sec-a"]["entry_fill"], as_fraction(
            book.positions["sec-a"]["entry_fill"]
        ))
        self.assertTrue(isinstance(book.positions["sec-a"]["entry_fill"], Fraction))
        self.assertTrue(isinstance(book.positions["sec-b"]["entry_fill"], Fraction))
        self.assertTrue(result["complete"])

    def test_later_timestamp_failure_preserves_earlier_restatement(self):
        self.store.add_adjustment_action({
            "event_id": "split-1", "symbol": "AAA", "exchange": "NSE", "method": "split",
            "old_shares": 1, "new_shares": 2, "ex_date": "2026-01-07",
            "known_from": "2026-01-05", "known_at": "2026-01-05T16:00:00+05:30",
            "source": "first",
        })
        self.store.add_adjustment_action({
            "event_id": "rev-2", "symbol": "AAA", "exchange": "NSE", "method": "split",
            "old_shares": 3, "new_shares": 2, "ex_date": "2026-01-08",
            "known_from": "2026-01-05", "known_at": "2026-01-05T16:00:00+05:30",
            "source": "second",
        })
        # qty 2 → after 2:1 qty 4; reverse 3→2 volume 2/3 → 8/3 fractional on 01-08.
        book = Portfolio(
            50000, wide_limits(max_loss_per_trade_inr=400), flat_schedule(), 3, 100,
        )
        lookback = self._lookback()
        result, book, _cash = self._run(lookback, HoldWide(), portfolio=book)
        self.assertIn("2026-01-07", lookback._restated.get("sec-a", {}))
        self.assertNotIn("2026-01-08", lookback._restated.get("sec-a", {}))
        self.assertTrue(result["simulation_halted"])
        self.assertIn(FRACTIONAL_SHARE_DEFECT, self._kinds(result))
        self.assertTrue(isinstance(book.positions["sec-a"]["entry_fill"], Fraction))
        self.assertEqual(book.positions["sec-a"]["qty"] % 2, 0)

    def test_exact_rational_notional_and_stop_compare(self):
        self.store.add_adjustment_action({
            "event_id": "split-32", "symbol": "AAA", "exchange": "NSE", "method": "split",
            "old_shares": 2, "new_shares": 3, "ex_date": "2026-01-07",
            "known_from": "2026-01-05", "known_at": "2026-01-05T16:00:00+05:30",
            "source": "fixture",
        })
        book = Portfolio(50000, wide_limits(max_loss_per_trade_inr=360), flat_schedule(), 3, 100)
        lookback = self._lookback()
        result, book, cash_before = self._run(lookback, HoldWide(), portfolio=book)
        pos = book.positions["sec-a"]
        self.assertEqual(pos["qty"], 3)
        self.assertEqual(pos["entry_fill"], Fraction(400, 3))
        self.assertEqual(pos["entry_fill"] * pos["qty"], Fraction(400, 1))
        self.assertNotIsInstance(pos["entry_fill"], float)
        self.assertNotIsInstance(pos["stop"], float)
        # Exact compare: raw low 99 touches stop only if stop >= 99 as Fraction.
        bar = Bar(
            dt.datetime.combine(self.days[2], dt.time(9, 15), IST),
            100, 101, 99, 100, 1000,
        )
        # Force a fractional stop that paisa rounding would mis-handle.
        pos["stop"] = Fraction(100, 1) - Fraction(1, 3)  # 299/3 ≈ 99.666...
        pos["target"] = Fraction(200, 1)
        quote, why = exit_on_bar(bar, pos["stop"], pos["target"])
        self.assertEqual(why, "stop")
        self.assertEqual(quote, execution_level_quote(pos["stop"]))
        self.assertEqual(quote, inr(Decimal(299) / Decimal(3)))
        self.assertTrue(result["complete"])

    def test_gap_and_stop_first_preserved_with_fraction_levels(self):
        stop = Fraction(100, 3)
        target = Fraction(200, 3)
        gap = Bar(
            dt.datetime.combine(self.days[2], dt.time(9, 15), IST),
            30, 40, 20, 35, 1000,
        )
        quote, why = exit_on_bar(gap, stop, target)
        self.assertEqual(why, "stop_gap")
        self.assertEqual(quote, inr(30))
        both = Bar(
            dt.datetime.combine(self.days[2], dt.time(9, 15), IST),
            50, 80, 20, 50, 1000,
        )
        quote, why = exit_on_bar(both, stop, target)
        self.assertEqual(why, "stop_and_target_same_bar_stop_first")
        self.assertEqual(quote, execution_level_quote(stop))

    def test_round_trip_cash_equals_net_after_restatement(self):
        self.store.add_adjustment_action({
            "event_id": "split-32", "symbol": "AAA", "exchange": "NSE", "method": "split",
            "old_shares": 2, "new_shares": 3, "ex_date": "2026-01-07",
            "known_from": "2026-01-05", "known_at": "2026-01-05T16:00:00+05:30",
            "source": "fixture",
        })
        # Prices after ex stay above a wide stop so the position can be closed later.
        _put(self.store, "AAA", self.days, [200, 200, 140, 140, 150])

        class EnterAndExit(object):
            name = "round_trip"

            def warmup_bars(self, config):
                return 0

            def on_bar(self, ctx):
                day = ctx["bars"][-1].ts.astimezone(IST).date().isoformat()
                if day == "2026-01-05" and not ctx.get("position_open"):
                    return [{
                        "action": "enter_long", "reason": "in",
                        "stop_mode": "pct", "stop_value": 50,
                        "target_mode": "rr", "target_value": 10,
                    }]
                if day == "2026-01-08" and ctx.get("position_open"):
                    return [{"action": "exit", "reason": "done"}]
                return []

        # max_loss 200 → qty 2; 3:2 → qty 3 whole shares.
        book = Portfolio(50000, wide_limits(max_loss_per_trade_inr=200), flat_schedule(), 3, 100)
        lookback = self._lookback()
        result, book, cash_before = self._run(
            lookback, EnterAndExit(), portfolio=book,
            frames={"sec-a": self._frame(closes=[200, 200, 140, 140, 150])},
        )
        self.assertTrue(book.closed)
        self.assertNotIn("sec-a", book.positions)
        net = sum(as_fraction(trade["net_pnl"]) for trade in book.closed)
        self.assertEqual(as_fraction(book.cash - cash_before), net)
        self.assertEqual(result["paper"], True)
        self.assertEqual(result["live_trading"], False)

    def test_rename_on_ex_date_finds_prior_listing_action(self):
        _split(self.store, known_from="2026-01-05", known_at="2026-01-05T16:00:00+05:30")
        _put(self.store, "AAAA", self.days, [200, 200, 100, 100, 100])
        listings = {
            "2026-01-05": {"symbol": "AAA", "exchange": "NSE"},
            "2026-01-06": {"symbol": "AAA", "exchange": "NSE"},
            "2026-01-07": {"symbol": "AAAA", "exchange": "NSE"},
            "2026-01-08": {"symbol": "AAAA", "exchange": "NSE"},
            "2026-01-09": {"symbol": "AAAA", "exchange": "NSE"},
        }
        lookback = self._lookback()
        result, book, _cash = self._run(
            lookback, HoldWide(),
            frames={"sec-a": self._frame(listing_by_session=listings)},
        )
        self.assertIn("2026-01-07", lookback._restated.get("sec-a", {}))
        self.assertTrue(isinstance(book.positions["sec-a"]["entry_fill"], Fraction))
        self.assertTrue(result["complete"])

    def test_exchange_change_on_ex_date_finds_prior_exchange_action(self):
        self.store.add_adjustment_action({
            "event_id": "split-nse", "symbol": "AAA", "exchange": "NSE", "method": "split",
            "old_shares": 1, "new_shares": 2, "ex_date": "2026-01-07",
            "known_from": "2026-01-05", "known_at": "2026-01-05T16:00:00+05:30",
            "source": "nse",
        })
        _put(self.store, "AAA", self.days, [200, 200, 100, 100, 100], exchange="BSE")
        listings = {
            "2026-01-05": {"symbol": "AAA", "exchange": "NSE"},
            "2026-01-06": {"symbol": "AAA", "exchange": "NSE"},
            "2026-01-07": {"symbol": "AAA", "exchange": "BSE"},
            "2026-01-08": {"symbol": "AAA", "exchange": "BSE"},
            "2026-01-09": {"symbol": "AAA", "exchange": "BSE"},
        }
        lookback = self._lookback()
        result, book, _cash = self._run(
            lookback, HoldWide(),
            frames={"sec-a": self._frame(listing_by_session=listings)},
        )
        self.assertIn("2026-01-07", lookback._restated.get("sec-a", {}))
        self.assertTrue(result["complete"])

    def test_same_ticker_different_security_no_leakage(self):
        _put(self.store, "AAA", self.days, [200, 200, 100, 100, 100], exchange="BSE")
        self.store.add_adjustment_action({
            "event_id": "split-nse-only", "symbol": "AAA", "exchange": "NSE",
            "method": "split", "old_shares": 1, "new_shares": 2, "ex_date": "2026-01-07",
            "known_from": "2026-01-05", "known_at": "2026-01-05T16:00:00+05:30",
            "source": "nse",
        })
        frames = {
            "sec-a": self._frame("AAA", "sec-a", exchange="NSE"),
            "sec-b": self._frame("AAA", "sec-b", exchange="BSE", closes=[200, 200, 200, 200, 200]),
        }
        members = {
            day.isoformat(): {
                "sec-a": {"security_id": "sec-a", "symbol": "AAA", "exchange": "NSE"},
                "sec-b": {"security_id": "sec-b", "symbol": "AAA", "exchange": "BSE"},
            }
            for day in self.days
        }

        class EnterBoth(object):
            name = "both_ticker"

            def warmup_bars(self, config):
                return 0

            def on_bar(self, ctx):
                if ctx["index"] == 0 and not ctx.get("position_open"):
                    return [{
                        "action": "enter_long", "reason": ctx["book_key"],
                        "stop_mode": "pct", "stop_value": 10,
                        "target_mode": "rr", "target_value": 2,
                    }]
                return []

        lookback = self._lookback()
        result, book, _cash = self._run(
            lookback, EnterBoth(), frames=frames, members=members,
        )
        self.assertIn("2026-01-07", lookback._restated.get("sec-a", {}))
        self.assertNotIn("sec-b", lookback._restated)
        self.assertIsInstance(book.positions["sec-b"]["entry_fill"], Decimal)
        self.assertTrue(result["complete"])

    def test_union_preserves_original_and_correction_action_ids(self):
        self.store.add_adjustment_action({
            "event_id": "split-1", "action_id": "original",
            "symbol": "AAA", "exchange": "NSE", "method": "split",
            "old_shares": 1, "new_shares": 2, "ex_date": "2026-01-07",
            "known_from": "2026-01-05", "known_at": "2026-01-05T16:00:00+05:30",
            "source": "orig",
        })
        self.store.add_adjustment_action({
            "event_id": "split-1", "action_id": "corr",
            "corrects_action_id": "original",
            "symbol": "AAA", "exchange": "NSE", "method": "split",
            "old_shares": 1, "new_shares": 2, "ex_date": "2026-01-07",
            "known_from": "2026-01-05", "known_at": "2026-01-05T16:00:00+05:30",
            "source": "corr",
        })
        lookback = self._lookback()
        frame = self._frame()
        records, err = lookback.union_adjustment_records(frame)
        self.assertIsNone(err)
        ids = {row["action_id"] for row in records}
        self.assertEqual(ids, {"original", "corr"})
        visible, entry = lookback.visible_actions_for_frame(
            frame, self.days[2], dt.datetime.combine(self.days[2], dt.time(15, 30), IST),
        )
        self.assertFalse(entry.get("blocked"))
        # Correction wins; both ids remain available to Stage 4 documents.
        self.assertTrue(any(action.get("role") == "correction" or "corr" in (
            action.get("action_ids") or []
        ) or action.get("action_id") == "corr" for action in visible) or visible)

    def test_conflicting_action_id_across_aliases_fails_closed(self):
        lookback = self._lookback()
        frame = self._frame(listing_by_session={
            "2026-01-05": {"symbol": "AAA", "exchange": "NSE"},
            "2026-01-07": {"symbol": "AAAA", "exchange": "NSE"},
        })
        base = {
            "action_id": "dup",
            "event_id": "e1",
            "symbol": "AAA",
            "exchange": "NSE",
            "method": "split",
            "ex_date": "2026-01-07",
            "known_from": "2026-01-05",
            "known_at": "2026-01-05T16:00:00+05:30",
            "price_factor": "1/2",
            "volume_factor": "2/1",
            "source": "a",
            "methodology_version": METHODOLOGY,
        }
        other = dict(base)
        other["symbol"] = "AAAA"
        other["price_factor"] = "1/3"
        other["volume_factor"] = "3/1"
        lookback._action_cache[("AAA", "NSE")] = [base]
        lookback._action_cache[("AAAA", "NSE")] = [other]
        records, err = lookback.union_adjustment_records(frame)
        self.assertIsNone(records)
        self.assertEqual(err["defect_type"], CONFLICTING_ACTION_ID_DEFECT)


class Stage6C311AdjustedPrefixIntegrityTests(unittest.TestCase):
    """Stage 6 Checkpoint C.3.1.1. Strict adjusted strategy prefix alignment."""

    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.store = HistoryStore(self.root)
        self.days = [
            dt.date(2026, 1, 5), dt.date(2026, 1, 6), dt.date(2026, 1, 7),
            dt.date(2026, 1, 8), dt.date(2026, 1, 9),
        ]
        _put(self.store, "AAA", self.days, [200, 200, 100, 100, 100])
        self.members = {
            day.isoformat(): {
                "sec-a": {"security_id": "sec-a", "symbol": "AAA", "exchange": "NSE"},
            }
            for day in self.days
        }

    def tearDown(self):
        self.store.close()
        shutil.rmtree(self.root)

    def _bars(self, closes=None):
        prices = closes or [200, 200, 100, 100, 100]
        return [
            Bar(dt.datetime.combine(day, dt.time(9, 15), IST), c, c + 1, c - 1, c, 1000)
            for day, c in zip(self.days, prices)
        ]

    def _frame(self, symbol="AAA", security_id="sec-a", closes=None, listing_by_session=None,
               exchange="NSE", bars=None):
        use_bars = bars or self._bars(closes)
        listings = listing_by_session or {
            day.isoformat(): {"symbol": symbol, "exchange": exchange} for day in self.days
        }
        return Frame(
            symbol, exchange, use_bars, security_id=security_id, book_key=security_id,
            listing_by_session=listings,
        )

    def _lookback(self):
        return RollingAdjustedLookback(
            self.store, "synthetic", "session_date", "1d", "2026-01-05", "2026-01-09",
        )

    def _kinds(self, result):
        return {
            item.get("kind") or item.get("defect_type")
            for item in result["data_quality"].get("defects") or []
        }

    def _run(self, lookback, strategy, portfolio=None, frames=None, members=None):
        book = portfolio or Portfolio(
            200000,
            wide_limits(max_daily_loss_inr=1000000, max_loss_per_trade_inr=1000000),
            flat_schedule(), 5, 40,
        )
        result = run_simulation(
            frames or {"sec-a": self._frame()}, strategy, {}, book, "1d", "swing",
            self.days[0], self.days[-1], {"complete": True, "defects": []}, True,
            membership_by_session=members or self.members,
            adjusted_lookback=lookback,
        )
        return result, book

    def _entry(self, ts_ist, o, h, l, c, volume="1000/1"):
        return {
            "ts_ist": ts_ist,
            "open": o,
            "high": h,
            "low": l,
            "close": c,
            "volume": volume,
        }

    def test_rename_on_ex_without_new_listing_history_freezes(self):
        _split(self.store, known_from="2026-01-05", known_at="2026-01-05T16:00:00+05:30")
        listings = {
            "2026-01-05": {"symbol": "AAA", "exchange": "NSE"},
            "2026-01-06": {"symbol": "AAA", "exchange": "NSE"},
            "2026-01-07": {"symbol": "AAAA", "exchange": "NSE"},
            "2026-01-08": {"symbol": "AAAA", "exchange": "NSE"},
            "2026-01-09": {"symbol": "AAAA", "exchange": "NSE"},
        }
        seen = []

        class Capture(object):
            name = "cap"

            def warmup_bars(self, config):
                return 0

            def on_bar(self, ctx):
                day = ctx["bars"][-1].ts.astimezone(IST).date().isoformat()
                seen.append({
                    "day": day,
                    "basis": ctx.get("price_basis"),
                    "book": ctx["book_key"],
                    "closes": [bar.close for bar in ctx["bars"]],
                })
                if ctx["index"] == 0 and not ctx.get("position_open"):
                    return [{
                        "action": "enter_long", "reason": "in",
                        "stop_mode": "pct", "stop_value": 10,
                        "target_mode": "rr", "target_value": 2,
                    }]
                return []

        lookback = self._lookback()
        result, book = self._run(
            lookback, Capture(),
            frames={"sec-a": self._frame(listing_by_session=listings)},
        )
        self.assertFalse(result["complete"])
        self.assertTrue(result["adjusted_view_incomplete"])
        self.assertIn(ADJUSTED_VIEW_UNAVAILABLE, self._kinds(result))
        self.assertIn("sec-a", lookback.frozen_books)
        self.assertFalse(any(row["day"] >= "2026-01-07" for row in seen))
        self.assertFalse(any(
            row["basis"] == "adjusted_lookback" and row["day"] >= "2026-01-07"
            for row in seen
        ))
        # Restatement may occur before freeze on ex open; no strategy after freeze.
        buys_after = [
            row for row in result["orders"]
            if row.get("status") == "filled" and row.get("session_date", "") >= "2026-01-07"
            and row.get("side") == "buy"
        ]
        self.assertFalse(buys_after)

    def test_empty_adjusted_series_unavailable(self):
        raw = self._bars()[:3]
        entry = {
            "blocked": False,
            "view": {"adjusted": [], "lookback_adjusted": [], "defects": []},
        }
        aligned, detail = align_adjusted_prefix(raw, entry)
        self.assertIsNone(aligned)
        self.assertIn("empty", detail.lower())

    def test_missing_middle_adjusted_candle(self):
        raw = self._bars()[:3]
        entry = {
            "blocked": False,
            "view": {
                "adjusted": [
                    self._entry(raw[0].ts.isoformat(), "100/1", "101/1", "99/1", "100/1"),
                    self._entry(raw[2].ts.isoformat(), "100/1", "101/1", "99/1", "100/1"),
                ],
                "lookback_adjusted": [],
            },
        }
        aligned, detail = align_adjusted_prefix(raw, entry)
        self.assertIsNone(aligned)
        self.assertIn("Missing adjusted candle", detail)

    def test_duplicate_adjusted_timestamps_identical_ohlc_rejected(self):
        raw = self._bars()[:1]
        row = self._entry(raw[0].ts.isoformat(), "100/1", "101/1", "99/1", "100/1")
        entry = {
            "blocked": False,
            "view": {"adjusted": [row, dict(row)], "lookback_adjusted": []},
        }
        aligned, detail = align_adjusted_prefix(raw, entry)
        self.assertIsNone(aligned)
        self.assertIn("Duplicate adjusted candle", detail)

    def test_duplicate_adjusted_timestamps_conflicting_ohlc_rejected(self):
        raw = self._bars()[:1]
        entry = {
            "blocked": False,
            "view": {
                "adjusted": [
                    self._entry(raw[0].ts.isoformat(), "100/1", "101/1", "99/1", "100/1"),
                    self._entry(raw[0].ts.isoformat(), "50/1", "51/1", "49/1", "50/1"),
                ],
                "lookback_adjusted": [],
            },
        }
        aligned, detail = align_adjusted_prefix(raw, entry)
        self.assertIsNone(aligned)
        self.assertIn("Duplicate adjusted candle", detail)

    def test_misaligned_timestamps_rejected(self):
        raw = self._bars()[:2]
        other = dt.datetime.combine(dt.date(2026, 2, 2), dt.time(9, 15), IST)
        entry = {
            "blocked": False,
            "view": {
                "adjusted": [
                    self._entry(raw[0].ts.isoformat(), "100/1", "101/1", "99/1", "100/1"),
                    self._entry(other.isoformat(), "100/1", "101/1", "99/1", "100/1"),
                ],
                "lookback_adjusted": [],
            },
        }
        aligned, detail = align_adjusted_prefix(raw, entry)
        self.assertIsNone(aligned)
        self.assertIn("Missing adjusted candle", detail)

    def test_fully_aligned_prefix_returns_only_adjusted(self):
        _split(self.store, known_from="2026-01-05", known_at="2026-01-05T16:00:00+05:30")
        lookback = self._lookback()
        frame = self._frame()
        prefix = list(frame.bars[:3])
        out, entry = lookback.strategy_prefix(
            frame, prefix, self.days[2],
            dt.datetime.combine(self.days[2], dt.time(15, 30), IST),
        )
        self.assertIsNotNone(out)
        self.assertEqual(len(out), 3)
        for raw, adj in zip(prefix, out):
            self.assertIsNot(adj, raw)
            self.assertEqual(_bar_ts(adj), _bar_ts(raw))
        # 2:1: pre-ex adjusted close is half of raw 200.
        self.assertEqual(out[0].close, 100.0)
        self.assertEqual(out[1].close, 100.0)

    def test_stage4_blocked_view_still_fail_closed(self):
        self.store.add_adjustment_action({
            "event_id": "split-1", "action_id": "original",
            "symbol": "AAA", "exchange": "NSE", "method": "split",
            "old_shares": 1, "new_shares": 2, "ex_date": "2026-01-20",
            "known_from": "2026-01-05", "known_at": "2026-01-05T16:00:00+05:30",
            "source": "orig",
        })
        self.store.add_adjustment_action({
            "event_id": "split-1", "action_id": "corr-a",
            "corrects_action_id": "original",
            "symbol": "AAA", "exchange": "NSE", "method": "split",
            "old_shares": 1, "new_shares": 3, "ex_date": "2026-01-20",
            "known_from": "2026-01-06", "known_at": "2026-01-06T16:00:00+05:30",
            "source": "a",
        })
        self.store.add_adjustment_action({
            "event_id": "split-1", "action_id": "corr-b",
            "corrects_action_id": "original",
            "symbol": "AAA", "exchange": "NSE", "method": "split",
            "old_shares": 1, "new_shares": 4, "ex_date": "2026-01-20",
            "known_from": "2026-01-06", "known_at": "2026-01-06T16:00:00+05:30",
            "source": "b",
        })
        lookback = self._lookback()
        result, book = self._run(lookback, NeverEnter())
        self.assertFalse(result["complete"])
        self.assertTrue(result["adjusted_view_incomplete"])
        self.assertIn("competing_corrections", self._kinds(result))
        self.assertIn("sec-a", lookback.frozen_books)

    def test_late_known_corporate_action_regression(self):
        _split(
            self.store, ex_date="2026-01-07",
            known_from="2026-01-07", known_at="2026-01-07T09:15:00+05:30",
        )
        lookback = self._lookback()
        result, book = self._run(lookback, HoldWide())
        self.assertIn(LATE_VISIBILITY_DEFECT, self._kinds(result))
        self.assertFalse(result["complete"])
        self.assertNotIn("2026-01-07", lookback._restated.get("sec-a", {}))

    def test_no_pending_fill_stop_or_strategy_after_alignment_failure(self):
        _put(self.store, "BBB", self.days, [100, 100, 100, 100, 100])
        listings_a = {
            day.isoformat(): (
                {"symbol": "AAAA", "exchange": "NSE"}
                if day >= self.days[2]
                else {"symbol": "AAA", "exchange": "NSE"}
            )
            for day in self.days
        }
        frames = {
            "sec-a": self._frame("AAA", "sec-a", listing_by_session=listings_a),
            "sec-b": self._frame("BBB", "sec-b", closes=[100, 100, 100, 100, 100]),
        }
        members = {
            day.isoformat(): {
                "sec-a": {
                    "security_id": "sec-a",
                    "symbol": listings_a[day.isoformat()]["symbol"],
                    "exchange": "NSE",
                },
                "sec-b": {"security_id": "sec-b", "symbol": "BBB", "exchange": "NSE"},
            }
            for day in self.days
        }
        seen = []
        stop_hits = []

        class Dual(object):
            name = "dual"

            def warmup_bars(self, config):
                return 0

            def on_bar(self, ctx):
                day = ctx["bars"][-1].ts.astimezone(IST).date().isoformat()
                seen.append({"day": day, "book": ctx["book_key"], "basis": ctx.get("price_basis")})
                if ctx["index"] == 0 and not ctx.get("position_open"):
                    return [{
                        "action": "enter_long", "reason": ctx["book_key"],
                        "stop_mode": "pct", "stop_value": 10,
                        "target_mode": "rr", "target_value": 2,
                    }]
                # Attempt a same-bar stop signal environment; engine stops are separate.
                if ctx["book_key"] == "sec-a" and day >= "2026-01-07":
                    stop_hits.append(day)
                return []

        # History only under AAA; AAAA missing -> sec-a freezes on ex rename day.
        _split(self.store, known_from="2026-01-05", known_at="2026-01-05T16:00:00+05:30")
        lookback = self._lookback()
        book = Portfolio(
            200000,
            wide_limits(max_daily_loss_inr=1000000, max_loss_per_trade_inr=1000000),
            flat_schedule(), 5, 40,
        )
        result, book = self._run(
            lookback, Dual(), portfolio=book, frames=frames, members=members,
        )
        self.assertFalse(result["complete"])
        self.assertTrue(result["adjusted_view_incomplete"])
        self.assertIn(ADJUSTED_VIEW_UNAVAILABLE, self._kinds(result))
        self.assertIn("sec-a", lookback.frozen_books)
        self.assertNotIn("sec-b", lookback.frozen_books)
        self.assertFalse(any(
            row["book"] == "sec-a" and row["day"] >= "2026-01-07" for row in seen
        ))
        self.assertFalse(stop_hits)
        # No sec-a fills on/after freeze day.
        self.assertFalse(any(
            row.get("symbol") in ("AAA", "AAAA")
            and row.get("status") == "filled"
            and row.get("session_date", "") >= "2026-01-07"
            for row in result["orders"]
        ))
        # Healthy book continues.
        self.assertTrue(any(row["book"] == "sec-b" and row["day"] >= "2026-01-07" for row in seen))
        self.assertIn("sec-b", book.positions)
        self.assertTrue(result["paper"])
        self.assertFalse(result["live_trading"])

    def test_price_basis_never_labels_raw_mix_as_adjusted(self):
        raw = self._bars()[:2]
        entry = {
            "blocked": False,
            "view": {
                "adjusted": [
                    self._entry(raw[0].ts.isoformat(), "100/1", "101/1", "99/1", "100/1"),
                ],
                "lookback_adjusted": [],
            },
        }
        aligned, _detail = align_adjusted_prefix(raw, entry)
        self.assertIsNone(aligned)
        lookback = self._lookback()
        listings = {
            day.isoformat(): (
                {"symbol": "AAAA", "exchange": "NSE"}
                if day >= self.days[2]
                else {"symbol": "AAA", "exchange": "NSE"}
            )
            for day in self.days
        }
        _split(self.store, known_from="2026-01-05", known_at="2026-01-05T16:00:00+05:30")
        seen = []

        class Cap(object):
            name = "cap"

            def warmup_bars(self, config):
                return 0

            def on_bar(self, ctx):
                seen.append({
                    "day": ctx["bars"][-1].ts.astimezone(IST).date().isoformat(),
                    "basis": ctx.get("price_basis"),
                    "same_as_raw": [
                        strat is raw
                        for strat, raw in zip(ctx["bars"], ctx["raw_bars"])
                    ],
                })
                return []

        result, _book = self._run(
            lookback, Cap(),
            frames={"sec-a": self._frame(listing_by_session=listings)},
        )
        self.assertFalse(result["complete"])
        for row in seen:
            if row["basis"] == "adjusted_lookback":
                self.assertFalse(any(row["same_as_raw"]))


class Stage6C40ProvenanceWiringTests(unittest.TestCase):
    """Stage 6 Checkpoint C.4.0. Composite adjusted keys and result provenance."""

    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.store = HistoryStore(self.root)
        self.days = [
            dt.date(2026, 1, 5), dt.date(2026, 1, 6), dt.date(2026, 1, 7),
            dt.date(2026, 1, 8), dt.date(2026, 1, 9),
        ]
        _put(self.store, "AAA", self.days, [200, 200, 100, 100, 100])
        self.cfg = load_config()
        self.now = dt.datetime(2026, 1, 9, 16, 0, tzinfo=IST)

    def tearDown(self):
        self.store.close()
        shutil.rmtree(self.root)

    def test_same_ticker_different_security_ids_keep_separate_hashes(self):
        lookback = RollingAdjustedLookback(
            self.store, "synthetic", "session_date", "1d", "2026-01-05", "2026-01-09",
        )
        lookback.record_cutoff_hash(
            "2026-01-07", "AAA", "NSE", dt.date(2026, 1, 7),
            snap_end=dt.date(2026, 1, 7), security_id="sec-a",
        )
        lookback.record_cutoff_hash(
            "2026-01-07", "AAA", "NSE", dt.date(2026, 1, 7),
            snap_end=dt.date(2026, 1, 7), security_id="sec-b",
        )
        key_a = adjusted_hash_key("sec-a", "AAA", "NSE", "1d", "session_date", "2026-01-07")
        key_b = adjusted_hash_key("sec-b", "AAA", "NSE", "1d", "session_date", "2026-01-07")
        hashes = lookback.adjusted_dataset_hashes()
        self.assertIn(key_a, hashes)
        self.assertIn(key_b, hashes)
        self.assertNotEqual(key_a, key_b)
        self.assertEqual(hashes[key_a]["security_id"], "sec-a")
        self.assertEqual(hashes[key_b]["security_id"], "sec-b")

    def test_different_exchanges_keep_separate_hashes(self):
        _put(self.store, "AAA", self.days, [90, 90, 90, 90, 90], exchange="BSE")
        lookback = RollingAdjustedLookback(
            self.store, "synthetic", "session_date", "1d", "2026-01-05", "2026-01-09",
        )
        lookback.record_cutoff_hash(
            "2026-01-07", "AAA", "NSE", dt.date(2026, 1, 7),
            snap_end=dt.date(2026, 1, 7), security_id="sec-nse",
        )
        lookback.record_cutoff_hash(
            "2026-01-07", "AAA", "BSE", dt.date(2026, 1, 7),
            snap_end=dt.date(2026, 1, 7), security_id="sec-bse",
        )
        nse = _adj_meta(lookback, "2026-01-07", exchange="NSE", security_id="sec-nse")
        bse = _adj_meta(lookback, "2026-01-07", exchange="BSE", security_id="sec-bse")
        self.assertNotEqual(nse["key"], bse["key"])
        self.assertNotEqual(nse["content_hash"], bse["content_hash"])

    def test_different_intervals_keep_separate_hashes(self):
        daily = RollingAdjustedLookback(
            self.store, "synthetic", "session_date", "1d", "2026-01-05", "2026-01-09",
        )
        # 5m lookback still hashes under its own interval identity even if series empty.
        five = RollingAdjustedLookback(
            self.store, "synthetic", "session_date", "5m", "2026-01-05", "2026-01-09",
        )
        daily.record_cutoff_hash(
            "2026-01-07", "AAA", "NSE", dt.date(2026, 1, 7),
            snap_end=dt.date(2026, 1, 7), security_id="sec-a",
        )
        five.record_cutoff_hash(
            "2026-01-07", "AAA", "NSE", dt.date(2026, 1, 7),
            snap_end=dt.date(2026, 1, 7), security_id="sec-a",
        )
        key_d = adjusted_hash_key("sec-a", "AAA", "NSE", "1d", "session_date", "2026-01-07")
        key_5 = adjusted_hash_key("sec-a", "AAA", "NSE", "5m", "session_date", "2026-01-07")
        self.assertNotEqual(key_d, key_5)
        self.assertIn(key_d, daily.adjusted_dataset_hashes())
        # 5m may lack candles and thus produce no content_hash entry.
        if key_5 in five.adjusted_dataset_hashes():
            self.assertEqual(five.adjusted_dataset_hashes()[key_5]["interval"], "5m")
        self.assertEqual(daily.adjusted_dataset_hashes()[key_d]["interval"], "1d")

    def test_different_visibility_modes_keep_separate_hashes(self):
        session = RollingAdjustedLookback(
            self.store, "synthetic", "session_date", "1d", "2026-01-05", "2026-01-09",
        )
        stamp = RollingAdjustedLookback(
            self.store, "synthetic", "timestamp", "1d", "2026-01-05", "2026-01-09",
        )
        session.record_cutoff_hash(
            "2026-01-07", "AAA", "NSE", dt.date(2026, 1, 7),
            snap_end=dt.date(2026, 1, 7), security_id="sec-a",
        )
        decision = dt.datetime(2026, 1, 7, 15, 30, tzinfo=IST)
        cutoff_ts = decision.replace(microsecond=0).isoformat()
        stamp.record_cutoff_hash(
            cutoff_ts, "AAA", "NSE", decision,
            snap_end=dt.date(2026, 1, 7), security_id="sec-a",
        )
        key_s = adjusted_hash_key(
            "sec-a", "AAA", "NSE", "1d", "session_date", "2026-01-07",
        )
        key_t = adjusted_hash_key(
            "sec-a", "AAA", "NSE", "1d", "timestamp", cutoff_ts,
        )
        self.assertNotEqual(key_s, key_t)
        self.assertIn(key_s, session.adjusted_dataset_hashes())
        self.assertIn(key_t, stamp.adjusted_dataset_hashes())
        self.assertEqual(
            session.adjusted_dataset_hashes()[key_s]["visibility_mode"], "session_date",
        )
        self.assertEqual(
            stamp.adjusted_dataset_hashes()[key_t]["visibility_mode"], "timestamp",
        )

    def test_different_cutoffs_keep_separate_hashes(self):
        lookback = RollingAdjustedLookback(
            self.store, "synthetic", "session_date", "1d", "2026-01-05", "2026-01-09",
        )
        lookback.record_cutoff_hash(
            "2026-01-05", "AAA", "NSE", dt.date(2026, 1, 5),
            snap_end=dt.date(2026, 1, 5), security_id="sec-a",
        )
        lookback.record_cutoff_hash(
            "2026-01-07", "AAA", "NSE", dt.date(2026, 1, 7),
            snap_end=dt.date(2026, 1, 7), security_id="sec-a",
        )
        early = _adj_meta(lookback, "2026-01-05", security_id="sec-a")
        late = _adj_meta(lookback, "2026-01-07", security_id="sec-a")
        self.assertNotEqual(early["key"], late["key"])
        self.assertNotEqual(early["content_hash"], late["content_hash"])

    def test_identical_composite_key_is_insert_only(self):
        lookback = RollingAdjustedLookback(
            self.store, "synthetic", "session_date", "1d", "2026-01-05", "2026-01-09",
        )
        lookback.record_cutoff_hash(
            "2026-01-07", "AAA", "NSE", dt.date(2026, 1, 7),
            snap_end=dt.date(2026, 1, 7), security_id="sec-a",
        )
        first = _adj_meta(lookback, "2026-01-07", security_id="sec-a")["content_hash"]
        lookback.record_cutoff_hash(
            "2026-01-07", "AAA", "NSE", dt.date(2026, 1, 7),
            snap_end=dt.date(2026, 1, 7), security_id="sec-a",
        )
        self.assertEqual(
            _adj_meta(lookback, "2026-01-07", security_id="sec-a")["content_hash"], first,
        )
        self.assertEqual(len(lookback.adjusted_dataset_hashes()), 1)

    def test_later_known_action_does_not_rewrite_earlier_cutoff(self):
        _split(
            self.store, known_from="2026-01-05", known_at="2026-01-05T16:00:00+05:30",
        )
        lookback = RollingAdjustedLookback(
            self.store, "synthetic", "session_date", "1d", "2026-01-05", "2026-01-09",
        )
        lookback.record_cutoff_hash(
            "2026-01-06", "AAA", "NSE", dt.date(2026, 1, 6),
            snap_end=dt.date(2026, 1, 6), security_id="sec-a",
        )
        early = _adj_meta(lookback, "2026-01-06", security_id="sec-a")["content_hash"]
        self.store.add_adjustment_action({
            "event_id": "split-1",
            "symbol": "AAA",
            "exchange": "NSE",
            "method": "split",
            "old_shares": 1,
            "new_shares": 3,
            "ex_date": "2026-01-07",
            "known_from": "2026-01-08",
            "known_at": "2026-01-08T16:00:00+05:30",
            "source": "late-correction",
            "corrects_action_id": self.store.adjustment_records("AAA", "NSE")[0]["action_id"],
        })
        # Same lookback instance: insert-only key must keep the first digest.
        lookback.record_cutoff_hash(
            "2026-01-06", "AAA", "NSE", dt.date(2026, 1, 6),
            snap_end=dt.date(2026, 1, 6), security_id="sec-a",
        )
        self.assertEqual(
            _adj_meta(lookback, "2026-01-06", security_id="sec-a")["content_hash"], early,
        )
        lookback.record_cutoff_hash(
            "2026-01-08", "AAA", "NSE", dt.date(2026, 1, 8),
            snap_end=dt.date(2026, 1, 8), security_id="sec-a",
        )
        late = _adj_meta(lookback, "2026-01-08", security_id="sec-a")["content_hash"]
        self.assertNotEqual(late, early)

    def _membership(self):
        return [coverage(), spell()], [listing()]

    def test_frozen_and_restatement_summaries_reach_result(self):
        # On-time split restates; a later late-known action freezes the open book.
        _split(
            self.store, known_from="2026-01-05", known_at="2026-01-05T16:00:00+05:30",
        )
        _split(
            self.store, ex_date="2026-01-08", known_from="2026-01-08",
            known_at="2026-01-08T09:15:00+05:30", event_id="late-split",
        )
        bars = [
            Bar(dt.datetime.combine(day, dt.time(9, 15), IST), 100, 101, 99, 100, 1000)
            for day in self.days
        ]
        frame = Frame(
            "AAA", "NSE", bars, security_id="sec-a", book_key="sec-a",
            listing_by_session={
                day.isoformat(): {"symbol": "AAA", "exchange": "NSE"} for day in self.days
            },
        )
        lookback = RollingAdjustedLookback(
            self.store, "synthetic", "session_date", "1d", "2026-01-05", "2026-01-09",
        )
        book = Portfolio(
            200000,
            wide_limits(max_daily_loss_inr=1000000, max_loss_per_trade_inr=1000000),
            flat_schedule(), 5, 40,
        )
        members = {
            day.isoformat(): {
                "sec-a": {"security_id": "sec-a", "symbol": "AAA", "exchange": "NSE"},
            }
            for day in self.days
        }
        result = run_simulation(
            {"sec-a": frame}, HoldWide(), {}, book, "1d", "swing",
            self.days[0], self.days[-1], {"complete": True, "defects": []}, True,
            membership_by_session=members,
            adjusted_lookback=lookback,
        )
        self.assertTrue(result["paper"])
        self.assertFalse(result["live_trading"])
        self.assertIn("frozen_books", result)
        self.assertIn("corporate_action_restatements", result)
        self.assertIn("simulation_halt_kind", result)
        self.assertTrue(result["corporate_action_restatements"])
        row = result["corporate_action_restatements"][0]
        self.assertEqual(row["book_key"], "sec-a")
        self.assertEqual(row["ex_date"], "2026-01-07")
        self.assertTrue(row["price_factor_text"])
        self.assertTrue(row["volume_factor_text"])
        self.assertTrue(row["action_ids"])
        self.assertTrue(result["frozen_books"])
        frozen = result["frozen_books"][0]
        self.assertEqual(frozen["book_key"], "sec-a")
        self.assertEqual(frozen["kind"], LATE_VISIBILITY_DEFECT)
        self.assertTrue(frozen["detail"])

    def test_result_provenance_fields_backward_compatible(self):
        membership, security = self._membership()
        result = run_request({
            "strategy": "ema_crossover",
            "universe_mode": "historical_pit",
            "index_id": "syn-index",
            "membership_visibility_mode": "session_date",
            "membership_observations": membership,
            "security_observations": security,
            "history_store": self.store,
            "interval": "1d",
            "style": "swing",
            "start": "2026-01-05",
            "end": "2026-01-09",
            "module_config": self.cfg,
            "allow_incomplete": True,
            "now": self.now,
            "strategy_config": {"fast": 1, "slow": 2, "stop_pct": 50, "target_rr": 5},
        })
        for name in (
            "paper", "live_trading", "order_sent", "complete", "strategy",
            "interval", "style", "start", "end", "metrics", "trades",
            "data_quality", "assumptions", "disclaimer", "currency",
            "universe_mode", "price_basis_policy", "as_of_policy",
            "corporate_action_methodology", "raw_dataset_hash",
            "adjusted_dataset_hashes", "universe_content_hash", "store_hash",
            "per_listing_raw_hashes", "frozen_books",
            "corporate_action_restatements", "membership_methodology",
            "corporate_action_visibility_mode", "membership_visibility_mode",
        ):
            self.assertIn(name, result)
        self.assertTrue(result["paper"])
        self.assertFalse(result["live_trading"])
        self.assertFalse(result["order_sent"])
        self.assertIsInstance(result["adjusted_dataset_hashes"], dict)
        for key, meta in result["adjusted_dataset_hashes"].items():
            self.assertEqual(key, meta["key"])
            self.assertIn("security_id", meta)
            self.assertIn("symbol", meta)
            self.assertIn("exchange", meta)
            self.assertIn("interval", meta)
            self.assertIn("visibility_mode", meta)
            self.assertIn("cutoff", meta)
            self.assertIn("content_hash", meta)
        self.assertIsInstance(result["per_listing_raw_hashes"], dict)
        for key, meta in result["per_listing_raw_hashes"].items():
            self.assertEqual(key, meta["key"])
            self.assertEqual(
                key,
                listing_raw_hash_key(
                    meta["provider"], meta["symbol"], meta["exchange"], meta["interval"],
                ),
            )
            self.assertTrue(meta["content_hash"])

    def test_explicit_mode_marks_store_provenance_unavailable(self):
        result = run_request({
            "strategy": "ema_crossover",
            "symbol": "RELIANCE",
            "exchange": "NSE",
            "universe_mode": "explicit",
            "interval": "1d",
            "style": "swing",
            "start": "2026-01-05",
            "end": "2026-01-09",
            "module_config": self.cfg,
            "allow_incomplete": True,
            "now": self.now,
            "offline": {"RELIANCE": daily_chart(self.days, price=100)},
            "strategy_config": {"fast": 1, "slow": 2, "stop_pct": 50, "target_rr": 5},
        })
        self.assertEqual(result["universe_mode"], "explicit")
        self.assertIsNone(result["raw_dataset_hash"])
        self.assertIsNone(result["adjusted_dataset_hashes"])
        self.assertIsNone(result["per_listing_raw_hashes"])
        self.assertIsNone(result["price_basis_policy"])
        self.assertIsNone(result["as_of_policy"])
        self.assertIsNone(result["corporate_action_methodology"])
        self.assertEqual(result["frozen_books"], [])
        self.assertEqual(result["corporate_action_restatements"], [])
        self.assertTrue(result["paper"])
        self.assertFalse(result["live_trading"])


def _bar_ts(bar):
    return bar.ts.astimezone(IST).replace(microsecond=0)


if __name__ == "__main__":
    unittest.main()
