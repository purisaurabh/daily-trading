"""Train, validation, and test ranges, plus a training-only parameter grid.

The test range is never used to choose a parameter. A single date range is
in-sample only.
"""

import itertools

from india.backtesting.runner import run_request
from india.risk.costs import inr


def split_ranges(spec, train, validate, test):
    """Run the same config on three windows. Parameters are not selected from the test window."""
    windows = {"train": train, "validate": validate, "test": test}
    out = {
        "parameters_selected_from_test": False,
        "sample_note": "Each window uses the supplied config. The test window did not choose the parameters.",
        "paper": True,
        "live_trading": False,
        "order_sent": False,
        "windows": {},
    }
    for name, bounds in windows.items():
        piece = dict(spec)
        piece["start"], piece["end"] = bounds
        result = run_request(piece)
        result["sample"] = name
        out["windows"][name] = result
    out["complete"] = all(item["complete"] for item in out["windows"].values())
    return out


def sensitivity(spec, grid):
    """Every combination is reported. Nothing here is written back as an out-of-sample result."""
    keys = list(grid.keys())
    rows = []
    best = None
    for values in itertools.product(*[grid[key] for key in keys]):
        overrides = dict(spec.get("strategy_config") or {})
        overrides.update(dict(zip(keys, values)))
        piece = dict(spec)
        piece["strategy_config"] = overrides
        result = run_request(piece)
        row = {
            "parameters": overrides,
            "sample": "in_sample",
            "complete": result["complete"],
            "realized_net_profit": (result.get("metrics") or {}).get("realized_net_profit"),
            "total_trades": (result.get("metrics") or {}).get("total_trades"),
            "net_profit_factor": (result.get("metrics") or {}).get("net_profit_factor"),
            "max_drawdown_inr": (result.get("metrics") or {}).get("max_drawdown_inr"),
        }
        rows.append(row)
        profit = row["realized_net_profit"]
        if profit is not None and (best is None or inr(profit) > inr(best["realized_net_profit"] or 0)):
            best = row
    return {
        "paper": True,
        "live_trading": False,
        "order_sent": False,
        "sample": "in_sample",
        "parameters_selected_from_test": False,
        "note": (
            "The grid used only the supplied date range. "
            "The training-best row is informational and is not an out-of-sample result."
        ),
        "rows": rows,
        "training_best": best,
        "disclaimer": "A profitable in-sample row is not evidence that the strategy will make money.",
    }


def buy_and_hold(frames, schedule, limits, capital, interval, style, start, end, quality):
    """Buy each symbol at its first open and mark the exit at its last close.

    Capital is split equally. The exit uses the last completed close because the
    test is over; that close is already known. Costs use the same schedule.
    Strategy runs do not close positions this way.
    """
    from india.backtesting.execution import plan_entry
    from india.backtesting.portfolio import Portfolio
    from india.risk.costs import inr

    names = sorted(frames.keys())
    if not names:
        return {
            "complete": False,
            "error": "no symbols",
            "paper": True,
            "live_trading": False,
            "order_sent": False,
        }
    slice_capital = inr(inr(capital) / len(names))
    books = []
    data_complete = bool(quality.get("complete", True))
    for symbol in names:
        frame = frames[symbol]
        window = [bar for bar in frame.bars if start <= bar.ts.date() <= end]
        book = Portfolio(slice_capital, limits, schedule, 1, 100)
        if len(window) < 1:
            data_complete = False
            books.append(book)
            continue
        first = window[0]
        last = window[-1]
        try:
            planned = plan_entry(first.open, schedule, "pct", 90, "pct", 900, limits.get("min_reward_risk", 0))
        except Exception as exc:
            book.reject(symbol, first.ts.date().isoformat(), first.ts.isoformat(), str(exc))
            books.append(book)
            continue
        if hasattr(planned, "reason") and not isinstance(planned, dict):
            book.reject(symbol, first.ts.date().isoformat(), first.ts.isoformat(), planned.reason, planned.details)
            books.append(book)
            continue
        # A wide stop and target keep the benchmark from exiting on the path.
        opened = book.try_entry(
            symbol, frame.exchange, style, first.ts.date().isoformat(),
            first.ts.isoformat(), planned, "buy_and_hold",
        )
        if opened.get("status") == "open":
            book.close_position(
                symbol, last.close, last.ts.isoformat(), last.ts.date().isoformat(),
                "buy_and_hold_mark",
            )
        books.append(book)
    return {
        "strategy": "buy_and_hold",
        "benchmark": True,
        "paper": True,
        "live_trading": False,
        "order_sent": False,
        "complete": data_complete,
        "books": [
            {
                "cash": format(book.cash, "f"),
                "trades": book.closed,
                "open_positions": list(book.positions.keys()),
            }
            for book in books
        ],
        "note": (
            "Each symbol receives an equal slice of capital. "
            "The entry price is the first candle's open after slippage. "
            "The exit price is the last candle's close after slippage. "
            "This mark is only for the benchmark."
        ),
    }
