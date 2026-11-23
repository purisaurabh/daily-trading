"""Bar-by-bar simulation. One portfolio per call. No broker and no paper ledger."""

import datetime as dt

from india.backtesting.assumptions import ASSUMPTIONS, DISCLAIMER
from india.backtesting.data import INTERVAL_SECONDS
from india.backtesting.execution import RejectedOrder, exit_on_bar, market_exit_quote
from india.backtesting.metrics import summarize
from india.backtesting.portfolio import entry_from_signal
from india.market.calendar import IST, session_on
from india.risk.costs import inr


def bar_session(bar):
    return session_on(bar.ts.astimezone(IST).date())


def bar_close_time(bar, interval, session):
    if interval == "1d":
        return dt.datetime.combine(session.date, session.close, IST)
    end = bar.ts + dt.timedelta(seconds=INTERVAL_SECONDS[interval])
    close = dt.datetime.combine(session.date, session.close, IST)
    return close if end > close else end


def execution_clock(bar, interval, session):
    """When an order at this candle's open could be placed.

    Daily Yahoo stamps are 05:30 IST. The open price belongs to the session
    open, and that clock is what gets recorded. The price still comes from
    the candle.
    """
    if interval == "1d":
        return dt.datetime.combine(session.date, session.open, IST)
    return bar.ts


def _in_window(bar, start, end):
    day = bar.ts.astimezone(IST).date()
    return start <= day <= end


def _entry_block(bar, next_bar, session, interval, style, start, end):
    if not _in_window(bar, start, end):
        return "outside_window"
    if session.kind == "closed":
        return "session_closed"
    if next_bar is None:
        return "no_next_candle"
    if style == "intraday" and next_bar.ts.astimezone(IST).date() != session.date:
        return "no_next_candle"
    if style == "intraday":
        cutoff = dt.datetime.combine(session.date, session.no_new_entry, IST)
        if bar_close_time(bar, interval, session) >= cutoff:
            return "entry_cutoff"
        if next_bar.ts.astimezone(IST).timetz().replace(tzinfo=None) >= session.no_new_entry:
            return "entry_cutoff"
    return None


def _square_off(bar, next_bar, session, interval):
    if interval == "1d" or session.kind == "closed" or session.flat_by is None:
        return None
    flat_at = dt.datetime.combine(session.date, session.flat_by, IST)
    close_at = dt.datetime.combine(session.date, session.close, IST)
    same_day = (
        next_bar is not None
        and next_bar.ts.astimezone(IST).date() == session.date
        and next_bar.ts < close_at
    )
    if same_day:
        nxt = next_bar.ts.astimezone(IST).timetz().replace(tzinfo=None)
        if session.flat_by <= nxt < session.close and bar_close_time(bar, interval, session) <= flat_at:
            return "schedule"
        return None
    return "unfilled"


def _visible_range_bars(frame, interval, decision_time, config):
    finer = config.get("opening_range_interval")
    if not finer or interval not in ("30m", "60m"):
        return []
    step = dt.timedelta(seconds=INTERVAL_SECONDS[finer])
    return [bar for bar in frame.opening_range_bars if bar.ts + step <= decision_time]


class Frame(object):
    def __init__(self, symbol, exchange, bars, opening_range_bars=None):
        self.symbol = symbol
        self.exchange = exchange
        self.bars = list(bars)
        self.opening_range_bars = list(opening_range_bars or [])


