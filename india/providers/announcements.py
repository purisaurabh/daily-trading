"""NSE and BSE corporate announcements as two separate feeds.

A failed or rate-limited request is unavailable. It is not an empty live
feed, and the two sources are not merged into one live list.
"""

import datetime as dt
import json
import urllib.error
import urllib.parse
import urllib.request

from india.market.calendar import IST

UA = "Mozilla/5.0 (compatible; day-trader-skill-india/0.1)"
NSE_URL = "https://www.nseindia.com/api/corporate-announcements?index=equities&symbol=%s"
BSE_URL = (
    "https://api.bseindia.com/BseIndiaAPI/api/AnnGetData/w"
    "?pageno=1&strCat=-1&strPrevDate=%s&strScrip=%s&strSearch=P&strToDate=%s&strType=C&subcategory=-1"
)


class AnnouncementError(ValueError):
    pass


def _as_ist(text):
    text = (text or "").strip()
    if not text:
        raise AnnouncementError("missing time")
    patterns = (
        "%d-%b-%Y %H:%M:%S",
        "%d-%b-%Y %H:%M",
        "%Y-%m-%dT%H:%M:%S",
        "%Y-%m-%d %H:%M:%S",
        "%d %b %Y %I:%M %p",
    )
    if text.endswith("Z"):
        moment = dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
        return moment.astimezone(IST)
    for pattern in patterns:
        try:
            moment = dt.datetime.strptime(text, pattern)
        except ValueError:
            continue
        return moment.replace(tzinfo=IST)
    try:
        moment = dt.datetime.fromisoformat(text)
    except ValueError:
        raise AnnouncementError("unparsed time %s" % text)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=IST)
    return moment.astimezone(IST)


def _item(source, symbol, headline, published, url, raw_id):
    return {
        "source": source,
        "symbol": symbol,
        "headline": headline,
        "published_at": published.isoformat(),
        "url": url or "",
        "id": raw_id or "",
        "live": False,
    }


def parse_nse(payload, symbol):
    rows = payload if isinstance(payload, list) else (payload or {}).get("data") or (payload or {}).get("rows") or []
    items = []
    unparsed = 0
    for row in rows:
        if not isinstance(row, dict):
            unparsed += 1
            continue
        headline = row.get("desc") or row.get("sm_desc") or row.get("attchmntText") or ""
        when = row.get("an_dt") or row.get("dt") or row.get("sort_date")
        try:
            published = _as_ist(when)
        except AnnouncementError:
            unparsed += 1
            continue
        if not headline:
            unparsed += 1
            continue
        items.append(_item(
            "nse",
            (row.get("symbol") or symbol or "").upper(),
            headline.strip(),
            published,
            row.get("attchmntFile") or row.get("url") or "",
            str(row.get("seq_id") or row.get("id") or ""),
        ))
    return items, unparsed


def parse_bse(payload, symbol):
    if isinstance(payload, list):
        rows = payload
    else:
        rows = (payload or {}).get("Table") or (payload or {}).get("data") or []
    items = []
    unparsed = 0
    for row in rows:
        if not isinstance(row, dict):
            unparsed += 1
            continue
        headline = row.get("NEWSSUB") or row.get("HEADLINE") or row.get("More") or ""
        when = row.get("DT_TM") or row.get("News_submission_dt") or row.get("DissemDT")
        try:
            published = _as_ist(when)
        except AnnouncementError:
            unparsed += 1
            continue
        if not headline:
            unparsed += 1
            continue
        code = str(row.get("SCRIP_CD") or symbol or "")
        url = row.get("NSURL") or ""
        attachment = row.get("ATTACHMENTNAME") or ""
        if attachment and not url:
            url = "https://www.bseindia.com/xml-data/corpfiling/AttachLive/" + attachment
        items.append(_item(
            "bse",
            code,
            headline.strip(),
            published,
            url,
            str(row.get("NEWSID") or ""),
        ))
    return items, unparsed


def _envelope(source, symbol, availability, items, unparsed=0, reason="", status=None):
    return {
        "source": source,
        "symbol": symbol,
        "availability": availability,
        "live": False,
        "delayed": availability in ("delayed", "offline-fixture", "partial"),
        "reason": reason,
        "http_status": status,
        "unparsed": unparsed,
        "items": items,
    }


def nse_request_url(symbol):
    return NSE_URL % urllib.parse.quote((symbol or "").strip().upper())


def bse_request_url(bse_code, day):
    stamp = day.strftime("%Y%m%d")
    return BSE_URL % (stamp, urllib.parse.quote(str(bse_code)), stamp)


def _read(transport, url):
    try:
        return transport.get(url)
    except urllib.error.URLError as exc:
        raise AnnouncementError(getattr(exc, "reason", exc))


