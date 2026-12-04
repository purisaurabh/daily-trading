"""Offline tests for historical backtests. No network."""

import datetime as dt
import json
import os
import shutil
import sys
import tempfile
import unittest
from decimal import Decimal

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

from india.backtesting.data import (  # noqa: E402
    assess_window,
    default_asof,
    load_symbol,
)
from india.backtesting.engine import Frame, run_simulation  # noqa: E402
from india.backtesting.compare import compare_strategies  # noqa: E402
from india.backtesting.execution import (  # noqa: E402
    RejectedOrder,
    exit_on_bar,
    plan_entry,
)
from india.backtesting.metrics import consecutive, max_drawdown  # noqa: E402
from india.backtesting.portfolio import Portfolio  # noqa: E402
from india.backtesting.reports import (  # noqa: E402
    COMPARE_FIELDS,
    comparison_row,
    write_comparison,
    write_run,
)
from india.backtesting.runner import make_portfolio, run_request, strategy_settings  # noqa: E402
from india.backtesting.strategies import (  # noqa: E402
    EmaCrossoverStrategy,
    OrbStrategy,
    RsiRecoveryStrategy,
    VwapBreakoutStrategy,
    opening_range_bounds,
    recovery_action,
    validate_strategy_interval,
)
from india.backtesting.strategies.base import range_midpoint, stop_target_fields  # noqa: E402
from fractions import Fraction  # noqa: E402
from india.backtesting.data import DataError  # noqa: E402
from india.config import LiveTradingDisabled, enforce_paper, load_config  # noqa: E402
from india.market.calendar import IST, session_on  # noqa: E402
from india.paper_trading.engine import submit_live_order  # noqa: E402
from india.providers.yahoo import Bar, _epoch_ist, chart_url  # noqa: E402
from india.risk.costs import inr  # noqa: E402

FIX = os.path.join(os.path.dirname(__file__), "fixtures", "backtesting")


def utc_midnight(day):
    moment = dt.datetime(day.year, day.month, day.day, tzinfo=dt.timezone.utc)
    return int(moment.timestamp())


def chart(stamps, opens, highs, lows, closes, volumes, granularity="1d"):
    return {
        "chart": {
            "result": [{
                "meta": {
                    "symbol": "RELIANCE.NS",
                    "exchangeTimezoneName": "Asia/Kolkata",
                    "delay": 0,
                    "dataGranularity": granularity,
                },
                "timestamp": stamps,
                "indicators": {"quote": [{
                    "open": opens, "high": highs, "low": lows, "close": closes, "volume": volumes,
                }]},
            }],
            "error": None,
        }
    }


def flat_schedule(**overrides):
    schedule = {
        "slippage_bps": 0,
        "brokerage_inr_per_order": 0,
        "brokerage_pct": 0,
        "brokerage_cap_inr": None,
        "stt_intraday_sell_pct": 0,
        "stt_delivery_pct": 0,
        "exchange_txn_pct": 0,
        "sebi_pct": 0,
        "stamp_intraday_buy_pct": 0,
        "stamp_delivery_buy_pct": 0,
        "gst_pct_on_brokerage_exchange_sebi": 0,
    }
    schedule.update(overrides)
    return schedule


def wide_limits(**overrides):
    limits = {
        "max_loss_per_trade_inr": 100000,
        "max_daily_loss_inr": 100000,
        "max_trades_per_day": 10,
        "min_reward_risk": 1,
    }
    limits.update(overrides)
    return limits


def session_bars(day, interval="5m", price=100.0, volume=1000):
    session = session_on(day)
    seconds = {"1m": 60, "5m": 300, "15m": 900, "30m": 1800, "60m": 3600}[interval]
    cursor = dt.datetime.combine(day, session.open, IST)
    close = dt.datetime.combine(day, session.close, IST)
    step = dt.timedelta(seconds=seconds)
    bars = []
    while cursor < close:
        bars.append(Bar(cursor, price, price + 0.4, price - 0.4, price, volume))
        cursor += step
    return bars


class Threshold(object):
    name = "threshold"
    fired = set()

    def warmup_bars(self, config):
        return 1

    def on_bar(self, ctx):
        if ctx["index"] == 1 and ctx["bars"][-1].close > 100 and not ctx.get("position_open"):
            return [{
                "action": "enter_long",
                "reason": "threshold",
                "stop_mode": "pct",
                "stop_value": 5,
                "target_mode": "rr",
                "target_value": 2,
            }]
        if ctx["index"] == 2 and ctx.get("position_open"):
            return [{
                "action": "exit",
                "reason": "threshold_exit",
                "stop_mode": "pct",
                "stop_value": 5,
                "target_mode": "rr",
                "target_value": 2,
            }]
        return []


