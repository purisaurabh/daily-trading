"""Paper buy and sell for cash equities.

This module has no broker client. submit_live_order raises and returns no
network call. Prices are the quotes the caller supplies (a delayed print or
a fixture). Slippage and brokerage are applied locally.
"""

from india.config import LiveTradingDisabled, enforce_paper
from india.market.calendar import ensure_ist, session_on
from india.market.symbols import assert_cash_equity, normalize_exchange, yahoo_symbol
from india.paper_trading.ledger import assert_paper_ledger, cash_balance
from india.risk.costs import as_strings, breakdown, inr, slipped_price
from india.risk.limits import check_new_long, ist_day
from india.risk.sizing import SizingError, resolve_stop, resolve_target, size_position


class PaperError(ValueError):
    pass


class ShortSellingDisabled(LiveTradingDisabled):
    pass


def submit_live_order(*_args, **_kwargs):
    """Live orders are not implemented. This function never contacts a broker."""
    raise LiveTradingDisabled(
        "Live trading is disabled. No broker order was sent."
    )


def sell_short(*_args, **_kwargs):
    raise ShortSellingDisabled("Short selling is disabled. No order was sent.")


def _whole_qty(qty):
    if isinstance(qty, bool) or not isinstance(qty, int) or qty < 1:
        raise PaperError("quantity must be a positive whole number of shares")
    return qty


def _money_trade(trade):
    """JSON-ready copy. Decimals become strings."""
    out = {}
    for key, value in trade.items():
        if hasattr(value, "as_tuple") and value.__class__.__name__ == "Decimal":
            out[key] = format(value, "f")
        else:
            out[key] = value
    return out


def buy(cfg, ledger, symbol, exchange, qty, quote, style, now, stop=None, target=None,
        stop_pct=None, stop_points=None, target_rr=None, target_pct=None, segment="EQ",
        bse_code=None):
    enforce_paper(cfg)
    assert_paper_ledger(ledger)
    if cfg.get("risk", {}).get("allow_short") or cfg.get("risk", {}).get("allow_leverage"):
        raise LiveTradingDisabled("Short selling and leverage are disabled.")
    assert_cash_equity({"segment": segment})
    exchange = normalize_exchange(exchange)
    qty = _whole_qty(qty)
    now = ensure_ist(now)
    session = session_on(now)
    allowed, why = session.entry_decision(now, style)
    if not allowed:
        raise PaperError(why)
    for trade in ledger["trades"]:
        if trade["status"] == "open" and trade["symbol"] == symbol.strip().upper() and trade["exchange"] == exchange:
            raise PaperError("an open long in %s %s already exists; close it before another buy" % (exchange, symbol))
    entry = inr(quote)
    stop_price = resolve_stop(entry, stop, stop_pct, stop_points)
    target_price = resolve_target(entry, stop_price, target, target_rr, target_pct)
    schedule = cfg["costs"]
    limits = cfg["risk"]
    available = cash_balance(ledger)
    sized = size_position(entry, stop_price, target_price, available, style, schedule, limits)
    if qty > int(sized["qty"]):
        raise PaperError(
            "quantity %s is above the sized maximum %s (cash, max loss, whole shares, no leverage)"
            % (qty, sized["qty"])
        )
    check_new_long(
        ledger["trades"], ist_day(now), entry, stop_price, target_price, qty, style, schedule, limits
    )
    fill = slipped_price(entry, "buy", schedule.get("slippage_bps", 0))
    costs = breakdown("buy", qty, fill, style, schedule)
    spent = inr(fill * qty) + costs["total"]
    if spent > available:
        raise PaperError("cost %s exceeds cash %s; leverage is disabled" % (spent, available))
    trade = {
        "id": int(ledger["next_id"]),
        "symbol": symbol.strip().upper(),
        "exchange": exchange,
        "yahoo_symbol": yahoo_symbol(symbol, exchange),
        "bse_code": bse_code,
        "segment": "EQ",
        "style": style,
        "side": "long",
        "qty": qty,
        "entry_quote": format(entry, "f"),
        "entry_fill": format(fill, "f"),
        "entry_costs": format(costs["total"], "f"),
        "entry_cost_breakdown": as_strings(costs),
        "entry_time": now.isoformat(),
        "stop": format(stop_price, "f"),
        "target": format(target_price, "f"),
        "slippage_bps": schedule.get("slippage_bps", 0),
        "status": "open",
        "exit_quote": None,
        "exit_fill": None,
        "exit_costs": None,
        "exit_time": None,
        "pnl": None,
        "paper": True,
        "order_sent": False,
    }
    ledger["trades"].append(trade)
    ledger["next_id"] = trade["id"] + 1
    return trade


def sell(cfg, ledger, trade_id, quote, now):
    """Close one open long at a caller-supplied quote. This is not a broker order."""
    enforce_paper(cfg)
    assert_paper_ledger(ledger)
    now = ensure_ist(now)
    session = session_on(now)
    if not session.is_continuous_at(now):
        raise PaperError("outside the continuous session %s; paper sell was not recorded" % (
            session.name if session.kind == "closed" else "%s-%s" % (
                session.open.strftime("%H:%M"), session.close.strftime("%H:%M"))))
    trade = _open_trade(ledger, trade_id)
    qty = int(trade["qty"])
    fill = slipped_price(quote, "sell", cfg["costs"].get("slippage_bps", 0))
    costs = breakdown("sell", qty, fill, trade["style"], cfg["costs"])
    basis = inr(trade["entry_fill"]) * qty + inr(trade["entry_costs"])
    proceeds = inr(fill * qty) - costs["total"]
    pnl = proceeds - basis
    slippage_inr = abs(inr(quote) - fill) * qty
    trade["exit_quote"] = format(inr(quote), "f")
    trade["exit_fill"] = format(fill, "f")
    trade["exit_costs"] = format(costs["total"], "f")
    trade["exit_cost_breakdown"] = as_strings(costs)
    trade["exit_time"] = now.isoformat()
    trade["pnl"] = format(pnl, "f")
    trade["slippage_inr"] = format(slippage_inr, "f")
    trade["status"] = "closed"
    trade["order_sent"] = False
    trade["paper"] = True
    return trade


def _open_trade(ledger, trade_id):
    for trade in ledger["trades"]:
        if int(trade["id"]) == int(trade_id):
            if trade["status"] != "open":
                raise PaperError("trade %s is already %s" % (trade_id, trade["status"]))
            if trade.get("side") != "long":
                raise ShortSellingDisabled("only long cash positions can be closed")
            return trade
    raise PaperError("no trade with id %s" % trade_id)


def snapshot(ledger):
    assert_paper_ledger(ledger)
    closed = [trade for trade in ledger["trades"] if trade["status"] == "closed"]
    realized = sum((inr(trade["pnl"]) for trade in closed), inr(0))
    return {
        "paper": True,
        "live_trading": False,
        "order_sent": False,
        "currency": "INR",
        "starting_capital_inr": ledger["starting_capital_inr"],
        "cash": format(cash_balance(ledger), "f"),
        "realized_pnl": format(realized, "f"),
        "open_trades": [trade for trade in ledger["trades"] if trade["status"] == "open"],
        "closed_trades": closed,
    }
