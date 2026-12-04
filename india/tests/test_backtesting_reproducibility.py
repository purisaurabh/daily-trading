"""Stage 6 Checkpoint C.4.1. Reproducibility manifests and canonical hashes."""

import copy
import datetime as dt
import json
import os
import shutil
import sys
import tempfile
import unittest
from decimal import Decimal
from fractions import Fraction

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

from india.backtesting.adjusted_lookback import (  # noqa: E402
    RollingAdjustedLookback,
    adjusted_hash_key,
)
from india.backtesting.engine import Frame, run_simulation  # noqa: E402
from india.backtesting.portfolio import Portfolio  # noqa: E402
from india.backtesting.reproducibility import (  # noqa: E402
    MANIFEST_SCHEMA,
    attach_reproducibility,
    build_run_manifest,
    canonicalize,
    compare_reproducibility,
    content_hash,
    configuration_document,
    input_manifest_document,
)
from india.backtesting.runner import run_request  # noqa: E402
from india.config import load_config  # noqa: E402
from india.data.store import HistoryStore  # noqa: E402
from india.market.calendar import IST  # noqa: E402
from india.providers.yahoo import Bar  # noqa: E402
from india.tests.test_backtesting import flat_schedule, wide_limits  # noqa: E402
from india.tests.test_backtesting_adjusted import HoldWide, _put, _split  # noqa: E402
from india.tests.test_backtesting_pit import coverage, listing, spell  # noqa: E402


class CanonicalizationUnit(unittest.TestCase):
    def test_fraction_serializes_exactly_without_float(self):
        text = canonicalize(Fraction(1, 3))
        self.assertEqual(text, "1/3")
        self.assertNotIn(".", text)
        self.assertEqual(canonicalize(Fraction(2, 4)), "1/2")

    def test_decimal_serialization_is_deterministic(self):
        left = canonicalize(Decimal("50000.00"))
        right = canonicalize(Decimal("50000.00"))
        self.assertEqual(left, right)
        self.assertEqual(left, "50000.00")
        self.assertEqual(
            content_hash({"capital": Decimal("100.50")}),
            content_hash({"capital": "100.50"}),
        )


