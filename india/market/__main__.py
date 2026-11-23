import sys

from india.market.calendar import main as calendar_main
from india.market.symbols import main as symbols_main


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv or argv[0] in ("-h", "--help"):
        print("usage: python -m india.market calendar [--date YYYY-MM-DD] [--now ISO]")
        print("       python -m india.market symbols --universe nifty50|nifty_next50|nifty500")
        print("       python -m india.market symbols --symbol RELIANCE --exchange NSE")
        return 0
    command = argv[0]
    rest = argv[1:]
    if command == "calendar":
        return calendar_main(rest)
    if command == "symbols":
        return symbols_main(rest)
    print("unknown command %s" % command)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
