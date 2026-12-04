"""Stage 6 checkpoint B. Historical PIT universe in the backtester. Synthetic only."""

import datetime as dt
import json
import os
import sys
import unittest
from decimal import Decimal
from unittest import mock

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

from india.backtesting.engine import Frame, run_simulation  # noqa: E402
from india.backtesting.portfolio import Portfolio  # noqa: E402
from india.backtesting.runner import load_frames, make_portfolio, run_request  # noqa: E402
from india.backtesting.universe_source import (  # noqa: E402
    CURRENT_SNAPSHOT_NOTE,
    UniverseError,
    bars_to_price_candles,
    finish_historical_prices,
    load_pit_frames,
    resolve_offline_payload,
    resolve_run_universe,
    resolve_security_listing_schedule,
)
from india.config import load_config  # noqa: E402
from india.market.calendar import IST  # noqa: E402
from india.providers.yahoo import Bar  # noqa: E402
from india.tests.test_backtesting import chart, flat_schedule, session_bars, wide_limits  # noqa: E402


def epoch_day(day):
    return int(dt.datetime(day.year, day.month, day.day, tzinfo=dt.timezone.utc).timestamp())


def daily_chart(days, price=100.0):
    stamps = [epoch_day(day) for day in days]
    n = len(days)
    return chart(
        stamps,
        [price] * n, [price + 1] * n, [price - 1] * n, [price] * n, [1000] * n,
        granularity="1d",
    )


def coverage(**overrides):
    row = {
        "observation_id": "cover-1",
        "event_id": "cover-1",
        "index_id": "syn-index",
        "record_kind": "coverage",
        "coverage_from": "2026-01-01",
        "coverage_to": "2026-02-01",
        "known_from": "2026-01-01",
        "known_at": "2026-01-01T09:00:00+05:30",
        "source": "fixture",
    }
    row.update(overrides)
    return row


def listing(security_id="sec-a", symbol="AAA", **overrides):
    row = {
        "observation_id": "list-%s" % security_id,
        "event_id": "list-%s" % security_id,
        "security_id": security_id,
        "kind": "listing",
        "symbol": symbol,
        "exchange": "NSE",
        "effective_from": "2026-01-01",
        "known_from": "2026-01-01",
        "known_at": "2026-01-01T09:00:00+05:30",
        "source": "fixture",
    }
    row.update(overrides)
    return row


def spell(security_id="sec-a", symbol="AAA", **overrides):
    row = {
        "observation_id": "spell-%s" % security_id,
        "event_id": "spell-%s" % security_id,
        "index_id": "syn-index",
        "security_id": security_id,
        "record_kind": "spell",
        "published_symbol": symbol,
        "published_exchange": "NSE",
        "effective_from": "2026-01-05",
        "effective_to": None,
        "known_from": "2026-01-05",
        "known_at": "2026-01-05T16:00:00+05:30",
        "source": "fixture",
    }
    row.update(overrides)
    return row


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


class PitUniverseModes(unittest.TestCase):
    def test_explicit_does_not_call_csv_or_pit_resolver(self):
        with mock.patch("india.backtesting.universe_source.resolve_list") as csv_resolver:
            with mock.patch("india.backtesting.universe_source.historical_range") as pit:
                prepared = resolve_run_universe(
                    {"symbol": "AAA", "universe_mode": "explicit", "exchange": "NSE"},
                    "2026-01-05", "2026-01-06", "1d",
                )
        self.assertEqual(prepared["universe_mode"], "explicit")
        self.assertFalse(prepared["historical"])
        self.assertEqual(prepared["entries"][0]["symbol"], "AAA")
        csv_resolver.assert_not_called()
        pit.assert_not_called()

    def test_current_snapshot_is_labeled_non_historical(self):
        prepared = resolve_run_universe(
            {"universe": "nifty50", "universe_mode": "current_snapshot"},
            "2026-01-05", "2026-01-06", "1d",
        )
        self.assertEqual(prepared["universe_mode"], "current_snapshot")
        self.assertFalse(prepared["historical"])
        self.assertIn("not point-in-time", prepared["universe_note"])
        self.assertEqual(prepared["universe_note"], CURRENT_SNAPSHOT_NOTE)
        self.assertGreater(len(prepared["entries"]), 10)

    def test_bare_universe_defaults_to_current_snapshot_not_pit(self):
        prepared = resolve_run_universe(
            {"universe": "nifty50"},
            "2026-01-05", "2026-01-06", "1d",
        )
        self.assertEqual(prepared["universe_mode"], "current_snapshot")
        self.assertFalse(prepared["historical"])

    def test_historical_pit_never_calls_resolve_list(self):
        membership = [coverage(), spell()]
        security = [listing()]
        with mock.patch("india.backtesting.universe_source.resolve_list") as csv_resolver:
            prepared = resolve_run_universe(
                {
                    "universe_mode": "historical_pit",
                    "index_id": "syn-index",
                    "membership_visibility_mode": "session_date",
                    "membership_observations": membership,
                    "security_observations": security,
                },
                "2026-01-05", "2026-01-06", "1d",
            )
        csv_resolver.assert_not_called()
        self.assertTrue(prepared["historical"])
        self.assertEqual(prepared["entries"][0]["security_id"], "sec-a")