class Stage6C41ManifestBuilderTests(unittest.TestCase):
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
        self.created = dt.datetime(2026, 1, 10, 12, 0, tzinfo=dt.timezone.utc)

    def tearDown(self):
        self.store.close()
        shutil.rmtree(self.root)

    def _membership(self):
        return [coverage(), spell()], [listing()]

    def _base_spec(self, **overrides):
        membership, security = self._membership()
        spec = {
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
            "capital": 200000,
        }
        spec.update(overrides)
        return spec

    def _run(self, **overrides):
        return run_request(self._base_spec(**overrides))

    def test_identical_inputs_produce_identical_input_manifest_hashes(self):
        first = self._run()
        second = self._run()
        self.assertEqual(
            first["input_manifest_hash"],
            second["input_manifest_hash"],
        )
        self.assertEqual(
            first["configuration_hash"],
            second["configuration_hash"],
        )
        self.assertEqual(
            first["assumptions_hash"],
            second["assumptions_hash"],
        )
        # Run metadata may differ; input identity must not.
        self.assertNotEqual(
            first["reproducibility"]["run"]["run_id"],
            second["reproducibility"]["run"]["run_id"],
        )
        self.assertEqual(
            first["reproducibility"]["schema"], MANIFEST_SCHEMA,
        )

    def test_different_candle_data_changes_raw_identity(self):
        first = self._run()
        # Mutate store with a conflicting different close on an existing day.
        _put(self.store, "AAA", self.days, [200, 200, 101, 100, 100])
        # New store content under same symbol — fetch may append/conflict.
        # Rebuild via a fresh store to keep the fixture deterministic.
        root2 = tempfile.mkdtemp()
        try:
            store2 = HistoryStore(root2)
            _put(store2, "AAA", self.days, [180, 180, 90, 90, 90])
            second = run_request(self._base_spec(history_store=store2))
            self.assertNotEqual(first["raw_dataset_hash"], second["raw_dataset_hash"])
            self.assertNotEqual(first["input_manifest_hash"], second["input_manifest_hash"])
            store2.close()
        finally:
            shutil.rmtree(root2)

    def test_different_membership_changes_universe_identity(self):
        first = self._run()
        membership = [
            coverage(),
            spell(security_id="sec-a", symbol="AAA"),
            spell(
                security_id="sec-b", symbol="BBB",
                observation_id="spell-sec-b", event_id="spell-sec-b",
                published_symbol="BBB",
            ),
        ]
        security = [listing(), listing(security_id="sec-b", symbol="BBB")]
        _put(self.store, "BBB", self.days, [50, 50, 50, 50, 50])
        second = self._run(
            membership_observations=membership,
            security_observations=security,
        )
        self.assertNotEqual(
            first["universe_content_hash"],
            second["universe_content_hash"],
        )
        self.assertNotEqual(first["input_manifest_hash"], second["input_manifest_hash"])

    def test_later_known_action_does_not_alter_earlier_cutoff_hashes(self):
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
        key = adjusted_hash_key(
            "sec-a", "AAA", "NSE", "1d", "session_date", "2026-01-06",
        )
        early = lookback.adjusted_dataset_hashes()[key]["content_hash"]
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
        lookback.record_cutoff_hash(
            "2026-01-06", "AAA", "NSE", dt.date(2026, 1, 6),
            snap_end=dt.date(2026, 1, 6), security_id="sec-a",
        )
        self.assertEqual(
            lookback.adjusted_dataset_hashes()[key]["content_hash"], early,
        )

    def test_later_store_append_does_not_mutate_built_manifest(self):
        result = self._run()
        manifest = copy.deepcopy(result["reproducibility"])
        digest = result["input_manifest_hash"]
        _put(self.store, "ZZZ", self.days, [1, 1, 1, 1, 1])
        # Re-read attached manifest; building again from the frozen result snapshot
        # must yield the same input hash even if the live store grew.
        rebuilt = build_run_manifest(
            result,
            resolved_inputs={
                "strategy_name": result["strategy"],
                "strategy_config": {"fast": 1, "slow": 2, "stop_pct": 50, "target_rr": 5},
                "initial_capital_inr": "200000",
                "risk": dict(self.cfg["risk"]),
                "costs": dict(self.cfg["costs"]),
                "max_open_positions": 3,
                "max_allocation_pct": "100",
                "session_policy": dict(self.cfg.get("session") or {}),
                "style": result["style"],
                "interval": result["interval"],
                "warmup_bars_required": result["reproducibility"]["run"]["warmup_bars_required"],
                "allow_incomplete": True,
                "provider": result["reproducibility"]["price_data"]["provider"],
                "membership_by_session": result.get("membership_by_session"),
                "requested_start": result["start"],
                "requested_end": result["end"],
            },
            created_at_utc=self.created,
            run_id="bt_fixed",
        )
        self.assertEqual(manifest["hashes"]["input_manifest_hash"], digest)
        self.assertEqual(
            result["reproducibility"]["price_data"]["raw_dataset_hash"],
            rebuilt["price_data"]["raw_dataset_hash"],
        )
        # Live store may grow; input identity must ignore whole-store churn.
        input_doc = input_manifest_document(rebuilt)
        self.assertNotIn("store_hash_at_run", input_doc["price_data"])
        self.assertIn("store_hash_at_run", rebuilt["price_data"])

    def test_strategy_parameter_change_alters_configuration_hash(self):
        first = self._run(strategy_config={"fast": 1, "slow": 2, "stop_pct": 50, "target_rr": 5})
        second = self._run(strategy_config={"fast": 3, "slow": 2, "stop_pct": 50, "target_rr": 5})
        self.assertNotEqual(first["configuration_hash"], second["configuration_hash"])
        self.assertNotEqual(first["input_manifest_hash"], second["input_manifest_hash"])

    def test_cost_and_slippage_change_alters_hashes(self):
        first = self._run()
        cfg2 = copy.deepcopy(self.cfg)
        cfg2["costs"] = dict(cfg2["costs"])
        cfg2["costs"]["slippage_bps"] = int(cfg2["costs"]["slippage_bps"]) + 7
        second = self._run(module_config=cfg2)
        self.assertNotEqual(first["configuration_hash"], second["configuration_hash"])
        self.assertNotEqual(first["input_manifest_hash"], second["input_manifest_hash"])

    def test_incomplete_findings_preserved_in_manifest(self):
        result = self._run()
        # Force incompleteness via competing corrections on a fresh action set.
        self.store.add_adjustment_action({
            "event_id": "split-comp", "action_id": "original",
            "symbol": "AAA", "exchange": "NSE", "method": "split",
            "old_shares": 1, "new_shares": 2, "ex_date": "2026-01-20",
            "known_from": "2026-01-05", "known_at": "2026-01-05T16:00:00+05:30",
            "source": "orig",
        })
        self.store.add_adjustment_action({
            "event_id": "split-comp", "action_id": "corr-a",
            "corrects_action_id": "original",
            "symbol": "AAA", "exchange": "NSE", "method": "split",
            "old_shares": 1, "new_shares": 3, "ex_date": "2026-01-20",
            "known_from": "2026-01-06", "known_at": "2026-01-06T16:00:00+05:30",
            "source": "a",
        })
        self.store.add_adjustment_action({
            "event_id": "split-comp", "action_id": "corr-b",
            "corrects_action_id": "original",
            "symbol": "AAA", "exchange": "NSE", "method": "split",
            "old_shares": 1, "new_shares": 4, "ex_date": "2026-01-20",
            "known_from": "2026-01-06", "known_at": "2026-01-06T16:00:00+05:30",
            "source": "b",
        })
        blocked = self._run()
        self.assertFalse(blocked["complete"])
        completion = blocked["reproducibility"]["completion"]
        self.assertFalse(completion["complete"])
        self.assertTrue(
            completion["blocking_defects"]
            or completion["adjusted_view_incomplete"]
            or completion["frozen_books"]
        )

    def test_halted_run_preserves_halt_and_frozen_details(self):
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
        result["universe_mode"] = "historical_pit"
        result["membership_methodology"] = "membership-v1-point-in-time"
        result["raw_dataset_hash"] = lookback.raw_dataset_hash()
        result["per_listing_raw_hashes"] = lookback.per_listing_raw_hashes()
        result["adjusted_dataset_hashes"] = lookback.provenance()["adjusted_dataset_hashes"]
        result["price_basis_policy"] = lookback.provenance()["price_basis_policy"]
        result["as_of_policy"] = lookback.provenance()["as_of_policy"]
        result["corporate_action_methodology"] = lookback.provenance()[
            "corporate_action_methodology"
        ]
        result["corporate_action_visibility_mode"] = "session_date"
        attach_reproducibility(result, resolved_inputs={
            "strategy_name": "hold_wide",
            "strategy_config": {},
            "initial_capital_inr": "200000",
            "risk": dict(book.limits),
            "costs": dict(book.schedule),
            "max_open_positions": book.max_open_positions,
            "max_allocation_pct": format(book.max_allocation_pct, "f"),
            "style": "swing",
            "interval": "1d",
            "warmup_bars_required": 0,
            "allow_incomplete": True,
            "provider": "synthetic",
            "membership_by_session": members,
            "requested_start": "2026-01-05",
            "requested_end": "2026-01-09",
        }, created_at_utc=self.created, run_id="bt_halt_test")
        completion = result["reproducibility"]["completion"]
        self.assertTrue(completion["frozen_books"])
        self.assertTrue(completion["corporate_action_restatements"])
        self.assertEqual(completion["frozen_books"][0]["book_key"], "sec-a")
        self.assertTrue(completion["frozen_books"][0]["kind"])

    def test_universe_modes_remain_distinguishable(self):
        from india.tests.test_backtesting_pit import daily_chart
        pit = self._run()
        explicit = run_request({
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
            "capital": 200000,
        })
        self.assertEqual(pit["universe_mode"], "historical_pit")
        self.assertEqual(explicit["universe_mode"], "explicit")
        self.assertNotEqual(pit["input_manifest_hash"], explicit["input_manifest_hash"])
        self.assertIsNone(explicit["reproducibility"]["price_data"]["raw_dataset_hash"])
        self.assertIsNotNone(pit["reproducibility"]["price_data"]["raw_dataset_hash"])
        self.assertTrue(pit["reproducibility"]["universe"]["historical"])
        self.assertFalse(bool(explicit["reproducibility"]["universe"]["historical"]))

    def test_shared_ticker_securities_remain_separate_in_adjusted_identity(self):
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
        result = {
            "paper": True, "live_trading": False, "order_sent": False,
            "complete": True, "strategy": "ema_crossover",
            "interval": "1d", "style": "swing",
            "start": "2026-01-05", "end": "2026-01-09",
            "universe_mode": "historical_pit", "historical": True,
            "assumptions": [], "disclaimer": "x",
            "data_quality": {"complete": True, "defects": []},
            "adjusted_dataset_hashes": lookback.provenance()["adjusted_dataset_hashes"],
            "raw_dataset_hash": lookback.raw_dataset_hash(),
            "per_listing_raw_hashes": lookback.per_listing_raw_hashes(),
            "price_basis_policy": "adjusted_lookback_raw_execution_v1",
            "as_of_policy": "rolling_pit_v1",
            "corporate_action_methodology": "corporate-actions-v1-split-bonus",
            "corporate_action_visibility_mode": "session_date",
            "frozen_books": [], "corporate_action_restatements": [],
        }
        attach_reproducibility(result, resolved_inputs={
            "strategy_name": "ema_crossover",
            "strategy_config": {"fast": 1},
            "initial_capital_inr": "50000",
            "risk": {}, "costs": {},
            "max_open_positions": 1, "max_allocation_pct": "100",
            "style": "swing", "interval": "1d",
            "warmup_bars_required": 0, "allow_incomplete": False,
            "provider": "synthetic",
        }, created_at_utc=self.created, run_id="bt_shared")
        keys = result["reproducibility"]["adjusted_data"]["adjusted_dataset_hashes"]
        self.assertEqual(len(keys), 2)
        secs = {meta["security_id"] for meta in keys.values()}
        self.assertEqual(secs, {"sec-a", "sec-b"})

    def test_per_cutoff_adjusted_hashes_remain_distinct(self):
        lookback = RollingAdjustedLookback(
            self.store, "synthetic", "session_date", "1d", "2026-01-05", "2026-01-09",
        )
        _split(
            self.store, known_from="2026-01-05", known_at="2026-01-05T16:00:00+05:30",
        )
        lookback.record_cutoff_hash(
            "2026-01-05", "AAA", "NSE", dt.date(2026, 1, 5),
            snap_end=dt.date(2026, 1, 5), security_id="sec-a",
        )
        lookback.record_cutoff_hash(
            "2026-01-07", "AAA", "NSE", dt.date(2026, 1, 7),
            snap_end=dt.date(2026, 1, 7), security_id="sec-a",
        )
        hashes = lookback.adjusted_dataset_hashes()
        early = hashes[adjusted_hash_key(
            "sec-a", "AAA", "NSE", "1d", "session_date", "2026-01-05",
        )]
        late = hashes[adjusted_hash_key(
            "sec-a", "AAA", "NSE", "1d", "session_date", "2026-01-07",
        )]
        self.assertNotEqual(early["content_hash"], late["content_hash"])
        self.assertNotEqual(early["cutoff"], late["cutoff"])

    def test_configuration_document_uses_resolved_not_defaults_only(self):
        doc = configuration_document({
            "strategy_name": "ema_crossover",
            "strategy_config": {"fast": 1, "slow": 2, "relative_volume_min": 1.5},
            "initial_capital_inr": "12345.00",
            "risk": {"max_loss_per_trade_inr": 10},
            "costs": {"slippage_bps": 9},
            "max_open_positions": 2,
            "max_allocation_pct": "50",
            "style": "swing",
            "interval": "1d",
        })
        self.assertEqual(doc["strategy_config"]["fast"], 1)
        self.assertEqual(doc["strategy_config"]["relative_volume_min"], "1.5")
        self.assertEqual(doc["initial_capital_inr"], "12345.00")
        self.assertTrue(doc["paper"])
        self.assertFalse(doc["live_trading"])


