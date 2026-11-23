"""Whole-share INR sizing for a long cash position.

Quantity is the largest whole number whose loss at the stop, including
estimated round-trip costs and slippage, fits the per-trade loss and the
cash on hand. There is no leverage and no short side.
"""

from decimal import Decimal

from india.risk.costs import as_strings, breakdown, inr, slipped_price


class SizingError(ValueError):
    pass


def resolve_stop(entry, stop=None, stop_pct=None, stop_points=None):
    choices = [stop is not None, stop_pct is not None, stop_points is not None]
    if sum(1 for chosen in choices if chosen) != 1:
        raise SizingError("set exactly one of stop, stop_pct, stop_points")
    entry = inr(entry)
    if stop is not None:
        price = inr(stop)
    elif stop_points is not None:
        price = inr(entry - inr(stop_points))
    else:
        price = inr(entry * (Decimal("1") - Decimal(str(stop_pct)) / Decimal("100")))
    if price <= 0:
        raise SizingError("stop must be above zero")
    if price >= entry:
        raise SizingError("stop must be below the entry (long only, no short)")
    return price


def resolve_target(entry, stop, target=None, target_rr=None, target_pct=None):
    choices = [target is not None, target_rr is not None, target_pct is not None]
    if sum(1 for chosen in choices if chosen) != 1:
        raise SizingError("set exactly one of target, target_rr, target_pct")
    entry = inr(entry)
    stop = inr(stop)
    risk = entry - stop
    if target is not None:
        price = inr(target)
    elif target_pct is not None:
        price = inr(entry * (Decimal("1") + Decimal(str(target_pct)) / Decimal("100")))
    else:
        price = inr(entry + (risk * Decimal(str(target_rr))))
    if price <= entry:
        raise SizingError("target must be above the entry")
    return price


def reward_risk(entry, stop, target):
    entry, stop, target = inr(entry), inr(stop), inr(target)
    risk = entry - stop
    if risk <= 0:
        raise SizingError("stop must be below the entry")
    return (target - entry) / risk


def loss_at_stop(entry, stop, qty, style, schedule):
    """Estimated INR loss if the stop fills, after slippage and both sides' costs."""
    bps = schedule.get("slippage_bps", 0)
    buy_fill = slipped_price(entry, "buy", bps)
    sell_fill = slipped_price(stop, "sell", bps)
    buy_costs = breakdown("buy", qty, buy_fill, style, schedule)["total"]
    sell_costs = breakdown("sell", qty, sell_fill, style, schedule)["total"]
    basis = inr(buy_fill * qty) + buy_costs
    proceeds = inr(sell_fill * qty) - sell_costs
    loss = basis - proceeds
    return loss if loss > 0 else inr(0)


def size_position(entry, stop, target, cash, style, schedule, limits):
    """Return a sizing decision. `limits` supplies max_loss_per_trade_inr and min_reward_risk."""
    entry = inr(entry)
    stop = inr(stop)
    target = inr(target)
    cash = inr(cash)
    if stop >= entry:
        raise SizingError("stop must be below the entry")
    if target <= entry:
        raise SizingError("target must be above the entry")
    ratio = reward_risk(entry, stop, target)
    minimum = Decimal(str(limits.get("min_reward_risk", 1)))
    if ratio < minimum:
        raise SizingError("reward:risk %s is below the minimum %s" % (ratio, minimum))
    max_loss = inr(limits["max_loss_per_trade_inr"])
    bps = schedule.get("slippage_bps", 0)
    buy_fill = slipped_price(entry, "buy", bps)
    if buy_fill <= 0:
        raise SizingError("entry fill must be positive")
    # Cash cap, ignoring costs first. The loop then checks costs.
    raw = int(max_loss / (entry - stop))
    cash_cap = int(cash / buy_fill)
    qty = min(raw, cash_cap)
    chosen = None
    while qty >= 1:
        trade_loss = loss_at_stop(entry, stop, qty, style, schedule)
        buy_costs = breakdown("buy", qty, buy_fill, style, schedule)["total"]
        spent = inr(buy_fill * qty) + buy_costs
        if trade_loss <= max_loss and spent <= cash:
            chosen = qty
            break
        qty -= 1
    if chosen is None:
        raise SizingError("no whole share fits the cash and the max loss (no leverage)")
    trade_loss = loss_at_stop(entry, stop, chosen, style, schedule)
    buy_fill = slipped_price(entry, "buy", bps)
    return {
        "qty": chosen,
        "entry": format(entry, "f"),
        "stop": format(stop, "f"),
        "target": format(target, "f"),
        "reward_risk": format(ratio, "f"),
        "estimated_loss_at_stop": format(trade_loss, "f"),
        "buy_fill": format(buy_fill, "f"),
        "buy_costs": as_strings(breakdown("buy", chosen, buy_fill, style, schedule)),
        "whole_shares": True,
        "leverage": False,
        "side": "long",
    }


def _main(argv):
    import argparse
    import json
    from india.config import LiveTradingDisabled, load_config
    parser = argparse.ArgumentParser(description="Size a long INR cash position. Nothing is sent.")
    parser.add_argument("--entry", required=True)
    parser.add_argument("--stop")
    parser.add_argument("--stop-pct")
    parser.add_argument("--stop-points")
    parser.add_argument("--target")
    parser.add_argument("--target-rr")
    parser.add_argument("--target-pct")
    parser.add_argument("--cash")
    parser.add_argument("--style", choices=["intraday", "swing"], default="intraday")
    args = parser.parse_args(argv)
    cfg = load_config()
    try:
        entry = inr(args.entry)
        stop = resolve_stop(entry, args.stop, args.stop_pct, args.stop_points)
        target = resolve_target(entry, stop, args.target, args.target_rr, args.target_pct)
        cash = inr(args.cash if args.cash is not None else cfg["starting_capital_inr"])
        decision = size_position(entry, stop, target, cash, args.style, cfg["costs"], cfg["risk"])
    except (SizingError, LiveTradingDisabled) as exc:
        print(json.dumps({"ok": False, "order_sent": False, "error": str(exc)}))
        return 2
    print(json.dumps({"ok": True, "order_sent": False, "sizing": decision}, indent=2))
    return 0


def main(argv=None):
    return _main(argv)


if __name__ == "__main__":
    raise SystemExit(main())
