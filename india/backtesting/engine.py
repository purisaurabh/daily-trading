"""Bar-by-bar simulation. One portfolio per call. No broker and no paper ledger."""

import datetime as dt

from india.backtesting.adjusted_lookback import ADJUSTED_VIEW_UNAVAILABLE
from india.backtesting.assumptions import ASSUMPTIONS, DISCLAIMER
from india.backtesting.corporate_restatement import market_fraction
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
    def __init__(self, symbol, exchange, bars, opening_range_bars=None, security_id=None, book_key=None,
                 listing_by_session=None):
        self.symbol = symbol
        self.exchange = exchange
        self.bars = list(bars)
        self.opening_range_bars = list(opening_range_bars or [])
        self.security_id = security_id
        self.book_key = book_key or security_id or symbol
        self.listing_by_session = dict(listing_by_session or {})

    def published_on(self, session_date):
        """Published ticker for a session, falling back to the frame display listing."""
        day = session_date.isoformat() if hasattr(session_date, "isoformat") else str(session_date)
        listing = self.listing_by_session.get(day) or {}
        return (
            listing.get("symbol") or self.symbol,
            listing.get("exchange") or self.exchange,
        )


def _book_key(frame):
    return frame.book_key


def _member_on_session(frame, session_date, membership_by_session):
    """True when no PIT gate is active, or the frame's security is a member that day."""
    if membership_by_session is None:
        return True
    day = session_date.isoformat() if hasattr(session_date, "isoformat") else str(session_date)
    members = membership_by_session.get(day) or {}
    security_id = frame.security_id or frame.book_key
    return security_id in members