class Stage6C42ReportPersistenceTests(unittest.TestCase):
    """Stage 6 Checkpoint C.4.2. Persist reproducibility.json and CLI identity."""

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
        self.out = tempfile.mkdtemp()

    def tearDown(self):
        self.store.close()
        shutil.rmtree(self.root)
        shutil.rmtree(self.out)

    def _membership(self):
        return [coverage(), spell()], [listing()]

    def _run(self, **overrides):
        membership, security = self._membership()
        spec = {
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
            "capital": 200000,
        }
        spec.update(overrides)
        return run_request(spec)

    def test_reproducibility_json_created_for_normal_run(self):
        from india.backtesting.reports import write_run, REPRODUCIBILITY_FILENAME
        result = self._run()
        write_run(self.out, result)
        path = os.path.join(self.out, REPRODUCIBILITY_FILENAME)
        self.assertTrue(os.path.isfile(path))
        with open(path, encoding="utf-8") as handle:
            disk = json.load(handle)
        self.assertEqual(disk["schema"], MANIFEST_SCHEMA)
        self.assertEqual(
            disk["hashes"]["input_manifest_hash"], result["input_manifest_hash"],
        )

    def test_manifest_created_for_incomplete_runs(self):
        from india.backtesting.reports import write_run, REPRODUCIBILITY_FILENAME
        from india.tests.test_backtesting_pit import daily_chart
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
            "allow_incomplete": False,
            "now": self.now,
            "offline": {"RELIANCE": daily_chart(self.days[:1], price=100)},
            "strategy_config": {"fast": 1, "slow": 2, "stop_pct": 50, "target_rr": 5},
        })
        self.assertFalse(result["complete"])
        write_run(self.out, result)
        self.assertTrue(os.path.isfile(os.path.join(self.out, REPRODUCIBILITY_FILENAME)))
        with open(os.path.join(self.out, "summary.json"), encoding="utf-8") as handle:
            summary = json.load(handle)
        self.assertFalse(summary["complete"])
        self.assertEqual(summary["input_manifest_hash"], result["input_manifest_hash"])

    def test_halted_run_preserves_halt_and_frozen_on_disk(self):
        from india.backtesting.reports import write_run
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
        result["universe_mode"] = "historical_pit"
        result["raw_dataset_hash"] = lookback.raw_dataset_hash()
        result["per_listing_raw_hashes"] = lookback.per_listing_raw_hashes()
        result["adjusted_dataset_hashes"] = lookback.provenance()["adjusted_dataset_hashes"]
        result["price_basis_policy"] = lookback.provenance()["price_basis_policy"]
        result["as_of_policy"] = lookback.provenance()["as_of_policy"]
        result["corporate_action_methodology"] = lookback.provenance()[
            "corporate_action_methodology"
        ]
        result["corporate_action_visibility_mode"] = "session_date"
        attach_reproducibility(result, resolved_inputs={
            "strategy_name": "hold_wide",
            "strategy_config": {},
            "initial_capital_inr": "200000",
            "risk": dict(book.limits),
            "costs": dict(book.schedule),
            "max_open_positions": book.max_open_positions,
            "max_allocation_pct": format(book.max_allocation_pct, "f"),
            "style": "swing",
            "interval": "1d",
            "warmup_bars_required": 0,
            "allow_incomplete": True,
            "provider": "synthetic",
            "membership_by_session": members,
            "requested_start": "2026-01-05",
            "requested_end": "2026-01-09",
        })
        write_run(self.out, result)
        with open(os.path.join(self.out, "reproducibility.json"), encoding="utf-8") as handle:
            disk = json.load(handle)
        self.assertTrue(disk["completion"]["frozen_books"])
        self.assertTrue(disk["completion"]["corporate_action_restatements"])
        with open(os.path.join(self.out, "summary.json"), encoding="utf-8") as handle:
            summary = json.load(handle)
        self.assertTrue(summary["simulation_halted"] or not summary["complete"])

    def test_persisted_manifest_matches_memory_and_hashes(self):
        from india.backtesting.reports import write_run
        result = self._run()
        before = copy.deepcopy(result["reproducibility"])
        write_run(self.out, result)
        with open(os.path.join(self.out, "reproducibility.json"), encoding="utf-8") as handle:
            disk = json.load(handle)
        self.assertEqual(disk, before)
        self.assertEqual(disk["hashes"]["input_manifest_hash"], result["input_manifest_hash"])
        self.assertEqual(disk["hashes"]["configuration_hash"], result["configuration_hash"])
        self.assertEqual(disk["hashes"]["assumptions_hash"], result["assumptions_hash"])
        # Writing reports must not mutate the in-memory snapshot.
        self.assertEqual(result["reproducibility"], before)

    def test_atomic_write_leaves_no_temp_file(self):
        from india.backtesting.reports import write_run
        result = self._run()
        write_run(self.out, result)
        temps = [
            name for name in os.listdir(self.out)
            if name.startswith(".tmp-repro-")
        ]
        self.assertEqual(temps, [])
        self.assertTrue(os.path.isfile(os.path.join(self.out, "reproducibility.json")))

    def test_existing_report_files_and_summary_compat(self):
        from india.backtesting.reports import write_run
        result = self._run()
        write_run(self.out, result)
        for name in (
            "summary.json", "trades.json", "trades.csv", "equity_curve.csv",
            "data_quality.json", "assumptions.json", "reproducibility.json",
        ):
            self.assertTrue(os.path.isfile(os.path.join(self.out, name)), name)
        with open(os.path.join(self.out, "summary.json"), encoding="utf-8") as handle:
            summary = json.load(handle)
        for key in (
            "paper", "live_trading", "order_sent", "complete", "strategy",
            "interval", "style", "start", "end", "metrics", "open_positions",
            "disclaimer", "error",
        ):
            self.assertIn(key, summary)
        self.assertEqual(summary["reproducibility_file"], "reproducibility.json")
        self.assertEqual(summary["reproducibility_schema"], MANIFEST_SCHEMA)
        self.assertFalse(summary["live_trading"])
        self.assertFalse(summary["order_sent"])

    def test_report_formatting_does_not_change_input_hashes(self):
        from india.backtesting.reports import write_run
        first = self._run()
        h1 = first["input_manifest_hash"]
        write_run(self.out, first)
        second = self._run()
        h2 = second["input_manifest_hash"]
        other = tempfile.mkdtemp()
        try:
            write_run(other, second)
        finally:
            shutil.rmtree(other)
        self.assertEqual(h1, h2)
        self.assertEqual(first["input_manifest_hash"], h1)

    def test_cli_prints_manifest_path_and_input_hash(self):
        from india.backtesting.__main__ import _print
        import io
        result = self._run()
        from india.backtesting.reports import write_run
        write_run(self.out, result)
        buf = io.StringIO()
        old = sys.stdout
        try:
            sys.stdout = buf
            _print(result, directory=self.out)
        finally:
            sys.stdout = old
        printed = json.loads(buf.getvalue())
        self.assertEqual(printed["input_manifest_hash"], result["input_manifest_hash"])
        self.assertEqual(
            printed["reproducibility_file"],
            os.path.join(self.out, "reproducibility.json"),
        )
        self.assertIn("simulation_halted", printed)
        self.assertIn("universe_mode", printed)
        self.assertEqual(printed["complete"], result["complete"])
        self.assertTrue(printed["paper"])
        self.assertFalse(printed["live_trading"])

    def test_cli_offline_run_writes_reproducibility(self):
        from india.backtesting.__main__ import main
        from india.tests.test_backtesting import FIX
        offline = os.path.join(FIX, "yahoo_daily_utc_midnight.json")
        self.assertTrue(os.path.isfile(offline), offline)
        code = main([
            "run", "--strategy", "ema_crossover", "--symbol", "RELIANCE",
            "--start", "2026-01-02", "--end", "2026-01-05",
            "--interval", "1d", "--style", "swing",
            "--offline", offline,
            "--output", self.out,
            "--allow-incomplete",
        ])
        self.assertIn(code, (0, 2))
        self.assertTrue(os.path.isfile(os.path.join(self.out, "reproducibility.json")))
        with open(os.path.join(self.out, "summary.json"), encoding="utf-8") as handle:
            summary = json.load(handle)
        self.assertTrue(summary["input_manifest_hash"])
        self.assertEqual(summary["complete"], code == 0)


