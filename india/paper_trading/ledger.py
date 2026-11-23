"""JSON ledger. Money is stored as decimal strings so a paisa does not drift."""

import json
import os

from india.config import LiveTradingDisabled
from india.risk.costs import inr


def new_ledger(capital):
    return {
        "currency": "INR",
        "paper": True,
        "live_trading": False,
        "starting_capital_inr": format(inr(capital), "f"),
        "next_id": 1,
        "trades": [],
    }


def assert_paper_ledger(doc):
    if not isinstance(doc, dict) or doc.get("paper") is not True or doc.get("live_trading") is not False:
        raise LiveTradingDisabled("ledger is not a paper book. No broker order was sent.")
    if doc.get("currency") != "INR":
        raise LiveTradingDisabled("ledger currency must be INR.")
    return doc


def cash_balance(doc):
    assert_paper_ledger(doc)
    amount = inr(doc["starting_capital_inr"])
    for trade in doc["trades"]:
        qty = int(trade["qty"])
        amount -= inr(trade["entry_fill"]) * qty
        amount -= inr(trade["entry_costs"])
        if trade.get("status") == "closed":
            amount += inr(trade["exit_fill"]) * qty
            amount -= inr(trade["exit_costs"])
    return amount


def load_ledger(path, capital):
    if not os.path.exists(path):
        return new_ledger(capital)
    with open(path, encoding="utf-8") as fh:
        return assert_paper_ledger(json.load(fh))


def save_ledger(path, doc):
    assert_paper_ledger(doc)
    folder = os.path.dirname(path)
    if folder:
        os.makedirs(folder, exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(doc, fh, indent=2)
        fh.write("\n")
