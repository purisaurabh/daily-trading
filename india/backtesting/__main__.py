"""Command line for historical backtests. Paper only. No broker orders."""

import argparse
import datetime as dt
import json
import os
import sys

from india.backtesting.compare import compare_strategies
from india.backtesting.data import parse_date
from india.backtesting.reports import comparison_row, write_comparison, write_run
from india.backtesting.robustness import sensitivity, split_ranges
from india.backtesting.runner import load_frames, make_portfolio, resolve_symbols, run_frames, run_request, strategy_settings
from india.backtesting.strategies import STRATEGIES
from india.backtesting.universe_source import UniverseError, resolve_run_universe
from india.config import load_config
from india.market.calendar import IST

INTERVALS = ["1m", "5m", "15m", "30m", "60m", "1d"]


def _pair(text):
    start, end = text.split(":")
    return start, end


def _load_json(path):
    with open(path, encoding="utf-8") as handle:
        return json.load(handle)


def _offline_map(path, entries, interval):
    if not path:
        return None
    if os.path.isfile(path):
        payload = _load_json(path)
        if len(entries) != 1:
            raise SystemExit("a single offline file needs a single --symbol")
        return {entries[0]["symbol"]: payload}
    found = {}
    for entry in entries:
        symbol = entry["symbol"]
        candidate = os.path.join(path, "%s_%s.json" % (symbol, interval))
        if not os.path.isfile(candidate):
            candidate = os.path.join(path, "%s.json" % symbol)
        if os.path.isfile(candidate):
            found[symbol] = _load_json(candidate)
    return found


def _output(path, strategy):
    if path:
        return path
    stamp = dt.datetime.now(IST).strftime("%Y%m%dT%H%M%S")
    india_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    root = os.path.join(india_dir, "state", "backtests")
    return os.path.join(root, "%s-%s" % (strategy, stamp))


def _add_common(parser, dates_required=True):
    parser.add_argument("--symbol")
    parser.add_argument("--universe", choices=["nifty50", "nifty_next50", "nifty500"])
    parser.add_argument("--watchlist")
    parser.add_argument(
        "--universe-mode",
        choices=["explicit", "current_snapshot", "historical_pit"],
        help="explicit=symbol/watchlist; current_snapshot=CSV (non-historical); historical_pit=Stage 5",
    )
    parser.add_argument("--index-id", help="Stage 5 index_id for historical_pit mode")
    parser.add_argument(
        "--membership-visibility-mode",
        choices=["session_date", "timestamp"],
        default=None,
        help="visibility mode for historical_pit (default session_date)",
    )
    parser.add_argument("--exchange", default="NSE")
    parser.add_argument("--start", required=dates_required)
    parser.add_argument("--end", required=dates_required)
    parser.add_argument("--interval", required=True, choices=INTERVALS)
    parser.add_argument("--style", required=True, choices=["intraday", "swing"])
    parser.add_argument("--capital", type=float)
    parser.add_argument("--offline", help="one chart JSON, or a directory of SYMBOL_interval.json files")
    parser.add_argument("--output")
    parser.add_argument("--allow-incomplete", action="store_true")
    parser.add_argument("--config", help="JSON object of strategy overrides")


def _spec_from_args(args, strategy):
    overrides = _load_json(args.config) if args.config else None
    spec = {
        "strategy": strategy,
        "symbol": args.symbol,
        "universe": args.universe,
        "watchlist": args.watchlist,
        "universe_mode": getattr(args, "universe_mode", None),
        "index_id": getattr(args, "index_id", None),
        "membership_visibility_mode": getattr(args, "membership_visibility_mode", None),
        "exchange": args.exchange,
        "start": args.start,
        "end": args.end,
        "interval": args.interval,
        "style": args.style,
        "capital": args.capital,
        "allow_incomplete": args.allow_incomplete,
        "strategy_config": overrides,
        "now": dt.datetime.now(IST),
    }
    # Resolve entries first so offline maps bind to published listings / book keys.
    try:
        prepared = resolve_run_universe(
            spec, parse_date(args.start), parse_date(args.end), interval=args.interval,
        )
        spec["offline"] = _offline_map(args.offline, prepared["entries"], args.interval)
    except UniverseError:
        spec["offline"] = None
    return spec