class DataWindow(unittest.TestCase):
    def test_daily_fixture_uses_utc_midnight_not_0915(self):
        with open(os.path.join(FIX, "yahoo_daily_utc_midnight.json"), encoding="utf-8") as handle:
            payload = json.load(handle)
        now = dt.datetime(2026, 1, 5, 16, 0, tzinfo=IST)
        quality = load_symbol(
            "RELIANCE", "NSE", "1d", "2026-01-02", "2026-01-05",
            offline_payload=payload, now=now,
        )
        self.assertTrue(quality["complete"], quality["defects"])
        self.assertEqual(quality["source"], "offline-fixture")
        stamps = [bar.ts.isoformat() for bar in quality["bars"]]
        self.assertEqual(stamps, [
            "2026-01-02T05:30:00+05:30",
            "2026-01-05T05:30:00+05:30",
        ])
        self.assertNotIn("09:15:00", stamps[0])
        kinds = {item["kind"] for item in quality["expected_breaks"]}
        self.assertIn("weekend", kinds)
        self.assertFalse(any(item["kind"] == "missing_candle" for item in quality["defects"]))

    def test_null_daily_keeps_the_original_timestamp(self):
        with open(os.path.join(FIX, "yahoo_null_daily.json"), encoding="utf-8") as handle:
            payload = json.load(handle)
        now = dt.datetime(2026, 1, 5, 16, 0, tzinfo=IST)
        quality = load_symbol(
            "RELIANCE", "NSE", "1d", "2026-01-02", "2026-01-05",
            offline_payload=payload, now=now,
        )
        self.assertFalse(quality["complete"])
        nulls = [item for item in quality["defects"] if item["kind"] == "null_ohlcv"]
        self.assertEqual(len(nulls), 1)
        self.assertEqual(nulls[0]["original_epoch"], 1767312000)
        self.assertEqual(nulls[0]["timestamp"], "2026-01-02T05:30:00+05:30")
        self.assertEqual(nulls[0]["session_date"], "2026-01-02")
        self.assertIn("close", nulls[0]["null_fields"])
        self.assertFalse(any(
            item["kind"] in ("missing_candle", "skipped_trading_session")
            and item["session_date"] == "2026-01-02"
            for item in quality["defects"]
        ))

    def test_null_intraday_is_not_rewritten_as_a_hole(self):
        with open(os.path.join(FIX, "yahoo_null_5m.json"), encoding="utf-8") as handle:
            payload = json.load(handle)
        now = dt.datetime(2026, 11, 23, 15, 30, tzinfo=IST)
        quality = load_symbol(
            "RELIANCE", "NSE", "5m", "2026-11-23", "2026-11-23",
            offline_payload=payload, now=now,
        )
        self.assertFalse(quality["complete"])
        nulls = [item for item in quality["defects"] if item["kind"] == "null_ohlcv"]
        self.assertEqual(nulls[0]["original_epoch"], 1795405800)
        self.assertEqual(nulls[0]["timestamp"], "2026-11-23T09:20:00+05:30")
        self.assertFalse(any(
            item["kind"] == "missing_candle" and item["timestamp"].startswith("2026-11-23T09:20")
            for item in quality["defects"]
        ))
        self.assertTrue(any(item["kind"] == "missing_candle" for item in quality["defects"]))

    def test_weekend_and_holiday_ends_are_not_missing_sessions(self):
        friday = dt.date(2026, 1, 30)
        points = [{
            "epoch": utc_midnight(friday),
            "ts": _epoch_ist(utc_midnight(friday)).replace(microsecond=0),
            "open": 10, "high": 11, "low": 9, "close": 10, "volume": 100, "null_fields": [],
        }]
        asof = default_asof(dt.date(2026, 1, 30), dt.date(2026, 1, 31))
        saturday = assess_window(
            "RELIANCE", "NSE", "1d", points, "2026-01-30", "2026-01-31", asof,
            "offline-fixture", "2026-01-31T16:00:00+05:30",
        )
        self.assertTrue(saturday["complete"], saturday["defects"])
        self.assertTrue(any(item["session_date"] == "2026-01-31" and item["kind"] == "weekend"
                            for item in saturday["expected_breaks"]))

        sunday = assess_window(
            "RELIANCE", "NSE", "1d", points, "2026-01-30", "2026-02-01", asof,
            "offline-fixture", "2026-02-01T16:00:00+05:30",
        )
        self.assertTrue(sunday["complete"], sunday["defects"])

        republic = dt.date(2026, 1, 23)
        holiday_points = [{
            "epoch": utc_midnight(republic),
            "ts": _epoch_ist(utc_midnight(republic)).replace(microsecond=0),
            "open": 10, "high": 11, "low": 9, "close": 10, "volume": 100, "null_fields": [],
        }]
        holiday = assess_window(
            "RELIANCE", "NSE", "1d", holiday_points, "2026-01-23", "2026-01-26",
            default_asof(dt.date(2026, 1, 23), dt.date(2026, 1, 26)),
            "offline-fixture", "2026-01-26T16:00:00+05:30",
        )
        self.assertTrue(holiday["complete"], holiday["defects"])
        self.assertTrue(any(item["session_date"] == "2026-01-26" and item["kind"] == "holiday"
                            for item in holiday["expected_breaks"]))

        only_weekend = assess_window(
            "RELIANCE", "NSE", "1d", [], "2026-01-03", "2026-01-04",
            default_asof(dt.date(2026, 1, 3), dt.date(2026, 1, 4)),
            "offline-fixture", "2026-01-04T16:00:00+05:30",
        )
        self.assertTrue(only_weekend["complete"])
        self.assertIn("no trading sessions", only_weekend["note"])

    def test_missing_weekday_stays_a_defect_when_the_range_ends_on_saturday(self):
        def daily(day):
            epoch = utc_midnight(day)
            return {
                "epoch": epoch,
                "ts": _epoch_ist(epoch).replace(microsecond=0),
                "open": 10, "high": 11, "low": 9, "close": 10, "volume": 5, "null_fields": [],
            }
        points = [daily(dt.date(2026, 1, 5)), daily(dt.date(2026, 1, 7))]
        quality = assess_window(
            "RELIANCE", "NSE", "1d", points, "2026-01-05", "2026-01-10",
            default_asof(dt.date(2026, 1, 5), dt.date(2026, 1, 10)),
            "offline-fixture", "2026-01-10T16:00:00+05:30",
        )
        self.assertFalse(quality["complete"])
        skipped = [item for item in quality["defects"] if item["kind"] == "skipped_trading_session"]
        self.assertIn("2026-01-06", [item["session_date"] for item in skipped])
        self.assertFalse(any(item["session_date"] == "2026-01-10" and item["kind"] != "coverage_shortfall"
                             for item in quality["defects"]))
        self.assertTrue(any(item["session_date"] == "2026-01-10" and item["kind"] == "weekend"
                            for item in quality["expected_breaks"]))

    def test_duplicate_and_invalid_ohlc(self):
        day = dt.date(2026, 1, 5)
        epoch = utc_midnight(day)
        ts = _epoch_ist(epoch).replace(microsecond=0)
        duplicate = assess_window(
            "RELIANCE", "NSE", "1d", [
                {"epoch": epoch, "ts": ts, "open": 10, "high": 11, "low": 9, "close": 10, "volume": 1, "null_fields": []},
                {"epoch": epoch + 1, "ts": ts, "open": 10, "high": 11, "low": 9, "close": 10, "volume": 1, "null_fields": []},
            ],
            "2026-01-05", "2026-01-05", default_asof(day, day), "offline-fixture", ts.isoformat(),
        )
        self.assertTrue(any(item["kind"] == "duplicate_timestamp" for item in duplicate["defects"]))
        invalid = assess_window(
            "RELIANCE", "NSE", "1d", [
                {"epoch": epoch, "ts": ts, "open": 10, "high": 9, "low": 11, "close": 10, "volume": 1, "null_fields": []},
            ],
            "2026-01-05", "2026-01-05", default_asof(day, day), "offline-fixture", ts.isoformat(),
        )
        self.assertTrue(any(item["kind"] == "invalid_ohlc" for item in invalid["defects"]))
        self.assertEqual(invalid["bars"], [])

    def test_zero_volume_ohlc_remains_a_usable_candle(self):
        """C.5.3: volume 0 is valid under assess_window; negative volume is not."""
        day = dt.date(2026, 1, 5)
        epoch = utc_midnight(day)
        ts = _epoch_ist(epoch).replace(microsecond=0)
        zero = assess_window(
            "RELIANCE", "NSE", "1d", [
                {
                    "epoch": epoch, "ts": ts, "open": 10, "high": 11, "low": 9, "close": 10,
                    "volume": 0, "null_fields": [],
                },
            ],
            "2026-01-05", "2026-01-05", default_asof(day, day), "offline-fixture", ts.isoformat(),
        )
        self.assertTrue(zero["complete"], zero["defects"])
        self.assertEqual(len(zero["bars"]), 1)
        self.assertEqual(zero["bars"][0].volume, 0)
        negative = assess_window(
            "RELIANCE", "NSE", "1d", [
                {
                    "epoch": epoch, "ts": ts, "open": 10, "high": 11, "low": 9, "close": 10,
                    "volume": -1, "null_fields": [],
                },
            ],
            "2026-01-05", "2026-01-05", default_asof(day, day), "offline-fixture", ts.isoformat(),
        )
        self.assertFalse(negative["complete"])
        self.assertTrue(any(item["kind"] == "invalid_ohlc" for item in negative["defects"]))
        self.assertEqual(negative["bars"], [])

    def test_chart_url_period_does_not_replace_the_scanner_range_query(self):
        historical = chart_url("query1.finance.yahoo.com", "RELIANCE.NS", "5m", period1=100, period2=200)
        self.assertIn("period1=100", historical)
        self.assertIn("period2=200", historical)
        self.assertNotIn("range=", historical)
        scanner = chart_url("query2.finance.yahoo.com", "RELIANCE.NS", "5m", "60d")
        self.assertIn("range=60d", scanner)
        self.assertNotIn("period1", scanner)

    def test_dates_outside_2026_are_refused(self):
        with self.assertRaises(DataError):
            assess_window(
                "RELIANCE", "NSE", "1d", [], "2025-01-01", "2025-01-05",
                dt.datetime(2025, 1, 5, 16, 0, tzinfo=IST), "offline-fixture", "x",
            )