class PitMembershipAndEngine(unittest.TestCase):
    def setUp(self):
        self.cfg = load_config()
        self.days = [
            dt.date(2026, 1, 5), dt.date(2026, 1, 6), dt.date(2026, 1, 7),
            dt.date(2026, 1, 8), dt.date(2026, 1, 9),
        ]

    def _offline(self, symbol="AAA"):
        return {symbol: daily_chart(self.days)}

    def _base_spec(self, **overrides):
        spec = {
            "strategy": "ema_crossover",
            "universe_mode": "historical_pit",
            "index_id": "syn-index",
            "membership_visibility_mode": "session_date",
            "interval": "1d",
            "style": "swing",
            "start": "2026-01-05",
            "end": "2026-01-09",
            "capital": 50000,
            "offline": self._offline(),
            "module_config": self.cfg,
            "strategy_config": {"fast": 1, "slow": 2, "stop_pct": 50, "target_rr": 5},
            "now": dt.datetime(2026, 1, 9, 16, 0, tzinfo=IST),
        }
        spec.update(overrides)
        return spec

    def test_future_addition_excluded_from_earlier_sessions(self):
        membership = [
            coverage(),
            spell(
                security_id="sec-future", symbol="FUT",
                observation_id="spell-future", event_id="spell-future",
                effective_from="2026-01-08", known_from="2026-01-08",
                known_at="2026-01-08T16:00:00+05:30",
            ),
        ]
        security = [listing("sec-future", "FUT")]
        prepared = resolve_run_universe(
            {
                "universe_mode": "historical_pit",
                "index_id": "syn-index",
                "membership_visibility_mode": "session_date",
                "membership_observations": membership,
                "security_observations": security,
            },
            "2026-01-05", "2026-01-09", "1d",
        )
        prepared = __import__(
            "india.backtesting.universe_source", fromlist=["finish_historical_prices"]
        ).finish_historical_prices(
            prepared,
            [{"session_date": "2026-01-08", "symbol": "FUT", "exchange": "NSE", "interval": "1d",
              "open": 1, "high": 1, "low": 1, "close": 1, "volume": 1, "null_fields": []},
             {"session_date": "2026-01-09", "symbol": "FUT", "exchange": "NSE", "interval": "1d",
              "open": 1, "high": 1, "low": 1, "close": 1, "volume": 1, "null_fields": []}],
            "1d",
        )
        early = prepared["membership_by_session"].get("2026-01-05") or {}
        late = prepared["membership_by_session"].get("2026-01-08") or {}
        self.assertNotIn("sec-future", early)
        self.assertIn("sec-future", late)

    def test_removed_member_eligible_before_exclusive_end(self):
        membership = [
            coverage(),
            spell(effective_from="2026-01-05", effective_to="2026-01-08"),
        ]
        security = [listing()]
        prepared = resolve_run_universe(
            {
                "universe_mode": "historical_pit",
                "index_id": "syn-index",
                "membership_visibility_mode": "session_date",
                "membership_observations": membership,
                "security_observations": security,
            },
            "2026-01-05", "2026-01-09", "1d",
        )
        candles = []
        for day in ("2026-01-05", "2026-01-06", "2026-01-07", "2026-01-08", "2026-01-09"):
            candles.append({
                "session_date": day, "symbol": "AAA", "exchange": "NSE", "interval": "1d",
                "open": 1, "high": 1, "low": 1, "close": 1, "volume": 1, "null_fields": [],
            })
        from india.backtesting.universe_source import finish_historical_prices
        prepared = finish_historical_prices(prepared, candles, "1d")
        self.assertIn("sec-a", prepared["membership_by_session"]["2026-01-07"])
        self.assertNotIn("sec-a", prepared["membership_by_session"].get("2026-01-08") or {})

    def test_missing_member_price_keeps_member_and_marks_incomplete(self):
        membership = [coverage(), spell()]
        security = [listing()]
        # Offline chart outside the window: member stays, prices missing, no network.
        empty = {"AAA": daily_chart([dt.date(2026, 2, 2)], price=100)}
        result = run_request(self._base_spec(
            membership_observations=membership,
            security_observations=security,
            offline=empty,
            allow_incomplete=True,
        ))
        self.assertFalse(result["complete"])
        universe_defects = result["data_quality"].get("universe_defects") or []
        self.assertTrue(
            any(item.get("defect_type") == "member_price_missing" for item in universe_defects),
            result["data_quality"],
        )
        sessions = result.get("membership_by_session") or {}
        self.assertTrue(
            any("sec-a" in (members or {}) for members in sessions.values()),
            sessions,
        )

    def test_incomplete_universe_blocks_unless_allow_incomplete(self):
        membership = [coverage(), spell()]
        security = [listing()]
        empty = {"AAA": daily_chart([dt.date(2026, 2, 2)], price=100)}
        blocked = run_request(self._base_spec(
            membership_observations=membership,
            security_observations=security,
            offline=empty,
            allow_incomplete=False,
        ))
        self.assertFalse(blocked["complete"])
        self.assertIn("incomplete", (blocked.get("error") or "").lower())
        allowed = run_request(self._base_spec(
            membership_observations=membership,
            security_observations=security,
            offline=empty,
            allow_incomplete=True,
        ))
        self.assertFalse(allowed["complete"])

    def test_two_security_ids_same_symbol_are_not_merged(self):
        membership = [
            coverage(),
            spell(security_id="sec-one", symbol="DUP", observation_id="s1", event_id="s1",
                  effective_from="2026-01-05", effective_to="2026-01-07"),
            spell(security_id="sec-two", symbol="DUP", observation_id="s2", event_id="s2",
                  published_exchange="BSE", effective_from="2026-01-05", effective_to="2026-01-07",
                  known_from="2026-01-05"),
        ]
        security = [
            listing("sec-one", "DUP"),
            listing("sec-two", "DUP", exchange="BSE", observation_id="list-sec-two",
                    event_id="list-sec-two"),
        ]
        prepared = resolve_run_universe(
            {
                "universe_mode": "historical_pit",
                "index_id": "syn-index",
                "membership_visibility_mode": "session_date",
                "membership_observations": membership,
                "security_observations": security,
            },
            "2026-01-05", "2026-01-06", "1d",
        )
        keys = sorted(row["book_key"] for row in prepared["entries"])
        self.assertEqual(keys, ["sec-one", "sec-two"])
        offline = {
            "sec-one": daily_chart(self.days[:2], price=10),
            "sec-two": daily_chart(self.days[:2], price=90),
        }
        frames, _quality = load_pit_frames(
            prepared, "1d", "2026-01-05", "2026-01-06", offline_payloads=offline,
        )
        self.assertIn("sec-one", frames)
        self.assertIn("sec-two", frames)
        self.assertIsNot(frames["sec-one"], frames["sec-two"])
        self.assertEqual(frames["sec-one"].bars[0].close, 10)
        self.assertEqual(frames["sec-two"].bars[0].close, 90)

    def test_rename_does_not_inherit_other_security_candles_or_positions(self):
        membership = [
            coverage(),
            spell(security_id="sec-old", symbol="OLD", observation_id="so", event_id="so"),
            spell(security_id="sec-new", symbol="NEW", observation_id="sn", event_id="sn",
                  effective_from="2026-01-05"),
        ]
        security = [
            listing("sec-old", "OLD"),
            listing("sec-new", "NEW", observation_id="ln", event_id="ln"),
        ]
        offline = {
            "sec-old": daily_chart(self.days, price=11),
            "sec-new": daily_chart(self.days, price=77),
        }
        prepared = resolve_run_universe(
            {
                "universe_mode": "historical_pit",
                "index_id": "syn-index",
                "membership_visibility_mode": "session_date",
                "membership_observations": membership,
                "security_observations": security,
            },
            "2026-01-05", "2026-01-09", "1d",
        )
        frames, quality = load_pit_frames(
            prepared, "1d", "2026-01-05", "2026-01-09", offline_payloads=offline,
        )
        prepared = finish_historical_prices(
            prepared, bars_to_price_candles(frames, "1d"), "1d",
        )
        book = Portfolio(50000, wide_limits(), flat_schedule(), 3, 100)
        result = run_simulation(
            frames, EnterFirst(), {}, book, "1d", "swing",
            dt.date(2026, 1, 5), dt.date(2026, 1, 9), quality, True,
            membership_by_session=prepared["membership_by_session"],
        )
        self.assertIn("sec-old", book.positions or {t["symbol"]: t for t in result["trades"]})
        # Separate books: filling sec-old must not open sec-new using old prices.
        if "sec-old" in book.positions:
            self.assertEqual(book.positions["sec-old"]["symbol"], "OLD")
        if "sec-new" in book.positions:
            self.assertEqual(book.positions["sec-new"]["symbol"], "NEW")
            self.assertNotEqual(
                book.positions["sec-new"]["entry_fill"],
                book.positions.get("sec-old", {}).get("entry_fill"),
            )

    def test_membership_removal_blocks_new_entries_not_open_positions(self):
        day0 = dt.date(2026, 1, 5)
        day1 = dt.date(2026, 1, 6)
        day2 = dt.date(2026, 1, 7)
        bars = [
            Bar(dt.datetime.combine(day0, dt.time(9, 15), IST), 100, 101, 99, 100, 1000),
            Bar(dt.datetime.combine(day1, dt.time(9, 15), IST), 100, 101, 99, 100, 1000),
            Bar(dt.datetime.combine(day2, dt.time(9, 15), IST), 100, 101, 99, 100, 1000),
        ]
        frame = Frame("AAA", "NSE", bars, security_id="sec-a", book_key="sec-a")
        member = {"sec-a": {"security_id": "sec-a", "symbol": "AAA", "exchange": "NSE"}}
        # Signal day and fill day remain members; removal is the following session.
        membership = {
            "2026-01-05": member,
            "2026-01-06": member,
            "2026-01-07": {},
        }

        class EnterExitRetry(object):
            name = "enter_exit_retry"

            def warmup_bars(self, config):
                return 0

            def on_bar(self, ctx):
                if ctx["index"] == 0 and not ctx.get("position_open"):
                    return [{
                        "action": "enter_long", "reason": "in",
                        "stop_mode": "pct", "stop_value": 50,
                        "target_mode": "rr", "target_value": 5,
                    }]
                if ctx["index"] == 1 and ctx.get("position_open"):
                    return [{"action": "exit", "reason": "flatten"}]
                if ctx["index"] == 2 and not ctx.get("position_open"):
                    return [{
                        "action": "enter_long", "reason": "again",
                        "stop_mode": "pct", "stop_value": 50,
                        "target_mode": "rr", "target_value": 5,
                    }]
                return []

        book = Portfolio(50000, wide_limits(), flat_schedule(), 3, 100)
        # First prove an open position survives a non-member session without forced liquidation.
        hold_book = Portfolio(50000, wide_limits(), flat_schedule(), 3, 100)

        class HoldOnly(object):
            name = "hold_only"

            def warmup_bars(self, config):
                return 0

            def on_bar(self, ctx):
                if ctx["index"] == 0 and not ctx.get("position_open"):
                    return [{
                        "action": "enter_long", "reason": "in",
                        "stop_mode": "pct", "stop_value": 50,
                        "target_mode": "rr", "target_value": 5,
                    }]
                return []

        held = run_simulation(
            {"sec-a": frame}, HoldOnly(), {}, hold_book, "1d", "swing",
            day0, day2, {"complete": True, "defects": []}, True,
            membership_by_session=membership,
        )
        self.assertIn("sec-a", hold_book.positions, held["orders"])
        # Removal day has no membership; position is still open (no force-flat).
        self.assertEqual(list(hold_book.positions.keys()), ["sec-a"])
        forced = [
            row for row in held["orders"]
            if row.get("side") == "sell" and "member" in (row.get("reason") or "")
        ]
        self.assertEqual(forced, [])
        self.assertTrue(held["paper"] and not held["live_trading"] and not held["order_sent"])
        result = run_simulation(
            {"sec-a": frame}, EnterExitRetry(), {}, book, "1d", "swing",
            day0, day2, {"complete": True, "defects": []}, True,
            membership_by_session=membership,
        )
        rejects = [row for row in result["orders"] if row.get("reason") == "not_index_member"]
        self.assertTrue(rejects, result["orders"])
        self.assertTrue(
            any(row.get("session_date") == "2026-01-07" for row in rejects),
            rejects,
        )

    def test_next_bar_execution_and_completed_bar_signals_unchanged(self):
        day = dt.date(2026, 1, 5)
        bars = session_bars(day, "15m", price=100)
        bars[1] = Bar(bars[1].ts, 101, 102, 100, 101, 1000)
        bars[2] = Bar(bars[2].ts, 105, 106, 104, 105, 1000)
        quality = {"complete": True, "defects": [], "expected_breaks": []}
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
            Threshold(), {}, book, "15m", "swing", day, day, quality, False,
        )
        self.assertTrue(result["trades"] or book.positions)
        filled = [row for row in result["orders"] if row.get("status") == "filled" and row.get("side") == "buy"]
        # Fill is the next bar's open (105), never the signal close (101).
        self.assertEqual(filled[0]["fill"], "105.00")
        self.assertNotEqual(filled[0]["fill"], "101.00")

    def test_shared_portfolio_cash_and_risk_limits_remain(self):
        day = dt.date(2026, 1, 5)
        bars_a = session_bars(day, "15m", price=100)
        bars_b = session_bars(day, "15m", price=100)
        bars_a[0] = Bar(bars_a[0].ts, 100, 101, 99, 100.5, 1000)
        bars_b[0] = Bar(bars_b[0].ts, 100, 101, 99, 100.5, 1000)
        membership = {
            "2026-01-05": {
                "sec-a": {"security_id": "sec-a", "symbol": "AAA", "exchange": "NSE"},
                "sec-b": {"security_id": "sec-b", "symbol": "BBB", "exchange": "NSE"},
            }
        }

        class Enter(object):
            name = "enter"

            def warmup_bars(self, config):
                return 0

            def on_bar(self, ctx):
                if ctx["index"] == 0 and not ctx.get("position_open"):
                    return [{
                        "action": "enter_long", "reason": "in",
                        "stop_mode": "pct", "stop_value": 1,
                        "target_mode": "rr", "target_value": 2,
                    }]
                return []

        book = Portfolio(
            50000,
            {"max_loss_per_trade_inr": 50000, "max_daily_loss_inr": 50000,
             "max_trades_per_day": 10, "min_reward_risk": 1},
            flat_schedule(),
            max_open_positions=1,
            max_allocation_pct=100,
        )
        result = run_simulation(
            {
                "sec-a": Frame("AAA", "NSE", bars_a, security_id="sec-a", book_key="sec-a"),
                "sec-b": Frame("BBB", "NSE", bars_b, security_id="sec-b", book_key="sec-b"),
            },
            Enter(), {}, book, "15m", "swing", day, day, {"complete": True, "defects": []}, True,
            membership_by_session=membership,
        )
        open_count = len(book.positions)
        rejected = [row for row in result["orders"] if row.get("reason") == "max_open_positions"]
        self.assertLessEqual(open_count, 1)
        self.assertTrue(open_count == 1 or rejected)

    def test_same_timestamp_book_key_contention_is_deterministic(self):
        """C.5.1: earlier book_key wins under max_open_positions=1; outcome is stable."""
        day = dt.date(2026, 1, 5)
        bars_a = session_bars(day, "15m", price=100)
        bars_b = session_bars(day, "15m", price=100)
        bars_a[0] = Bar(bars_a[0].ts, 100, 101, 99, 100.5, 1000)
        bars_b[0] = Bar(bars_b[0].ts, 100, 101, 99, 100.5, 1000)
        # Identical timestamps; fill bar opens match so only book_key order decides.
        self.assertEqual(bars_a[0].ts, bars_b[0].ts)
        self.assertEqual(bars_a[1].ts, bars_b[1].ts)
        membership = {
            "2026-01-05": {
                "sec-a": {"security_id": "sec-a", "symbol": "AAA", "exchange": "NSE"},
                "sec-b": {"security_id": "sec-b", "symbol": "BBB", "exchange": "NSE"},
            }
        }

        class EnterBoth(object):
            name = "enter_both"

            def warmup_bars(self, config):
                return 0

            def on_bar(self, ctx):
                if ctx["index"] == 0 and not ctx.get("position_open"):
                    return [{
                        "action": "enter_long", "reason": "same_ts",
                        "stop_mode": "pct", "stop_value": 1,
                        "target_mode": "rr", "target_value": 2,
                    }]
                return []

        # Insert sec-b before sec-a so dict order cannot explain the winner.
        frames = {
            "sec-b": Frame("BBB", "NSE", bars_b, security_id="sec-b", book_key="sec-b"),
            "sec-a": Frame("AAA", "NSE", bars_a, security_id="sec-a", book_key="sec-a"),
        }
        limits = {
            "max_loss_per_trade_inr": 50000, "max_daily_loss_inr": 50000,
            "max_trades_per_day": 10, "min_reward_risk": 1,
        }

        def once():
            book = Portfolio(50000, limits, flat_schedule(), max_open_positions=1, max_allocation_pct=100)
            result = run_simulation(
                frames, EnterBoth(), {}, book, "15m", "swing", day, day,
                {"complete": True, "defects": []}, True,
                membership_by_session=membership,
            )
            return book, result

        first_book, first = once()
        second_book, second = once()

        self.assertEqual(list(first_book.positions.keys()), ["sec-a"])
        self.assertNotIn("sec-b", first_book.positions)
        rejected = [
            row for row in first["orders"]
            if row.get("status") == "rejected" and row.get("symbol") == "sec-b"
        ]
        self.assertTrue(rejected, first["orders"])
        self.assertEqual(rejected[0]["reason"], "max_open_positions")
        buys = [
            row for row in first["orders"]
            if row.get("status") == "filled" and row.get("side") == "buy"
        ]
        self.assertEqual([row["symbol"] for row in buys], ["sec-a"])
        self.assertEqual(len(first_book.positions), 1)
        self.assertTrue(first["paper"] and not first["live_trading"] and not first["order_sent"])

        self.assertEqual(list(second_book.positions.keys()), list(first_book.positions.keys()))
        self.assertEqual(
            [(row.get("symbol"), row.get("status"), row.get("reason"), row.get("side"))
             for row in second["orders"]],
            [(row.get("symbol"), row.get("status"), row.get("reason"), row.get("side"))
             for row in first["orders"]],
        )


