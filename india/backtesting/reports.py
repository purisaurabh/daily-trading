"""CSV and JSON reports. Money stays in decimal strings."""

import csv
import json
import os


def _dump(path, payload):
    folder = os.path.dirname(path)
    if folder:
        os.makedirs(folder, exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, indent=2)
        handle.write("\n")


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
    "strategy", "universe", "start", "end", "interval", "style", "complete",
    "total_trades", "net_win_rate", "gross_profit", "gross_loss", "net_profit",
    "total_charges", "unrealized_pnl", "total_equity_change", "profit_factor",
    "max_drawdown_inr", "max_drawdown_pct", "final_capital", "open_positions",
]


def write_run(directory, result):
    os.makedirs(directory, exist_ok=True)
    _dump(os.path.join(directory, "summary.json"), {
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
    })
    _dump(os.path.join(directory, "trades.json"), result.get("trades") or [])
    _dump(os.path.join(directory, "data_quality.json"), result.get("data_quality") or {})
    _dump(os.path.join(directory, "assumptions.json"), {
        "assumptions": result.get("assumptions") or [],
        "disclaimer": result.get("disclaimer"),
        "complete": result["complete"],
    })
    _write_csv(os.path.join(directory, "trades.csv"), result.get("trades") or [], TRADE_FIELDS)
    _write_csv(os.path.join(directory, "equity_curve.csv"), result.get("equity_curve") or [], EQUITY_FIELDS)
    return directory


def comparison_row(result, universe):
    metrics = result.get("metrics") or {}
    return {
        "strategy": result.get("strategy"),
        "universe": universe,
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
