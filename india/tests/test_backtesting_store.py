"""Stage 6 Checkpoint C.1. Store-backed raw PIT frames. Synthetic store only."""

import datetime as dt
import hashlib
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

from india.backtesting.universe_source import (  # noqa: E402
    DEFAULT_STORE_PROVIDER,
    UniverseError,
    load_pit_frames,
    resolve_run_universe,
    resolve_store_provider,
)
from india.backtesting.runner import run_request  # noqa: E402
from india.config import load_config  # noqa: E402
from india.data.provider import FetchRequest, YAHOO_CHART_CAPABILITY  # noqa: E402
from india.data.store import HistoryStore  # noqa: E402
from india.data.synthetic import SyntheticProvider  # noqa: E402
from india.market.calendar import IST  # noqa: E402
from india.tests.test_backtesting_pit import coverage, listing, spell  # noqa: E402
from india.tests.test_provider_store import fetch_result, point  # noqa: E402


def _put_daily(store, symbol, days, close=100, exchange="NSE", provider=None):
    points = [point(day, close=close) for day in days]
    start = days[0] if isinstance(days[0], dt.date) else dt.date.fromisoformat(days[0])
    end = days[-1] if isinstance(days[-1], dt.date) else dt.date.fromisoformat(days[-1])
    result = fetch_result(points, start, end, symbol=symbol, interval="1d")
    if provider is not None:
        result.capability = provider
    store.put(result)
    return result