class DelistingSuspensionAndZeroVolume(unittest.TestCase):
    """C.5.2 / C.5.3. Documented status and zero-volume policies; no algorithm changes."""

    def setUp(self):
        self.cfg = load_config()
        self.days = [
            dt.date(2026, 1, 5), dt.date(2026, 1, 6), dt.date(2026, 1, 7),
            dt.date(2026, 1, 8), dt.date(2026, 1, 9),
        ]

    def _status(self, kind, day="2026-01-07", security_id="sec-a", symbol="AAA"):
        return {
            "observation_id": "%s-%s" % (kind, day),
            "event_id": "%s-%s" % (kind, day),
            "security_id": security_id,
            "kind": kind,
            "symbol": symbol,
            "exchange": "NSE",
            "effective_from": day,
            "known_from": day,
            "known_at": "%sT09:00:00+05:30" % day,
            "source": "fixture-%s" % kind,
        }

    def _status_information_kinds(self, prepared, session_date):
        kinds = []
        for session in (prepared.get("universe_result") or {}).get("sessions") or []:
            if session.get("session_date") != session_date:
                continue
            for item in session.get("information") or []:
                kinds.append(item.get("defect_type"))
        return kinds

    def _priced_days(self):
        # Listing starts 2026-01-01; EMA slow=2 needs two prior open sessions for warmup.
        return [dt.date(2026, 1, 1), dt.date(2026, 1, 2)] + list(self.days)

    def test_delisting_is_informational_and_does_not_end_membership(self):
        membership = [coverage(), spell()]
        security = [listing(), self._status("delisting")]
        prepared = resolve_run_universe(
            {
                "universe_mode": "historical_pit",
                "index_id": "syn-index",
                "membership_visibility_mode": "session_date",
                "membership_observations": membership,
                "security_observations": security,
            },
            "2026-01-05", "2026-01-09", "1d",
        )
        self.assertIn("security_status", self._status_information_kinds(prepared, "2026-01-07"))
        result = run_request({
            "strategy": "ema_crossover",
            "universe_mode": "historical_pit",
            "index_id": "syn-index",
            "membership_visibility_mode": "session_date",
            "membership_observations": membership,
            "security_observations": security,
            "interval": "1d",
            "style": "swing",
            "start": "2026-01-05",
            "end": "2026-01-09",
            "capital": 50000,
            "offline": {"AAA": daily_chart(self._priced_days())},
            "module_config": self.cfg,
            "strategy_config": {"fast": 1, "slow": 2, "stop_pct": 50, "target_rr": 5},
            "now": dt.datetime(2026, 1, 9, 16, 0, tzinfo=IST),
        })
        self.assertIn("sec-a", (result.get("membership_by_session") or {}).get("2026-01-07") or {})
        self.assertTrue(result["complete"], result.get("data_quality"))
        self.assertTrue(result["paper"] and not result["live_trading"] and not result["order_sent"])

    def test_suspension_is_informational_and_does_not_end_membership(self):
        membership = [coverage(), spell()]
        security = [listing(), self._status("suspension")]
        prepared = resolve_run_universe(
            {
                "universe_mode": "historical_pit",
                "index_id": "syn-index",
                "membership_visibility_mode": "session_date",
                "membership_observations": membership,
                "security_observations": security,
            },
            "2026-01-05", "2026-01-09", "1d",
        )
        self.assertIn("security_status", self._status_information_kinds(prepared, "2026-01-07"))
        result = run_request({
            "strategy": "ema_crossover",
            "universe_mode": "historical_pit",
            "index_id": "syn-index",
            "membership_visibility_mode": "session_date",
            "membership_observations": membership,
            "security_observations": security,
            "interval": "1d",
            "style": "swing",
            "start": "2026-01-05",
            "end": "2026-01-09",
            "capital": 50000,
            "offline": {"AAA": daily_chart(self._priced_days())},
            "module_config": self.cfg,
            "strategy_config": {"fast": 1, "slow": 2, "stop_pct": 50, "target_rr": 5},
            "now": dt.datetime(2026, 1, 9, 16, 0, tzinfo=IST),
        })
        self.assertIn("sec-a", (result.get("membership_by_session") or {}).get("2026-01-07") or {})
        self.assertTrue(result["complete"], result.get("data_quality"))

    def test_open_position_after_membership_end_can_still_stop_out(self):
        day0 = dt.date(2026, 1, 5)
        day1 = dt.date(2026, 1, 6)
        day2 = dt.date(2026, 1, 7)
        bars = [
            Bar(dt.datetime.combine(day0, dt.time(9, 15), IST), 100, 101, 99, 100, 1000),
            Bar(dt.datetime.combine(day1, dt.time(9, 15), IST), 100, 101, 99, 100, 1000),
            Bar(dt.datetime.combine(day2, dt.time(9, 15), IST), 98, 99, 90, 91, 1000),
        ]
        frame = Frame("AAA", "NSE", bars, security_id="sec-a", book_key="sec-a")
        member = {"sec-a": {"security_id": "sec-a", "symbol": "AAA", "exchange": "NSE"}}
        membership = {
            "2026-01-05": member,
            "2026-01-06": member,
            "2026-01-07": {},
        }

        class EnterThenHold(object):
            name = "enter_then_hold"

            def warmup_bars(self, config):
                return 0

            def on_bar(self, ctx):
                if ctx["index"] == 0 and not ctx.get("position_open"):
                    return [{
                        "action": "enter_long", "reason": "in",
                        "stop_mode": "pct", "stop_value": 5,
                        "target_mode": "rr", "target_value": 5,
                    }]
                return []

        book = Portfolio(50000, wide_limits(), flat_schedule(), 3, 100)
        result = run_simulation(
            {"sec-a": frame}, EnterThenHold(), {}, book, "1d", "swing",
            day0, day2, {"complete": True, "defects": []}, True,
            membership_by_session=membership,
        )
        self.assertNotIn("sec-a", book.positions, result["orders"])
        stops = [
            row for row in result["orders"]
            if row.get("side") == "sell" and row.get("reason") in ("stop", "stop_gap")
        ]
        self.assertTrue(stops, result["orders"])
        self.assertEqual(stops[0].get("session_date"), "2026-01-07")
        member_exits = [
            row for row in result["orders"]
            if row.get("side") == "sell" and "member" in (row.get("reason") or "")
        ]
        self.assertEqual(member_exits, [])

    def test_missing_prices_with_status_stay_incomplete_under_allow_incomplete(self):
        membership = [coverage(), spell()]
        security = [listing(), self._status("delisting")]
        # Prices only outside the request window: member stays, no fabricated bars.
        empty = {"AAA": daily_chart([dt.date(2026, 2, 2)], price=100)}
        result = run_request({
            "strategy": "ema_crossover",
            "universe_mode": "historical_pit",
            "index_id": "syn-index",
            "membership_visibility_mode": "session_date",
            "membership_observations": membership,
            "security_observations": security,
            "interval": "1d",
            "style": "swing",
            "start": "2026-01-05",
            "end": "2026-01-09",
            "capital": 50000,
            "offline": empty,
            "allow_incomplete": True,
            "module_config": self.cfg,
            "strategy_config": {"fast": 1, "slow": 2, "stop_pct": 50, "target_rr": 5},
            "now": dt.datetime(2026, 1, 9, 16, 0, tzinfo=IST),
        })
        self.assertFalse(result["complete"])
        universe_defects = (result.get("data_quality") or {}).get("universe_defects") or []
        self.assertTrue(
            any(item.get("defect_type") == "member_price_missing" for item in universe_defects),
            result.get("data_quality"),
        )
        sessions = result.get("membership_by_session") or {}
        self.assertTrue(any("sec-a" in (members or {}) for members in sessions.values()), sessions)

    def test_zero_volume_bar_is_valid_and_does_not_block_paper_fill(self):
        day = dt.date(2026, 1, 5)
        bars = session_bars(day, "15m", price=100, volume=0)
        bars[0] = Bar(bars[0].ts, 100, 101, 99, 100.5, 0)
        bars[1] = Bar(bars[1].ts, 101, 102, 100, 101, 0)
        quality = {"complete": True, "defects": [], "expected_breaks": []}
        book = Portfolio(50000, wide_limits(), flat_schedule(), 3, 100)

        class Enter(object):
            name = "enter_zero_vol"

            def warmup_bars(self, config):
                return 0

            def on_bar(self, ctx):
                if ctx["index"] == 0 and not ctx.get("position_open"):
                    return [{
                        "action": "enter_long", "reason": "zero_vol",
                        "stop_mode": "pct", "stop_value": 5,
                        "target_mode": "rr", "target_value": 2,
                    }]
                return []

        result = run_simulation(
            {"RELIANCE": Frame("RELIANCE", "NSE", bars)},
            Enter(), {}, book, "15m", "swing", day, day, quality, False,
        )
        filled = [
            row for row in result["orders"]
            if row.get("status") == "filled" and row.get("side") == "buy"
        ]
        self.assertTrue(filled, result["orders"])
        self.assertEqual(filled[0]["fill"], "101.00")
        self.assertTrue(result["paper"] and not result["live_trading"] and not result["order_sent"])

    def test_zero_volume_run_quality_warning_remains_visible(self):
        from india.data.quality import assess_series
        from india.tests.test_quality import candles_for, point

        zeros, _defects = candles_for([
            point("2026-01-05", close=100, volume=0),
            point("2026-01-06", close=100, volume=0),
            point("2026-01-07", close=100, volume=0),
        ])
        quality = assess_series("AAA", "NSE", "1d", zeros, "2026-01-05", "2026-01-07", "synthetic")
        self.assertTrue(quality["complete"], quality["defects"])
        kinds = {item["defect_type"] for item in quality["warnings"]}
        self.assertIn("zero_volume_run", kinds)
        self.assertEqual(quality["warnings"][0]["severity"], "warning")


