"""Load a window once and run one strategy on its own book."""

import datetime as dt
import json
import os

from india.backtesting.adjusted_lookback import (
    AS_OF_POLICY,
    CACHE_LIFETIME_NOTE,
    PRICE_BASIS_POLICY,
    RollingAdjustedLookback,
)
from india.backtesting.assumptions import ASSUMPTIONS, DISCLAIMER
from india.backtesting.data import load_symbol, merge_quality, parse_date
from india.backtesting.engine import Frame, run_simulation, simulation_allowed
from india.backtesting.portfolio import Portfolio
from india.backtesting.reproducibility import attach_reproducibility
from india.backtesting.strategies import build_strategy, validate_strategy_interval
from india.backtesting.universe_source import (
    UniverseError,
    bars_to_price_candles,
    finish_historical_prices,
    load_pit_frames,
    resolve_offline_payload,
    resolve_run_universe,
)
from india.data.actions import METHODOLOGY as CA_METHODOLOGY
from india.data.universe import METHODOLOGY as MEMBERSHIP_METHODOLOGY

_WARMUP_DEFECT_KINDS = (
    "warmup_listing_missing",
    "warmup_price_missing",
    "insufficient_warmup_bars",
    "warmup_history_unavailable",
    "listing_price_missing",
    "store_series_missing",
)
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
    """Legacy helper. Prefer resolve_run_universe for mode-aware selection."""
    if symbol:
        return [{"symbol": symbol.strip().upper(), "exchange": exchange, "segment": "EQ"}]
    if universe:
        return resolve_list(universe)
    if watchlist:
        return resolve_list(watchlist)
    raise ValueError("pass a symbol, a universe, or a watchlist")


def _unavailable_provenance():
    """Explicit not-applicable provenance when store-backed adjusted lookback is off."""
    return {
        "price_basis_policy": None,
        "as_of_policy": None,
        "corporate_action_methodology": None,
        "corporate_action_visibility_mode": None,
        "membership_methodology": None,
        "raw_dataset_hash": None,
        "per_listing_raw_hashes": None,
        "adjusted_dataset_hashes": None,
        "universe_content_hash": None,
        "store_hash": None,
        "cache_lifetime": None,
        "frozen_books": [],
        "corporate_action_restatements": [],
        "simulation_halt_kind": None,
    }


def _empty_result(strategy_name, interval, style, start, end, quality, error=None):
    result = {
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
        "execution_incomplete": False,
        "position_basis_incomplete": False,
        "adjusted_view_incomplete": False,
        "corporate_action_incomplete": False,
        "simulation_halted": False,
    }
    result.update(_unavailable_provenance())
    return result


def _symbol_owners_from_entries(entries):
    owners = {}
    for entry in entries or []:
        security_id = entry.get("security_id")
        symbol = (entry.get("symbol") or "").upper()
        if security_id and symbol:
            owners.setdefault(symbol, set()).add(security_id)
    return {symbol: frozenset(ids) for symbol, ids in owners.items()}


def load_frames(entries, interval, start, end, offline_payloads=None, now=None, opening_range_interval=None,
                opening_payloads=None, symbol_owners=None):
    parts = []
    frames = {}
    payloads = offline_payloads or {}
    range_payloads = opening_payloads or {}
    owners = symbol_owners if symbol_owners is not None else _symbol_owners_from_entries(entries)
    for entry in entries:
        symbol = entry["symbol"]
        exchange = entry.get("exchange") or "NSE"
        security_id = entry.get("security_id")
        book_key = entry.get("book_key") or security_id or symbol
        payload = resolve_offline_payload(
            payloads, symbol, exchange=exchange, security_id=security_id,
            book_key=book_key, symbol_owners=owners,
        )
        quality = load_symbol(
            symbol, exchange, interval, start, end,
            offline_payload=payload, now=now,
        )
        parts.append(quality)
        opening_bars = []
        if opening_range_interval:
            opening_payload = resolve_offline_payload(
                range_payloads, symbol, exchange=exchange, security_id=security_id,
                book_key=book_key, symbol_owners=owners,
            )
            opening = load_symbol(
                symbol, exchange, opening_range_interval, start, end,
                offline_payload=opening_payload, now=now,
            )
            parts.append(opening)
            opening_bars = list(opening["warmup_bars"]) + list(opening["bars"])
        frames[book_key] = Frame(
            symbol, exchange,
            list(quality["warmup_bars"]) + list(quality["bars"]),
            opening_bars,
            security_id=security_id,
            book_key=book_key,
        )
    return frames, merge_quality(parts)


