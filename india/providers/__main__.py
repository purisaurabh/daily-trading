import sys

from india.providers.announcements import main as announcements_main
from india.providers.yahoo import main as yahoo_main


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv or argv[0] in ("-h", "--help"):
        print("usage: python -m india.providers history SYMBOL --exchange NSE --interval 5m [--offline FILE]")
        print("       python -m india.providers announcements SYMBOL [--bse-code CODE] [--nse-offline FILE]")
        return 0
    command = argv[0]
    rest = argv[1:]
    if command == "history":
        return yahoo_main(rest)
    if command == "announcements":
        return announcements_main(rest)
    print("unknown command %s" % command)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