class RangeMidPrecision(unittest.TestCase):
    """C.5.6: range_mid keeps exact arithmetic; formula stays (low + high) / 2."""

    def test_integer_inputs_use_exact_half(self):
        mid = range_midpoint(95, 110)
        self.assertEqual(mid, Fraction(205, 2))
        self.assertIsInstance(mid, Fraction)
        fields = stop_target_fields({"stop_mode": "range_mid"}, 95, 110)
        self.assertEqual(fields["stop_mode"], "range_mid")
        self.assertEqual(fields["stop_value"], Fraction(205, 2))

    def test_decimal_inputs_stay_decimal(self):
        low = Decimal("95.10")
        high = Decimal("110.30")
        mid = range_midpoint(low, high)
        self.assertIsInstance(mid, Decimal)
        self.assertEqual(mid, Decimal("102.70"))
        fields = stop_target_fields({"stop_mode": "range_mid"}, low, high)
        self.assertEqual(fields["stop_value"], Decimal("102.70"))

    def test_fraction_inputs_keep_exact_rational(self):
        low = Fraction(1, 3)
        high = Fraction(1, 1)
        mid = range_midpoint(low, high)
        self.assertEqual(mid, Fraction(2, 3))
        self.assertNotEqual(mid, float(mid))
        fields = stop_target_fields({"stop_mode": "range_mid"}, low, high)
        self.assertEqual(fields["stop_value"], Fraction(2, 3))
        # Mixed Fraction + int stays on the exact Fraction path.
        self.assertEqual(range_midpoint(Fraction(1, 3), 1), Fraction(2, 3))

    def test_float_inputs_remain_compatible(self):
        mid = range_midpoint(95.0, 110.0)
        self.assertIsInstance(mid, float)
        self.assertEqual(mid, 102.5)
        fields = stop_target_fields({"stop_mode": "range_mid"}, 95.0, 110.0)
        self.assertEqual(fields["stop_value"], 102.5)

    def test_range_mid_formula_and_missing_bounds(self):
        self.assertEqual(range_midpoint(90, 100), Fraction(95, 1))
        self.assertEqual(
            stop_target_fields({"stop_mode": "range_mid"}, 90, 100)["stop_value"],
            Fraction(95, 1),
        )
        missing = stop_target_fields({"stop_mode": "range_mid"}, 90, None)
        self.assertIsNone(missing["stop_value"])
        missing_low = stop_target_fields({"stop_mode": "range_mid"}, None, 100)
        self.assertIsNone(missing_low["stop_value"])

    def test_range_low_mode_unchanged(self):
        fields = stop_target_fields({"stop_mode": "range_low"}, Fraction(99, 1), Fraction(110, 1))
        self.assertEqual(fields["stop_mode"], "range_low")
        self.assertEqual(fields["stop_value"], Fraction(99, 1))