def run_simulation(frames, strategy, config, portfolio, interval, style, start, end, quality, allow_incomplete):
    """Walk completed candles. `frames` map symbol -> Frame."""
    config = dict(config)
    config["_candle_interval"] = interval
    start_day = start
    end_day = end
    pending = {}
    last_close = {}
    equity_curve = []
    execution_incomplete = False
    warmup = strategy.warmup_bars(config)
    minimum_rr = portfolio.limits.get("min_reward_risk", 1)
    events = []
    for symbol, frame in frames.items():
        for index, bar in enumerate(frame.bars):
            events.append((bar.ts, symbol, index))
    events.sort(key=lambda item: (item[0], item[1]))
    seen_ts = None

    def flush(ts):
        if ts is None or not (start_day <= ts.astimezone(IST).date() <= end_day):
            return
        equity = portfolio.cash
        for sym, position in portfolio.positions.items():
            equity += inr(last_close[sym]) * int(position["qty"])
        equity_curve.append({
            "timestamp": ts.astimezone(IST).isoformat(),
            "equity": format(inr(equity), "f"),
            "cash": format(portfolio.cash, "f"),
            "positions_open": len(portfolio.positions),
        })

    for ts, symbol, index in events:
        if seen_ts is not None and ts != seen_ts:
            flush(seen_ts)
        seen_ts = ts
        frame = frames[symbol]
        bar = frame.bars[index]
        session = bar_session(bar)
        last_close[symbol] = bar.close
        nxt = frame.bars[index + 1] if index + 1 < len(frame.bars) else None
        plan = pending.get(symbol)
        entered = False
        if plan is not None and plan["execute_ts"] == bar.ts:
            if plan["action"] == "enter_long" and _in_window(frame.bars[plan["signal_index"]], start_day, end_day):
                entered = _fill_entry(portfolio, frame, bar, session, interval, style, plan, minimum_rr)
            elif plan["action"] == "exit" and symbol in portfolio.positions:
                quote, why = market_exit_quote(bar, portfolio.positions[symbol]["stop"], portfolio.positions[symbol]["target"], plan["reason"])
                portfolio.close_position(
                    symbol, quote, execution_clock(bar, interval, session).isoformat(),
                    session.date.isoformat(), why,
                )
            pending.pop(symbol, None)
        if symbol in portfolio.positions and not entered:
            quote, why = exit_on_bar(bar, portfolio.positions[symbol]["stop"], portfolio.positions[symbol]["target"])
            if quote is not None:
                when = execution_clock(bar, interval, session) if why in (
                    "stop_gap", "target_gap", "stop_and_target_same_bar_stop_first") and inr(bar.open) <= inr(portfolio.positions[symbol]["stop"]) else bar_close_time(bar, interval, session)
                if why == "target_gap":
                    when = execution_clock(bar, interval, session)
                portfolio.close_position(symbol, quote, when.isoformat(), session.date.isoformat(), why)
        if _in_window(bar, start_day, end_day) and session.kind != "closed":
            prefix = list(frame.bars[:index + 1])
            decision = bar_close_time(bar, interval, session)
            ctx = {
                "symbol": symbol,
                "strategy": strategy,
                "index": index,
                "bars": prefix,
                "interval": interval,
                "style": style,
                "session": session,
                "position_open": symbol in portfolio.positions,
                "config": config,
                "opening_range_bars": _visible_range_bars(frame, interval, decision, config),
            }
            signals = strategy.on_bar(ctx)
            for signal in signals:
                _schedule_signal(
                    portfolio, pending, frame, bar, nxt, session, interval, style,
                    start_day, end_day, signal, index, warmup,
                )
            _apply_max_hold(
                portfolio, pending, symbol, session, nxt, config, style, index,
            )
            if style == "intraday" and symbol in portfolio.positions and not (
                pending.get(symbol) and pending[symbol]["action"] == "exit"
            ):
                decision_flat = _square_off(bar, nxt, session, interval)
                if decision_flat == "schedule":
                    pending[symbol] = {
                        "action": "exit",
                        "reason": "square_off",
                        "execute_ts": nxt.ts,
                        "signal_index": index,
                    }
                elif decision_flat == "unfilled":
                    portfolio.unfilled(
                        symbol, session.date.isoformat(),
                        bar_close_time(bar, interval, session).isoformat(),
                        "square_off_unfilled",
                    )
                    execution_incomplete = True
    flush(seen_ts)
    for symbol, plan in list(pending.items()):
        portfolio.unfilled(
            symbol, plan["execute_ts"].astimezone(IST).date().isoformat(),
            plan["execute_ts"].astimezone(IST).isoformat(),
            "no_next_candle" if plan["action"] == "enter_long" else plan["reason"],
        )
        if plan["reason"] == "square_off":
            execution_incomplete = True
    mark_prices = {}
    for symbol, position in portfolio.positions.items():
        mark_prices[symbol] = last_close[symbol]
    metrics, open_positions = summarize(portfolio, equity_curve, mark_prices)
    data_complete = bool(quality.get("complete", True))
    complete = data_complete and not execution_incomplete
    return {
        "paper": True,
        "live_trading": False,
        "order_sent": False,
        "complete": complete,
        "execution_incomplete": execution_incomplete,
        "strategy": strategy.name,
        "interval": interval,
        "style": style,
        "start": start_day.isoformat(),
        "end": end_day.isoformat(),
        "metrics": metrics,
        "trades": portfolio.closed,
        "open_positions": open_positions,
        "orders": portfolio.orders,
        "equity_curve": equity_curve,
        "data_quality": quality,
        "assumptions": list(ASSUMPTIONS),
        "disclaimer": DISCLAIMER,
        "charge_applications": dict(portfolio.charge_applications),
        "currency": "INR",
    }


