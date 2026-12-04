"""Performance figures for one backtest.

Gross profit and gross loss are sums of price P&L before charges.
Realized net profit uses closed trades only. Open positions stay open.
"""

from decimal import Decimal
from fractions import Fraction

from india.backtesting.corporate_restatement import as_fraction, money_text
from india.risk.costs import inr


def _money(value):
    return format(inr(value), "f")


def _parse_money(value):
    """Parse a stored money field (paisa decimal or rational text) to Decimal via inr."""
    number = as_fraction(value)
    return inr(Decimal(number.numerator) / Decimal(number.denominator))


def _entry_notional(entry_fill, qty):
    number = as_fraction(entry_fill) * Fraction(int(qty))
    return inr(Decimal(number.numerator) / Decimal(number.denominator))


def _ratio(numerator, denominator):
    if denominator == 0:
        return None
    return format(Decimal(numerator) / Decimal(denominator), "f")


def max_drawdown(equity_points):
    peak = None
    worst = inr(0)
    worst_pct = None
    for point in equity_points:
        equity = inr(point["equity"])
        if peak is None or equity > peak:
            peak = equity
        drop = peak - equity
        if drop > worst:
            worst = drop
            worst_pct = None if peak == 0 else drop / peak
    return worst, worst_pct


def consecutive(trades):
    wins = 0
    losses = 0
    best_wins = 0
    best_losses = 0
    for trade in trades:
        net = _parse_money(trade["net_pnl"])
        if net > 0:
            wins += 1
            losses = 0
            best_wins = max(best_wins, wins)
        elif net < 0:
            losses += 1
            wins = 0
            best_losses = max(best_losses, losses)
    return best_wins, best_losses


def holding_minutes(trade):
    from datetime import datetime
    start = datetime.fromisoformat(trade["entry_time"])
    end = datetime.fromisoformat(trade["exit_time"])
    return (end - start).total_seconds() / 60.0