class SignalRules(unittest.TestCase):
    def test_opening_range_is_exact_and_coarse_candles_are_rejected(self):
        day = dt.date(2026, 11, 23)
        session = session_on(day)
        bars = session_bars(day, "15m", price=100)
        bars[0] = Bar(bars[0].ts, 100, 110, 95, 108, 1000)
        window = opening_range_bounds(bars, session, 15, 15)
        self.assertEqual(window["high"], 110)
        self.assertEqual(window["low"], 95)
        five = session_bars(day, "5m", price=100)
        five[0] = Bar(five[0].ts, 100, 104, 90, 101, 1)
        five[1] = Bar(five[1].ts, 101, 109, 92, 103, 1)
        five[2] = Bar(five[2].ts, 103, 106, 91, 104, 1)
        exact = opening_range_bounds(five, session, 15, 5)
        self.assertEqual(exact["high"], 109)
        self.assertEqual(exact["low"], 90)
        self.assertIsNone(opening_range_bounds(session_bars(day, "30m"), session, 15, 30))
        with self.assertRaises(DataError) as coarse:
            validate_strategy_interval("orb", "30m", {"opening_range_minutes": 15})
        self.assertEqual(str(coarse.exception), "opening_range_interval_too_coarse")
        with self.assertRaises(DataError) as daily:
            validate_strategy_interval("orb_vwap", "1d", {
                "opening_range_minutes": 15, "opening_range_interval": "5m",
            })
        self.assertEqual(str(daily.exception), "daily_candle_overlaps_opening_range")
        validate_strategy_interval("orb", "60m", {
            "opening_range_minutes": 15, "opening_range_interval": "5m",
        })

    def test_sixty_minute_breakout_uses_the_five_minute_range(self):
        day = dt.date(2026, 11, 23)
        session = session_on(day)
        coarse = session_bars(day, "60m", price=100)
        coarse[0] = Bar(coarse[0].ts, 100, 150, 50, 140, 5000)
        fine = session_bars(day, "5m", price=100)[:3]
        fine[0] = Bar(fine[0].ts, 100, 104, 90, 101, 10)
        fine[1] = Bar(fine[1].ts, 101, 108, 91, 102, 10)
        fine[2] = Bar(fine[2].ts, 102, 106, 92, 103, 10)
        strategy = OrbStrategy()
        config = strategy_settings("orb")
        config["volume_confirmation"] = False
        config["opening_range_interval"] = "5m"
        config["_candle_interval"] = "60m"
        early = strategy.on_bar({
            "symbol": "RELIANCE", "strategy": strategy, "bars": [coarse[0]], "interval": "60m",
            "session": session, "position_open": False, "config": config, "opening_range_bars": fine,
        })
        self.assertEqual(early, [])
        later_fine = fine
        signal = strategy.on_bar({
            "symbol": "RELIANCE", "strategy": strategy, "bars": coarse[:2], "interval": "60m",
            "session": session, "position_open": False, "config": config,
            "opening_range_bars": later_fine,
        })
        coarse[1] = Bar(coarse[1].ts, 100, 112, 99, 111, 10)
        signal = strategy.on_bar({
            "symbol": "RELIANCE", "strategy": strategy, "bars": coarse[:2], "interval": "60m",
            "session": session, "position_open": False, "config": config,
            "opening_range_bars": later_fine,
        })
        self.assertEqual(signal[0]["action"], "enter_long")
        self.assertEqual(signal[0]["stop_value"], 90)
        self.assertNotEqual(signal[0]["stop_value"], 50)

    def test_vwap_resets_and_rsi_waits_for_recovery(self):
        day = dt.date(2026, 11, 23)
        bars = session_bars(day, "5m", price=100, volume=10)
        bars[0] = Bar(bars[0].ts, 100, 100, 100, 100, 10)
        bars[1] = Bar(bars[1].ts, 101, 101, 101, 101, 10)
        nxt = dt.date(2026, 1, 6)
        second = session_bars(nxt, "5m", price=50, volume=10)
        strategy = VwapBreakoutStrategy()
        config = {"volume_confirmation": False, "stop_mode": "pct", "stop_pct": 1, "target_mode": "rr", "target_rr": 2}
        session = session_on(nxt)
        # First bar of the new day cannot inherit Monday's VWAP.
        self.assertEqual(strategy.on_bar({
            "symbol": "INFY", "strategy": strategy, "bars": bars[:2] + [second[0]],
            "interval": "5m", "session": session, "position_open": False, "config": config,
            "opening_range_bars": [],
        }), [])
        self.assertIsNone(recovery_action([None, 40, 25, 22], 30, 30, 70, False))
        self.assertEqual(recovery_action([None, 40, 25, 22, 28, 35], 30, 30, 70, False), "enter")
        self.assertEqual(strategy_settings("rsi")["period"], 14)
        self.assertEqual(strategy_settings("ema_crossover")["fast"], 9)
        self.assertEqual(strategy_settings("ema_crossover")["slow"], 21)

    def test_ema_signal_ignores_a_later_candle(self):
        closes = [10, 9, 8, 8, 9, 11, 12, 13]
        strategy = EmaCrossoverStrategy()
        config = {"fast": 2, "slow": 3, "stop_mode": "pct", "stop_pct": 1, "target_mode": "rr", "target_rr": 2}
        bars = []
        cursor = dt.datetime(2026, 1, 5, 9, 15, tzinfo=IST)
        for price in closes:
            bars.append(Bar(cursor, price, price, price, price, 1))
            cursor += dt.timedelta(minutes=5)
        found = None
        for index in range(len(bars)):
            signals = strategy.on_bar({
                "symbol": "TCS", "strategy": strategy, "bars": bars[:index + 1], "index": index,
                "interval": "5m", "session": session_on(cursor.date()), "position_open": False,
                "config": config, "opening_range_bars": [],
            })
            if signals and signals[0]["action"] == "enter_long":
                found = index
                break
        self.assertIsNotNone(found)
        fresh = EmaCrossoverStrategy()
        mutated = list(bars) + [Bar(cursor, 1, 1, 1, 1, 1)]
        again = fresh.on_bar({
            "symbol": "TCS", "strategy": fresh, "bars": mutated[:found + 1], "index": found,
            "interval": "5m", "session": session_on(bars[0].ts.date()), "position_open": False,
            "config": config, "opening_range_bars": [],
        })
        self.assertEqual(again[0]["action"], "enter_long")