class SecurityIdentityRemediation(unittest.TestCase):
    """Stage 6 Checkpoint B.1. Mid-window rename and offline payload identity."""

    def setUp(self):
        self.cfg = load_config()
        self.days = [
            dt.date(2026, 1, 5), dt.date(2026, 1, 6), dt.date(2026, 1, 7),
            dt.date(2026, 1, 8), dt.date(2026, 1, 9),
        ]

    def _rename_observations(self):
        membership = [
            coverage(),
            spell(
                security_id="sec-renamed", symbol="OLD",
                observation_id="spell-renamed", event_id="spell-renamed",
                effective_from="2026-01-05", effective_to=None,
            ),
        ]
        security = [
            listing(
                "sec-renamed", "OLD",
                observation_id="list-old", event_id="list-old",
                effective_from="2026-01-01", effective_to="2026-01-07",
            ),
            listing(
                "sec-renamed", "NEW",
                observation_id="list-new", event_id="list-rename",
                kind="rename",
                effective_from="2026-01-07",
                known_from="2026-01-06",
                known_at="2026-01-06T16:00:00+05:30",
            ),
        ]
        return membership, security

    def test_mid_window_rename_uses_per_session_ticker_candles(self):
        membership, security = self._rename_observations()
        prepared = resolve_run_universe(
            {
                "universe_mode": "historical_pit",
                "index_id": "syn-index",
                "membership_visibility_mode": "session_date",
                "membership_observations": membership,
                "security_observations": security,
            },
            "2026-01-05", "2026-01-09", "1d",
        )
        offline = {
            "OLD": daily_chart(self.days, price=11),
            "NEW": daily_chart(self.days, price=77),
        }
        frames, _quality = load_pit_frames(
            prepared, "1d", "2026-01-05", "2026-01-09", offline_payloads=offline,
        )
        frame = frames["sec-renamed"]
        self.assertEqual(frame.book_key, "sec-renamed")
        by_day = {bar.ts.astimezone(IST).date().isoformat(): bar.close for bar in frame.bars}
        self.assertEqual(by_day["2026-01-06"], 11)
        self.assertEqual(by_day["2026-01-07"], 77)
        self.assertEqual(frame.listing_by_session["2026-01-06"]["symbol"], "OLD")
        self.assertEqual(frame.listing_by_session["2026-01-07"]["symbol"], "NEW")

    def test_same_security_keeps_one_book_across_rename(self):
        membership, security = self._rename_observations()
        result = run_request({
            "strategy": "ema_crossover",
            "universe_mode": "historical_pit",
            "index_id": "syn-index",
            "membership_visibility_mode": "session_date",
            "membership_observations": membership,
            "security_observations": security,
            "interval": "1d",
            "style": "swing",
            "start": "2026-01-05",
            "end": "2026-01-09",
            "capital": 50000,
            "offline": {
                "OLD": daily_chart(self.days, price=11),
                "NEW": daily_chart(self.days, price=77),
            },
            "module_config": self.cfg,
            "strategy_config": {"fast": 1, "slow": 2, "stop_pct": 50, "target_rr": 5},
            "allow_incomplete": True,
            "now": dt.datetime(2026, 1, 9, 16, 0, tzinfo=IST),
        })
        self.assertEqual(result["universe_mode"], "historical_pit")
        members = result.get("membership_by_session") or {}
        self.assertIn("sec-renamed", members.get("2026-01-06") or {})
        self.assertIn("sec-renamed", members.get("2026-01-07") or {})
        self.assertEqual(members["2026-01-06"]["sec-renamed"]["symbol"], "OLD")
        self.assertEqual(members["2026-01-07"]["sec-renamed"]["symbol"], "NEW")

    def test_reused_old_ticker_does_not_inherit_renamed_security(self):
        membership = [
            coverage(),
            spell(
                security_id="sec-renamed", symbol="OLD",
                observation_id="spell-renamed", event_id="spell-renamed",
            ),
            spell(
                security_id="sec-reuse", symbol="OLD",
                observation_id="spell-reuse", event_id="spell-reuse",
                effective_from="2026-01-07", known_from="2026-01-07",
                known_at="2026-01-07T16:00:00+05:30",
            ),
        ]
        security = [
            listing(
                "sec-renamed", "OLD",
                observation_id="list-old", event_id="list-old",
                effective_from="2026-01-01", effective_to="2026-01-07",
            ),
            listing(
                "sec-renamed", "NEW",
                observation_id="list-new", event_id="list-rename",
                kind="rename", effective_from="2026-01-07",
                known_from="2026-01-06", known_at="2026-01-06T16:00:00+05:30",
            ),
            listing(
                "sec-reuse", "OLD",
                observation_id="list-reuse", event_id="list-reuse",
                effective_from="2026-01-07",
                known_from="2026-01-07", known_at="2026-01-07T09:00:00+05:30",
            ),
        ]
        prepared = resolve_run_universe(
            {
                "universe_mode": "historical_pit",
                "index_id": "syn-index",
                "membership_visibility_mode": "session_date",
                "membership_observations": membership,
                "security_observations": security,
            },
            "2026-01-05", "2026-01-09", "1d",
        )
        offline = {
            "sec-renamed": daily_chart(self.days, price=11),
            "NEW": daily_chart(self.days, price=77),
            "sec-reuse": daily_chart(self.days, price=55),
        }
        # On 2026-01-07 both NEW (renamed) and OLD (reuse) exist; OLD ticker is shared that day
        # across listing history — security-specific payloads keep books apart.
        frames, _quality = load_pit_frames(
            prepared, "1d", "2026-01-05", "2026-01-09", offline_payloads=offline,
        )
        self.assertIn("sec-renamed", frames)
        self.assertIn("sec-reuse", frames)
        renamed = {bar.ts.astimezone(IST).date().isoformat(): bar.close
                   for bar in frames["sec-renamed"].bars}
        reused = {bar.ts.astimezone(IST).date().isoformat(): bar.close
                  for bar in frames["sec-reuse"].bars}
        self.assertEqual(renamed.get("2026-01-06"), 11)
        self.assertEqual(renamed.get("2026-01-07"), 77)
        self.assertEqual(reused.get("2026-01-07"), 55)

    def test_missing_rename_side_candles_are_incomplete(self):
        membership, security = self._rename_observations()
        result = run_request({
            "strategy": "ema_crossover",
            "universe_mode": "historical_pit",
            "index_id": "syn-index",
            "membership_visibility_mode": "session_date",
            "membership_observations": membership,
            "security_observations": security,
            "interval": "1d",
            "style": "swing",
            "start": "2026-01-05",
            "end": "2026-01-09",
            "offline": {"OLD": daily_chart(self.days, price=11)},
            "module_config": self.cfg,
            "allow_incomplete": True,
            "now": dt.datetime(2026, 1, 9, 16, 0, tzinfo=IST),
        })
        self.assertFalse(result["complete"])
        defects = result["data_quality"].get("universe_defects") or []
        self.assertTrue(
            any(item.get("defect_type") == "member_price_missing" for item in defects),
            result["data_quality"],
        )

    def test_unambiguous_ticker_offline_payload_works(self):
        membership = [coverage(), spell()]
        security = [listing()]
        prepared = resolve_run_universe(
            {
                "universe_mode": "historical_pit",
                "index_id": "syn-index",
                "membership_visibility_mode": "session_date",
                "membership_observations": membership,
                "security_observations": security,
            },
            "2026-01-05", "2026-01-06", "1d",
        )
        frames, quality = load_pit_frames(
            prepared, "1d", "2026-01-05", "2026-01-06",
            offline_payloads={"AAA": daily_chart(self.days[:2], price=42)},
        )
        self.assertTrue(quality["complete"] or frames["sec-a"].bars)
        self.assertEqual(frames["sec-a"].bars[0].close, 42)

    def test_ambiguous_ticker_offline_payload_is_rejected(self):
        membership = [
            coverage(),
            spell(security_id="sec-one", symbol="DUP", observation_id="s1", event_id="s1"),
            spell(security_id="sec-two", symbol="DUP", observation_id="s2", event_id="s2",
                  published_exchange="BSE"),
        ]
        security = [
            listing("sec-one", "DUP"),
            listing("sec-two", "DUP", exchange="BSE", observation_id="l2", event_id="l2"),
        ]
        prepared = resolve_run_universe(
            {
                "universe_mode": "historical_pit",
                "index_id": "syn-index",
                "membership_visibility_mode": "session_date",
                "membership_observations": membership,
                "security_observations": security,
            },
            "2026-01-05", "2026-01-06", "1d",
        )
        with self.assertRaises(UniverseError) as raised:
            load_pit_frames(
                prepared, "1d", "2026-01-05", "2026-01-06",
                offline_payloads={"DUP": daily_chart(self.days[:2])},
            )
        self.assertIn("ambiguous", str(raised.exception).lower())

    def test_security_specific_payloads_for_shared_ticker(self):
        membership = [
            coverage(),
            spell(security_id="sec-one", symbol="DUP", observation_id="s1", event_id="s1"),
            spell(security_id="sec-two", symbol="DUP", observation_id="s2", event_id="s2"),
        ]
        security = [
            listing("sec-one", "DUP"),
            listing(
                "sec-two", "DUP", observation_id="l2", event_id="l2",
                # Same exchange forces shared listing key and security-specific payloads.
            ),
        ]
        # Two securities claiming same NSE ticker is an unresolved identity at the resolver;
        # use BSE for the second so membership resolves but ticker key DUP is still shared.
        membership[2] = spell(
            security_id="sec-two", symbol="DUP", observation_id="s2", event_id="s2",
            published_exchange="BSE",
        )
        security[1] = listing(
            "sec-two", "DUP", exchange="BSE", observation_id="l2", event_id="l2",
        )
        prepared = resolve_run_universe(
            {
                "universe_mode": "historical_pit",
                "index_id": "syn-index",
                "membership_visibility_mode": "session_date",
                "membership_observations": membership,
                "security_observations": security,
            },
            "2026-01-05", "2026-01-06", "1d",
        )
        frames, _quality = load_pit_frames(
            prepared, "1d", "2026-01-05", "2026-01-06",
            offline_payloads={
                "sec-one": daily_chart(self.days[:2], price=10),
                "sec-two": daily_chart(self.days[:2], price=90),
            },
        )
        self.assertEqual(frames["sec-one"].bars[0].close, 10)
        self.assertEqual(frames["sec-two"].bars[0].close, 90)

    def test_explicit_and_current_snapshot_remain_compatible(self):
        explicit = resolve_run_universe(
            {"symbol": "AAA", "universe_mode": "explicit", "exchange": "NSE"},
            "2026-01-05", "2026-01-06", "1d",
        )
        self.assertEqual(explicit["universe_mode"], "explicit")
        frames, _quality = load_frames(
            explicit["entries"], "1d", "2026-01-05", "2026-01-06",
            offline_payloads={"AAA": daily_chart(self.days[:2], price=5)},
        )
        self.assertEqual(frames["AAA"].bars[0].close, 5)
        snapshot = resolve_run_universe(
            {"universe": "nifty50", "universe_mode": "current_snapshot"},
            "2026-01-05", "2026-01-06", "1d",
        )
        self.assertFalse(snapshot["historical"])
        self.assertIn("not point-in-time", snapshot["universe_note"])

    def test_checkpoint_b_removal_and_next_bar_still_hold(self):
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