class CandlesBetweenAPI(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.store = HistoryStore(self.root)
        self.days = [
            dt.date(2026, 1, 5), dt.date(2026, 1, 6), dt.date(2026, 1, 7),
        ]

    def tearDown(self):
        self.store.close()
        shutil.rmtree(self.root)

    def test_returns_exact_listing_candles(self):
        _put_daily(self.store, "AAA", self.days, close=11)
        _put_daily(self.store, "BBB", self.days, close=22)
        rows = self.store.candles_between(
            "synthetic", "AAA", "NSE", "1d", "2026-01-05", "2026-01-07",
        )
        self.assertEqual(len(rows), 3)
        self.assertEqual([row["session_date"] for row in rows], [
            "2026-01-05", "2026-01-06", "2026-01-07",
        ])
        self.assertTrue(all(row["symbol"] == "AAA" for row in rows))
        self.assertTrue(all(float(row["close"]) == 11 for row in rows))

    def test_provider_symbol_exchange_interval_isolation(self):
        _put_daily(self.store, "AAA", self.days, close=11, exchange="NSE")
        points = [point(day, close=33) for day in self.days]
        bse = SyntheticProvider(points=points).fetch(
            FetchRequest("AAA", "BSE", "1d", self.days[0], self.days[-1])
        )
        self.store.put(bse)
        nse = self.store.candles_between(
            "synthetic", "AAA", "NSE", "1d", "2026-01-05", "2026-01-07",
        )
        bse_rows = self.store.candles_between(
            "synthetic", "AAA", "BSE", "1d", "2026-01-05", "2026-01-07",
        )
        self.assertEqual(float(nse[0]["close"]), 11)
        self.assertEqual(float(bse_rows[0]["close"]), 33)
        empty = self.store.candles_between(
            "synthetic", "AAA", "NSE", "5m", "2026-01-05", "2026-01-07",
        )
        self.assertEqual(empty, [])

    def test_date_window_is_inclusive_on_session_date(self):
        _put_daily(self.store, "AAA", self.days, close=11)
        rows = self.store.candles_between(
            "synthetic", "AAA", "NSE", "1d", "2026-01-06", "2026-01-06",
        )
        self.assertEqual([row["session_date"] for row in rows], ["2026-01-06"])

    def test_empty_listing_returns_no_fabricated_candles(self):
        rows = self.store.candles_between(
            "synthetic", "ZZZ", "NSE", "1d", "2026-01-05", "2026-01-07",
        )
        self.assertEqual(rows, [])

    def test_read_does_not_mutate_store_bytes(self):
        _put_daily(self.store, "AAA", self.days, close=11)
        raw_dir = os.path.join(self.root, "raw")
        before = {}
        for name in sorted(os.listdir(raw_dir)):
            path = os.path.join(raw_dir, name)
            with open(path, "rb") as handle:
                before[name] = hashlib.sha256(handle.read()).hexdigest()
        count_before = self.store.candle_count()
        self.store.candles_between(
            "synthetic", "AAA", "NSE", "1d", "2026-01-05", "2026-01-07",
        )
        after = {}
        for name in sorted(os.listdir(raw_dir)):
            path = os.path.join(raw_dir, name)
            with open(path, "rb") as handle:
                after[name] = hashlib.sha256(handle.read()).hexdigest()
        self.assertEqual(before, after)
        self.assertEqual(self.store.candle_count(), count_before)


class StoreProviderPolicy(unittest.TestCase):
    def test_omitted_provider_selects_synthetic(self):
        self.assertEqual(resolve_store_provider(None), DEFAULT_STORE_PROVIDER)
        self.assertEqual(resolve_store_provider(""), DEFAULT_STORE_PROVIDER)

    def test_explicit_synthetic_is_respected(self):
        self.assertEqual(resolve_store_provider("synthetic"), "synthetic")

    def test_storage_permitted_false_is_rejected(self):
        with self.assertRaises(UniverseError) as raised:
            resolve_store_provider("yahoo")
        self.assertIn("storage_permitted=false", str(raised.exception))
        self.assertEqual(YAHOO_CHART_CAPABILITY.storage_permitted, False)


class StoreBackedPitFrames(unittest.TestCase):
    def setUp(self):
        self.cfg = load_config()
        self.root = tempfile.mkdtemp()
        self.store = HistoryStore(self.root)
        self.days = [
            dt.date(2026, 1, 2), dt.date(2026, 1, 5), dt.date(2026, 1, 6),
            dt.date(2026, 1, 7), dt.date(2026, 1, 8), dt.date(2026, 1, 9),
        ]
        self.now = dt.datetime(2026, 1, 9, 16, 0, tzinfo=IST)

    def tearDown(self):
        self.store.close()
        shutil.rmtree(self.root)

    def _membership(self, symbol="AAA", security_id="sec-a", join_from="2026-01-05"):
        return [
            coverage(),
            spell(
                security_id=security_id, symbol=symbol,
                observation_id="spell-%s" % security_id,
                event_id="spell-%s" % security_id,
                effective_from=join_from, known_from=join_from,
                known_at="%sT16:00:00+05:30" % join_from,
            ),
        ], [
            listing(
                security_id, symbol,
                observation_id="list-%s" % security_id,
                event_id="list-%s" % security_id,
            ),
        ]

    def test_empty_store_is_incomplete_without_yahoo_or_offline(self):
        membership, security = self._membership()
        prepared = resolve_run_universe(
            {
                "universe_mode": "historical_pit",
                "index_id": "syn-index",
                "membership_visibility_mode": "session_date",
                "membership_observations": membership,
                "security_observations": security,
                "history_store": self.store,
            },
            "2026-01-05", "2026-01-09", "1d",
        )
        with mock.patch("india.backtesting.universe_source.load_symbol") as yahoo:
            frames, quality = load_pit_frames(
                prepared, "1d", "2026-01-05", "2026-01-09",
                history_store=self.store, warmup_bars=0, now=self.now,
            )
        yahoo.assert_not_called()
        self.assertFalse(quality["complete"], quality)
        kinds = {item.get("kind") for item in quality.get("defects") or []}
        self.assertIn("store_series_missing", kinds)
        self.assertEqual(frames["sec-a"].bars, [])

    def test_missing_listing_series_is_blocking(self):
        membership, security = self._membership(symbol="MISSING")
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
        _put_daily(self.store, "OTHER", self.days[1:3], close=10)
        frames, quality = load_pit_frames(
            prepared, "1d", "2026-01-05", "2026-01-06",
            history_store=self.store, warmup_bars=0, now=self.now,
        )
        self.assertFalse(quality["complete"])
        kinds = {item.get("kind") for item in quality.get("defects") or []}
        self.assertIn("store_series_missing", kinds)

    def test_store_candles_load_without_offline_or_yahoo(self):
        membership, security = self._membership()
        _put_daily(self.store, "AAA", self.days[1:], close=42)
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
        with mock.patch("india.backtesting.universe_source.load_symbol") as yahoo:
            frames, quality = load_pit_frames(
                prepared, "1d", "2026-01-05", "2026-01-09",
                history_store=self.store, warmup_bars=0, now=self.now,
            )
        yahoo.assert_not_called()
        self.assertTrue(quality["complete"], quality)
        by_day = {
            bar.ts.astimezone(IST).date().isoformat(): bar.close
            for bar in frames["sec-a"].bars
        }
        self.assertEqual(by_day["2026-01-05"], 42)
        self.assertEqual(frames["sec-a"].book_key, "sec-a")

    def test_offline_payload_rejected_when_store_selected(self):
        membership, security = self._membership()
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
                history_store=self.store,
                offline_payloads={"AAA": {"chart": {"result": []}}},
                warmup_bars=0,
            )
        self.assertIn("offline", str(raised.exception).lower())

    def test_yahoo_provider_rejected_before_candle_reads(self):
        membership, security = self._membership()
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
        with mock.patch.object(self.store, "candles_between") as reader:
            with self.assertRaises(UniverseError):
                load_pit_frames(
                    prepared, "1d", "2026-01-05", "2026-01-06",
                    history_store=self.store, store_provider="yahoo",
                    warmup_bars=0,
                )
        reader.assert_not_called()

    def test_missing_member_price_keeps_member_incomplete(self):
        membership, security = self._membership()
        # Only one membership day priced.
        _put_daily(self.store, "AAA", [dt.date(2026, 1, 5)], close=10)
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
        self.assertFalse(result["complete"])
        members = result.get("membership_by_session") or {}
        self.assertIn("sec-a", members.get("2026-01-05") or {})

    def test_pre_membership_warmup_from_store(self):
        membership, security = self._membership(join_from="2026-01-07")
        _put_daily(self.store, "AAA", self.days, close=55)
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
            history_store=self.store, warmup_bars=3, now=self.now,
        )
        by_day = {
            bar.ts.astimezone(IST).date().isoformat(): bar.close
            for bar in frames["sec-a"].bars
        }
        self.assertEqual(by_day.get("2026-01-02"), 55)
        self.assertEqual(by_day.get("2026-01-05"), 55)
        self.assertEqual(by_day.get("2026-01-07"), 55)
        self.assertTrue(quality["complete"], quality)

    def test_rename_schedule_loads_correct_listing_series(self):
        membership = [
            coverage(),
            spell(
                security_id="sec-renamed", symbol="OLD",
                observation_id="spell-renamed", event_id="spell-renamed",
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
        _put_daily(self.store, "OLD", self.days[1:], close=11)
        _put_daily(self.store, "NEW", self.days[1:], close=77)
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
            history_store=self.store, warmup_bars=0, now=self.now,
        )
        by_day = {
            bar.ts.astimezone(IST).date().isoformat(): bar.close
            for bar in frames["sec-renamed"].bars
        }
        self.assertEqual(by_day["2026-01-06"], 11)
        self.assertEqual(by_day["2026-01-07"], 77)
        self.assertEqual(frames["sec-renamed"].book_key, "sec-renamed")
        self.assertTrue(quality["complete"], quality)

    def test_exchange_change_loads_correct_series(self):
        membership = [
            coverage(),
            spell(
                security_id="sec-x", symbol="AAA",
                observation_id="spell-x", event_id="spell-x",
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
        _put_daily(self.store, "AAA", self.days[1:], close=10, exchange="NSE")
        points = [point(day, close=90) for day in self.days[1:]]
        self.store.put(SyntheticProvider(points=points).fetch(
            FetchRequest("AAA", "BSE", "1d", self.days[1], self.days[-1])
        ))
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
            history_store=self.store, warmup_bars=0, now=self.now,
        )
        by_day = {
            bar.ts.astimezone(IST).date().isoformat(): bar.close
            for bar in frames["sec-x"].bars
        }
        self.assertEqual(by_day["2026-01-06"], 10)
        self.assertEqual(by_day["2026-01-07"], 90)

    def test_shared_ticker_different_exchanges_stay_isolated(self):
        membership = [
            coverage(),
            spell(security_id="sec-one", symbol="DUP", observation_id="s1", event_id="s1"),
            spell(
                security_id="sec-two", symbol="DUP", observation_id="s2", event_id="s2",
                published_exchange="BSE",
            ),
        ]
        security = [
            listing("sec-one", "DUP"),
            listing("sec-two", "DUP", exchange="BSE", observation_id="l2", event_id="l2"),
        ]
        _put_daily(self.store, "DUP", self.days[1:3], close=10, exchange="NSE")
        points = [point(day, close=90) for day in self.days[1:3]]
        self.store.put(SyntheticProvider(points=points).fetch(
            FetchRequest("DUP", "BSE", "1d", self.days[1], self.days[2])
        ))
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
            history_store=self.store, warmup_bars=0, now=self.now,
        )
        self.assertEqual(frames["sec-one"].bars[0].close, 10)
        self.assertEqual(frames["sec-two"].bars[0].close, 90)
        self.assertNotEqual(frames["sec-one"].book_key, frames["sec-two"].book_key)

    def test_default_provider_is_synthetic_on_run_request(self):
        membership, security = self._membership()
        _put_daily(self.store, "AAA", self.days[1:], close=12)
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
        self.assertIn("synthetic", (result.get("universe_note") or "").lower())
        self.assertTrue(result["paper"])
        self.assertFalse(result["live_trading"])


if __name__ == "__main__":
    unittest.main()