class FillsAndBooks(unittest.TestCase):
    def test_stop_and_reward_use_the_slipped_fill(self):
        schedule = flat_schedule(slippage_bps=100)
        with self.assertRaises(RejectedOrder) as rejected:
            plan_entry(100, schedule, "price", 101, "price", 110, 1.5)
        self.assertEqual(rejected.exception.reason, "stop_not_below_fill")
        self.assertEqual(rejected.exception.details["fill"], "101.00")
        with self.assertRaises(RejectedOrder) as ratio:
            plan_entry(100, schedule, "price", 99, "price", 102, 1.5)
        self.assertEqual(ratio.exception.reason, "reward_risk_below_minimum_on_fill")
        accepted = plan_entry(100, schedule, "price", 99, "rr", 2, 1.5)
        self.assertEqual(accepted["fill"], Decimal("101.00"))
        self.assertGreaterEqual(accepted["actual_reward_risk"], Decimal("2"))

    def test_same_candle_stop_target_and_gaps(self):
        bar = Bar(dt.datetime(2026, 1, 5, 10, 0, tzinfo=IST), 100, 120, 90, 105, 1)
        quote, reason = exit_on_bar(bar, 95, 110)
        self.assertEqual(reason, "stop_and_target_same_bar_stop_first")
        self.assertEqual(quote, Decimal("95.00"))
        gap_stop = Bar(bar.ts, 90, 96, 89, 94, 1)
        self.assertEqual(exit_on_bar(gap_stop, 95, 110)[1], "stop_gap")
        self.assertEqual(exit_on_bar(gap_stop, 95, 110)[0], Decimal("90.00"))
        gap_target = Bar(bar.ts, 115, 116, 112, 114, 1)
        self.assertEqual(exit_on_bar(gap_target, 95, 110), (Decimal("110.00"), "target_gap"))

    def test_charges_apply_once_and_gross_differs_from_net(self):
        schedule = flat_schedule(brokerage_inr_per_order=20)
        limits = wide_limits(min_reward_risk=Decimal("1.5"))
        book = Portfolio(150, limits, schedule, 3, 100)
        day = dt.date(2026, 1, 5)
        bars = []
        cursor = dt.datetime(2026, 1, 5, 10, 0, tzinfo=IST)
        for price in (100, 101, 100, 101):
            bars.append(Bar(cursor, price, price + 0.2, price - 0.2, price, 100))
            cursor += dt.timedelta(minutes=5)
        result = run_simulation(
            {"INFY": Frame("INFY", "NSE", bars)},
            Threshold(), {"stop_pct": 5, "target_rr": 2},
            book, "5m", "swing", day, day,
            {"complete": True, "defects": [], "expected_breaks": []}, False,
        )
        self.assertEqual(result["charge_applications"], {"buy": 1, "sell": 1})
        trade = result["trades"][0]
        self.assertEqual(trade["gross_pnl"], "1.00")
        self.assertEqual(trade["charges"], "40.00")
        self.assertEqual(trade["net_pnl"], "-39.00")
        self.assertEqual(result["metrics"]["gross_winning_trades"], 1)
        self.assertEqual(result["metrics"]["net_losing_trades"], 1)
        self.assertEqual(result["metrics"]["gross_profit"], "1.00")
        self.assertEqual(result["metrics"]["realized_net_profit"], "-39.00")
        self.assertEqual(Decimal(result["metrics"]["identity_difference"]), Decimal("0.00"))
        self.assertEqual(result["open_positions"], [])

    def test_open_position_is_not_a_closed_trade(self):
        schedule = flat_schedule()
        book = Portfolio(50000, wide_limits(), schedule, 3, 100)
        day = dt.date(2026, 1, 5)
        bars = []
        cursor = dt.datetime(2026, 1, 5, 10, 0, tzinfo=IST)
        for price in (100, 100, 110):
            bars.append(Bar(cursor, price, price + 1, price - 1, price, 100))
            cursor += dt.timedelta(minutes=5)

        class EnterOnce(Threshold):
            def on_bar(self, ctx):
                if ctx["index"] == 0 and not ctx.get("position_open"):
                    return [{
                        "action": "enter_long", "reason": "hold",
                        "stop_mode": "pct", "stop_value": 10,
                        "target_mode": "rr", "target_value": 5,
                    }]
                return []

        result = run_simulation(
            {"INFY": Frame("INFY", "NSE", bars)},
            EnterOnce(), {}, book, "5m", "swing", day, day,
            {"complete": True, "defects": [], "expected_breaks": []}, False,
        )
        self.assertEqual(result["metrics"]["total_trades"], 0)
        self.assertEqual(len(result["open_positions"]), 1)
        self.assertEqual(result["open_positions"][0]["status"], "open")
        self.assertEqual(result["open_positions"][0]["unrealized"], "unrealized_gain")
        self.assertEqual(result["metrics"]["realized_net_profit"], "0.00")
        self.assertNotEqual(result["metrics"]["total_equity_change"], result["metrics"]["realized_net_profit"])
        self.assertEqual(Decimal(result["metrics"]["identity_difference"]), Decimal("0.00"))

    def test_future_candle_does_not_change_the_fill(self):
        schedule = flat_schedule()
        day = dt.date(2026, 1, 5)
        cursor = dt.datetime(2026, 1, 5, 10, 0, tzinfo=IST)
        bars = []
        for price in (100, 101, 102, 103):
            bars.append(Bar(cursor, price, price + 1, price - 1, price, 50))
            cursor += dt.timedelta(minutes=5)
        quality = {"complete": True, "defects": [], "expected_breaks": []}

        def run(series):
            return run_simulation(
                {"INFY": Frame("INFY", "NSE", series)},
                Threshold(), {}, Portfolio(50000, wide_limits(), schedule, 3, 100),
                "5m", "swing", day, day, quality, False,
            )

        first = run(bars)
        bars[3].close = 999
        bars[3].high = 1000
        second = run(bars)
        self.assertEqual(first["trades"][0]["entry_fill"], second["trades"][0]["entry_fill"])
        self.assertEqual(first["trades"][0]["exit_fill"], second["trades"][0]["exit_fill"])
        self.assertEqual(first["trades"][0]["entry_fill"], "102.00")
        self.assertNotEqual(first["trades"][0]["entry_fill"], "101.00")

    def test_independent_books(self):
        day = dt.date(2026, 1, 5)
        bars = session_bars(day, "15m", price=100)
        bars[1] = Bar(bars[1].ts, 101, 102, 100, 101, 1000)
        quality = {"complete": True, "defects": [], "expected_breaks": []}
        cfg = load_config()
        frames = {"RELIANCE": Frame("RELIANCE", "NSE", bars)}
        compared = compare_strategies(
            frames, ["ema_crossover", "rsi"], {}, "15m", "swing", day, day, quality, cfg, capital=50000,
        )
        self.assertEqual(len(compared["results"]), 2)
        self.assertIsNot(compared["results"][0], compared["results"][1])
        left = Portfolio(50000, wide_limits(), flat_schedule(), 3, 100)
        right = Portfolio(50000, wide_limits(), flat_schedule(), 3, 100)

        class EnterOnce(Threshold):
            def on_bar(self, ctx):
                if ctx["index"] == 0 and not ctx.get("position_open"):
                    return [{
                        "action": "enter_long", "reason": "hold",
                        "stop_mode": "pct", "stop_value": 10,
                        "target_mode": "rr", "target_value": 5,
                    }]
                return []

        run_simulation(
            frames, EnterOnce(), {}, left, "15m", "swing", day, day, quality, False,
        )
        self.assertEqual(right.cash, Decimal("50000.00"))
        self.assertNotEqual(left.cash, right.cash)

    def test_drawdown_profit_factor_and_breakeven_streak(self):
        drop, pct = max_drawdown([
            {"equity": "100.00"}, {"equity": "80.00"}, {"equity": "90.00"},
        ])
        self.assertEqual(drop, Decimal("20.00"))
        self.assertEqual(pct, Decimal("0.2"))
        trades = [
            {"net_pnl": "1"}, {"net_pnl": "1"}, {"net_pnl": "0"}, {"net_pnl": "1"},
        ]
        self.assertEqual(consecutive(trades), (3, 0))
        book = Portfolio(100, wide_limits(), flat_schedule(), 1, 100)
        book.closed.append({
            "gross_pnl": "5.00", "net_pnl": "5.00", "charges": "0.00", "slippage_inr": "0.00",
            "entry_fill": "10.00", "qty": 1, "actual_reward_risk": "2",
            "entry_time": "2026-01-05T10:00:00+05:30", "exit_time": "2026-01-05T11:00:00+05:30",
        })
        from india.backtesting.metrics import summarize
        metrics, _open = summarize(book, [{"equity": "105.00", "positions_open": 0}], {})
        self.assertIsNone(metrics["gross_profit_factor"])
        self.assertEqual(metrics["gross_profit_factor_reason"], "undefined_no_losing_trades")