def run_frames(frames, strategy_name, config, portfolio, interval, style, start, end, quality,
               allow_incomplete, membership_by_session=None, adjusted_lookback=None):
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
        membership_by_session=membership_by_session,
        adjusted_lookback=adjusted_lookback,
    )
    if not quality.get("complete"):
        result["complete"] = False
    if result.get("position_basis_incomplete"):
        result["complete"] = False
    if result.get("adjusted_view_incomplete"):
        result["complete"] = False
    if result.get("corporate_action_incomplete") or result.get("simulation_halted"):
        result["complete"] = False
    return result


def _merge_universe_quality(price_quality, universe_defects, universe_complete):
    quality = dict(price_quality or {})
    defects = list(quality.get("defects") or [])
    for item in universe_defects or []:
        defects.append({
            "symbol": item.get("symbol"),
            "exchange": item.get("exchange"),
            "interval": None,
            "session_date": item.get("session_date"),
            "kind": item.get("defect_type"),
            "timestamp": None,
            "original_epoch": None,
            "detail": item.get("explanation"),
            "null_fields": [],
            "source": item.get("source") or "universe",
        })
    quality["defects"] = defects
    quality["universe_defects"] = list(universe_defects or [])
    quality["complete"] = bool(price_quality.get("complete", True)) and bool(universe_complete)
    return quality


