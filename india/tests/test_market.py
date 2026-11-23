import datetime as dt
import os
import sys
import unittest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

from india.market.calendar import (  # noqa: E402
    IST,
    CalendarError,
    clock,
    ensure_ist,
    previous_trading_day,
    session_on,
    status,
)
from india.market.symbols import (  # noqa: E402
    SymbolError,
    assert_cash_equity,
    load_universe,
    load_watchlist,
    split_yahoo_symbol,
    yahoo_symbol,
)

UTC = dt.timezone.utc
HERE = os.path.dirname(os.path.abspath(__file__))


class SymbolMapping(unittest.TestCase):
    def test_nse_and_bse_suffixes(self):
        self.assertEqual(yahoo_symbol("reliance", "NSE"), "RELIANCE.NS")
        self.assertEqual(yahoo_symbol("RELIANCE", "bse"), "RELIANCE.BO")
        self.assertEqual(yahoo_symbol("500325", "BSE"), "500325.BO")
        self.assertEqual(yahoo_symbol("BAJAJ-AUTO", "NSE"), "BAJAJ-AUTO.NS")
        self.assertEqual(yahoo_symbol("M&M", "NSE"), "M&M.NS")
        self.assertEqual(split_yahoo_symbol("RELIANCE.BO"), ("RELIANCE", "BSE"))

    def test_suffix_must_match_the_exchange(self):
        self.assertEqual(yahoo_symbol("RELIANCE.NS", "NSE"), "RELIANCE.NS")
        with self.assertRaises(SymbolError):
            yahoo_symbol("RELIANCE.NS", "BSE")
        with self.assertRaises(SymbolError):
            yahoo_symbol("RELIANCE", "NYSE")
        with self.assertRaises(SymbolError):
            yahoo_symbol("", "NSE")

    def test_universes_are_the_offline_snapshots(self):
        nifty50 = load_universe("nifty50")
        next50 = load_universe("nifty_next50")
        nifty500 = load_universe("nifty500")
        self.assertEqual(len(nifty50), 50)
        self.assertEqual(len(next50), 50)
        self.assertEqual(len(nifty500), 501)
        symbols50 = {row["symbol"] for row in nifty50}
        self.assertIn("RELIANCE", symbols50)
        self.assertIn("TMPV", symbols50)
        self.assertTrue(symbols50.isdisjoint({row["symbol"] for row in next50}))
        self.assertTrue(symbols50.issubset({row["symbol"] for row in nifty500}))
        self.assertTrue(all(row["yahoo"].endswith(".NS") and row["segment"] == "EQ" for row in nifty50))

    def test_watchlist_and_fno_rejection(self):
        path = os.path.join(HERE, "..", "watchlists", "example.json")
        rows = load_watchlist(os.path.abspath(path))
        self.assertEqual(rows[0]["yahoo"], "RELIANCE.NS")
        self.assertEqual(rows[2]["yahoo"], "500325.BO")
        with self.assertRaises(SymbolError):
            assert_cash_equity({"segment": "FUT"})