def _print(result, directory=None):
    metrics = result.get("metrics") or {}
    repro_file = result.get("reproducibility_file")
    if repro_file is None and directory:
        repro_file = os.path.join(directory, "reproducibility.json")
    payload = {
        "paper": True,
        "live_trading": False,
        "order_sent": False,
        "complete": result.get("complete"),
        "simulation_halted": bool(result.get("simulation_halted")),
        "strategy": result.get("strategy"),
        "universe_mode": result.get("universe_mode"),
        "historical": result.get("historical"),
        "universe_note": result.get("universe_note"),
        "index_id": result.get("index_id"),
        "error": result.get("error"),
        "input_manifest_hash": result.get("input_manifest_hash"),
        "reproducibility_file": repro_file,
        "total_trades": metrics.get("total_trades"),
        "realized_net_profit": metrics.get("realized_net_profit"),
        "total_equity_change": metrics.get("total_equity_change"),
        "open_positions": len(result.get("open_positions") or []),
        "disclaimer": result.get("disclaimer"),
    }
    print(json.dumps(payload, indent=2))


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="python -m india.backtesting",
        description="Historical backtests for NSE cash equities. Paper research only. No orders are sent.",
    )
    sub = parser.add_subparsers(dest="command")
    run = sub.add_parser("run", help="run one strategy")
    run.add_argument("--strategy", required=True, choices=sorted(STRATEGIES))
    run.add_argument("--allow-daily-vwap", action="store_true")
    run.add_argument("--opening-range-interval", choices=["1m", "5m", "15m"])
    run.add_argument("--benchmark", action="store_true")
    _add_common(run)

    compare = sub.add_parser("compare", help="run several strategies on the same data and separate books")
    compare.add_argument("--strategies", default=",".join(sorted(STRATEGIES)))
    _add_common(compare)

    split = sub.add_parser("split", help="train, validation, and test windows")
    split.add_argument("--strategy", required=True, choices=sorted(STRATEGIES))
    split.add_argument("--train", required=True, help="YYYY-MM-DD:YYYY-MM-DD")
    split.add_argument("--validate", required=True)
    split.add_argument("--test", required=True)
    _add_common(split, dates_required=False)
    split.set_defaults(start="2026-01-01", end="2026-01-02")

    grid = sub.add_parser("sensitivity", help="parameter grid on one in-sample window")
    grid.add_argument("--strategy", required=True, choices=sorted(STRATEGIES))
    grid.add_argument("--param", action="append", required=True, help="name=v1,v2")
    _add_common(grid)

    args = parser.parse_args(argv)
    if not args.command:
        parser.print_help()
        return 2
    if args.command == "run":
        spec = _spec_from_args(args, args.strategy)
        if args.allow_daily_vwap:
            spec["allow_daily_vwap"] = True
        if args.opening_range_interval:
            spec["opening_range_interval"] = args.opening_range_interval
        result = run_request(spec)
        directory = _output(args.output, args.strategy)
        write_run(directory, result)
        if args.benchmark:
            from india.backtesting.robustness import buy_and_hold
            entries = resolve_symbols(args.symbol, args.exchange, args.universe, args.watchlist)
            frames, quality = load_frames(
                entries, args.interval, parse_date(args.start), parse_date(args.end),
                offline_payloads=spec["offline"], now=spec["now"],
            )
            cfg = load_config()
            bench = buy_and_hold(
                frames, cfg["costs"], cfg["risk"], spec.get("capital") or 50000,
                args.interval, args.style, parse_date(args.start), parse_date(args.end), quality,
            )
            with open(os.path.join(directory, "benchmark.json"), "w", encoding="utf-8") as handle:
                json.dump(bench, handle, indent=2)
                handle.write("\n")
        _print(result, directory=directory)
        print(directory)
        return 0 if result["complete"] else 2
    if args.command == "compare":
        names = [item.strip() for item in args.strategies.split(",") if item.strip()]
        entries = resolve_symbols(args.symbol, args.exchange, args.universe, args.watchlist)
        start = parse_date(args.start)
        end = parse_date(args.end)
        frames, quality = load_frames(
            entries, args.interval, start, end,
            offline_payloads=_offline_map(args.offline, entries, args.interval),
            now=dt.datetime.now(IST),
        )
        cfg = load_config()
        compared = compare_strategies(
            frames, names, {}, args.interval, args.style, start, end, quality, cfg,
            capital=args.capital, allow_incomplete=args.allow_incomplete,
        )
        universe = args.universe or args.symbol or args.watchlist
        rows = []
        directory = _output(args.output, "compare")
        for result in compared["results"]:
            result["universe"] = universe
            write_run(os.path.join(directory, result["strategy"]), result)
            rows.append(comparison_row(result, universe))
        write_comparison(directory, rows)
        print(json.dumps({
            "paper": True, "live_trading": False, "order_sent": False,
            "complete": compared["complete"], "rows": rows,
        }, indent=2))
        return 0 if compared["complete"] else 2
    if args.command == "split":
        spec = _spec_from_args(args, args.strategy)
        result = split_ranges(spec, _pair(args.train), _pair(args.validate), _pair(args.test))
        directory = _output(args.output, args.strategy + "-split")
        for name, window in result["windows"].items():
            write_run(os.path.join(directory, name), window)
        with open(os.path.join(directory, "split.json"), "w", encoding="utf-8") as handle:
            json.dump({
                "parameters_selected_from_test": False,
                "complete": result["complete"],
                "sample_note": result["sample_note"],
            }, handle, indent=2)
            handle.write("\n")
        print(json.dumps({"complete": result["complete"], "parameters_selected_from_test": False}, indent=2))
        return 0 if result["complete"] else 2
    if args.command == "sensitivity":
        spec = _spec_from_args(args, args.strategy)
        grid = {}
        for item in args.param:
            key, raw = item.split("=", 1)
            values = []
            for piece in raw.split(","):
                try:
                    values.append(int(piece) if piece.isdigit() else float(piece))
                except ValueError:
                    values.append(piece)
            grid[key] = values
        result = sensitivity(spec, grid)
        directory = _output(args.output, args.strategy + "-sensitivity")
        os.makedirs(directory, exist_ok=True)
        with open(os.path.join(directory, "sensitivity.json"), "w", encoding="utf-8") as handle:
            json.dump(result, handle, indent=2)
            handle.write("\n")
        print(json.dumps({
            "paper": True,
            "parameters_selected_from_test": False,
            "rows": len(result["rows"]),
            "note": result["note"],
        }, indent=2))
        return 0
    parser.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())
