"""In-memory long-only book for one backtest.

Each strategy run constructs its own Portfolio. Cash moves by one stored
entry total and, later, one stored exit total.
"""

from fractions import Fraction

from india.backtesting.corporate_restatement import (
    as_fraction,
    exact_pnl_text,
    money_text,
)
from india.risk.costs import as_strings, breakdown, inr, slipped_price
from india.backtesting.execution import RejectedOrder, loss_from_fill, plan_entry


class Portfolio(object):
    def __init__(self, capital, limits, schedule, max_open_positions, max_allocation_pct):
        self.starting = inr(capital)
        self.cash = inr(capital)
        self.limits = limits
        self.schedule = schedule
        self.max_open_positions = int(max_open_positions)
        self.max_allocation_pct = inr(max_allocation_pct)
        self.positions = {}
        self.closed = []
        self.orders = []
        self.next_id = 1
        self.charge_applications = {"buy": 0, "sell": 0}
        self.paper = True
        self.live_trading = False
        self.order_sent = False

    def _order(self, **fields):
        fields["paper"] = True
        fields["order_sent"] = False
        self.orders.append(fields)
        return fields

    def _opened_on(self, day):
        return sum(1 for trade in self.closed if trade["entry_session"] == day) + sum(
            1 for position in self.positions.values() if position["entry_session"] == day
        )

    def _realized_loss_on(self, day):
        total = inr(0)
        for trade in self.closed:
            if trade["exit_session"] != day:
                continue
            net = inr(trade["net_pnl"])
            if net < 0:
                total += -net
        return total

    def _open_risk(self):
        total = inr(0)
        for position in self.positions.values():
            loss, _buy = loss_from_fill(
                position["entry_fill"], position["stop"], position["qty"],
                position["style"], self.schedule,
            )
            total += loss
        return total

    def allocation_cap(self):
        return inr(self.starting * self.max_allocation_pct / inr(100))

    def choose_quantity(self, plan, style):
        fill = plan["fill"]
        stop = plan["stop"]
        risk = plan["actual_risk"]
        if risk <= 0 or fill <= 0:
            return 0, None
        max_loss = inr(self.limits["max_loss_per_trade_inr"])
        raw = int(max_loss / risk)
        cash_cap = int(self.cash / fill)
        alloc_cap = int(self.allocation_cap() / fill)
        qty = min(raw, cash_cap, alloc_cap)
        while qty >= 1:
            loss, buy_costs = loss_from_fill(fill, stop, qty, style, self.schedule)
            spent = inr(fill * qty) + buy_costs
            if loss <= max_loss and spent <= self.cash and spent <= self.allocation_cap():
                return qty, loss
            qty -= 1
        return 0, None

    def try_entry(self, symbol, exchange, style, session_day, when, plan, reason):
        """Size and book one long, or record a rejection. Charges hit cash once."""
        if symbol in self.positions:
            return self._order(
                status="rejected", symbol=symbol, reason="position_already_open",
                session_date=session_day, time=when,
            )
        if len(self.positions) >= self.max_open_positions:
            return self._order(
                status="rejected", symbol=symbol, reason="max_open_positions",
                session_date=session_day, time=when,
            )
        opened = self._opened_on(session_day)
        cap = int(self.limits["max_trades_per_day"])
        if opened >= cap:
            return self._order(
                status="rejected", symbol=symbol, reason="max_trades_per_day",
                session_date=session_day, time=when, trades_opened=opened,
            )
        qty, estimated = self.choose_quantity(plan, style)
        if qty < 1:
            return self._order(
                status="rejected", symbol=symbol, reason="no_whole_share",
                session_date=session_day, time=when, details=plan["details"],
            )
        loss, _buy_costs = loss_from_fill(
            plan["fill"], plan["stop"], qty, style, self.schedule)
        used = self._realized_loss_on(session_day) + self._open_risk()
        daily_cap = inr(self.limits["max_daily_loss_inr"])
        per_trade = inr(self.limits["max_loss_per_trade_inr"])
        if loss > per_trade:
            return self._order(
                status="rejected", symbol=symbol, reason="max_loss_per_trade",
                session_date=session_day, time=when, estimated_loss=format(loss, "f"),
            )
        if used + loss > daily_cap:
            return self._order(
                status="rejected", symbol=symbol, reason="max_daily_loss",
                session_date=session_day, time=when,
                risk_already_used=format(used, "f"), estimated_loss=format(loss, "f"),
            )
        costs = breakdown("buy", qty, plan["fill"], style, self.schedule)
        spent = inr(plan["fill"] * qty) + costs["total"]
        if spent > self.cash:
            return self._order(
                status="rejected", symbol=symbol, reason="insufficient_cash",
                session_date=session_day, time=when,
            )
        self.charge_applications["buy"] += 1
        self.cash = inr(self.cash - spent)
        slippage = abs(plan["quote"] - plan["fill"]) * qty
        position = {
            "id": self.next_id,
            "symbol": symbol,
            "exchange": exchange,
            "style": style,
            "side": "long",
            "qty": qty,
            "entry_quote": plan["quote"],
            "entry_fill": plan["fill"],
            "entry_costs": costs["total"],
            "entry_cost_breakdown": as_strings(costs),
            "entry_time": when,
            "entry_session": session_day,
            "stop": plan["stop"],
            "target": plan["target"],
            "actual_risk": plan["actual_risk"],
            "actual_reward": plan["actual_reward"],
            "actual_reward_risk": plan["actual_reward_risk"],
            "entry_slippage": inr(slippage),
            "reason": reason,
            "status": "open",
            "paper": True,
            "order_sent": False,
        }
        self.next_id += 1
        self.positions[symbol] = position
        self._order(
            status="filled", symbol=symbol, side="buy", reason=reason,
            session_date=session_day, time=when, qty=qty,
            quote=format(plan["quote"], "f"), fill=format(plan["fill"], "f"),
            charges=format(costs["total"], "f"), trade_id=position["id"],
            details=plan["details"],
        )
        return position

    def close_position(self, symbol, quote, when, session_day, reason):
        position = self.positions[symbol]
        qty = int(position["qty"])
        quote = inr(quote)
        fill = slipped_price(quote, "sell", self.schedule.get("slippage_bps", 0))
        costs = breakdown("sell", qty, fill, position["style"], self.schedule)
        self.charge_applications["sell"] += 1
        proceeds = inr(fill * qty) - costs["total"]
        self.cash = inr(self.cash + proceeds)
        entry = position["entry_fill"]
        # Exact gross when entry basis is Fraction (C.3.1); paisa Decimal otherwise.
        if isinstance(entry, Fraction) or isinstance(fill, Fraction):
            gross_exact = (as_fraction(fill) - as_fraction(entry)) * Fraction(qty)
            charges = inr(position["entry_costs"] + costs["total"])
            net_exact = gross_exact - as_fraction(charges)
            gross_text = exact_pnl_text(gross_exact)
            net_text = exact_pnl_text(net_exact)
            rr_text = money_text(position["actual_reward_risk"])
        else:
            gross = inr((fill - entry) * qty)
            charges = inr(position["entry_costs"] + costs["total"])
            net = inr(gross - charges)
            gross_text = format(gross, "f")
            net_text = format(net, "f")
            rr_text = format(position["actual_reward_risk"], "f")
        exit_slippage = inr(abs(quote - fill) * qty)
        trade = {
            "id": position["id"],
            "symbol": symbol,
            "exchange": position["exchange"],
            "style": position["style"],
            "side": "long",
            "status": "closed",
            "qty": qty,
            "entry_quote": money_text(position["entry_quote"]),
            "entry_fill": money_text(position["entry_fill"]),
            "entry_costs": format(position["entry_costs"], "f"),
            "entry_time": position["entry_time"],
            "entry_session": position["entry_session"],
            "exit_quote": format(quote, "f"),
            "exit_fill": format(fill, "f"),
            "exit_costs": format(costs["total"], "f"),
            "exit_cost_breakdown": as_strings(costs),
            "exit_time": when,
            "exit_session": session_day,
            "exit_reason": reason,
            "stop": money_text(position["stop"]),
            "target": money_text(position["target"]),
            "gross_pnl": gross_text,
            "charges": format(charges, "f"),
            "net_pnl": net_text,
            "slippage_inr": format(inr(position["entry_slippage"] + exit_slippage), "f"),
            "actual_reward_risk": rr_text,
            "paper": True,
            "order_sent": False,
        }
        del self.positions[symbol]
        self.closed.append(trade)
        self._order(
            status="filled", symbol=symbol, side="sell", reason=reason,
            session_date=session_day, time=when, qty=qty,
            quote=format(quote, "f"), fill=format(fill, "f"),
            charges=format(costs["total"], "f"), trade_id=trade["id"],
        )
        return trade

    def reject(self, symbol, session_day, when, reason, details=None):
        return self._order(
            status="rejected", symbol=symbol, reason=reason,
            session_date=session_day, time=when, details=details,
        )

    def unfilled(self, symbol, session_day, when, reason, details=None):
        return self._order(
            status="unfilled", symbol=symbol, reason=reason,
            session_date=session_day, time=when, details=details,
            paper=True, order_sent=False,
        )


def entry_from_signal(quote, schedule, signal, minimum_rr):
    try:
        return plan_entry(
            quote, schedule,
            signal["stop_mode"], signal["stop_value"],
            signal["target_mode"], signal["target_value"],
            minimum_rr,
        )
    except RejectedOrder as exc:
        return exc