def _fill_entry(portfolio, frame, bar, session, interval, style, plan, minimum_rr):
    """Book the entry. Return True when the position is still open after this candle."""
    planned = entry_from_signal(bar.open, portfolio.schedule, plan["signal"], minimum_rr)
    when = execution_clock(bar, interval, session).isoformat()
    day = session.date.isoformat()
    if isinstance(planned, RejectedOrder):
        portfolio.reject(frame.symbol, day, when, planned.reason, planned.details)
        return False
    result = portfolio.try_entry(
        frame.symbol, frame.exchange, style, day, when, planned, plan["signal"].get("reason", "enter_long"),
    )
    if result.get("status") != "open":
        return False
    quote, why = exit_on_bar(bar, result["stop"], result["target"])
    if quote is None:
        return True
    if why in ("stop_gap", "target_gap", "stop_and_target_same_bar_stop_first") and (
        inr(bar.open) <= inr(result["stop"]) or why == "target_gap"
    ):
        exit_when = when
    else:
        exit_when = bar_close_time(bar, interval, session).isoformat()
    portfolio.close_position(frame.symbol, quote, exit_when, day, why)
    return False


def _schedule_signal(portfolio, pending, frame, bar, nxt, session, interval, style,
                     start, end, signal, index, warmup):
    symbol = frame.symbol
    day = session.date.isoformat()
    when = bar_close_time(bar, interval, session).isoformat()
    if signal.get("action") == "exit":
        if symbol not in portfolio.positions:
            return
        if nxt is None:
            portfolio.unfilled(symbol, day, when, "no_next_candle")
            return
        pending[symbol] = {
            "action": "exit",
            "reason": signal.get("reason", "exit"),
            "execute_ts": nxt.ts,
            "signal_index": index,
        }
        return
    if signal.get("action") != "enter_long":
        return
    if index + 1 < warmup:
        return
    if symbol in portfolio.positions:
        portfolio.reject(symbol, day, when, "position_already_open")
        return
    block = _entry_block(bar, nxt, session, interval, style, start, end)
    if block == "outside_window":
        return
    if block in ("no_next_candle",):
        portfolio.unfilled(symbol, day, when, block, signal)
        return
    if block:
        portfolio.reject(symbol, day, when, block, signal)
        return
    pending[symbol] = {
        "action": "enter_long",
        "reason": signal.get("reason", "enter_long"),
        "signal": signal,
        "execute_ts": nxt.ts,
        "signal_index": index,
    }


def _apply_max_hold(portfolio, pending, symbol, session, nxt, config, style, index):
    hold = config.get("max_hold_sessions")
    if style != "swing" or not hold or symbol not in portfolio.positions:
        return
    if pending.get(symbol) and pending[symbol]["action"] == "exit":
        return
    entry_day = dt.date.fromisoformat(portfolio.positions[symbol]["entry_session"])
    count = 0
    day = entry_day
    while day <= session.date:
        if session_on(day).kind != "closed":
            count += 1
        day += dt.timedelta(days=1)
    if count < int(hold):
        return
    if nxt is None:
        portfolio.unfilled(
            symbol, session.date.isoformat(),
            dt.datetime.combine(session.date, session.close, IST).isoformat(),
            "max_hold_unfilled",
        )
        return
    pending[symbol] = {
        "action": "exit",
        "reason": "max_hold",
        "execute_ts": nxt.ts,
        "signal_index": index,
    }


def simulation_allowed(quality, allow_incomplete):
    return bool(quality.get("complete")) or bool(allow_incomplete)