def fetch_nse(symbol, transport=None, offline_payload=None):
    symbol = (symbol or "").strip().upper()
    if offline_payload is not None:
        items, unparsed = parse_nse(offline_payload, symbol)
        availability = "offline-fixture" if not unparsed else "partial"
        return _envelope("nse", symbol, availability, items, unparsed)
    if transport is None:
        transport = UrllibTransport()
    try:
        status, body = _read(transport, nse_request_url(symbol))
    except AnnouncementError as exc:
        return _envelope("nse", symbol, "unavailable", [], reason=str(exc))
    if status == 429:
        return _envelope("nse", symbol, "rate_limited", [], reason="NSE rate limited", status=status)
    if status != 200:
        return _envelope("nse", symbol, "unavailable", [], reason="NSE HTTP %s" % status, status=status)
    try:
        payload = json.loads(body.decode("utf-8"))
    except (ValueError, UnicodeError) as exc:
        return _envelope("nse", symbol, "unavailable", [], reason="NSE payload was not JSON: %s" % exc)
    items, unparsed = parse_nse(payload, symbol)
    availability = "delayed" if not unparsed else "partial"
    return _envelope("nse", symbol, availability, items, unparsed, status=status)


def fetch_bse(symbol, bse_code=None, day=None, transport=None, offline_payload=None):
    code = str(bse_code or "").strip()
    if not code and symbol and str(symbol).strip().isdigit():
        code = str(symbol).strip()
    label = code or (symbol or "")
    if offline_payload is not None:
        items, unparsed = parse_bse(offline_payload, label)
        availability = "offline-fixture" if not unparsed else "partial"
        return _envelope("bse", label, availability, items, unparsed)
    if not code:
        return _envelope(
            "bse", label, "unavailable", [],
            reason="BSE announcements need a numeric scrip code",
        )
    if transport is None:
        transport = UrllibTransport()
    day = day or dt.datetime.now(IST).date()
    try:
        status, body = _read(transport, bse_request_url(code, day))
    except AnnouncementError as exc:
        return _envelope("bse", code, "unavailable", [], reason=str(exc))
    if status == 429:
        return _envelope("bse", code, "rate_limited", [], reason="BSE rate limited", status=status)
    if status != 200:
        return _envelope("bse", code, "unavailable", [], reason="BSE HTTP %s" % status, status=status)
    try:
        payload = json.loads(body.decode("utf-8"))
    except (ValueError, UnicodeError) as exc:
        return _envelope("bse", code, "unavailable", [], reason="BSE payload was not JSON: %s" % exc)
    items, unparsed = parse_bse(payload, code)
    availability = "delayed" if not unparsed else "partial"
    return _envelope("bse", code, availability, items, unparsed, status=status)


def fetch_both(symbol, bse_code=None, **kwargs):
    """Two feeds. Callers must not present the pair as one live source."""
    return {
        "live": False,
        "nse": fetch_nse(symbol, transport=kwargs.get("transport"), offline_payload=kwargs.get("nse_offline")),
        "bse": fetch_bse(
            symbol, bse_code=bse_code, day=kwargs.get("day"),
            transport=kwargs.get("transport"), offline_payload=kwargs.get("bse_offline"),
        ),
    }


class UrllibTransport(object):
    def __init__(self, timeout=20):
        self.timeout = timeout

    def get(self, url):
        request = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                return response.status, response.read()
        except urllib.error.HTTPError as exc:
            body = exc.read() if exc.fp else b""
            return exc.code, body


def _main(argv):
    import argparse
    parser = argparse.ArgumentParser(description="NSE and BSE announcements. Never a live feed.")
    parser.add_argument("symbol")
    parser.add_argument("--bse-code")
    parser.add_argument("--nse-offline")
    parser.add_argument("--bse-offline")
    parser.add_argument("--source", choices=["nse", "bse", "both"], default="both")
    args = parser.parse_args(argv)
    nse_payload = bse_payload = None
    if args.nse_offline:
        with open(args.nse_offline, encoding="utf-8") as fh:
            nse_payload = json.load(fh)
    if args.bse_offline:
        with open(args.bse_offline, encoding="utf-8") as fh:
            bse_payload = json.load(fh)
    if args.source == "nse":
        result = fetch_nse(args.symbol, offline_payload=nse_payload)
    elif args.source == "bse":
        result = fetch_bse(args.symbol, bse_code=args.bse_code, offline_payload=bse_payload)
    else:
        result = fetch_both(args.symbol, bse_code=args.bse_code, nse_offline=nse_payload, bse_offline=bse_payload)
    print(json.dumps(result, indent=2))
    return 0


def main(argv=None):
    return _main(argv)


if __name__ == "__main__":
    raise SystemExit(main())