def run_request(spec):
    """spec keys: strategy, symbol/universe/watchlist or historical_pit fields, interval, style, start, end."""
    cfg = enforce_paper(spec.get("module_config") or load_config())
    start = parse_date(spec["start"])
    end = parse_date(spec["end"])
    try:
        prepared = resolve_run_universe(spec, start, end, interval=spec["interval"])
    except UniverseError as exc:
        quality = {"complete": False, "defects": [], "expected_breaks": [], "symbols": []}
        result = _empty_result(
            spec.get("strategy"), spec.get("interval"), spec.get("style"), start, end, quality, str(exc),
        )
        result["universe_mode"] = spec.get("universe_mode")
        result["historical"] = False
        return result
    settings = strategy_settings(spec["strategy"], spec.get("strategy_config"))
    if spec.get("opening_range_interval"):
        settings["opening_range_interval"] = spec["opening_range_interval"]
    if spec.get("allow_daily_vwap"):
        settings["allow_daily_vwap"] = True
    settings["_candle_interval"] = spec["interval"]
    warmup_bars = build_strategy(spec["strategy"]).warmup_bars(settings)
    entries = prepared["entries"]
    offline = spec.get("offline")
    history_store = spec.get("history_store")
    try:
        if prepared["universe_mode"] == "historical_pit":
            # Store-backed PIT uses HistoryStore only; offline/Yahoo are not fallbacks.
            if history_store is not None and (
                offline is not None or spec.get("opening_offline") is not None
            ):
                raise UniverseError(
                    "store-backed PIT cannot combine history_store with offline payloads"
                )
            frames, price_quality = load_pit_frames(
                prepared, spec["interval"], start, end,
                offline_payloads=None if history_store is not None else offline,
                now=spec.get("now"),
                opening_range_interval=settings.get("opening_range_interval"),
                opening_payloads=(
                    None if history_store is not None else spec.get("opening_offline")
                ),
                warmup_bars=warmup_bars,
                history_store=history_store,
                store_provider=spec.get("provider"),
            )
        else:
            frames, price_quality = load_frames(
                entries, spec["interval"], start, end,
                offline_payloads=offline,
                now=spec.get("now"),
                opening_range_interval=settings.get("opening_range_interval"),
                opening_payloads=spec.get("opening_offline"),
            )
    except UniverseError as exc:
        quality = {"complete": False, "defects": [], "expected_breaks": [], "symbols": []}
        result = _empty_result(
            spec.get("strategy"), spec.get("interval"), spec.get("style"), start, end, quality, str(exc),
        )
        result["universe_mode"] = prepared["universe_mode"]
        result["historical"] = bool(prepared.get("historical"))
        result["universe_note"] = prepared.get("universe_note")
        result["index_id"] = prepared.get("index_id")
        return result
    membership_by_session = prepared.get("membership_by_session")
    universe_defects = list(prepared.get("universe_defects") or [])
    universe_complete = prepared.get("universe_complete", True)
    if prepared["universe_mode"] == "historical_pit":
        candles = bars_to_price_candles(frames, spec["interval"])
        price_provider = prepared.get("store_provider") or spec.get("provider") or "offline-fixture"
        prepared = finish_historical_prices(
            prepared, candles, spec["interval"],
            provider=price_provider,
        )
        membership_by_session = prepared["membership_by_session"]
        universe_defects = list(prepared["universe_defects"])
        universe_complete = prepared["universe_complete"]
        # Stage 6 B.2: post-removal listing defects stay blocking for completeness.
        for item in price_quality.get("listing_defects") or []:
            universe_defects.append(item)
            if item.get("severity", "blocking") == "blocking":
                universe_complete = False
        for item in price_quality.get("defects") or []:
            kind = item.get("kind")
            if kind in _WARMUP_DEFECT_KINDS:
                universe_defects.append({
                    "defect_type": kind,
                    "explanation": item.get("detail"),
                    "session_date": item.get("session_date"),
                    "symbol": item.get("symbol"),
                    "exchange": item.get("exchange"),
                    "source": item.get("source") or "universe",
                    "severity": "blocking",
                })
                universe_complete = False
        # Keep candidate frames even when a member lacks prices; do not drop members.
    quality = _merge_universe_quality(price_quality, universe_defects, universe_complete)
    portfolio = make_portfolio(
        cfg,
        capital=spec.get("capital"),
        max_open_positions=spec.get("max_open_positions"),
        max_allocation_pct=spec.get("max_allocation_pct"),
        risk_overrides=spec.get("risk"),
    )
    adjusted_lookback = None
    ca_mode = None
    if (
        prepared["universe_mode"] == "historical_pit"
        and history_store is not None
        and spec.get("adjusted_lookback", True)
    ):
        ca_mode = (
            spec.get("corporate_action_visibility_mode")
            or prepared.get("membership_visibility_mode")
            or "session_date"
        )
        lookback_start = start
        meta = prepared.get("listing_schedule_meta") or {}
        for day_text in (meta.get("listing_from") or {}).values():
            day = parse_date(day_text)
            if day < lookback_start:
                lookback_start = day
        adjusted_lookback = RollingAdjustedLookback(
            history_store,
            prepared.get("store_provider") or "synthetic",
            ca_mode,
            spec["interval"],
            start,
            end,
            lookback_start=lookback_start,
        )
        note = prepared.get("universe_note") or ""
        extra = (
            "Rolling PIT adjusted lookback uses Stage 4 %s; execution prices stay raw (%s)."
            % (CA_METHODOLOGY, PRICE_BASIS_POLICY)
        )
        if extra not in note:
            prepared["universe_note"] = (note + " " + extra).strip() if note else extra
    result = run_frames(
        frames, spec["strategy"], settings, portfolio, spec["interval"], spec["style"],
        start, end, quality, spec.get("allow_incomplete"),
        membership_by_session=membership_by_session,
        adjusted_lookback=adjusted_lookback,
    )
    result["symbol"] = spec.get("symbol")
    result["universe"] = spec.get("universe") or spec.get("index_id") or spec.get("symbol")
    result["universe_mode"] = prepared["universe_mode"]
    result["index_id"] = prepared.get("index_id")
    result["historical"] = bool(prepared.get("historical"))
    result["universe_note"] = prepared.get("universe_note")
    result["membership_visibility_mode"] = prepared.get("membership_visibility_mode")
    result["membership_by_session"] = membership_by_session
    result["paper"] = True
    result["live_trading"] = False
    result["order_sent"] = False
    # Preserve engine audit fields before applying explicit N/A defaults.
    engine_frozen = list(result.get("frozen_books") or [])
    engine_restatements = list(result.get("corporate_action_restatements") or [])
    engine_halt_kind = result.get("simulation_halt_kind")
    # C.4.0: always expose provenance keys; unavailable values stay explicit None.
    result.update(_unavailable_provenance())
    result["frozen_books"] = engine_frozen
    result["corporate_action_restatements"] = engine_restatements
    result["simulation_halt_kind"] = engine_halt_kind
    universe_result = prepared.get("universe_result") or {}
    if prepared["universe_mode"] == "historical_pit":
        result["membership_methodology"] = MEMBERSHIP_METHODOLOGY
        result["universe_content_hash"] = universe_result.get("content_hash")
    if history_store is not None:
        result["store_hash"] = history_store.store_identity().get("store_hash")
    if adjusted_lookback is not None:
        provenance = adjusted_lookback.provenance()
        result["price_basis_policy"] = provenance["price_basis_policy"]
        result["as_of_policy"] = provenance["as_of_policy"]
        result["corporate_action_methodology"] = provenance["corporate_action_methodology"]
        result["corporate_action_visibility_mode"] = ca_mode
        result["membership_methodology"] = MEMBERSHIP_METHODOLOGY
        result["raw_dataset_hash"] = provenance["raw_dataset_hash"]
        result["per_listing_raw_hashes"] = provenance["per_listing_raw_hashes"]
        result["adjusted_dataset_hashes"] = provenance["adjusted_dataset_hashes"]
        result["cache_lifetime"] = CACHE_LIFETIME_NOTE
        if not result["frozen_books"]:
            result["frozen_books"] = list(provenance["frozen_books"])
        if not result["corporate_action_restatements"]:
            result["corporate_action_restatements"] = list(
                provenance["corporate_action_restatements"]
            )
        if result.get("simulation_halt_kind") is None:
            result["simulation_halt_kind"] = provenance.get("simulation_halt_kind")
        if adjusted_lookback.defects:
            quality = dict(result.get("data_quality") or quality)
            defects = list(quality.get("defects") or [])
            for item in adjusted_lookback.defects:
                # Engine already merges lookback defects; keep CLI path idempotent.
                if item not in defects:
                    defects.append(item)
                if (item.get("severity") or "blocking") == "blocking":
                    quality["complete"] = False
            quality["defects"] = defects
            result["data_quality"] = quality
            result["complete"] = False
        if result.get("adjusted_view_incomplete"):
            result["complete"] = False
        if result.get("corporate_action_incomplete") or result.get("simulation_halted"):
            result["complete"] = False
    if not quality.get("complete"):
        result["complete"] = False
    # C.4.1: attach an immutable reproducibility manifest (not persisted yet).
    provider = None
    if adjusted_lookback is not None:
        provider = adjusted_lookback.provider
    elif prepared.get("store_provider"):
        provider = prepared.get("store_provider")
    elif prepared["universe_mode"] != "historical_pit":
        provider = "offline-fixture" if offline else (spec.get("provider") or None)
    attach_reproducibility(result, resolved_inputs={
        "strategy_name": spec.get("strategy"),
        "strategy_config": settings,
        "initial_capital_inr": format(portfolio.starting, "f"),
        "risk": dict(portfolio.limits),
        "costs": dict(portfolio.schedule),
        "max_open_positions": portfolio.max_open_positions,
        "max_allocation_pct": format(portfolio.max_allocation_pct, "f"),
        "session_policy": dict(cfg.get("session") or {}),
        "style": spec.get("style"),
        "interval": spec.get("interval"),
        "warmup_bars_required": warmup_bars,
        "allow_incomplete": bool(spec.get("allow_incomplete")),
        "provider": provider,
        "membership_by_session": membership_by_session,
        "listing_schedule": prepared.get("listing_schedule"),
        "listing_schedule_meta": prepared.get("listing_schedule_meta"),
        "universe_findings": universe_defects,
        "requested_start": start.isoformat(),
        "requested_end": end.isoformat(),
    })
    return result
