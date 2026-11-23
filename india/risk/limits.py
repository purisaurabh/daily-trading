"""Daily loss and trade-count checks for the Indian paper book.

Getting out of an open long is not blocked by these limits. A new long is.
"""

from decimal import Decimal

from india.market.calendar import ensure_ist
from india.risk.costs import breakdown, inr, slipped_price
from india.risk.sizing import SizingError, loss_at_stop, reward_risk


def ist_day(moment):
    if isinstance(moment, str):
        from datetime import datetime
        moment = datetime.fromisoformat(moment)
    return ensure_ist(moment).date().isoformat()


def realized_loss(trades, day):
    """Sum of closed losing P&L on an IST date. Winners do not refill the budget."""
    total = inr(0)
    for trade in trades:
        if trade.get("status") != "closed":
            continue
        if ist_day(trade["exit_time"]) != day:
            continue
        pnl = inr(trade["pnl"])
        if pnl < 0:
            total += -pnl
    return total


def remaining_loss(trade, schedule):
    """Further loss if an open long hits its stop, using the fill already paid."""
    qty = int(trade["qty"])
    spent = inr(Decimal(str(trade["entry_fill"])) * qty) + inr(trade["entry_costs"])
    sell_fill = slipped_price(trade["stop"], "sell", schedule.get("slippage_bps", 0))
    sell_costs = breakdown("sell", qty, sell_fill, trade["style"], schedule)["total"]
    proceeds = inr(sell_fill * qty) - sell_costs
    loss = spent - proceeds
    return loss if loss > 0 else inr(0)


def open_risk(trades, schedule):
    total = inr(0)
    for trade in trades:
        if trade.get("status") == "open":
            total += remaining_loss(trade, schedule)
    return total


def trades_opened_on(trades, day):
    return sum(1 for trade in trades if ist_day(trade["entry_time"]) == day)


def check_new_long(trades, day, entry, stop, target, qty, style, schedule, limits):
    """Raise SizingError when this new long breaks a limit. Returns a breakdown dict."""
    ratio = reward_risk(entry, stop, target)
    minimum = Decimal(str(limits.get("min_reward_risk", 1)))
    if ratio < minimum:
        raise SizingError("reward:risk %s is below the minimum %s" % (ratio, minimum))
    new_loss = loss_at_stop(entry, stop, qty, style, schedule)
    per_trade = inr(limits["max_loss_per_trade_inr"])
    if new_loss > per_trade:
        raise SizingError("loss at the stop is %s, above the %s per-trade cap" % (new_loss, per_trade))
    opened = trades_opened_on(trades, day)
    cap = int(limits["max_trades_per_day"])
    if opened >= cap:
        raise SizingError("already opened %s trades on %s; the daily cap is %s" % (opened, day, cap))
    used = realized_loss(trades, day) + open_risk(trades, schedule)
    daily_cap = inr(limits["max_daily_loss_inr"])
    if used >= daily_cap:
        raise SizingError("realized and open risk %s has reached the daily loss limit %s" % (used, daily_cap))
    if used + new_loss > daily_cap:
        raise SizingError(
            "this trade's %s risk plus %s already at risk exceeds the daily loss limit %s"
            % (new_loss, used, daily_cap)
        )
    return {
        "reward_risk": format(ratio, "f"),
        "new_loss": format(new_loss, "f"),
        "risk_already_used": format(used, "f"),
        "trades_opened_today": opened,
    }
