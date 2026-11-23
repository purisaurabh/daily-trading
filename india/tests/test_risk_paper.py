import datetime as dt
import os
import sys
import unittest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

from india.config import LiveTradingDisabled, enforce_paper, load_config  # noqa: E402
from india.market.calendar import IST  # noqa: E402
from india.paper_trading.engine import (  # noqa: E402
    PaperError,
    ShortSellingDisabled,
    buy,
    sell,
    sell_short,
    snapshot,
    submit_live_order,
)
from india.paper_trading.ledger import new_ledger
from india.risk.costs import breakdown, slipped_price  # noqa: E402
from india.risk.sizing import SizingError, resolve_stop, resolve_target, reward_risk, size_position  # noqa: E402

ZERO = {
    "brokerage_inr_per_order": 0,
    "brokerage_pct": 0,
    "brokerage_cap_inr": None,
    "slippage_bps": 0,
    "stt_intraday_sell_pct": 0,
    "stt_delivery_pct": 0,
    "exchange_txn_pct": 0,
    "sebi_pct": 0,
    "stamp_intraday_buy_pct": 0,
    "stamp_delivery_buy_pct": 0,
    "gst_pct_on_brokerage_exchange_sebi": 0,
}


def paper_config(**overrides):
    risk = {
        "max_loss_per_trade_inr": 500,
        "max_daily_loss_inr": 1500,
        "max_trades_per_day": 3,
        "min_reward_risk": 1.5,
        "allow_leverage": False,
        "allow_short": False,
    }
    risk.update(overrides.pop("risk", {}))
    costs = dict(ZERO)
    costs.update(overrides.pop("costs", {}))
    cfg = {
        "paper": True,
        "live_trading": False,
        "currency": "INR",
        "starting_capital_inr": 50000,
        "risk": risk,
        "costs": costs,
    }
    cfg.update(overrides)
    return enforce_paper(cfg)


class Sizing(unittest.TestCase):
    def test_stop_target_and_whole_share_size(self):
        from decimal import Decimal
        stop = resolve_stop(250, stop_points=10)
        target = resolve_target(250, stop, target_rr=2)
        self.assertEqual(stop, Decimal("240.00"))
        self.assertEqual(target, Decimal("270.00"))
        self.assertEqual(reward_risk(250, 240, 270), Decimal("2"))
        with self.assertRaises(SizingError):
            resolve_stop(100, stop=100)
        with self.assertRaises(SizingError):
            resolve_target(100, 90, target=100)
        sized = size_position(250, 240, 270, 50000, "intraday", ZERO, paper_config()["risk"])
        self.assertEqual(sized["qty"], 50)
        self.assertEqual(sized["estimated_loss_at_stop"], "500.00")
        self.assertFalse(sized["leverage"])
        with_fee = dict(ZERO)
        with_fee["brokerage_inr_per_order"] = 20
        with_fee["brokerage_cap_inr"] = None
        costly = size_position(250, 240, 270, 50000, "intraday", with_fee, paper_config()["risk"])
        self.assertEqual(costly["qty"], 46)

    def test_brokerage_slippage_and_gst(self):
        from decimal import Decimal
        self.assertEqual(slipped_price(100, "buy", 100), Decimal("101.00"))
        self.assertEqual(slipped_price(110, "sell", 100), Decimal("108.90"))
        flat = breakdown("buy", 1, 100, "intraday", {
            "brokerage_inr_per_order": 100,
            "brokerage_pct": 0,
            "brokerage_cap_inr": None,
            "stt_intraday_sell_pct": 0,
            "exchange_txn_pct": 0,
            "sebi_pct": 0,
            "stamp_intraday_buy_pct": 0,
            "gst_pct_on_brokerage_exchange_sebi": 18,
        })
        self.assertEqual(flat["brokerage"], Decimal("100.00"))
        self.assertEqual(flat["gst"], Decimal("18.00"))
        self.assertEqual(flat["total"], Decimal("118.00"))
        stt = breakdown("sell", 10, 100, "intraday", {
            "brokerage_inr_per_order": 0,
            "brokerage_pct": 0,
            "stt_intraday_sell_pct": 0.025,
            "exchange_txn_pct": 0,
            "sebi_pct": 0,
            "gst_pct_on_brokerage_exchange_sebi": 0,
        })
        self.assertEqual(stt["stt"], Decimal("0.25"))
        self.assertEqual(stt["total"], Decimal("0.25"))