class SessionSimulation(unittest.TestCase):
    def test_intraday_square_off_and_reports(self):
        day = dt.date(2026, 11, 23)
        bars = session_bars(day, "5m", price=100, volume=1000)
        bars[0] = Bar(bars[0].ts, 100, 105, 90, 101, 100)
        bars[1] = Bar(bars[1].ts, 101, 106, 91, 102, 100)
        bars[2] = Bar(bars[2].ts, 102, 104, 92, 103, 100)
        bars[3] = Bar(bars[3].ts, 104, 112, 103, 111, 5000)
        cfg = load_config()
        book = make_portfolio(cfg, capital=50000)
        config = strategy_settings("orb")
        config["volume_confirmation"] = False
        result = run_simulation(
            {"RELIANCE": Frame("RELIANCE", "NSE", bars)},
            OrbStrategy(), config, book, "5m", "intraday", day, day,
            {"complete": True, "defects": [], "expected_breaks": []}, False,
        )
        self.assertTrue(result["complete"], result["orders"])
        self.assertEqual(result["trades"][0]["exit_reason"], "square_off")
        self.assertIn("T15:20:00", result["trades"][0]["exit_time"])
        self.assertTrue(result["order_sent"] is False)
        folder = tempfile.mkdtemp()
        try:
            write_run(folder, result)
            with open(os.path.join(folder, "summary.json"), encoding="utf-8") as handle:
                summary = json.load(handle)
            self.assertFalse(summary["live_trading"])
            self.assertTrue(os.path.isfile(os.path.join(folder, "trades.csv")))
            self.assertTrue(os.path.isfile(os.path.join(folder, "equity_curve.csv")))
        finally:
            shutil.rmtree(folder)

    def test_swing_holds_overnight(self):
        first = session_bars(dt.date(2026, 1, 5), "15m", price=100)
        second = session_bars(dt.date(2026, 1, 6), "15m", price=101)
        book = Portfolio(50000, wide_limits(), flat_schedule(), 3, 100)

        class EnterFirst(Threshold):
            def on_bar(self, ctx):
                if ctx["index"] == 0 and not ctx.get("position_open"):
                    return [{
                        "action": "enter_long", "reason": "swing",
                        "stop_mode": "pct", "stop_value": 20,
                        "target_mode": "rr", "target_value": 4,
                    }]
                return []

        result = run_simulation(
            {"INFY": Frame("INFY", "NSE", first + second)},
            EnterFirst(), {}, book, "15m", "swing",
            dt.date(2026, 1, 5), dt.date(2026, 1, 6),
            {"complete": True, "defects": [], "expected_breaks": []}, False,
        )
        self.assertEqual(result["metrics"]["total_trades"], 0)
        self.assertEqual(result["open_positions"][0]["status"], "open")
        self.assertTrue(result["complete"])

    def test_live_trading_stays_disabled(self):
        shipped = load_config()
        self.assertTrue(shipped["paper"])
        self.assertFalse(shipped["live_trading"])
        with self.assertRaises(LiveTradingDisabled):
            enforce_paper({"paper": True, "live_trading": True, "currency": "INR"})
        with self.assertRaises(LiveTradingDisabled):
            submit_live_order()

    def test_cli_help_and_offline_run(self):
        from india.backtesting.__main__ import main
        folder = tempfile.mkdtemp()
        try:
            code = main([
                "run", "--strategy", "ema_crossover", "--symbol", "RELIANCE",
                "--start", "2026-01-02", "--end", "2026-01-05",
                "--interval", "1d", "--style", "swing",
                "--offline", os.path.join(FIX, "yahoo_daily_utc_midnight.json"),
                "--output", folder,
            ])
            self.assertIn(code, (0, 2))
            self.assertTrue(os.path.isfile(os.path.join(folder, "data_quality.json")))
            self.assertTrue(os.path.isfile(os.path.join(folder, "reproducibility.json")))
            with open(os.path.join(folder, "summary.json"), encoding="utf-8") as handle:
                summary = json.load(handle)
            self.assertFalse(summary["order_sent"] if "order_sent" in summary else False)
            self.assertFalse(summary["live_trading"])
            self.assertTrue(summary.get("input_manifest_hash"))
            self.assertEqual(summary.get("reproducibility_file"), "reproducibility.json")
        finally:
            shutil.rmtree(folder)


