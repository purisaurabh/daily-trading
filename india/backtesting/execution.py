"""Fill rules for the backtester.

Stops and targets are judged against the slippage-adjusted buy fill.
Buy slippage is applied once, when the quote becomes that fill.
Charges are computed by the caller once per booked fill.
"""

from decimal import Decimal

from india.backtesting.corporate_restatement import (
    execution_level_quote,
    market_fraction,
)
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
        # Absolute levels from a restated pending signal may still be Fraction;
        # settle to paisa when the entry fill is planned.
        return execution_level_quote(value)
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
        return execution_level_quote(value)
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
    # Open-risk estimates settle Fraction bases to paisa for charge math only.
    fill_px = execution_level_quote(fill) if not isinstance(fill, Decimal) else inr(fill)
    stop_px = execution_level_quote(stop)
    sell_fill = slipped_price(stop_px, "sell", bps)
    buy_costs = breakdown("buy", qty, fill_px, style, schedule)["total"]
    sell_costs = breakdown("sell", qty, sell_fill, style, schedule)["total"]
    basis = inr(fill_px * qty) + buy_costs
    proceeds = inr(sell_fill * qty) - sell_costs
    loss = basis - proceeds
    return loss if loss > 0 else inr(0), buy_costs


def exit_on_bar(bar, stop, target):
    """Price touched inside one candle. The stop wins when both are touched.

    Comparisons use exact Fraction values (raw OHLC -> Fraction; restated levels
    stay Fraction). Returned quotes are paisa execution prices for settlement.
    """
    open_f = market_fraction(bar.open)
    high_f = market_fraction(bar.high)
    low_f = market_fraction(bar.low)
    stop_f = market_fraction(stop)
    target_f = market_fraction(target)
    open_quote = inr(bar.open)
    stop_quote = execution_level_quote(stop)
    target_quote = execution_level_quote(target)
    stop_at_open = open_f <= stop_f
    target_at_open = open_f >= target_f
    stop_touch = low_f <= stop_f
    target_touch = high_f >= target_f
    if stop_at_open and target_at_open:
        return open_quote, "stop_and_target_same_bar_stop_first"
    if stop_at_open:
        return open_quote, "stop_gap"
    if target_at_open:
        return target_quote, "target_gap"
    if stop_touch and target_touch:
        return stop_quote, "stop_and_target_same_bar_stop_first"
    if stop_touch:
        return stop_quote, "stop"
    if target_touch:
        return target_quote, "target"
    return None, None


def market_exit_quote(bar, stop, target, reason):
    """An exit scheduled for this candle's open. A gap through the stop still stops."""
    open_f = market_fraction(bar.open)
    stop_f = market_fraction(stop)
    target_f = market_fraction(target)
    open_quote = inr(bar.open)
    target_quote = execution_level_quote(target)
    if open_f <= stop_f and open_f >= target_f:
        return open_quote, "stop_and_target_same_bar_stop_first"
    if open_f <= stop_f:
        return open_quote, "stop_gap"
    if open_f >= target_f:
        return target_quote, "target_gap"
    return open_quote, reason
