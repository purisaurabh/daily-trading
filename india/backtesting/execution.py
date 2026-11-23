"""Fill rules for the backtester.

Stops and targets are judged against the slippage-adjusted buy fill.
Buy slippage is applied once, when the quote becomes that fill.
Charges are computed by the caller once per booked fill.
"""

from decimal import Decimal

from india.risk.costs import PAISE, breakdown, inr, slipped_price


class RejectedOrder(ValueError):
    def __init__(self, reason, details):
        super(RejectedOrder, self).__init__(reason)
        self.reason = reason
        self.details = details


def _decimal(value):
    return Decimal(str(value))


def resolve_stop_from_fill(fill, mode, value):
    fill = inr(fill)
    if mode == "pct":
        return inr(fill * (Decimal("1") - _decimal(value) / Decimal("100")))
    if mode == "points":
        return inr(fill - inr(value))
    if mode in ("price", "range_low", "range_mid"):
        return inr(value)
    raise RejectedOrder("unknown_stop_mode", {"stop_mode": mode})


def resolve_target_from_fill(fill, stop, mode, value):
    fill = inr(fill)
    stop = inr(stop)
    risk = fill - stop
    if mode == "rr":
        target = inr(fill + risk * _decimal(value))
        guard = 0
        while risk > 0 and (target - fill) / risk < _decimal(value) and guard < 5:
            target = inr(target + PAISE)
            guard += 1
        return target
    if mode == "pct":
        return inr(fill * (Decimal("1") + _decimal(value) / Decimal("100")))
    if mode == "price":
        return inr(value)
    raise RejectedOrder("unknown_target_mode", {"target_mode": mode})


def actual_reward_risk(fill, stop, target):
    fill, stop, target = inr(fill), inr(stop), inr(target)
    risk = fill - stop
    if risk <= 0:
        return None, risk, inr(0)
    reward = target - fill
    return reward / risk, risk, reward


def plan_entry(quote, schedule, stop_mode, stop_value, target_mode, target_value, minimum_rr):
    """Accept or reject an entry against the slipped fill. No charge is booked here."""
    bps = schedule.get("slippage_bps", 0)
    quote = inr(quote)
    fill = slipped_price(quote, "buy", bps)
    details = {
        "quote": format(quote, "f"),
        "fill": format(fill, "f"),
        "slippage_bps": bps,
        "stop_mode": stop_mode,
        "target_mode": target_mode,
    }
    try:
        stop = resolve_stop_from_fill(fill, stop_mode, stop_value)
        target = resolve_target_from_fill(fill, stop, target_mode, target_value)
    except RejectedOrder:
        raise
    details.update({
        "stop": format(stop, "f"),
        "target": format(target, "f"),
    })
    if stop <= 0:
        details["reason"] = "stop_not_positive"
        raise RejectedOrder("stop_not_positive", details)
    if stop >= fill:
        details["reason"] = "stop_not_below_fill"
        raise RejectedOrder("stop_not_below_fill", details)
    if target <= fill:
        details["reason"] = "target_not_above_fill"
        raise RejectedOrder("target_not_above_fill", details)
    ratio, risk, reward = actual_reward_risk(fill, stop, target)
    details.update({
        "actual_risk": format(risk, "f"),
        "actual_reward": format(reward, "f"),
        "actual_reward_risk": None if ratio is None else format(ratio, "f"),
        "minimum_reward_risk": str(minimum_rr),
    })
    if ratio is None or ratio < _decimal(minimum_rr):
        details["reason"] = "reward_risk_below_minimum_on_fill"
        raise RejectedOrder("reward_risk_below_minimum_on_fill", details)
    details["reason"] = "accepted"
    return {
        "quote": quote,
        "fill": fill,
        "stop": stop,
        "target": target,
        "actual_risk": risk,
        "actual_reward": reward,
        "actual_reward_risk": ratio,
        "slippage_bps": bps,
        "details": details,
    }


def loss_from_fill(fill, stop, qty, style, schedule):
    """Loss if the stop fills. The buy price is the fill already in hand."""
    bps = schedule.get("slippage_bps", 0)
    sell_fill = slipped_price(stop, "sell", bps)
    buy_costs = breakdown("buy", qty, fill, style, schedule)["total"]
    sell_costs = breakdown("sell", qty, sell_fill, style, schedule)["total"]
    basis = inr(fill * qty) + buy_costs
    proceeds = inr(sell_fill * qty) - sell_costs
    loss = basis - proceeds
    return loss if loss > 0 else inr(0), buy_costs


def exit_on_bar(bar, stop, target):
    """Price touched inside one candle. The stop wins when both are touched."""
    open_ = inr(bar.open)
    high = inr(bar.high)
    low = inr(bar.low)
    stop = inr(stop)
    target = inr(target)
    stop_at_open = open_ <= stop
    target_at_open = open_ >= target
    stop_touch = low <= stop
    target_touch = high >= target
    if stop_at_open and target_at_open:
        return open_, "stop_and_target_same_bar_stop_first"
    if stop_at_open:
        return open_, "stop_gap"
    if target_at_open:
        return target, "target_gap"
    if stop_touch and target_touch:
        return stop, "stop_and_target_same_bar_stop_first"
    if stop_touch:
        return stop, "stop"
    if target_touch:
        return target, "target"
    return None, None


def market_exit_quote(bar, stop, target, reason):
    """An exit scheduled for this candle's open. A gap through the stop still stops."""
    open_ = inr(bar.open)
    stop = inr(stop)
    target = inr(target)
    if open_ <= stop and open_ >= target:
        return open_, "stop_and_target_same_bar_stop_first"
    if open_ <= stop:
        return open_, "stop_gap"
    if open_ >= target:
        return target, "target_gap"
    return open_, reason