class ComparisonReporting(unittest.TestCase):
    """C.5.4: comparison rows expose universe_mode without changing hashes."""

    def _base_result(self, **overrides):
        result = {
            "strategy": "ema_crossover",
            "start": "2026-01-05",
            "end": "2026-01-09",
            "interval": "1d",
            "style": "swing",
            "complete": True,
            "metrics": {
                "total_trades": 0,
                "net_win_rate": None,
                "gross_profit": "0.00",
                "gross_loss": "0.00",
                "realized_net_profit": "0.00",
                "total_charges": "0.00",
                "unrealized_pnl": "0.00",
                "total_equity_change": "0.00",
                "net_profit_factor": None,
                "max_drawdown_inr": "0.00",
                "max_drawdown_pct": "0",
                "final_capital": "50000.00",
            },
            "open_positions": [],
            "error": None,
            "paper": True,
            "live_trading": False,
            "order_sent": False,
        }
        result.update(overrides)
        return result

    def test_comparison_row_includes_historical_pit_universe_mode(self):
        result = self._base_result(universe_mode="historical_pit")
        row = comparison_row(result, "syn-index")
        self.assertEqual(row["universe_mode"], "historical_pit")
        self.assertEqual(row["universe"], "syn-index")
        self.assertEqual(row["universe_mode"], result["universe_mode"])

    def test_comparison_row_includes_current_snapshot_universe_mode(self):
        result = self._base_result(universe_mode="current_snapshot")
        row = comparison_row(result, "nifty50")
        self.assertEqual(row["universe_mode"], "current_snapshot")
        self.assertEqual(row["universe_mode"], result["universe_mode"])

    def test_comparison_row_includes_explicit_universe_mode(self):
        result = self._base_result(universe_mode="explicit")
        row = comparison_row(result, "RELIANCE")
        self.assertEqual(row["universe_mode"], "explicit")
        self.assertEqual(row["universe_mode"], result["universe_mode"])

    def test_comparison_row_missing_universe_mode_is_none(self):
        result = self._base_result()
        self.assertNotIn("universe_mode", result)
        row = comparison_row(result, "RELIANCE")
        self.assertIsNone(row["universe_mode"])
        result_null = self._base_result(universe_mode=None)
        self.assertIsNone(comparison_row(result_null, "RELIANCE")["universe_mode"])

    def test_comparison_row_reads_universe_mode_from_manifest_when_result_omits_it(self):
        result = self._base_result(reproducibility={
            "run": {"universe_mode": "historical_pit"},
            "universe": {"universe_mode": "historical_pit"},
        })
        self.assertNotIn("universe_mode", result)
        row = comparison_row(result, "syn-index")
        self.assertEqual(row["universe_mode"], "historical_pit")
        self.assertEqual(
            row["universe_mode"],
            result["reproducibility"]["run"]["universe_mode"],
        )

    def test_write_comparison_persists_universe_mode_field(self):
        folder = tempfile.mkdtemp()
        try:
            rows = [
                comparison_row(self._base_result(universe_mode="explicit"), "AAA"),
                comparison_row(self._base_result(universe_mode="current_snapshot"), "nifty50"),
                comparison_row(self._base_result(universe_mode="historical_pit"), "syn-index"),
                comparison_row(self._base_result(), "missing"),
            ]
            write_comparison(folder, rows)
            with open(os.path.join(folder, "comparison.json"), encoding="utf-8") as handle:
                saved = json.load(handle)
            self.assertEqual(
                [row["universe_mode"] for row in saved],
                ["explicit", "current_snapshot", "historical_pit", None],
            )
            self.assertIn("universe_mode", COMPARE_FIELDS)
            with open(os.path.join(folder, "comparison.csv"), encoding="utf-8") as handle:
                header = handle.readline().strip().split(",")
            self.assertIn("universe_mode", header)
            self.assertEqual(
                header.index("universe_mode"),
                header.index("universe") + 1,
            )
        finally:
            shutil.rmtree(folder)


