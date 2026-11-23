"""Paper-trading commands. There is no live-order command that sends anything."""

import argparse
import datetime as dt
import json
import os

from india.config import DEFAULT_STATE_DIR, LiveTradingDisabled, load_config
from india.market.calendar import IST
from india.paper_trading.engine import PaperError, buy, sell, snapshot, submit_live_order
from india.paper_trading.ledger import load_ledger, save_ledger
from india.risk.sizing import SizingError


def _parse_now(text):
    if not text:
        return dt.datetime.now(IST)
    moment = dt.datetime.fromisoformat(text)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=IST)
    return moment


def main(argv=None):
    parser = argparse.ArgumentParser(description="Indian paper ledger. Live trading is disabled.")
    parser.add_argument("--ledger", help="ledger JSON path")
    parser.add_argument("--config", help="config JSON path")
    sub = parser.add_subparsers(dest="command")

    buy_p = sub.add_parser("buy", help="record a paper long")
    buy_p.add_argument("--symbol", required=True)
    buy_p.add_argument("--exchange", default="NSE")
    buy_p.add_argument("--qty", required=True, type=int)
    buy_p.add_argument("--price", required=True)
    buy_p.add_argument("--stop")
    buy_p.add_argument("--stop-pct")
    buy_p.add_argument("--stop-points")
    buy_p.add_argument("--target")
    buy_p.add_argument("--target-rr")
    buy_p.add_argument("--target-pct")
    buy_p.add_argument("--style", choices=["intraday", "swing"], default="intraday")
    buy_p.add_argument("--now", required=True, help="IST timestamp, for example 2026-11-23T10:00:00+05:30")

    sell_p = sub.add_parser("sell", help="close a paper long at a supplied quote")
    sell_p.add_argument("--id", required=True, type=int)
    sell_p.add_argument("--price", required=True)
    sell_p.add_argument("--now", required=True)

    sub.add_parser("ledger", help="print cash, open trades, and P&L")
    sub.add_parser("live", help="refuses. live trading is disabled")

    args = parser.parse_args(argv)
    if args.command == "live":
        try:
            submit_live_order()
        except LiveTradingDisabled as exc:
            print(json.dumps({"order_sent": False, "live_trading": False, "error": str(exc)}))
            return 2
    try:
        cfg = load_config(args.config)
    except LiveTradingDisabled as exc:
        print(json.dumps({"order_sent": False, "error": str(exc)}))
        return 2
    path = args.ledger or os.path.join(cfg.get("state_dir") or DEFAULT_STATE_DIR, "ledger.json")
    if args.command in (None, "ledger"):
        if args.command is None:
            parser.print_help()
            return 2
        doc = load_ledger(path, cfg["starting_capital_inr"])
        print(json.dumps(snapshot(doc), indent=2))
        return 0
    doc = load_ledger(path, cfg["starting_capital_inr"])
    try:
        if args.command == "buy":
            trade = buy(
                cfg, doc, args.symbol, args.exchange, args.qty, args.price, args.style, _parse_now(args.now),
                stop=args.stop, target=args.target, stop_pct=args.stop_pct,
                stop_points=args.stop_points, target_rr=args.target_rr, target_pct=args.target_pct,
            )
        elif args.command == "sell":
            trade = sell(cfg, doc, args.id, args.price, _parse_now(args.now))
        else:
            parser.error("unknown command")
            return 2
    except (PaperError, SizingError, LiveTradingDisabled) as exc:
        print(json.dumps({"order_sent": False, "error": str(exc)}))
        return 2
    save_ledger(path, doc)
    print(json.dumps({"order_sent": False, "paper": True, "trade": trade, "cash": snapshot(doc)["cash"]}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