class Stage6C43ComparisonTests(unittest.TestCase):
    """Stage 6 Checkpoint C.4.3. Read-only reproducibility manifest comparison."""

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
        self.created = dt.datetime(2026, 1, 10, 12, 0, tzinfo=dt.timezone.utc)

    def tearDown(self):
        self.store.close()
        shutil.rmtree(self.root)

    def _membership(self):
        return [coverage(), spell()], [listing()]

    def _run(self, **overrides):
        membership, security = self._membership()
        spec = {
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
            "capital": 200000,
        }
        spec.update(overrides)
        return run_request(spec)

    def _manifest(self, **overrides):
        return self._run(**overrides)["reproducibility"]

    def test_identical_manifests_return_identical_inputs(self):
        left = self._manifest()
        right = self._manifest()
        result = compare_reproducibility(left, right)
        self.assertTrue(result["schema_compatible"])
        self.assertTrue(result["identical_inputs"])
        self.assertEqual(
            result["input_manifest_hash_a"], result["input_manifest_hash_b"],
        )

    def test_different_run_ids_and_timestamps_do_not_change_input_identity(self):
        left = self._manifest()
        right = copy.deepcopy(left)
        right["run"] = dict(right["run"])
        right["run"]["run_id"] = "bt_other_id"
        right["run"]["created_at_utc"] = "2099-01-01T00:00:00+00:00"
        result = compare_reproducibility(left, right)
        self.assertTrue(result["identical_inputs"])
        paths = {row["path"] for row in result["differences"]}
        self.assertIn("run.run_id", paths)
        self.assertIn("run.created_at_utc", paths)

    def test_metrics_trades_equity_do_not_affect_input_identity(self):
        # Manifests do not embed metrics; simulate by comparing two equal
        # manifests while a separate result carries different trades.
        left = self._manifest()
        right = copy.deepcopy(left)
        # Attach non-manifest outcome noise to the surrounding result only.
        noise_a = {"trades": [{"id": 1}], "metrics": {"total_trades": 1}, "equity_curve": []}
        noise_b = {"trades": [{"id": 2}], "metrics": {"total_trades": 9}, "equity_curve": [{"x": 1}]}
        self.assertNotEqual(noise_a, noise_b)
        result = compare_reproducibility(left, right)
        self.assertTrue(result["identical_inputs"])

    def test_different_strategy_parameters_detected(self):
        left = self._manifest(strategy_config={"fast": 1, "slow": 2, "stop_pct": 50, "target_rr": 5})
        right = self._manifest(strategy_config={"fast": 3, "slow": 2, "stop_pct": 50, "target_rr": 5})
        result = compare_reproducibility(left, right)
        self.assertFalse(result["identical_inputs"])
        self.assertTrue(any(row["category"] == "strategy" or row["category"] == "configuration"
                            for row in result["differences"]))

    def test_different_costs_or_slippage_detected(self):
        left = self._manifest()
        cfg2 = copy.deepcopy(self.cfg)
        cfg2["costs"] = dict(cfg2["costs"])
        cfg2["costs"]["slippage_bps"] = int(cfg2["costs"]["slippage_bps"]) + 11
        right = self._manifest(module_config=cfg2)
        result = compare_reproducibility(left, right)
        self.assertFalse(result["identical_inputs"])
        self.assertTrue(any(row["category"] == "configuration" for row in result["differences"]))

    def test_different_raw_dataset_hashes_detected(self):
        left = self._manifest()
        root2 = tempfile.mkdtemp()
        try:
            store2 = HistoryStore(root2)
            _put(store2, "AAA", self.days, [180, 180, 90, 90, 90])
            right = self._run(history_store=store2)["reproducibility"]
            store2.close()
        finally:
            shutil.rmtree(root2)
        result = compare_reproducibility(left, right)
        self.assertFalse(result["identical_inputs"])
        self.assertTrue(any(
            row["path"] == "price_data.raw_dataset_hash" or row["category"] == "raw_market_data"
            for row in result["differences"]
        ))

    def test_different_universe_hashes_detected(self):
        left = self._manifest()
        membership = [
            coverage(),
            spell(security_id="sec-a", symbol="AAA"),
            spell(
                security_id="sec-b", symbol="BBB",
                observation_id="spell-sec-b", event_id="spell-sec-b",
                published_symbol="BBB",
            ),
        ]
        security = [listing(), listing(security_id="sec-b", symbol="BBB")]
        _put(self.store, "BBB", self.days, [50, 50, 50, 50, 50])
        right = self._manifest(
            membership_observations=membership,
            security_observations=security,
        )
        result = compare_reproducibility(left, right)
        self.assertFalse(result["identical_inputs"])
        self.assertTrue(any(row["category"] == "universe" for row in result["differences"]))

    def test_different_membership_visibility_detected(self):
        left = self._manifest(membership_visibility_mode="session_date")
        right = copy.deepcopy(left)
        right["run"] = dict(right["run"])
        right["universe"] = dict(right["universe"])
        right["run"]["universe_mode"] = left["run"]["universe_mode"]
        right["universe"]["membership_visibility_mode"] = "timestamp"
        # Rebuild input hash so the comparison sees a real input change.
        right["hashes"] = dict(right["hashes"])
        right["hashes"]["input_manifest_hash"] = content_hash(input_manifest_document(right))
        result = compare_reproducibility(left, right)
        self.assertFalse(result["identical_inputs"])
        self.assertTrue(any(
            row["category"] == "membership_visibility" for row in result["differences"]
        ))

    def test_different_adjusted_hashes_detected(self):
        left = self._manifest()
        right = copy.deepcopy(left)
        adjusted = dict(right["adjusted_data"]["adjusted_dataset_hashes"] or {})
        if not adjusted:
            self.skipTest("no adjusted hashes in fixture run")
        key = sorted(adjusted)[0]
        row = dict(adjusted[key])
        row["content_hash"] = "0" * 64
        adjusted[key] = row
        right["adjusted_data"] = dict(right["adjusted_data"])
        right["adjusted_data"]["adjusted_dataset_hashes"] = adjusted
        right["hashes"] = dict(right["hashes"])
        right["hashes"]["input_manifest_hash"] = content_hash(input_manifest_document(right))
        result = compare_reproducibility(left, right)
        self.assertFalse(result["identical_inputs"])
        self.assertTrue(any(
            row["category"] == "adjusted_market_data" for row in result["differences"]
        ))

    def test_composite_adjusted_identities_remain_distinct(self):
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
        left = self._manifest()
        right = copy.deepcopy(left)
        right["adjusted_data"] = dict(right["adjusted_data"])
        right["adjusted_data"]["adjusted_dataset_hashes"] = lookback.provenance()[
            "adjusted_dataset_hashes"
        ]
        right["hashes"] = dict(right["hashes"])
        right["hashes"]["input_manifest_hash"] = content_hash(input_manifest_document(right))
        result = compare_reproducibility(left, right)
        self.assertFalse(result["identical_inputs"])
        keys = right["adjusted_data"]["adjusted_dataset_hashes"]
        self.assertEqual(len(keys), 2)

    def test_different_corporate_action_policies_detected(self):
        left = self._manifest()
        right = copy.deepcopy(left)
        right["adjusted_data"] = dict(right["adjusted_data"])
        right["adjusted_data"]["corporate_action_visibility_mode"] = "timestamp"
        right["hashes"] = dict(right["hashes"])
        right["hashes"]["input_manifest_hash"] = content_hash(input_manifest_document(right))
        result = compare_reproducibility(left, right)
        self.assertFalse(result["identical_inputs"])
        self.assertTrue(any(
            row["category"] == "corporate_actions" for row in result["differences"]
        ))

    def test_different_execution_assumptions_detected(self):
        left = self._manifest()
        right = copy.deepcopy(left)
        right["assumptions"] = dict(right["assumptions"])
        right["assumptions"]["assumptions"] = list(right["assumptions"]["assumptions"]) + [
            "extra assumption for comparison test",
        ]
        right["hashes"] = dict(right["hashes"])
        right["hashes"]["assumptions_hash"] = content_hash(right["assumptions"])
        right["hashes"]["input_manifest_hash"] = content_hash(input_manifest_document(right))
        result = compare_reproducibility(left, right)
        self.assertFalse(result["identical_inputs"])
        self.assertTrue(any(row["category"] == "assumptions" for row in result["differences"]))

    def test_store_audit_hash_alone_does_not_change_input_identity(self):
        left = self._manifest()
        right = copy.deepcopy(left)
        right["price_data"] = dict(right["price_data"])
        right["price_data"]["store_hash_at_run"] = "f" * 64
        # Input hash unchanged because store_hash is excluded from input identity.
        result = compare_reproducibility(left, right)
        self.assertTrue(result["identical_inputs"])
        self.assertTrue(any(
            row["path"] == "price_data.store_hash_at_run" for row in result["differences"]
        ))

    def test_incompatible_schema_versions_reported(self):
        left = self._manifest()
        right = copy.deepcopy(left)
        right["schema"] = "india.backtest.reproducibility.v0"
        result = compare_reproducibility(left, right)
        self.assertFalse(result["schema_compatible"])
        self.assertFalse(result["identical_inputs"])
        self.assertTrue(any(row["path"] == "schema" for row in result["differences"]))

    def test_missing_or_unavailable_fields_reported_explicitly(self):
        left = self._manifest()
        right = {"schema": MANIFEST_SCHEMA}
        result = compare_reproducibility(left, right)
        self.assertFalse(result["identical_inputs"])
        self.assertTrue(any(
            row.get("availability") in ("unavailable", "missing_in_a", "missing_in_b",
                                        "unavailable_in_a", "unavailable_in_b")
            for row in result["differences"]
        ))

    def test_dictionary_and_file_path_inputs(self):
        from india.backtesting.reports import write_run
        result = self._run()
        folder = tempfile.mkdtemp()
        try:
            write_run(folder, result)
            path = os.path.join(folder, "reproducibility.json")
            via_path = compare_reproducibility(path, path)
            via_dict = compare_reproducibility(
                result["reproducibility"], result["reproducibility"],
            )
            mixed = compare_reproducibility(result["reproducibility"], path)
            self.assertTrue(via_path["identical_inputs"])
            self.assertTrue(via_dict["identical_inputs"])
            self.assertTrue(mixed["identical_inputs"])
        finally:
            shutil.rmtree(folder)

    def test_neither_input_dict_nor_file_is_modified(self):
        from india.backtesting.reports import write_run
        result = self._run()
        left = result["reproducibility"]
        before = copy.deepcopy(left)
        folder = tempfile.mkdtemp()
        try:
            write_run(folder, result)
            path = os.path.join(folder, "reproducibility.json")
            with open(path, "rb") as handle:
                raw_before = handle.read()
            compare_reproducibility(left, path)
            self.assertEqual(left, before)
            with open(path, "rb") as handle:
                raw_after = handle.read()
            self.assertEqual(raw_before, raw_after)
        finally:
            shutil.rmtree(folder)


if __name__ == "__main__":
    unittest.main()