class RequestPath(unittest.TestCase):
    def test_incomplete_run_is_marked_and_not_filled(self):
        payload = chart(
            [utc_midnight(dt.date(2026, 1, 5))],
            [10], [11], [9], [10], [100],
        )
        result = run_request({
            "strategy": "ema_crossover",
            "symbol": "RELIANCE",
            "interval": "1d",
            "style": "swing",
            "start": "2026-01-05",
            "end": "2026-01-07",
            "offline": {"RELIANCE": payload},
            "now": dt.datetime(2026, 1, 7, 16, 0, tzinfo=IST),
        })
        self.assertFalse(result["complete"])
        self.assertEqual(result["trades"], [])
        self.assertTrue(any(item["kind"] == "skipped_trading_session" for item in result["data_quality"]["defects"]))
        allowed = run_request({
            "strategy": "ema_crossover",
            "symbol": "RELIANCE",
            "interval": "1d",
            "style": "swing",
            "start": "2026-01-05",
            "end": "2026-01-07",
            "offline": {"RELIANCE": payload},
            "allow_incomplete": True,
            "now": dt.datetime(2026, 1, 7, 16, 0, tzinfo=IST),
        })
        self.assertFalse(allowed["complete"])
        self.assertTrue(any(item["kind"] == "skipped_trading_session" for item in allowed["data_quality"]["defects"]))


if __name__ == "__main__":
    unittest.main()