class Calendar(unittest.TestCase):
    def test_ist_is_a_fixed_offset_without_dst(self):
        winter = dt.datetime(2026, 1, 15, 12, 0, tzinfo=UTC)
        summer = dt.datetime(2026, 7, 15, 12, 0, tzinfo=UTC)
        self.assertEqual(winter.astimezone(IST).utcoffset(), dt.timedelta(hours=5, minutes=30))
        self.assertEqual(summer.astimezone(IST).utcoffset(), dt.timedelta(hours=5, minutes=30))
        self.assertEqual(IST.tzname(None), "Asia/Kolkata")
        open_ = dt.datetime(2026, 11, 23, 3, 45, tzinfo=UTC)
        self.assertEqual(open_.astimezone(IST).strftime("%Y-%m-%d %H:%M"), "2026-11-23 09:15")
        with self.assertRaises(CalendarError):
            ensure_ist(dt.datetime(2026, 11, 23, 9, 15))

    def test_regular_session_policy(self):
        day = session_on("2026-11-23")
        self.assertEqual(day.kind, "regular")
        self.assertEqual(day.open, dt.time(9, 15))
        self.assertEqual(day.close, dt.time(15, 30))
        self.assertEqual(day.opening_range_start, dt.time(9, 15))
        self.assertEqual(day.opening_range_end, dt.time(9, 30))
        self.assertEqual(day.no_new_entry, dt.time(14, 45))
        self.assertEqual(day.flat_by, dt.time(15, 20))
        before = dt.datetime(2026, 11, 23, 9, 14, tzinfo=IST)
        at_open = dt.datetime(2026, 11, 23, 9, 15, tzinfo=IST)
        last_entry = dt.datetime(2026, 11, 23, 14, 44, tzinfo=IST)
        cutoff = dt.datetime(2026, 11, 23, 14, 45, tzinfo=IST)
        flat = dt.datetime(2026, 11, 23, 15, 20, tzinfo=IST)
        close = dt.datetime(2026, 11, 23, 15, 30, tzinfo=IST)
        self.assertFalse(day.is_continuous_at(before))
        self.assertTrue(day.is_continuous_at(at_open))
        self.assertFalse(day.is_continuous_at(close))
        self.assertTrue(day.entry_decision(last_entry, "intraday")[0])
        self.assertFalse(day.entry_decision(cutoff, "intraday")[0])
        self.assertTrue(day.entry_decision(cutoff, "swing")[0])
        self.assertFalse(day.entry_decision(close, "swing")[0])
        self.assertTrue(day.flatten_due(flat, "intraday"))
        self.assertFalse(day.flatten_due(flat, "swing"))

    def test_weekends_holidays_and_muhurat_hours(self):
        self.assertEqual(session_on("2026-11-22").kind, "closed")
        holiday = session_on("2026-11-10")
        self.assertEqual(holiday.kind, "closed")
        self.assertEqual(holiday.name, "Diwali-Balipratipada")
        self.assertEqual(session_on("2026-01-26").name, "Republic Day")
        muhurat = session_on("2026-11-08")
        self.assertEqual(muhurat.kind, "muhurat")
        self.assertEqual(muhurat.open, dt.time(14, 20))
        self.assertEqual(muhurat.close, dt.time(15, 30))
        self.assertEqual(muhurat.opening_range_start, dt.time(14, 20))
        self.assertEqual(muhurat.opening_range_end, dt.time(14, 35))
        self.assertEqual(muhurat.no_new_entry, dt.time(14, 45))
        self.assertEqual(muhurat.flat_by, dt.time(15, 20))
        self.assertNotEqual(muhurat.open, dt.time(9, 15))
        self.assertIn("NSE/CMTR/76941", muhurat.source)
        morning = dt.datetime(2026, 11, 8, 9, 15, tzinfo=IST)
        preopen = dt.datetime(2026, 11, 8, 14, 10, tzinfo=IST)
        opened = dt.datetime(2026, 11, 8, 14, 20, tzinfo=IST)
        self.assertFalse(muhurat.is_continuous_at(morning))
        self.assertFalse(muhurat.is_continuous_at(preopen))
        self.assertTrue(muhurat.is_continuous_at(opened))
        cas = session_on("2026-11-08", cas=True)
        self.assertEqual(cas.close, dt.time(15, 15))
        self.assertEqual(cas.flat_by, dt.time(15, 5))
        self.assertEqual(cas.no_new_entry, dt.time(14, 30))
        self.assertEqual(cas.opening_range_start, dt.time(14, 20))

    def test_a_special_session_does_not_inherit_regular_hours(self):
        extra = [{
            "date": "2026-01-05",
            "name": "Synthetic special",
            "kind": "special",
            "source": "unit test",
            "continuous_start": "18:00",
            "continuous_end": "19:15",
            "notes": "hours belong to this session only",
        }]
        special = session_on("2026-01-05", extra_special=extra)
        self.assertEqual(special.open, dt.time(18, 0))
        self.assertEqual(special.close, dt.time(19, 15))
        self.assertEqual(special.opening_range_end, dt.time(18, 15))
        self.assertEqual(special.no_new_entry, dt.time(18, 30))
        self.assertEqual(special.flat_by, dt.time(19, 5))
        self.assertTrue(special.regular_open_was_not_used)
        self.assertNotEqual(special.opening_range_start, dt.time(9, 15))

    def test_circular_weekdays_and_previous_session(self):
        expected = {
            "2026-01-26": "Monday",
            "2026-03-03": "Tuesday",
            "2026-03-26": "Thursday",
            "2026-03-31": "Tuesday",
            "2026-04-03": "Friday",
            "2026-04-14": "Tuesday",
            "2026-05-01": "Friday",
            "2026-05-28": "Thursday",
            "2026-06-26": "Friday",
            "2026-09-14": "Monday",
            "2026-10-02": "Friday",
            "2026-10-20": "Tuesday",
            "2026-11-10": "Tuesday",
            "2026-11-24": "Tuesday",
            "2026-12-25": "Friday",
        }
        for iso, weekday in expected.items():
            year, month, day = [int(part) for part in iso.split("-")]
            self.assertEqual(dt.date(year, month, day).strftime("%A"), weekday)
            self.assertEqual(session_on(iso).kind, "closed")
        self.assertEqual(previous_trading_day("2026-11-23"), dt.date(2026, 11, 20))
        self.assertEqual(previous_trading_day("2026-11-09"), dt.date(2026, 11, 8))
        report = status(dt.datetime(2026, 11, 23, 10, 0, tzinfo=IST))
        self.assertTrue(report["open"])
        self.assertEqual(report["timezone"], "Asia/Kolkata")
        self.assertEqual(clock(dt.datetime(2026, 11, 23, 10, 0, tzinfo=IST)), dt.time(10, 0))


if __name__ == "__main__":
    unittest.main()