class PaperBook(unittest.TestCase):
    def test_buy_sell_pnl_slippage_and_brokerage(self):
        cfg = paper_config()
        book = new_ledger(50000)
        now = dt.datetime(2026, 11, 23, 10, 0, tzinfo=IST)
        trade = buy(cfg, book, "RELIANCE", "NSE", 10, 100, "intraday", now, stop=90, target=120)
        self.assertEqual(trade["entry_fill"], "100.00")
        self.assertEqual(trade["stop"], "90.00")
        self.assertEqual(trade["target"], "120.00")
        self.assertFalse(trade["order_sent"])
        self.assertEqual(snapshot(book)["cash"], "49000.00")
        closed = sell(cfg, book, trade["id"], 110, dt.datetime(2026, 11, 23, 14, 0, tzinfo=IST))
        self.assertEqual(closed["pnl"], "100.00")
        self.assertEqual(closed["status"], "closed")
        self.assertEqual(snapshot(book)["cash"], "50100.00")
        self.assertEqual(snapshot(book)["realized_pnl"], "100.00")

        slipped = paper_config(costs={"slippage_bps": 100})
        book = new_ledger(50000)
        buy(slipped, book, "TCS", "NSE", 10, 100, "intraday", now, stop=90, target=130)
        done = sell(slipped, book, 1, 110, dt.datetime(2026, 11, 23, 14, 0, tzinfo=IST))
        self.assertEqual(done["entry_fill"], "101.00")
        self.assertEqual(done["exit_fill"], "108.90")
        self.assertEqual(done["pnl"], "79.00")

        charged = paper_config(costs={"brokerage_inr_per_order": 20, "brokerage_cap_inr": None})
        book = new_ledger(50000)
        buy(charged, book, "INFY", "NSE", 10, 100, "intraday", now, stop=90, target=120)
        done = sell(charged, book, 1, 110, dt.datetime(2026, 11, 23, 14, 0, tzinfo=IST))
        self.assertEqual(done["entry_costs"], "20.00")
        self.assertEqual(done["exit_costs"], "20.00")
        self.assertEqual(done["pnl"], "60.00")

    def test_daily_loss_trade_cap_leverage_and_shorts(self):
        now = dt.datetime(2026, 11, 23, 10, 0, tzinfo=IST)
        later = dt.datetime(2026, 11, 23, 14, 0, tzinfo=IST)
        cfg = paper_config(risk={"max_daily_loss_inr": 100, "max_trades_per_day": 2})
        book = new_ledger(50000)
        buy(cfg, book, "RELIANCE", "NSE", 10, 100, "intraday", now, stop=90, target=120)
        sell(cfg, book, 1, 90, later)
        self.assertEqual(book["trades"][0]["pnl"], "-100.00")
        with self.assertRaises(SizingError):
            buy(cfg, book, "TCS", "NSE", 1, 100, "intraday",
                dt.datetime(2026, 11, 23, 14, 30, tzinfo=IST), stop=90, target=120)

        cfg = paper_config(risk={"max_trades_per_day": 1, "max_daily_loss_inr": 5000})
        book = new_ledger(50000)
        buy(cfg, book, "RELIANCE", "NSE", 1, 100, "intraday", now, stop=90, target=120)
        with self.assertRaises(SizingError):
            buy(cfg, book, "TCS", "NSE", 1, 100, "intraday", now, stop=90, target=120)

        cfg = paper_config()
        book = new_ledger(50000)
        with self.assertRaises(PaperError):
            buy(cfg, book, "RELIANCE", "NSE", 60, 1000, "intraday", now, stop=990, target=1020)
        bought = buy(cfg, book, "RELIANCE", "NSE", 50, 1000, "intraday", now, stop=990, target=1020)
        self.assertEqual(bought["qty"], 50)
        self.assertEqual(snapshot(book)["cash"], "0.00")
        with self.assertRaises(SizingError):
            buy(cfg, book, "TCS", "NSE", 1, 100, "swing", now, stop=90, target=120)

        with self.assertRaises(PaperError):
            buy(cfg, new_ledger(50000), "RELIANCE", "NSE", True, 100, "intraday", now, stop=90, target=120)
        with self.assertRaises(ShortSellingDisabled):
            sell_short()
        with self.assertRaises(LiveTradingDisabled):
            submit_live_order({"symbol": "RELIANCE", "qty": 1})

    def test_live_settings_are_refused_and_exits_still_follow_the_session(self):
        with self.assertRaises(LiveTradingDisabled):
            enforce_paper({"paper": False, "live_trading": False, "currency": "INR"})
        with self.assertRaises(LiveTradingDisabled):
            enforce_paper({"paper": True, "live_trading": True, "currency": "INR"})
        with self.assertRaises(LiveTradingDisabled):
            enforce_paper({
                "paper": True, "live_trading": False, "currency": "INR",
                "risk": {"allow_short": True},
            })
        shipped = load_config()
        self.assertTrue(shipped["paper"])
        self.assertFalse(shipped["live_trading"])
        self.assertEqual(shipped["starting_capital_inr"], 50000)
        self.assertFalse(shipped["risk"]["allow_leverage"])
        self.assertFalse(shipped["risk"]["allow_short"])
        cfg = paper_config()
        book = new_ledger(50000)
        now = dt.datetime(2026, 11, 23, 10, 0, tzinfo=IST)
        trade = buy(cfg, book, "RELIANCE", "NSE", 1, 100, "intraday", now, stop=90, target=120)
        with self.assertRaises(PaperError):
            sell(cfg, book, trade["id"], 110, dt.datetime(2026, 11, 23, 15, 30, tzinfo=IST))
        with self.assertRaises(PaperError):
            buy(cfg, new_ledger(50000), "INFY", "NSE", 1, 100, "intraday",
                dt.datetime(2026, 11, 23, 14, 45, tzinfo=IST), stop=90, target=120)
        swing = buy(cfg, new_ledger(50000), "INFY", "NSE", 1, 100, "swing",
                    dt.datetime(2026, 11, 23, 15, 0, tzinfo=IST), stop=90, target=120)
        self.assertEqual(swing["style"], "swing")


class NoBroker(unittest.TestCase):
    def test_indian_code_has_no_broker_order_endpoint(self):
        root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
        banned = ("kite.trade", "angelone", "upstox", "dhan.co", "groww.in", "place_stock_order", "alpaca")
        for dirpath, _dirs, files in os.walk(root):
            if os.path.basename(dirpath) == "tests":
                continue
            for name in files:
                if not name.endswith(".py"):
                    continue
                with open(os.path.join(dirpath, name), encoding="utf-8") as fh:
                    text = fh.read().lower()
                for word in banned:
                    self.assertNotIn(word, text, "%s contains %s" % (name, word))


if __name__ == "__main__":
    unittest.main()