class PostRemovalListingResolution(unittest.TestCase):
    """Stage 6 Checkpoint B.2. Listing resolution continues after index removal."""

    def setUp(self):
        self.cfg = load_config()
        self.days = [
            dt.date(2026, 1, 5), dt.date(2026, 1, 6), dt.date(2026, 1, 7),
            dt.date(2026, 1, 8), dt.date(2026, 1, 9),
        ]

    def _removed_then_renamed(self, rename_known_from="2026-01-06",
                              rename_known_at="2026-01-06T16:00:00+05:30"):
        membership = [
            coverage(),
            spell(
                security_id="sec-hold", symbol="OLD",
                observation_id="spell-hold", event_id="spell-hold",
                effective_from="2026-01-05", effective_to="2026-01-07",
            ),
        ]
        security = [
            listing(
                "sec-hold", "OLD",
                observation_id="list-old", event_id="list-old",
                effective_from="2026-01-01", effective_to="2026-01-07",
            ),
            listing(
                "sec-hold", "NEW",
                observation_id="list-new", event_id="list-rename",
                kind="rename",
                effective_from="2026-01-07",
                known_from=rename_known_from,
                known_at=rename_known_at,
            ),
        ]
        return membership, security

    def test_post_removal_rename_uses_new_ticker_candles(self):
        membership, security = self._removed_then_renamed()
        prepared = resolve_run_universe(
            {
                "universe_mode": "historical_pit",
                "index_id": "syn-index",
                "membership_visibility_mode": "session_date",
                "membership_observations": membership,
                "security_observations": security,
            },
            "2026-01-05", "2026-01-09", "1d",
        )
        frames, quality = load_pit_frames(
            prepared, "1d", "2026-01-05", "2026-01-09",
            offline_payloads={
                "OLD": daily_chart(self.days, price=11),
                "NEW": daily_chart(self.days, price=77),
            },
        )
        frame = frames["sec-hold"]
        by_day = {bar.ts.astimezone(IST).date().isoformat(): bar.close for bar in frame.bars}
        self.assertEqual(by_day["2026-01-06"], 11)
        self.assertEqual(by_day["2026-01-07"], 77)
        self.assertEqual(by_day["2026-01-08"], 77)
        self.assertEqual(frame.listing_by_session["2026-01-06"]["symbol"], "OLD")
        self.assertEqual(frame.listing_by_session["2026-01-07"]["symbol"], "NEW")
        self.assertTrue(quality["complete"], quality)

    def test_post_removal_exchange_change_uses_new_exchange_series(self):
        membership = [
            coverage(),
            spell(
                security_id="sec-x", symbol="AAA",
                observation_id="spell-x", event_id="spell-x",
                effective_from="2026-01-05", effective_to="2026-01-07",
            ),
        ]
        security = [
            listing(
                "sec-x", "AAA",
                observation_id="list-nse", event_id="list-nse",
                effective_from="2026-01-01", effective_to="2026-01-07",
            ),
            listing(
                "sec-x", "AAA",
                observation_id="list-bse", event_id="list-xchg",
                kind="exchange_change", exchange="BSE",
                effective_from="2026-01-07",
                known_from="2026-01-06",
                known_at="2026-01-06T16:00:00+05:30",
            ),
        ]
        prepared = resolve_run_universe(
            {
                "universe_mode": "historical_pit",
                "index_id": "syn-index",
                "membership_visibility_mode": "session_date",
                "membership_observations": membership,
                "security_observations": security,
            },
            "2026-01-05", "2026-01-09", "1d",
        )
        frames, _quality = load_pit_frames(
            prepared, "1d", "2026-01-05", "2026-01-09",
            offline_payloads={
                "AAA.NSE": daily_chart(self.days, price=10),
                "AAA.BSE": daily_chart(self.days, price=90),
            },
        )
        frame = frames["sec-x"]
        by_day = {bar.ts.astimezone(IST).date().isoformat(): bar.close for bar in frame.bars}
        self.assertEqual(by_day["2026-01-06"], 10)
        self.assertEqual(by_day["2026-01-07"], 90)
        self.assertEqual(frame.listing_by_session["2026-01-07"]["exchange"], "BSE")

    def test_same_security_keeps_one_book_across_removal_and_rename(self):
        membership, security = self._removed_then_renamed()
        result = run_request({
            "strategy": "ema_crossover",
            "universe_mode": "historical_pit",
            "index_id": "syn-index",
            "membership_visibility_mode": "session_date",
            "membership_observations": membership,
            "security_observations": security,
            "interval": "1d",
            "style": "swing",
            "start": "2026-01-05",
            "end": "2026-01-09",
            "capital": 50000,
            "offline": {
                "OLD": daily_chart(self.days, price=11),
                "NEW": daily_chart(self.days, price=77),
            },
            "module_config": self.cfg,
            "strategy_config": {"fast": 1, "slow": 2, "stop_pct": 50, "target_rr": 5},
            "allow_incomplete": True,
            "now": dt.datetime(2026, 1, 9, 16, 0, tzinfo=IST),
        })
        members = result.get("membership_by_session") or {}
        self.assertIn("sec-hold", members.get("2026-01-06") or {})
        self.assertNotIn("sec-hold", members.get("2026-01-07") or {})
        prepared = resolve_run_universe(
            {
                "universe_mode": "historical_pit",
                "index_id": "syn-index",
                "membership_visibility_mode": "session_date",
                "membership_observations": membership,
                "security_observations": security,
            },
            "2026-01-05", "2026-01-09", "1d",
        )
        frames, _quality = load_pit_frames(
            prepared, "1d", "2026-01-05", "2026-01-09",
            offline_payloads={
                "OLD": daily_chart(self.days, price=11),
                "NEW": daily_chart(self.days, price=77),
            },
        )
        self.assertEqual(frames["sec-hold"].book_key, "sec-hold")
        self.assertEqual(frames["sec-hold"].security_id, "sec-hold")

    def test_reused_old_ticker_cannot_inherit_post_removal_position(self):
        membership = [
            coverage(),
            spell(
                security_id="sec-hold", symbol="OLD",
                observation_id="spell-hold", event_id="spell-hold",
                effective_from="2026-01-05", effective_to="2026-01-07",
            ),
            spell(
                security_id="sec-reuse", symbol="OLD",
                observation_id="spell-reuse", event_id="spell-reuse",
                effective_from="2026-01-07", known_from="2026-01-07",
                known_at="2026-01-07T16:00:00+05:30",
            ),
        ]
        security = [
            listing(
                "sec-hold", "OLD",
                observation_id="list-old", event_id="list-old",
                effective_from="2026-01-01", effective_to="2026-01-07",
            ),
            listing(
                "sec-hold", "NEW",
                observation_id="list-new", event_id="list-rename",
                kind="rename", effective_from="2026-01-07",
                known_from="2026-01-06", known_at="2026-01-06T16:00:00+05:30",
            ),
            listing(
                "sec-reuse", "OLD",
                observation_id="list-reuse", event_id="list-reuse",
                effective_from="2026-01-07",
                known_from="2026-01-07", known_at="2026-01-07T09:00:00+05:30",
            ),
        ]
        prepared = resolve_run_universe(
            {
                "universe_mode": "historical_pit",
                "index_id": "syn-index",
                "membership_visibility_mode": "session_date",
                "membership_observations": membership,
                "security_observations": security,
            },
            "2026-01-05", "2026-01-09", "1d",
        )
        frames, _quality = load_pit_frames(
            prepared, "1d", "2026-01-05", "2026-01-09",
            offline_payloads={
                "sec-hold": daily_chart(self.days, price=11),
                "NEW": daily_chart(self.days, price=77),
                "sec-reuse": daily_chart(self.days, price=55),
            },
        )
        hold = {bar.ts.astimezone(IST).date().isoformat(): bar.close
                for bar in frames["sec-hold"].bars}
        reuse = {bar.ts.astimezone(IST).date().isoformat(): bar.close
                 for bar in frames["sec-reuse"].bars}
        self.assertEqual(hold.get("2026-01-07"), 77)
        self.assertEqual(reuse.get("2026-01-07"), 55)
        self.assertNotEqual(frames["sec-hold"].book_key, frames["sec-reuse"].book_key)

    def test_visible_later_listing_is_applied(self):
        membership, security = self._removed_then_renamed(
            rename_known_from="2026-01-06",
            rename_known_at="2026-01-06T16:00:00+05:30",
        )
        prepared = resolve_run_universe(
            {
                "universe_mode": "historical_pit",
                "index_id": "syn-index",
                "membership_visibility_mode": "session_date",
                "membership_observations": membership,
                "security_observations": security,
            },
            "2026-01-05", "2026-01-09", "1d",
        )
        frames, _quality = load_pit_frames(
            prepared, "1d", "2026-01-05", "2026-01-09",
            offline_payloads={
                "OLD": daily_chart(self.days, price=11),
                "NEW": daily_chart(self.days, price=77),
            },
        )
        self.assertEqual(frames["sec-hold"].listing_by_session["2026-01-07"]["symbol"], "NEW")

    def test_not_yet_known_later_listing_is_not_applied(self):
        membership, security = self._removed_then_renamed(
            rename_known_from="2026-01-08",
            rename_known_at="2026-01-08T16:00:00+05:30",
        )
        # OLD ends 2026-01-07; rename not visible until 01-08 → 01-07 unresolved.
        prepared = resolve_run_universe(
            {
                "universe_mode": "historical_pit",
                "index_id": "syn-index",
                "membership_visibility_mode": "session_date",
                "membership_observations": membership,
                "security_observations": security,
            },
            "2026-01-05", "2026-01-09", "1d",
        )
        frames, quality = load_pit_frames(
            prepared, "1d", "2026-01-05", "2026-01-09",
            offline_payloads={
                "OLD": daily_chart(self.days, price=11),
                "NEW": daily_chart(self.days, price=77),
            },
        )
        self.assertIsNone(frames["sec-hold"].listing_by_session.get("2026-01-07"))
        by_day = {bar.ts.astimezone(IST).date().isoformat(): bar.close
                  for bar in frames["sec-hold"].bars}
        self.assertNotEqual(by_day.get("2026-01-07"), 11)
        self.assertNotIn("2026-01-07", by_day)
        self.assertFalse(quality["complete"], quality)
        self.assertEqual(frames["sec-hold"].listing_by_session.get("2026-01-08", {}).get("symbol"), "NEW")

    def test_timestamp_visibility_respects_known_at(self):
        membership, security = self._removed_then_renamed(
            rename_known_from="2026-01-01",
            rename_known_at="2026-01-07T16:00:00+05:30",
        )
        prepared = resolve_run_universe(
            {
                "universe_mode": "historical_pit",
                "index_id": "syn-index",
                "membership_visibility_mode": "timestamp",
                "membership_observations": membership,
                "security_observations": security,
            },
            "2026-01-05", "2026-01-09", "1d",
        )
        frames, quality = load_pit_frames(
            prepared, "1d", "2026-01-05", "2026-01-09",
            offline_payloads={
                "OLD": daily_chart(self.days, price=11),
                "NEW": daily_chart(self.days, price=77),
            },
        )
        # Session close on 2026-01-07 is 15:30 IST; rename known_at is 16:00 that day.
        self.assertIsNone(frames["sec-hold"].listing_by_session.get("2026-01-07"))
        self.assertEqual(frames["sec-hold"].listing_by_session.get("2026-01-08", {}).get("symbol"), "NEW")
        self.assertFalse(quality["complete"], quality)

    def test_invalid_timestamp_visibility_does_not_fall_back(self):
        # Direct schedule resolution: invalid known_at must not fall back to known_from.
        sessions = [
            {
                "session_date": "2026-01-06",
                "members": [{
                    "security_id": "sec-hold", "symbol": "OLD", "exchange": "NSE",
                }],
            },
            {"session_date": "2026-01-07", "members": []},
        ]
        security = [
            listing(
                "sec-hold", "OLD",
                observation_id="list-old", event_id="list-old",
                effective_from="2026-01-01", effective_to="2026-01-07",
                known_at="2026-01-01T09:00:00+05:30",
            ),
            listing(
                "sec-hold", "NEW",
                observation_id="list-new", event_id="list-rename",
                kind="rename",
                effective_from="2026-01-07",
                known_from="2026-01-06",
                known_at="2026-01-06T16:00:00",  # naive — invalid for timestamp mode
            ),
        ]
        schedule, defects, _meta = resolve_security_listing_schedule(
            sessions, security, "timestamp",
        )
        kinds = {item.get("defect_type") for item in defects}
        self.assertTrue(
            "known_at_invalid" in kinds or "known_at_required" in kinds,
            defects,
        )
        self.assertIsNone(schedule["sec-hold"].get("2026-01-07"))
        # known_from would have made NEW visible under session_date; timestamp must not.
        self.assertNotEqual(
            (schedule["sec-hold"].get("2026-01-07") or {}).get("symbol"),
            "NEW",
        )

    def test_visible_correction_changes_listing_after_cutoff(self):
        membership = [
            coverage(),
            spell(
                security_id="sec-hold", symbol="OLD",
                observation_id="spell-hold", event_id="spell-hold",
                effective_from="2026-01-05", effective_to="2026-01-07",
            ),
        ]
        security = [
            listing(
                "sec-hold", "OLD",
                observation_id="list-old", event_id="list-old",
                effective_from="2026-01-01", effective_to="2026-01-07",
            ),
            listing(
                "sec-hold", "WRONG",
                observation_id="list-wrong", event_id="list-rename",
                kind="rename",
                effective_from="2026-01-07",
                known_from="2026-01-06",
                known_at="2026-01-06T16:00:00+05:30",
            ),
            listing(
                "sec-hold", "NEW",
                observation_id="list-correct", event_id="list-rename",
                kind="rename",
                effective_from="2026-01-07",
                known_from="2026-01-08",
                known_at="2026-01-08T16:00:00+05:30",
                corrects_observation_id="list-wrong",
            ),
        ]
        prepared = resolve_run_universe(
            {
                "universe_mode": "historical_pit",
                "index_id": "syn-index",
                "membership_visibility_mode": "session_date",
                "membership_observations": membership,
                "security_observations": security,
            },
            "2026-01-05", "2026-01-09", "1d",
        )
        frames, _quality = load_pit_frames(
            prepared, "1d", "2026-01-05", "2026-01-09",
            offline_payloads={
                "OLD": daily_chart(self.days, price=11),
                "WRONG": daily_chart(self.days, price=33),
                "NEW": daily_chart(self.days, price=77),
            },
        )
        self.assertEqual(frames["sec-hold"].listing_by_session["2026-01-07"]["symbol"], "WRONG")
        self.assertEqual(frames["sec-hold"].listing_by_session["2026-01-08"]["symbol"], "NEW")
        by_day = {bar.ts.astimezone(IST).date().isoformat(): bar.close
                  for bar in frames["sec-hold"].bars}
        self.assertEqual(by_day["2026-01-07"], 33)
        self.assertEqual(by_day["2026-01-08"], 77)

    def test_missing_post_removal_listing_candles_are_incomplete(self):
        membership, security = self._removed_then_renamed()
        result = run_request({
            "strategy": "ema_crossover",
            "universe_mode": "historical_pit",
            "index_id": "syn-index",
            "membership_visibility_mode": "session_date",
            "membership_observations": membership,
            "security_observations": security,
            "interval": "1d",
            "style": "swing",
            "start": "2026-01-05",
            "end": "2026-01-09",
            "offline": {"OLD": daily_chart(self.days, price=11)},
            "module_config": self.cfg,
            "allow_incomplete": True,
            "now": dt.datetime(2026, 1, 9, 16, 0, tzinfo=IST),
        })
        self.assertFalse(result["complete"])
        defects = list(result["data_quality"].get("defects") or [])
        universe_defects = list(result["data_quality"].get("universe_defects") or [])
        kinds = {item.get("kind") for item in defects} | {
            item.get("defect_type") for item in universe_defects
        }
        self.assertTrue(
            "listing_price_missing" in kinds or "missing_offline_payload" in kinds,
            (kinds, result["data_quality"]),
        )

    def test_unresolved_newer_listing_never_uses_stale_complete(self):
        membership, security = self._removed_then_renamed(
            rename_known_from="2026-01-10",
            rename_known_at="2026-01-10T16:00:00+05:30",
        )
        prepared = resolve_run_universe(
            {
                "universe_mode": "historical_pit",
                "index_id": "syn-index",
                "membership_visibility_mode": "session_date",
                "membership_observations": membership,
                "security_observations": security,
            },
            "2026-01-05", "2026-01-09", "1d",
        )
        frames, quality = load_pit_frames(
            prepared, "1d", "2026-01-05", "2026-01-09",
            offline_payloads={
                "OLD": daily_chart(self.days, price=11),
                "NEW": daily_chart(self.days, price=77),
            },
        )
        by_day = {bar.ts.astimezone(IST).date().isoformat(): bar.close
                  for bar in frames["sec-hold"].bars}
        self.assertNotIn("2026-01-07", by_day)
        self.assertNotIn("2026-01-08", by_day)
        self.assertFalse(quality["complete"], quality)
        self.assertIsNone(frames["sec-hold"].listing_by_session.get("2026-01-07"))

    def test_index_removal_alone_does_not_force_close(self):
        membership = [
            coverage(),
            spell(
                security_id="sec-a", symbol="AAA",
                observation_id="spell-a", event_id="spell-a",
                effective_from="2026-01-05", effective_to="2026-01-07",
            ),
        ]
        security = [
            listing(
                "sec-a", "AAA",
                observation_id="list-a", event_id="list-a",
                effective_from="2026-01-01",
            ),
        ]
        day0 = dt.date(2026, 1, 5)
        day1 = dt.date(2026, 1, 6)
        day2 = dt.date(2026, 1, 7)
        prepared = resolve_run_universe(
            {
                "universe_mode": "historical_pit",
                "index_id": "syn-index",
                "membership_visibility_mode": "session_date",
                "membership_observations": membership,
                "security_observations": security,
            },
            "2026-01-05", "2026-01-09", "1d",
        )
        frames, quality = load_pit_frames(
            prepared, "1d", "2026-01-05", "2026-01-09",
            offline_payloads={"AAA": daily_chart(self.days, price=100)},
        )
        self.assertTrue(quality["complete"], quality)
        self.assertEqual(frames["sec-a"].listing_by_session["2026-01-07"]["symbol"], "AAA")
        member = {"sec-a": {"security_id": "sec-a", "symbol": "AAA", "exchange": "NSE"}}
        membership_by_session = {
            "2026-01-05": member,
            "2026-01-06": member,
            "2026-01-07": {},
        }
        book = Portfolio(50000, wide_limits(), flat_schedule(), 3, 100)
        result = run_simulation(
            frames, EnterFirst(), {}, book, "1d", "swing",
            day0, day2, {"complete": True, "defects": []}, True,
            membership_by_session=membership_by_session,
        )
        self.assertIn("sec-a", book.positions, result["orders"])
        forced = [
            row for row in result["orders"]
            if row.get("side") == "sell" and "member" in (row.get("reason") or "")
        ]
        self.assertFalse(forced, result["orders"])


