"""NSE and BSE symbol mapping, index universes, and watchlists.

Yahoo Finance symbols used here are SYMBOL.NS and SYMBOL.BO. That is a
vendor convention, not an exchange order ticker. The constituent files are
offline snapshots. See universes/manifest.json for the download date.
"""

import csv
import json
import os

HERE = os.path.dirname(os.path.abspath(__file__))
UNIVERSE_DIR = os.path.join(HERE, "universes")

EXCHANGE_SUFFIX = {"NSE": ".NS", "BSE": ".BO"}
UNIVERSE_FILES = {
    "nifty50": "nifty50.csv",
    "nifty_50": "nifty50.csv",
    "nifty-50": "nifty50.csv",
    "nifty_next50": "niftynext50.csv",
    "nifty_next_50": "niftynext50.csv",
    "nifty-next-50": "niftynext50.csv",
    "niftynext50": "niftynext50.csv",
    "nifty500": "nifty500.csv",
    "nifty_500": "nifty500.csv",
    "nifty-500": "nifty500.csv",
}
CANONICAL_UNIVERSE = {
    "nifty50.csv": "nifty50",
    "niftynext50.csv": "nifty_next50",
    "nifty500.csv": "nifty500",
}


class SymbolError(ValueError):
    pass


def normalize_exchange(exchange):
    text = (exchange or "").strip().upper()
    if text not in EXCHANGE_SUFFIX:
        raise SymbolError("exchange must be NSE or BSE")
    return text


def assert_cash_equity(entry):
    """F&O is out of scope. Missing segment means cash equity."""
    segment = str((entry or {}).get("segment") or "EQ").strip().upper()
    if segment != "EQ":
        raise SymbolError("only cash equities (segment EQ) are supported, not %s" % segment)
    return segment


def yahoo_symbol(symbol, exchange):
    """Map a cash symbol to the Yahoo ticker for that exchange."""
    exchange = normalize_exchange(exchange)
    text = (symbol or "").strip().upper()
    if not text or any(ch.isspace() for ch in text):
        raise SymbolError("symbol is empty")
    suffix = EXCHANGE_SUFFIX[exchange]
    if text.endswith(".NS") or text.endswith(".BO"):
        if not text.endswith(suffix):
            raise SymbolError("suffix does not match exchange %s" % exchange)
        base = text[: -len(suffix)]
        if not base:
            raise SymbolError("symbol is empty")
        return text
    return text + suffix


def split_yahoo_symbol(yahoo):
    text = (yahoo or "").strip().upper()
    if text.endswith(".NS"):
        return text[:-3], "NSE"
    if text.endswith(".BO"):
        return text[:-3], "BSE"
    raise SymbolError("Yahoo symbol must end in .NS or .BO")


def load_universe(name):
    """Rows from an offline NSE index snapshot, tagged as NSE cash equities."""
    key = (name or "").strip().lower().replace(" ", "")
    filename = UNIVERSE_FILES.get(key)
    if not filename:
        raise SymbolError("unknown universe %s" % name)
    path = os.path.join(UNIVERSE_DIR, filename)
    rows = []
    with open(path, encoding="utf-8", newline="") as fh:
        reader = csv.DictReader(fh)
        for raw in reader:
            symbol = (raw.get("Symbol") or "").strip().upper()
            if not symbol:
                continue
            rows.append({
                "symbol": symbol,
                "name": (raw.get("Company Name") or "").strip(),
                "industry": (raw.get("Industry") or "").strip(),
                "series": (raw.get("Series") or "").strip(),
                "isin": (raw.get("ISIN Code") or "").strip(),
                "exchange": "NSE",
                "segment": "EQ",
                "yahoo": yahoo_symbol(symbol, "NSE"),
                "universe": CANONICAL_UNIVERSE[filename],
            })
    return rows


def load_watchlist(path):
    with open(path, encoding="utf-8") as fh:
        payload = json.load(fh)
    entries = payload.get("symbols") if isinstance(payload, dict) else payload
    if not isinstance(entries, list):
        raise SymbolError("watchlist must be a list or an object with symbols")
    out = []
    for entry in entries:
        if isinstance(entry, str):
            entry = {"symbol": entry, "exchange": "NSE"}
        assert_cash_equity(entry)
        exchange = normalize_exchange(entry.get("exchange"))
        symbol = entry.get("symbol")
        item = {
            "symbol": (symbol or "").strip().upper(),
            "exchange": exchange,
            "segment": "EQ",
            "yahoo": yahoo_symbol(symbol, exchange),
            "bse_code": (str(entry["bse_code"]).strip() if entry.get("bse_code") else None),
            "name": entry.get("name") or "",
        }
        out.append(item)
    return out


def resolve_list(spec, watchlist_path=None):
    """A universe name, a watchlist path, or a list of {symbol, exchange} rows."""
    if isinstance(spec, list):
        rows = []
        for entry in spec:
            assert_cash_equity(entry)
            exchange = normalize_exchange(entry.get("exchange") or "NSE")
            rows.append({
                "symbol": entry["symbol"].strip().upper(),
                "exchange": exchange,
                "segment": "EQ",
                "yahoo": yahoo_symbol(entry["symbol"], exchange),
                "bse_code": entry.get("bse_code"),
            })
        return rows
    text = str(spec or "").strip()
    if text.lower().replace(" ", "") in UNIVERSE_FILES or text.lower() in ("nifty50", "nifty_next50", "nifty500"):
        return load_universe(text)
    path = watchlist_path or text
    if path and os.path.isfile(path):
        return load_watchlist(path)
    raise SymbolError("not a universe or a watchlist file: %s" % spec)


def _main(argv):
    import argparse
    parser = argparse.ArgumentParser(description="Map NSE/BSE symbols and list offline universes.")
    parser.add_argument("--universe", choices=["nifty50", "nifty_next50", "nifty500"])
    parser.add_argument("--watchlist")
    parser.add_argument("--symbol")
    parser.add_argument("--exchange", default="NSE")
    args = parser.parse_args(argv)
    if args.symbol:
        print(yahoo_symbol(args.symbol, args.exchange))
        return 0
    if args.watchlist:
        rows = load_watchlist(args.watchlist)
    elif args.universe:
        rows = load_universe(args.universe)
    else:
        parser.error("pass --universe, --watchlist, or --symbol")
        return 2
    print(json.dumps({"count": len(rows), "symbols": rows}, indent=2))
    return 0


def main(argv=None):
    return _main(argv)


if __name__ == "__main__":
    raise SystemExit(main())