def summarize(portfolio, equity_curve, mark_prices):
    closed = list(portfolio.closed)
    gross_profit = inr(0)
    gross_loss = inr(0)
    gross_wins = gross_losses = gross_flat = 0
    net_wins = net_losses = net_flat = 0
    net_win_sum = inr(0)
    net_loss_sum = inr(0)
    realized = inr(0)
    slippage = inr(0)
    rr_sum = Decimal("0")
    rr_count = 0
    hold_sum = 0.0
    exposure = inr(0)
    for trade in closed:
        gross = _parse_money(trade["gross_pnl"])
        net = _parse_money(trade["net_pnl"])
        realized += net
        slippage += inr(trade["slippage_inr"])
        exposure += _entry_notional(trade["entry_fill"], trade["qty"])
        rr_sum += Decimal(str(trade["actual_reward_risk"]))
        rr_count += 1
        hold_sum += holding_minutes(trade)
        if gross > 0:
            gross_profit += gross
            gross_wins += 1
        elif gross < 0:
            gross_loss += -gross
            gross_losses += 1
        else:
            gross_flat += 1
        if net > 0:
            net_wins += 1
            net_win_sum += net
        elif net < 0:
            net_losses += 1
            net_loss_sum += -net
        else:
            net_flat += 1
    for position in portfolio.positions.values():
        slippage += inr(position["entry_slippage"])
    open_charges = inr(0)
    unrealized = inr(0)
    open_positions = []
    for symbol, position in sorted(portfolio.positions.items()):
        mark = inr(mark_prices[symbol])
        qty = int(position["qty"])
        price_pnl_exact = (as_fraction(mark) - as_fraction(position["entry_fill"])) * Fraction(qty)
        price_pnl = inr(Decimal(price_pnl_exact.numerator) / Decimal(price_pnl_exact.denominator))
        unrealized += price_pnl
        open_charges += inr(position["entry_costs"])
        exposure += _entry_notional(position["entry_fill"], qty)
        label = "flat"
        if price_pnl_exact > 0:
            label = "unrealized_gain"
        elif price_pnl_exact < 0:
            label = "unrealized_loss"
        open_positions.append({
            "id": position["id"],
            "symbol": symbol,
            "exchange": position["exchange"],
            "status": "open",
            "qty": qty,
            "entry_time": position["entry_time"],
            "entry_quote": money_text(position["entry_quote"]),
            "entry_fill": money_text(position["entry_fill"]),
            "entry_charges": format(position["entry_costs"], "f"),
            "stop": money_text(position["stop"]),
            "target": money_text(position["target"]),
            "mark": format(mark, "f"),
            "unrealized_pnl": money_text(price_pnl_exact),
            "unrealized": label,
            "paper": True,
            "order_sent": False,
        })
    closed_charges = inr(0)
    for trade in closed:
        closed_charges += inr(trade["charges"])
    total_charges = inr(closed_charges + open_charges)
    final_equity = portfolio.cash
    for symbol, position in portfolio.positions.items():
        final_equity += inr(mark_prices[symbol]) * int(position["qty"])
    final_equity = inr(final_equity)
    equity_change = inr(final_equity - portfolio.starting)
    identity = inr(realized + unrealized - open_charges)
    drawdown, drawdown_pct = max_drawdown(equity_curve)
    best_wins, best_losses = consecutive(closed)
    exposed_points = sum(1 for point in equity_curve if point.get("positions_open"))
    total = len(closed)
    gross_pf = None if gross_loss == 0 else gross_profit / gross_loss
    net_pf = None if net_loss_sum == 0 else net_win_sum / net_loss_sum
    metrics = {
        "initial_capital": _money(portfolio.starting),
        "final_capital": _money(final_equity),
        "final_equity": _money(final_equity),
        "cash": _money(portfolio.cash),
        "total_trades": total,
        "gross_winning_trades": gross_wins,
        "gross_losing_trades": gross_losses,
        "gross_breakeven_trades": gross_flat,
        "net_winning_trades": net_wins,
        "net_losing_trades": net_losses,
        "net_breakeven_trades": net_flat,
        "gross_win_rate": None if total == 0 else format(Decimal(gross_wins) / Decimal(total), "f"),
        "net_win_rate": None if total == 0 else format(Decimal(net_wins) / Decimal(total), "f"),
        "gross_profit": _money(gross_profit),
        "gross_loss": _money(gross_loss),
        "total_charges": _money(total_charges),
        "realized_net_profit": _money(realized),
        "realized_pnl": _money(realized),
        "unrealized_pnl": _money(unrealized),
        "open_entry_charges": _money(open_charges),
        "total_equity_change": _money(equity_change),
        "total_slippage": _money(slippage),
        "average_gross_win": None if gross_wins == 0 else _money(gross_profit / gross_wins),
        "average_gross_loss": None if gross_losses == 0 else _money(gross_loss / gross_losses),
        "average_net_win": None if net_wins == 0 else _money(net_win_sum / net_wins),
        "average_net_loss": None if net_losses == 0 else _money(net_loss_sum / net_losses),
        "average_net_pnl": None if total == 0 else _money(realized / total),
        "gross_profit_factor": None if gross_pf is None else format(gross_pf, "f"),
        "gross_profit_factor_reason": None if gross_pf is not None else "undefined_no_losing_trades",
        "net_profit_factor": None if net_pf is None else format(net_pf, "f"),
        "net_profit_factor_reason": None if net_pf is not None else "undefined_no_losing_trades",
        "max_drawdown_inr": _money(drawdown),
        "max_drawdown_pct": None if drawdown_pct is None else format(drawdown_pct, "f"),
        "average_reward_risk": None if rr_count == 0 else format(rr_sum / Decimal(rr_count), "f"),
        "max_consecutive_net_wins": best_wins,
        "max_consecutive_net_losses": best_losses,
        "average_holding_minutes": None if total == 0 else format(Decimal(str(hold_sum / total)), "f"),
        "total_market_exposure": _money(exposure),
        "average_exposure": None if not equity_curve else format(
            Decimal(exposed_points) / Decimal(len(equity_curve)), "f"),
        "identity_difference": _money(equity_change - identity),
    }
    return metrics, open_positions