def run_simulation(frames, strategy, config, portfolio, interval, style, start, end, quality,
                   allow_incomplete, membership_by_session=None, adjusted_lookback=None):
    """Walk completed candles. `frames` map book_key -> Frame.

    When adjusted_lookback is set (C.2 store-backed PIT), strategy prefixes use
    Stage 4 rolling adjusted history while fills, stops, targets, and marks use
    the raw bars on the Frame.
    """
    config = dict(config)
    config["_candle_interval"] = interval
    start_day = start
    end_day = end
    pending = {}
    last_close = {}
    equity_curve = []
    execution_incomplete = False
    position_basis_incomplete = False
    adjusted_view_incomplete = False
    corporate_action_incomplete = False
    simulation_halted = False
    warmup = strategy.warmup_bars(config)
    minimum_rr = portfolio.limits.get("min_reward_risk", 1)
    events = []
    for key, frame in frames.items():
        for index, bar in enumerate(frame.bars):
            events.append((bar.ts, key, index))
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

    # Process by timestamp so C.3.1 restatement is plan->validate->apply across books.
    idx = 0
    while idx < len(events):
        if simulation_halted:
            break
        ts = events[idx][0]
        group = []
        while idx < len(events) and events[idx][0] == ts:
            group.append(events[idx])
            idx += 1
        if seen_ts is not None and ts != seen_ts:
            flush(seen_ts)
        seen_ts = ts

        # Phase 1: mark closes, correction rebase, late-visibility freezes.
        work = []
        for _ts, key, index in group:
            frame = frames[key]
            book = _book_key(frame)
            bar = frame.bars[index]
            session = bar_session(bar)
            last_close[book] = bar.close
            nxt = frame.bars[index + 1] if index + 1 < len(frame.bars) else None
            decision = bar_close_time(bar, interval, session)
            frozen = bool(
                adjusted_lookback is not None and book in adjusted_lookback.frozen_books
            )
            entry_session = None
            if book in portfolio.positions:
                entry_session = portfolio.positions[book].get("entry_session")
            pending_signal_session = None
            plan_peek = pending.get(book)
            if plan_peek is not None:
                signal_index = plan_peek.get("signal_index")
                if signal_index is not None and 0 <= signal_index < len(frame.bars):
                    pending_signal_session = (
                        frame.bars[signal_index].ts.astimezone(IST).date().isoformat()
                    )
            if adjusted_lookback is not None and not frozen and _in_window(bar, start_day, end_day):
                rebase = adjusted_lookback.check_correction_rebase(
                    frame, session.date, decision,
                )
                if rebase is not None:
                    corporate_action_incomplete = True
                    simulation_halted = True
                    break
                conflict = adjusted_lookback.check_position_basis(
                    frame, session.date, decision,
                    has_position=book in portfolio.positions,
                    has_pending=book in pending,
                    entry_session=entry_session,
                    pending_signal_session=pending_signal_session,
                )
                if conflict is not None:
                    frozen = True
                    position_basis_incomplete = True
                    pending.pop(book, None)
            work.append({
                "frame": frame,
                "book": book,
                "bar": bar,
                "session": session,
                "nxt": nxt,
                "decision": decision,
                "index": index,
                "frozen": frozen,
                "entry_session": entry_session,
                "pending_signal_session": pending_signal_session,
            })
        if simulation_halted:
            break

        # Phase 2: timestamp-wide corporate-action restatement (C.3.1).
        if adjusted_lookback is not None:
            restatement_contexts = []
            for item in work:
                if item["frozen"]:
                    continue
                if not _in_window(item["bar"], start_day, end_day):
                    continue
                restatement_contexts.append({
                    "frame": item["frame"],
                    "session_date": item["session"].date,
                    "decision_ts": item["decision"],
                    "entry_session": item["entry_session"],
                    "pending_signal_session": item["pending_signal_session"],
                })
            if restatement_contexts:
                outcome = adjusted_lookback.restate_at_timestamp(
                    restatement_contexts, portfolio, pending,
                )
                if outcome.get("action") == "fractional_stop":
                    corporate_action_incomplete = True
                    simulation_halted = True
                    break
                if outcome.get("action") == "identity_stop":
                    corporate_action_incomplete = True
                    simulation_halted = True
                    break
                if outcome.get("action") == "pending_invalidated":
                    corporate_action_incomplete = True

        if simulation_halted:
            break

        # Phase 3: blocked-view freeze, fills, stops/targets, strategy.
        for item in work:
            frame = item["frame"]
            book = item["book"]
            bar = item["bar"]
            session = item["session"]
            nxt = item["nxt"]
            decision = item["decision"]
            index = item["index"]
            frozen = item["frozen"] or bool(
                adjusted_lookback is not None and book in adjusted_lookback.frozen_books
            )
            if adjusted_lookback is not None and not frozen and _in_window(bar, start_day, end_day):
                # C.3.1.1: validate adjusted prefix alignment before fills/stops/strategy.
                blocked_entry = adjusted_lookback.freeze_if_blocked_view(
                    frame, session.date, decision,
                    raw_prefix=list(frame.bars[:index + 1]),
                )
                if blocked_entry is not None:
                    frozen = True
                    adjusted_view_incomplete = True
                    pending.pop(book, None)
            plan = pending.get(book)
            entered = False
            if not frozen and plan is not None and plan["execute_ts"] == bar.ts:
                if plan["action"] == "enter_long" and _in_window(
                    frame.bars[plan["signal_index"]], start_day, end_day
                ):
                    if not _member_on_session(frame, session.date, membership_by_session):
                        portfolio.reject(
                            book, session.date.isoformat(),
                            execution_clock(bar, interval, session).isoformat(),
                            "not_index_member",
                        )
                    else:
                        entered = _fill_entry(
                            portfolio, frame, bar, session, interval, style, plan, minimum_rr,
                        )
                elif plan["action"] == "exit" and book in portfolio.positions:
                    quote, why = market_exit_quote(
                        bar,
                        portfolio.positions[book]["stop"],
                        portfolio.positions[book]["target"],
                        plan["reason"],
                    )
                    portfolio.close_position(
                        book, quote, execution_clock(bar, interval, session).isoformat(),
                        session.date.isoformat(), why,
                    )
                pending.pop(book, None)
            if not frozen and book in portfolio.positions and not entered:
                quote, why = exit_on_bar(
                    bar,
                    portfolio.positions[book]["stop"],
                    portfolio.positions[book]["target"],
                )
                if quote is not None:
                    stop_gap = why in (
                        "stop_gap", "target_gap", "stop_and_target_same_bar_stop_first",
                    ) and market_fraction(bar.open) <= market_fraction(
                        portfolio.positions[book]["stop"]
                    )
                    when = (
                        execution_clock(bar, interval, session)
                        if stop_gap else bar_close_time(bar, interval, session)
                    )
                    if why == "target_gap":
                        when = execution_clock(bar, interval, session)
                    portfolio.close_position(
                        book, quote, when.isoformat(), session.date.isoformat(), why,
                    )
            if not frozen and _in_window(bar, start_day, end_day) and session.kind != "closed":
                prefix = list(frame.bars[:index + 1])
                strategy_bars = prefix
                price_basis = "raw"
                run_strategy = True
                if adjusted_lookback is not None:
                    strategy_bars, entry = adjusted_lookback.strategy_prefix(
                        frame, prefix, session.date, decision,
                    )
                    if strategy_bars is None:
                        adjusted_view_incomplete = True
                        frozen = True
                        detail = (entry or {}).get("alignment_detail")
                        adjusted_lookback.mark_frozen(
                            book, ADJUSTED_VIEW_UNAVAILABLE, detail,
                        )
                        pending.pop(book, None)
                        run_strategy = False
                    else:
                        price_basis = "adjusted_lookback"
                if run_strategy:
                    published_symbol, published_exchange = frame.published_on(session.date)
                    ctx = {
                        "symbol": published_symbol,
                        "exchange": published_exchange,
                        "security_id": frame.security_id,
                        "book_key": book,
                        "strategy": strategy,
                        "index": index,
                        "bars": strategy_bars,
                        "raw_bars": prefix,
                        "price_basis": price_basis,
                        "interval": interval,
                        "style": style,
                        "session": session,
                        "position_open": book in portfolio.positions,
                        "config": config,
                        "opening_range_bars": _visible_range_bars(
                            frame, interval, decision, config,
                        ),
                    }
                    signals = strategy.on_bar(ctx)
                    for signal in signals:
                        _schedule_signal(
                            portfolio, pending, frame, bar, nxt, session, interval, style,
                            start_day, end_day, signal, index, warmup, membership_by_session,
                        )
                    _apply_max_hold(
                        portfolio, pending, book, session, nxt, config, style, index,
                    )
                    if style == "intraday" and book in portfolio.positions and not (
                        pending.get(book) and pending[book]["action"] == "exit"
                    ):
                        decision_flat = _square_off(bar, nxt, session, interval)
                        if decision_flat == "schedule":
                            pending[book] = {
                                "action": "exit",
                                "reason": "square_off",
                                "execute_ts": nxt.ts,
                                "signal_index": index,
                            }
                        elif decision_flat == "unfilled":
                            portfolio.unfilled(
                                book, session.date.isoformat(),
                                bar_close_time(bar, interval, session).isoformat(),
                                "square_off_unfilled",
                            )
                            execution_incomplete = True
    if seen_ts is not None and not simulation_halted:
        flush(seen_ts)
    elif seen_ts is not None and simulation_halted:
        # Keep the last completed timestamp's equity only; do not invent marks for
        # a halted restatement event beyond the preserved portfolio snapshot.
        flush(seen_ts)
    for book, plan in list(pending.items()):
        if simulation_halted:
            break
        if adjusted_lookback is not None and book in adjusted_lookback.frozen_books:
            continue
        portfolio.unfilled(
            book, plan["execute_ts"].astimezone(IST).date().isoformat(),
            plan["execute_ts"].astimezone(IST).isoformat(),
            "no_next_candle" if plan["action"] == "enter_long" else plan["reason"],
        )
        if plan["reason"] == "square_off":
            execution_incomplete = True
    mark_prices = {}
    for book, position in portfolio.positions.items():
        mark_prices[book] = last_close[book]
    metrics, open_positions = summarize(portfolio, equity_curve, mark_prices)
    data_complete = bool(quality.get("complete", True))
    quality = dict(quality or {})
    defects = list(quality.get("defects") or [])
    if adjusted_lookback is not None:
        for item in adjusted_lookback.defects:
            if item not in defects:
                defects.append(item)
            if (item.get("severity") or "blocking") == "blocking":
                data_complete = False
        if adjusted_lookback.simulation_halt:
            corporate_action_incomplete = True
            simulation_halted = True
    if (
        position_basis_incomplete
        or adjusted_view_incomplete
        or corporate_action_incomplete
        or simulation_halted
    ):
        data_complete = False
    quality["defects"] = defects
    quality["complete"] = data_complete
    complete = data_complete and not execution_incomplete
    frozen_books = []
    restatements = []
    halt_kind = None
    if adjusted_lookback is not None:
        frozen_books = adjusted_lookback.frozen_book_summaries()
        restatements = adjusted_lookback.restatement_event_summaries()
        halt_kind = adjusted_lookback.simulation_halt_kind
        if adjusted_lookback.simulation_halt:
            simulation_halted = True
    return {
        "paper": True,
        "live_trading": False,
        "order_sent": False,
        "complete": complete,
        "execution_incomplete": execution_incomplete,
        "position_basis_incomplete": position_basis_incomplete,
        "adjusted_view_incomplete": adjusted_view_incomplete,
        "corporate_action_incomplete": corporate_action_incomplete,
        "simulation_halted": simulation_halted,
        "simulation_halt_kind": halt_kind,
        "frozen_books": frozen_books,
        "corporate_action_restatements": restatements,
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
    book = _book_key(frame)
    planned = entry_from_signal(bar.open, portfolio.schedule, plan["signal"], minimum_rr)
    when = execution_clock(bar, interval, session).isoformat()
    day = session.date.isoformat()
    if isinstance(planned, RejectedOrder):
        portfolio.reject(book, day, when, planned.reason, planned.details)
        return False
    result = portfolio.try_entry(
        book, frame.exchange, style, day, when, planned, plan["signal"].get("reason", "enter_long"),
    )
    if result.get("status") != "open":
        return False
    # Keep the published ticker on the open position for reports.
    if book in portfolio.positions:
        published_symbol, published_exchange = frame.published_on(session.date)
        portfolio.positions[book]["symbol"] = published_symbol
        portfolio.positions[book]["exchange"] = published_exchange
        portfolio.positions[book]["security_id"] = frame.security_id
    quote, why = exit_on_bar(bar, result["stop"], result["target"])
    if quote is None:
        return True
    if why in ("stop_gap", "target_gap", "stop_and_target_same_bar_stop_first") and (
        market_fraction(bar.open) <= market_fraction(result["stop"]) or why == "target_gap"
    ):
        exit_when = when
    else:
        exit_when = bar_close_time(bar, interval, session).isoformat()
    portfolio.close_position(book, quote, exit_when, day, why)
    return False


def _schedule_signal(portfolio, pending, frame, bar, nxt, session, interval, style,
                     start, end, signal, index, warmup, membership_by_session=None):
    book = _book_key(frame)
    day = session.date.isoformat()
    when = bar_close_time(bar, interval, session).isoformat()
    if signal.get("action") == "exit":
        if book not in portfolio.positions:
            return
        if nxt is None:
            portfolio.unfilled(book, day, when, "no_next_candle")
            return
        pending[book] = {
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
    if book in portfolio.positions:
        portfolio.reject(book, day, when, "position_already_open")
        return
    if not _member_on_session(frame, session.date, membership_by_session):
        portfolio.reject(book, day, when, "not_index_member", signal)
        return
    block = _entry_block(bar, nxt, session, interval, style, start, end)
    if block == "outside_window":
        return
    if block in ("no_next_candle",):
        portfolio.unfilled(book, day, when, block, signal)
        return
    if block:
        portfolio.reject(book, day, when, block, signal)
        return
    pending[book] = {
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
