"""Load a window once and run one strategy on its own book."""

import datetime as dt
import json
import os

from india.backtesting.assumptions import ASSUMPTIONS, DISCLAIMER
from india.backtesting.data import load_symbol, merge_quality, parse_date
from india.backtesting.engine import Frame, run_simulation, simulation_allowed
from india.backtesting.portfolio import Portfolio
from india.backtesting.strategies import build_strategy, validate_strategy_interval
from india.config import enforce_paper, load_config
from india.market.symbols import resolve_list

PACKAGE_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULTS_PATH = os.path.join(PACKAGE_DIR, "defaults.json")


def load_defaults():
    with open(DEFAULTS_PATH, encoding="utf-8") as handle:
        return json.load(handle)


def strategy_settings(name, overrides=None):
    defaults = load_defaults()
    if name not in defaults["strategies"]:
        raise KeyError(name)
    settings = dict(defaults["strategies"][name])
    if overrides:
        settings.update(overrides)
    return settings


def make_portfolio(cfg, capital=None, max_open_positions=None, max_allocation_pct=None, risk_overrides=None):
    cfg = enforce_paper(cfg)
    defaults = load_defaults()["portfolio"]
    risk = dict(cfg["risk"])
    if risk_overrides:
        risk.update(risk_overrides)
    return Portfolio(
        defaults["initial_capital_inr"] if capital is None else capital,
        risk,
        cfg["costs"],
        defaults["max_open_positions"] if max_open_positions is None else max_open_positions,
        defaults["max_allocation_pct"] if max_allocation_pct is None else max_allocation_pct,
    )


def resolve_symbols(symbol=None, exchange="NSE", universe=None, watchlist=None):
    if symbol:
        return [{"symbol": symbol.strip().upper(), "exchange": exchange, "segment": "EQ"}]
    if universe:
        return resolve_list(universe)
    if watchlist:
        return resolve_list(watchlist)
    raise ValueError("pass a symbol, a universe, or a watchlist")


def _empty_result(strategy_name, interval, style, start, end, quality, error=None):
    return {
        "paper": True,
        "live_trading": False,
        "order_sent": False,
        "complete": False,
        "strategy": strategy_name,
        "interval": interval,
        "style": style,
        "start": start.isoformat(),
        "end": end.isoformat(),
        "metrics": {},
        "trades": [],
        "open_positions": [],
        "orders": [],
        "equity_curve": [],
        "data_quality": quality,
        "assumptions": list(ASSUMPTIONS),
        "disclaimer": DISCLAIMER,
        "charge_applications": {"buy": 0, "sell": 0},
        "error": error,
        "currency": "INR",
    }


def load_frames(entries, interval, start, end, offline_payloads=None, now=None, opening_range_interval=None,
                opening_payloads=None):
    parts = []
    frames = {}
    payloads = offline_payloads or {}
    range_payloads = opening_payloads or {}
    for entry in entries:
        symbol = entry["symbol"]
        exchange = entry.get("exchange") or "NSE"
        payload = payloads.get(symbol)
        quality = load_symbol(
            symbol, exchange, interval, start, end,
            offline_payload=payload, now=now,
        )
        parts.append(quality)
        opening_bars = []
        if opening_range_interval:
            opening = load_symbol(
                symbol, exchange, opening_range_interval, start, end,
                offline_payload=range_payloads.get(symbol), now=now,
            )
            parts.append(opening)
            opening_bars = list(opening["warmup_bars"]) + list(opening["bars"])
        frames[symbol] = Frame(
            symbol, exchange,
            list(quality["warmup_bars"]) + list(quality["bars"]),
            opening_bars,
        )
    return frames, merge_quality(parts)


def run_frames(frames, strategy_name, config, portfolio, interval, style, start, end, quality, allow_incomplete):
    """Run one fresh strategy. The portfolio argument is this run's book only."""
    try:
        validate_strategy_interval(strategy_name, interval, config)
    except Exception as exc:
        return _empty_result(strategy_name, interval, style, start, end, quality, str(exc))
    if not simulation_allowed(quality, allow_incomplete):
        result = _empty_result(
            strategy_name, interval, style, start, end, quality,
            "historical data is incomplete; pass --allow-incomplete to simulate anyway",
        )
        result["complete"] = False
        return result
    strategy = build_strategy(strategy_name)
    result = run_simulation(
        frames, strategy, config, portfolio, interval, style, start, end, quality, allow_incomplete,
    )
    if not quality.get("complete"):
        result["complete"] = False
    return result


def run_request(spec):
    """spec keys: strategy, symbol or universe, interval, style, start, end, offline, capital, config overrides."""
    cfg = enforce_paper(spec.get("module_config") or load_config())
    start = parse_date(spec["start"])
    end = parse_date(spec["end"])
    entries = resolve_symbols(spec.get("symbol"), spec.get("exchange") or "NSE", spec.get("universe"), spec.get("watchlist"))
    settings = strategy_settings(spec["strategy"], spec.get("strategy_config"))
    if spec.get("opening_range_interval"):
        settings["opening_range_interval"] = spec["opening_range_interval"]
    if spec.get("allow_daily_vwap"):
        settings["allow_daily_vwap"] = True
    frames, quality = load_frames(
        entries, spec["interval"], start, end,
        offline_payloads=spec.get("offline"),
        now=spec.get("now"),
        opening_range_interval=settings.get("opening_range_interval"),
        opening_payloads=spec.get("opening_offline"),
    )
    portfolio = make_portfolio(
        cfg,
        capital=spec.get("capital"),
        max_open_positions=spec.get("max_open_positions"),
        max_allocation_pct=spec.get("max_allocation_pct"),
        risk_overrides=spec.get("risk"),
    )
    result = run_frames(
        frames, spec["strategy"], settings, portfolio, spec["interval"], spec["style"],
        start, end, quality, spec.get("allow_incomplete"),
    )
    result["symbol"] = spec.get("symbol")
    result["universe"] = spec.get("universe") or spec.get("symbol")
    result["paper"] = True
    result["live_trading"] = False
    result["order_sent"] = False
    return result