class PreMembershipWarmupResolution(unittest.TestCase):
    """Stage 6 Checkpoint B.3. Warmup bars before index membership."""

    def setUp(self):
        self.cfg = load_config()
        # Include sessions before a mid-window join for EMA warmup=3.
        self.days = [
            dt.date(2026, 1, 2), dt.date(2026, 1, 5), dt.date(2026, 1, 6),
            dt.date(2026, 1, 7), dt.date(2026, 1, 8), dt.date(2026, 1, 9),
        ]

    def _join_mid_window(self, join_from="2026-01-07", listing_symbol="JOIN",
                         listing_known_from="2026-01-01"):
        membership = [
            coverage(),
            spell(
                security_id="sec-join", symbol=listing_symbol,
                observation_id="spell-join", event_id="spell-join",
                effective_from=join_from, known_from=join_from,
                known_at="%sT16:00:00+05:30" % join_from,
            ),
        ]
        security = [
            listing(
                "sec-join", listing_symbol,
                observation_id="list-join", event_id="list-join",
                effective_from="2026-01-01",
                known_from=listing_known_from,
                known_at="%sT09:00:00+05:30" % listing_known_from,
            ),
        ]
        return membership, security

    def test_mid_window_join_receives_pre_membership_warmup_candles(self):
        membership, security = self._join_mid_window()
        prepared = resolve_run_universe(
            {
                "universe_mode": "historical_pit",
                "index_id": "syn-index",
                "membership_visibility_mode": "session_date",
                "membership_observations": membership,
                "security_observations": security,
            },
            "2026-01-05", "2026-01-09", "1d",
        )
        frames, quality = load_pit_frames(
            prepared, "1d", "2026-01-05", "2026-01-09",
            offline_payloads={"JOIN": daily_chart(self.days, price=42)},
            warmup_bars=3,
        )
        frame = frames["sec-join"]
        by_day = {bar.ts.astimezone(IST).date().isoformat(): bar.close for bar in frame.bars}
        self.assertEqual(by_day.get("2026-01-02"), 42)
        self.assertEqual(by_day.get("2026-01-05"), 42)
        self.assertEqual(by_day.get("2026-01-06"), 42)
        self.assertEqual(by_day.get("2026-01-07"), 42)
        self.assertEqual(frame.listing_by_session["2026-01-02"]["symbol"], "JOIN")
        self.assertTrue(quality["complete"], quality)

    def test_join_on_first_session_receives_pre_start_warmup_bars(self):
        membership, security = self._join_mid_window(join_from="2026-01-05")
        prepared = resolve_run_universe(
            {
                "universe_mode": "historical_pit",
                "index_id": "syn-index",
                "membership_visibility_mode": "session_date",
                "membership_observations": membership,
                "security_observations": security,
            },
            "2026-01-05", "2026-01-09", "1d",
        )
        frames, quality = load_pit_frames(
            prepared, "1d", "2026-01-05", "2026-01-09",
            offline_payloads={"JOIN": daily_chart(self.days, price=17)},
            # One prior open session (2026-01-02) stays inside the shipped 2026 calendar.
            warmup_bars=1,
        )
        by_day = {
            bar.ts.astimezone(IST).date().isoformat(): bar.close
            for bar in frames["sec-join"].bars
        }
        self.assertIn("2026-01-02", by_day)
        self.assertEqual(by_day["2026-01-05"], 17)
        self.assertTrue(quality["complete"], quality)

    def test_pre_membership_bars_cannot_create_eligible_entry(self):
        membership, security = self._join_mid_window(join_from="2026-01-07")
        prepared = resolve_run_universe(
            {
                "universe_mode": "historical_pit",
                "index_id": "syn-index",
                "membership_visibility_mode": "session_date",
                "membership_observations": membership,
                "security_observations": security,
            },
            "2026-01-05", "2026-01-09", "1d",
        )
        frames, _quality = load_pit_frames(
            prepared, "1d", "2026-01-05", "2026-01-09",
            offline_payloads={"JOIN": daily_chart(self.days, price=50)},
            warmup_bars=3,
        )
        # Warmup bars are present for indicators before the join.
        prefix = [
            bar.ts.astimezone(IST).date().isoformat()
            for bar in frames["sec-join"].bars
            if bar.ts.astimezone(IST).date().isoformat() < "2026-01-07"
        ]
        self.assertTrue(prefix, frames["sec-join"].bars)

        class EnterBeforeJoin(object):
            name = "enter_before_join"

            def warmup_bars(self, config):
                return 0

            def on_bar(self, ctx):
                day = ctx["bars"][-1].ts.astimezone(IST).date().isoformat()
                if day == "2026-01-05" and not ctx.get("position_open"):
                    return [{
                        "action": "enter_long", "reason": "pre_member",
                        "stop_mode": "pct", "stop_value": 50,
                        "target_mode": "rr", "target_value": 5,
                    }]
                return []

        members = {
            "2026-01-05": {},
            "2026-01-06": {},
            "2026-01-07": {
                "sec-join": {"security_id": "sec-join", "symbol": "JOIN", "exchange": "NSE"},
            },
            "2026-01-08": {
                "sec-join": {"security_id": "sec-join", "symbol": "JOIN", "exchange": "NSE"},
            },
            "2026-01-09": {
                "sec-join": {"security_id": "sec-join", "symbol": "JOIN", "exchange": "NSE"},
            },
        }
        book = Portfolio(50000, wide_limits(), flat_schedule(), 3, 100)
        result = run_simulation(
            frames, EnterBeforeJoin(), {}, book, "1d", "swing",
            dt.date(2026, 1, 5), dt.date(2026, 1, 9),
            {"complete": True, "defects": []}, True,
            membership_by_session=members,
        )
        rejects = [row for row in result["orders"] if row.get("reason") == "not_index_member"]
        self.assertTrue(rejects, result["orders"])
        self.assertNotIn("sec-join", book.positions)

    def test_signal_session_membership_remains_mandatory(self):
        day0 = dt.date(2026, 1, 5)
        day1 = dt.date(2026, 1, 6)
        bars = [
            Bar(dt.datetime.combine(day0, dt.time(9, 15), IST), 100, 101, 99, 100, 1000),
            Bar(dt.datetime.combine(day1, dt.time(9, 15), IST), 100, 101, 99, 100, 1000),
        ]
        frame = Frame("JOIN", "NSE", bars, security_id="sec-join", book_key="sec-join")
        membership = {
            "2026-01-05": {},
            "2026-01-06": {
                "sec-join": {"security_id": "sec-join", "symbol": "JOIN", "exchange": "NSE"},
            },
        }
        book = Portfolio(50000, wide_limits(), flat_schedule(), 3, 100)
        result = run_simulation(
            {"sec-join": frame}, EnterFirst(), {}, book, "1d", "swing",
            day0, day1, {"complete": True, "defects": []}, True,
            membership_by_session=membership,
        )
        rejects = [row for row in result["orders"] if row.get("reason") == "not_index_member"]
        self.assertTrue(rejects, result["orders"])
        self.assertNotIn("sec-join", book.positions)

    def test_fill_session_membership_remains_mandatory(self):
        day0 = dt.date(2026, 1, 5)
        day1 = dt.date(2026, 1, 6)
        bars = [
            Bar(dt.datetime.combine(day0, dt.time(9, 15), IST), 100, 101, 99, 100, 1000),
            Bar(dt.datetime.combine(day1, dt.time(9, 15), IST), 100, 101, 99, 100, 1000),
        ]
        frame = Frame("JOIN", "NSE", bars, security_id="sec-join", book_key="sec-join")
        membership = {
            "2026-01-05": {
                "sec-join": {"security_id": "sec-join", "symbol": "JOIN", "exchange": "NSE"},
            },
            "2026-01-06": {},
        }
        book = Portfolio(50000, wide_limits(), flat_schedule(), 3, 100)
        result = run_simulation(
            {"sec-join": frame}, EnterFirst(), {}, book, "1d", "swing",
            day0, day1, {"complete": True, "defects": []}, True,
            membership_by_session=membership,
        )
        rejects = [row for row in result["orders"] if row.get("reason") == "not_index_member"]
        self.assertTrue(rejects, result["orders"])
        self.assertNotIn("sec-join", book.positions)

    def test_rename_before_join_uses_correct_warmup_tickers(self):
        membership = [
            coverage(),
            spell(
                security_id="sec-join", symbol="NEW",
                observation_id="spell-join", event_id="spell-join",
                effective_from="2026-01-07", known_from="2026-01-07",
                known_at="2026-01-07T16:00:00+05:30",
            ),
        ]
        security = [
            listing(
                "sec-join", "OLD",
                observation_id="list-old", event_id="list-old",
                effective_from="2026-01-01", effective_to="2026-01-06",
            ),
            listing(
                "sec-join", "NEW",
                observation_id="list-new", event_id="list-rename",
                kind="rename",
                effective_from="2026-01-06",
                known_from="2026-01-05",
                known_at="2026-01-05T16:00:00+05:30",
            ),
        ]
        prepared = resolve_run_universe(
            {
                "universe_mode": "historical_pit",
                "index_id": "syn-index",
                "membership_visibility_mode": "session_date",
                "membership_observations": membership,
                "security_observations": security,
            },
            "2026-01-05", "2026-01-09", "1d",
        )
        frames, quality = load_pit_frames(
            prepared, "1d", "2026-01-05", "2026-01-09",
            offline_payloads={
                "OLD": daily_chart(self.days, price=11),
                "NEW": daily_chart(self.days, price=77),
            },
            warmup_bars=3,
        )
        frame = frames["sec-join"]
        self.assertEqual(frame.listing_by_session["2026-01-05"]["symbol"], "OLD")
        self.assertEqual(frame.listing_by_session["2026-01-06"]["symbol"], "NEW")
        self.assertEqual(frame.listing_by_session["2026-01-07"]["symbol"], "NEW")
        by_day = {bar.ts.astimezone(IST).date().isoformat(): bar.close for bar in frame.bars}
        self.assertEqual(by_day["2026-01-05"], 11)
        self.assertEqual(by_day["2026-01-06"], 77)
        self.assertTrue(quality["complete"], quality)

    def test_exchange_change_before_join_uses_correct_history(self):
        membership = [
            coverage(),
            spell(
                security_id="sec-join", symbol="AAA",
                observation_id="spell-join", event_id="spell-join",
                published_exchange="BSE",
                effective_from="2026-01-07", known_from="2026-01-07",
                known_at="2026-01-07T16:00:00+05:30",
            ),
        ]
        security = [
            listing(
                "sec-join", "AAA",
                observation_id="list-nse", event_id="list-nse",
                effective_from="2026-01-01", effective_to="2026-01-06",
            ),
            listing(
                "sec-join", "AAA",
                observation_id="list-bse", event_id="list-xchg",
                kind="exchange_change", exchange="BSE",
                effective_from="2026-01-06",
                known_from="2026-01-05",
                known_at="2026-01-05T16:00:00+05:30",
            ),
        ]
        prepared = resolve_run_universe(
            {
                "universe_mode": "historical_pit",
                "index_id": "syn-index",
                "membership_visibility_mode": "session_date",
                "membership_observations": membership,
                "security_observations": security,
            },
            "2026-01-05", "2026-01-09", "1d",
        )
        frames, _quality = load_pit_frames(
            prepared, "1d", "2026-01-05", "2026-01-09",
            offline_payloads={
                "AAA.NSE": daily_chart(self.days, price=10),
                "AAA.BSE": daily_chart(self.days, price=90),
            },
            warmup_bars=3,
        )
        frame = frames["sec-join"]
        by_day = {bar.ts.astimezone(IST).date().isoformat(): bar.close for bar in frame.bars}
        self.assertEqual(by_day["2026-01-05"], 10)
        self.assertEqual(by_day["2026-01-06"], 90)
        self.assertEqual(frame.listing_by_session["2026-01-06"]["exchange"], "BSE")

    def test_future_known_pre_membership_listing_not_applied_early(self):
        membership, security = self._join_mid_window(
            join_from="2026-01-07", listing_known_from="2026-01-06",
        )
        # Replace with rename that is only known from 2026-01-08.
        security = [
            listing(
                "sec-join", "OLD",
                observation_id="list-old", event_id="list-old",
                effective_from="2026-01-01", effective_to="2026-01-06",
            ),
            listing(
                "sec-join", "NEW",
                observation_id="list-new", event_id="list-rename",
                kind="rename",
                effective_from="2026-01-06",
                known_from="2026-01-08",
                known_at="2026-01-08T16:00:00+05:30",
            ),
        ]
        membership = [
            coverage(),
            spell(
                security_id="sec-join", symbol="NEW",
                observation_id="spell-join", event_id="spell-join",
                effective_from="2026-01-07", known_from="2026-01-07",
                known_at="2026-01-07T16:00:00+05:30",
            ),
        ]
        prepared = resolve_run_universe(
            {
                "universe_mode": "historical_pit",
                "index_id": "syn-index",
                "membership_visibility_mode": "session_date",
                "membership_observations": membership,
                "security_observations": security,
            },
            "2026-01-05", "2026-01-09", "1d",
        )
        frames, quality = load_pit_frames(
            prepared, "1d", "2026-01-05", "2026-01-09",
            offline_payloads={
                "OLD": daily_chart(self.days, price=11),
                "NEW": daily_chart(self.days, price=77),
            },
            warmup_bars=3,
        )
        self.assertEqual(frames["sec-join"].listing_by_session.get("2026-01-05", {}).get("symbol"), "OLD")
        self.assertIsNone(frames["sec-join"].listing_by_session.get("2026-01-06"))
        self.assertFalse(quality["complete"], quality)

    def test_correction_applies_only_after_visibility_cutoff(self):
        membership = [
            coverage(),
            spell(
                security_id="sec-join", symbol="NEW",
                observation_id="spell-join", event_id="spell-join",
                effective_from="2026-01-07", known_from="2026-01-07",
                known_at="2026-01-07T16:00:00+05:30",
            ),
        ]
        security = [
            listing(
                "sec-join", "OLD",
                observation_id="list-old", event_id="list-old",
                effective_from="2026-01-01", effective_to="2026-01-06",
            ),
            listing(
                "sec-join", "WRONG",
                observation_id="list-wrong", event_id="list-rename",
                kind="rename",
                effective_from="2026-01-06",
                known_from="2026-01-05",
                known_at="2026-01-05T16:00:00+05:30",
            ),
            listing(
                "sec-join", "NEW",
                observation_id="list-correct", event_id="list-rename",
                kind="rename",
                effective_from="2026-01-06",
                known_from="2026-01-08",
                known_at="2026-01-08T16:00:00+05:30",
                corrects_observation_id="list-wrong",
            ),
        ]
        prepared = resolve_run_universe(
            {
                "universe_mode": "historical_pit",
                "index_id": "syn-index",
                "membership_visibility_mode": "session_date",
                "membership_observations": membership,
                "security_observations": security,
            },
            "2026-01-05", "2026-01-09", "1d",
        )
        frames, _quality = load_pit_frames(
            prepared, "1d", "2026-01-05", "2026-01-09",
            offline_payloads={
                "OLD": daily_chart(self.days, price=11),
                "WRONG": daily_chart(self.days, price=33),
                "NEW": daily_chart(self.days, price=77),
            },
            warmup_bars=3,
        )
        self.assertEqual(frames["sec-join"].listing_by_session["2026-01-06"]["symbol"], "WRONG")
        self.assertEqual(frames["sec-join"].listing_by_session["2026-01-08"]["symbol"], "NEW")

    def test_missing_pre_membership_listing_is_blocking(self):
        membership = [
            coverage(),
            spell(
                security_id="sec-join", symbol="JOIN",
                observation_id="spell-join", event_id="spell-join",
                effective_from="2026-01-07", known_from="2026-01-07",
                known_at="2026-01-07T16:00:00+05:30",
            ),
        ]
        # Listing only begins at join — warmup sessions have no covering listing.
        security = [
            listing(
                "sec-join", "JOIN",
                observation_id="list-join", event_id="list-join",
                effective_from="2026-01-07",
                known_from="2026-01-07",
                known_at="2026-01-07T09:00:00+05:30",
            ),
        ]
        prepared = resolve_run_universe(
            {
                "universe_mode": "historical_pit",
                "index_id": "syn-index",
                "membership_visibility_mode": "session_date",
                "membership_observations": membership,
                "security_observations": security,
            },
            "2026-01-05", "2026-01-09", "1d",
        )
        frames, quality = load_pit_frames(
            prepared, "1d", "2026-01-05", "2026-01-09",
            offline_payloads={"JOIN": daily_chart(self.days, price=42)},
            warmup_bars=3,
        )
        self.assertFalse(quality["complete"], quality)
        kinds = {item.get("kind") for item in quality.get("defects") or []}
        defect_types = {
            item.get("defect_type") for item in quality.get("listing_defects") or []
        }
        self.assertTrue(
            "warmup_listing_missing" in kinds
            or "warmup_listing_missing" in defect_types
            or "insufficient_warmup_bars" in kinds,
            (kinds, defect_types, quality),
        )
        self.assertNotIn("2026-01-05", frames["sec-join"].listing_by_session)

    def test_fewer_than_required_warmup_bars_is_incomplete(self):
        membership, security = self._join_mid_window(join_from="2026-01-07")
        prepared = resolve_run_universe(
            {
                "universe_mode": "historical_pit",
                "index_id": "syn-index",
                "membership_visibility_mode": "session_date",
                "membership_observations": membership,
                "security_observations": security,
            },
            "2026-01-05", "2026-01-09", "1d",
        )
        # Chart only covers membership days — warmup sessions lack candles.
        short_days = [
            dt.date(2026, 1, 7), dt.date(2026, 1, 8), dt.date(2026, 1, 9),
        ]
        frames, quality = load_pit_frames(
            prepared, "1d", "2026-01-05", "2026-01-09",
            offline_payloads={"JOIN": daily_chart(short_days, price=42)},
            warmup_bars=3,
        )
        self.assertFalse(quality["complete"], quality)
        kinds = {item.get("kind") for item in quality.get("defects") or []}
        self.assertTrue(
            "insufficient_warmup_bars" in kinds or "warmup_price_missing" in kinds,
            kinds,
        )


if __name__ == "__main__":
    unittest.main()
