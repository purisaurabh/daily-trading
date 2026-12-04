"""CSV and JSON reports. Money stays in decimal strings."""

import copy
import csv
import json
import os
import tempfile
import uuid


from india.backtesting.reproducibility import (
    MANIFEST_SCHEMA,
    attach_reproducibility,
)

REPRODUCIBILITY_FILENAME = "reproducibility.json"


class ReproducibilityReportError(RuntimeError):
    """Raised when a reproducibility manifest cannot be built or verified for reports."""


def _dump(path, payload):
    folder = os.path.dirname(path)
    if folder:
        os.makedirs(folder, exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, indent=2, ensure_ascii=False)
        handle.write("\n")


def _dump_atomic(path, payload):
    """Write JSON via a temp file in the same directory, then os.replace."""
    folder = os.path.dirname(path) or "."
    os.makedirs(folder, exist_ok=True)
    fd, temp_path = tempfile.mkstemp(
        prefix=".tmp-repro-",
        suffix="-%s.json" % uuid.uuid4().hex[:8],
        dir=folder,
        text=True,
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2, ensure_ascii=False)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, path)
        temp_path = None
    finally:
        if temp_path and os.path.exists(temp_path):
            try:
                os.remove(temp_path)
            except OSError:
                pass


def _write_csv(path, rows, fields):
    folder = os.path.dirname(path)
    if folder:
        os.makedirs(folder, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            writer.writerow(row)


TRADE_FIELDS = [
    "id", "symbol", "exchange", "style", "status", "qty",
    "entry_time", "exit_time", "entry_quote", "entry_fill", "exit_quote", "exit_fill",
    "gross_pnl", "charges", "net_pnl", "exit_reason", "stop", "target",
    "slippage_inr", "actual_reward_risk", "paper", "order_sent",
]

EQUITY_FIELDS = ["timestamp", "equity", "cash", "positions_open"]

COMPARE_FIELDS = [
    "strategy", "universe", "universe_mode", "start", "end", "interval", "style",
    "complete",
    "total_trades", "net_win_rate", "gross_profit", "gross_loss", "net_profit",
    "total_charges", "unrealized_pnl", "total_equity_change", "profit_factor",
    "max_drawdown_inr", "max_drawdown_pct", "final_capital", "open_positions",
]


def _result_universe_mode(result):
    """Universe-selection mode from the run result, else the attached manifest.

    Missing values stay None, matching summary.json / reproducibility conventions.
    """
    if not isinstance(result, dict):
        return None
    if "universe_mode" in result:
        return result.get("universe_mode")
    repro = result.get("reproducibility")
    if not isinstance(repro, dict):
        return None
    run = repro.get("run")
    if isinstance(run, dict) and "universe_mode" in run:
        return run.get("universe_mode")
    universe = repro.get("universe")
    if isinstance(universe, dict) and "universe_mode" in universe:
        return universe.get("universe_mode")
    return None


def ensure_result_manifest(result):
    """Return the result's reproducibility manifest, building one if absent.

    Raises ReproducibilityReportError when generation fails or hashes disagree.
    Never silently omits a manifest for a written run.
    """
    if not isinstance(result, dict):
        raise ReproducibilityReportError("backtest result must be a dict")
    try:
        if result.get("reproducibility") is None:
            attach_reproducibility(result)
        manifest = result.get("reproducibility")
        if not isinstance(manifest, dict):
            raise ReproducibilityReportError("reproducibility manifest is missing")
        hashes = manifest.get("hashes") or {}
        for name, key in (
            ("input_manifest_hash", "input_manifest_hash"),
            ("configuration_hash", "configuration_hash"),
            ("assumptions_hash", "assumptions_hash"),
        ):
            expected = hashes.get(key)
            actual = result.get(name)
            if actual is None:
                result[name] = expected
            elif actual != expected:
                raise ReproducibilityReportError(
                    "%s on the result does not match the attached manifest" % name
                )
        if hashes.get("input_manifest_hash") is None:
            raise ReproducibilityReportError("input_manifest_hash is missing from the manifest")
        return manifest
    except ReproducibilityReportError:
        raise
    except Exception as exc:
        raise ReproducibilityReportError(
            "failed to build reproducibility manifest: %s" % exc
        )


def write_reproducibility(directory, result):
    """Persist reproducibility.json atomically. Returns the written path."""
    manifest = ensure_result_manifest(result)
    # Snapshot so report I/O cannot mutate the in-memory manifest.
    payload = copy.deepcopy(manifest)
    path = os.path.join(directory, REPRODUCIBILITY_FILENAME)
    _dump_atomic(path, payload)
    return path


def write_run(directory, result):
    os.makedirs(directory, exist_ok=True)
    repro_path = write_reproducibility(directory, result)
    summary = {
        "paper": result.get("paper", True),
        "live_trading": False,
        "order_sent": False,
        "complete": result["complete"],
        "strategy": result.get("strategy"),
        "symbol": result.get("symbol"),
        "universe": result.get("universe"),
        "interval": result.get("interval"),
        "style": result.get("style"),
        "start": result.get("start"),
        "end": result.get("end"),
        "metrics": result.get("metrics"),
        "open_positions": result.get("open_positions"),
        "disclaimer": result.get("disclaimer"),
        "error": result.get("error"),
        # C.4.2 additive references; full body lives in reproducibility.json.
        "universe_mode": result.get("universe_mode"),
        "simulation_halted": bool(result.get("simulation_halted")),
        "reproducibility_schema": MANIFEST_SCHEMA,
        "reproducibility_file": REPRODUCIBILITY_FILENAME,
        "input_manifest_hash": result.get("input_manifest_hash"),
        "configuration_hash": result.get("configuration_hash"),
        "assumptions_hash": result.get("assumptions_hash"),
    }
    _dump(os.path.join(directory, "summary.json"), summary)
    _dump(os.path.join(directory, "trades.json"), result.get("trades") or [])
    _dump(os.path.join(directory, "data_quality.json"), result.get("data_quality") or {})
    _dump(os.path.join(directory, "assumptions.json"), {
        "assumptions": result.get("assumptions") or [],
        "disclaimer": result.get("disclaimer"),
        "complete": result["complete"],
    })
    _write_csv(os.path.join(directory, "trades.csv"), result.get("trades") or [], TRADE_FIELDS)
    _write_csv(os.path.join(directory, "equity_curve.csv"), result.get("equity_curve") or [], EQUITY_FIELDS)
    result["reproducibility_file"] = repro_path
    return directory


def comparison_row(result, universe):
    metrics = result.get("metrics") or {}
    return {
        "strategy": result.get("strategy"),
        "universe": universe,
        "universe_mode": _result_universe_mode(result),
        "start": result.get("start"),
        "end": result.get("end"),
        "interval": result.get("interval"),
        "style": result.get("style"),
        "complete": result.get("complete"),
        "total_trades": metrics.get("total_trades"),
        "net_win_rate": metrics.get("net_win_rate"),
        "gross_profit": metrics.get("gross_profit"),
        "gross_loss": metrics.get("gross_loss"),
        "net_profit": metrics.get("realized_net_profit"),
        "total_charges": metrics.get("total_charges"),
        "unrealized_pnl": metrics.get("unrealized_pnl"),
        "total_equity_change": metrics.get("total_equity_change"),
        "profit_factor": metrics.get("net_profit_factor"),
        "max_drawdown_inr": metrics.get("max_drawdown_inr"),
        "max_drawdown_pct": metrics.get("max_drawdown_pct"),
        "final_capital": metrics.get("final_capital"),
        "open_positions": len(result.get("open_positions") or []),
        "error": result.get("error"),
    }


def write_comparison(directory, rows):
    os.makedirs(directory, exist_ok=True)
    _dump(os.path.join(directory, "comparison.json"), rows)
    _write_csv(os.path.join(directory, "comparison.csv"), rows, COMPARE_FIELDS + ["error"])
    return directory
