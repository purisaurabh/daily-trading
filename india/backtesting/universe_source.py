"""Universe modes for backtests. Historical PIT uses Stage 5 historical_range."""

import datetime as dt

from india.backtesting.data import (
    DataError,
    assert_calendar_covers,
    assess_window,
    default_asof,
    load_symbol,
    merge_quality,
    parse_date,
)
from india.backtesting.engine import Frame
from india.data.quality import BLOCKING
from india.data.provider import YAHOO_CHART_CAPABILITY
from india.data.synthetic import synthetic_capability
from india.data.universe import (
    historical_range,
    _interpret_as_of,
    _known_at_problem,
    _listing_for,
    _visible,
)
from india.market.calendar import IST, ensure_ist, session_on
from india.market.symbols import resolve_list

UNIVERSE_MODES = ("explicit", "current_snapshot", "historical_pit")
DEFAULT_STORE_PROVIDER = "synthetic"

CURRENT_SNAPSHOT_NOTE = (
    "universe_mode=current_snapshot uses today's offline CSV constituents. "
    "It is not point-in-time historical membership."
)

STORE_BACKED_NOTE = (
    "Store-backed historical_pit loads raw candles from HistoryStore only. "
    "The default provider is synthetic when omitted. Providers with "
    "storage_permitted=false (including Yahoo) are rejected. Offline JSON "
    "and Yahoo chart fetches are not used as fallbacks on this path."
)


class UniverseError(ValueError):
    pass


def infer_universe_mode(spec):
    """Choose a mode without silently treating CSV as historical PIT."""
    mode = spec.get("universe_mode")
    if mode not in (None, ""):
        text = str(mode).strip().lower()
        if text not in UNIVERSE_MODES:
            raise UniverseError(
                "universe_mode must be explicit, current_snapshot, or historical_pit"
            )
        return text
    if spec.get("symbol") or spec.get("watchlist"):
        if spec.get("universe") or spec.get("index_id"):
            raise UniverseError(
                "pass universe_mode when combining an explicit symbol/watchlist with an index"
            )
        return "explicit"
    if spec.get("universe") or spec.get("index_id"):
        # Backward compatible: bare --universe stays a labeled current snapshot.
        return "current_snapshot"
    raise UniverseError("pass a symbol, a watchlist, or an index universe")


def resolve_run_universe(spec, start, end, interval="1d"):
    """Return entries, session membership, quality notes, and mode metadata."""
    mode = infer_universe_mode(spec)
    exchange = spec.get("exchange") or "NSE"
    if mode == "explicit":
        if spec.get("universe") and not spec.get("symbol") and not spec.get("watchlist"):
            raise UniverseError("explicit mode does not load a CSV index universe")
        entries = _explicit_entries(spec, exchange)
        return {
            "universe_mode": mode,
            "index_id": None,
            "historical": False,
            "universe_note": "explicit symbol or watchlist; index membership was not resolved",
            "entries": entries,
            "membership_by_session": None,
            "universe_complete": True,
            "universe_defects": [],
            "universe_result": None,
            "membership_visibility_mode": None,
        }
    if mode == "current_snapshot":
        if not spec.get("universe"):
            raise UniverseError("current_snapshot requires a CSV universe name")
        if spec.get("symbol") or spec.get("watchlist"):
            raise UniverseError("current_snapshot cannot mix an explicit symbol or watchlist")
        entries = resolve_list(spec["universe"])
        for row in entries:
            row.setdefault("security_id", None)
            row.setdefault("book_key", row["symbol"])
        return {
            "universe_mode": mode,
            "index_id": None,
            "historical": False,
            "universe_note": CURRENT_SNAPSHOT_NOTE,
            "entries": entries,
            "membership_by_session": None,
            "universe_complete": True,
            "universe_defects": [],
            "universe_result": None,
            "membership_visibility_mode": None,
        }
    return _historical_pit(spec, start, end, interval)


def _explicit_entries(spec, exchange):
    if spec.get("symbol"):
        return [{
            "symbol": spec["symbol"].strip().upper(),
            "exchange": exchange,
            "segment": "EQ",
            "security_id": None,
            "book_key": spec["symbol"].strip().upper(),
        }]
    if spec.get("watchlist"):
        rows = resolve_list(spec["watchlist"])
        out = []
        for row in rows:
            item = dict(row)
            item["security_id"] = None
            item["book_key"] = item["symbol"]
            out.append(item)
        return out
    raise UniverseError("explicit mode requires a symbol or watchlist")


def _historical_pit(spec, start, end, interval):
    index_id = spec.get("index_id") or None
    if not index_id:
        raise UniverseError("historical_pit requires index_id")
    if spec.get("universe"):
        raise UniverseError(
            "historical_pit must not load current CSV constituents; omit --universe and pass --index-id"
        )
    visibility = spec.get("membership_visibility_mode") or "session_date"
    if visibility not in ("session_date", "timestamp"):
        raise UniverseError("membership_visibility_mode must be session_date or timestamp")
    membership_rows, security_rows = _observation_rows(spec)
    if not membership_rows:
        raise UniverseError("historical_pit requires Stage 5 membership observations")
    start = parse_date(start)
    end = parse_date(end)
    # Pass 1: membership only. Candles are optional in Stage 5; price checks come after load.
    first = historical_range(
        index_id, start, end, visibility, membership_rows, security_rows,
        candles=None, interval=interval, provider=spec.get("provider") or "offline-fixture",
    )
    listings, symbol_owners, entries = _listing_plan(first["sessions"])
    return {
        "universe_mode": "historical_pit",
        "index_id": index_id,
        "historical": True,
        "universe_note": "point-in-time membership from Stage 5 historical_range",
        "entries": entries,
        "listing_series": listings,
        "symbol_owners": symbol_owners,
        "membership_by_session": None,  # filled after price pass
        "universe_complete": first["complete"],
        "universe_defects": list(first["defects"]),
        "universe_result": first,
        "membership_visibility_mode": visibility,
        "membership_rows": membership_rows,
        "security_rows": security_rows,
        "pass1": first,
    }


def finish_historical_prices(prepared, candles, interval, provider="offline-fixture"):
    """Pass 2: re-resolve with loaded candles so missing member prices stay incomplete."""
    index_id = prepared["index_id"]
    visibility = prepared["membership_visibility_mode"]
    start = prepared["pass1"]["requested_start"]
    end = prepared["pass1"]["requested_end"]
    second = historical_range(
        index_id, start, end, visibility,
        prepared["membership_rows"], prepared["security_rows"],
        candles=candles, interval=interval, provider=provider,
    )
    membership_by_session = {}
    for session in second["sessions"]:
        day = session.get("session_date")
        if not day:
            continue
        members = session.get("members") or []
        membership_by_session[day] = {
            member["security_id"]: {
                "security_id": member["security_id"],
                "symbol": member["symbol"],
                "exchange": member["exchange"],
            }
            for member in members
        }
    prepared = dict(prepared)
    prepared["universe_result"] = second
    prepared["universe_complete"] = second["complete"]
    prepared["universe_defects"] = list(second["defects"])
    prepared["membership_by_session"] = membership_by_session
    listings, symbol_owners, entries = _listing_plan(second["sessions"])
    if entries:
        prepared["entries"] = entries
        prepared["listing_series"] = listings
        prepared["symbol_owners"] = symbol_owners
    return prepared


def _observation_rows(spec):
    """Membership and security observations for historical_pit.

    Explicit request observations take precedence. When they are omitted and a
    HistoryStore is attached, Stage 5 observations are read from the store.
    Candle store-backed PIT (C.1) may pass fixture membership while loading
    prices from HistoryStore.
    """
    membership = spec.get("membership_observations")
    security = spec.get("security_observations")
    store = spec.get("history_store")
    if store is not None and membership is None and security is None:
        index_id = spec.get("index_id")
        membership = store.membership_observations(index_id)
        security_ids = {
            row.get("security_id")
            for row in membership
            if row.get("record_kind") == "spell" and row.get("security_id")
        }
        security = [
            row for row in store.security_observations()
            if row.get("security_id") in security_ids
        ]
    return list(membership or []), list(security or [])


def _listing_plan(sessions):
    """Per-session published listings, unique listing series, and security books."""
    listings = {}
    listing_owners = {}
    symbol_owners = {}
    books = {}
    for session in sessions:
        for member in session.get("members") or []:
            security_id = member["security_id"]
            symbol = (member.get("symbol") or "").upper()
            exchange = (member.get("exchange") or "").upper()
            listings[(symbol, exchange)] = {
                "symbol": symbol,
                "exchange": exchange,
                "segment": "EQ",
            }
            listing_owners.setdefault((symbol, exchange), set()).add(security_id)
            symbol_owners.setdefault(symbol, set()).add(security_id)
            books[security_id] = {
                "symbol": symbol,
                "exchange": exchange,
                "segment": "EQ",
                "security_id": security_id,
                "book_key": security_id,
            }
    return (
        [listings[key] for key in sorted(listings)],
        {
            "by_listing": {
                key: frozenset(owners) for key, owners in listing_owners.items()
            },
            "by_symbol": {
                symbol: frozenset(owners) for symbol, owners in symbol_owners.items()
            },
        },
        [books[key] for key in sorted(books)],
    )


def resolve_offline_payload(payloads, symbol, exchange=None, security_id=None, book_key=None,
                            symbol_owners=None, prefer_listing=False):
    """Resolve one offline chart. Ticker fallback is allowed only when unambiguous.

    prefer_listing=True tries the published ticker before security_id so a rename
    can bind OLD and NEW charts instead of one security-keyed series for both.
    """
    payloads = payloads or {}

    def _ticker():
        if not symbol:
            return None
        text = symbol.upper()
        if exchange:
            compound = "%s.%s" % (text, (exchange or "").upper())
            if compound in payloads:
                return payloads[compound]
        if text not in payloads:
            return None
        owners_map = symbol_owners or {}
        if "by_symbol" in owners_map:
            owners = set(owners_map["by_symbol"].get(text) or ())
        else:
            owners = set(owners_map.get(text) or ())
        if len(owners) > 1:
            raise UniverseError(
                "offline payload for %s is ambiguous across security identities %s"
                % (text, ", ".join(sorted(owners)))
            )
        return payloads[text]

    if prefer_listing:
        found = _ticker()
        if found is not None:
            return found
        if book_key and book_key in payloads:
            return payloads[book_key]
        if security_id and security_id in payloads:
            return payloads[security_id]
        return None
    if book_key and book_key in payloads:
        return payloads[book_key]
    if security_id and security_id in payloads:
        return payloads[security_id]
    return _ticker()


def open_sessions_before(day, count):
    """Return up to `count` open session dates strictly before day (chronological)."""
    day = parse_date(day)
    count = max(0, int(count or 0))
    if count <= 0:
        return []
    found = []
    cursor = day - dt.timedelta(days=1)
    guard = 0
    while len(found) < count and guard < 500:
        guard += 1
        try:
            assert_calendar_covers(cursor, cursor)
        except DataError:
            break
        if session_on(cursor).kind != "closed":
            found.append(cursor)
        cursor -= dt.timedelta(days=1)
    found.reverse()
    return found


def open_sessions_between(start, end):
    """Open session dates from start through end inclusive."""
    start = parse_date(start)
    end = parse_date(end)
    days = []
    cursor = start
    while cursor <= end:
        try:
            assert_calendar_covers(cursor, cursor)
        except DataError:
            break
        if session_on(cursor).kind != "closed":
            days.append(cursor)
        cursor += dt.timedelta(days=1)
    return days


def resolve_security_listing_schedule(sessions, security_rows, mode, warmup_bars=0):
    """Resolve each security's published listing per session via Stage 5 rules.

    Covers strategy warmup sessions before first membership and continues after
    index removal. Does not invent listings or fall back from timestamp to session_date.
    """
    first_seen = {}
    last_seen = {}
    security_ids = set()
    window_days = []
    for session in sessions or []:
        day = session.get("session_date")
        if not day:
            continue
        window_days.append(day)
        for member in session.get("members") or []:
            security_id = member.get("security_id")
            if not security_id:
                continue
            security_ids.add(security_id)
            if security_id not in first_seen or day < first_seen[security_id]:
                first_seen[security_id] = day
            if security_id not in last_seen or day > last_seen[security_id]:
                last_seen[security_id] = day
    window_days = sorted(set(window_days))
    warmup_n = max(0, int(warmup_bars or 0))
    listing_from = {}
    bounds_defects = []
    for security_id in security_ids:
        join = first_seen[security_id]
        prior = open_sessions_before(join, warmup_n)
        if warmup_n and len(prior) < warmup_n:
            bounds_defects.append({
                "defect_type": "warmup_history_unavailable",
                "explanation": (
                    "Security %s needs %s warmup sessions before %s but only %s "
                    "are available inside the shipped calendar."
                    % (security_id, warmup_n, join, len(prior))
                ),
                "session_date": join,
                "symbol": None,
                "exchange": None,
                "observation_id": None,
                "source": "universe",
                "severity": BLOCKING,
                "security_id": security_id,
            })
        if prior:
            listing_from[security_id] = prior[0].isoformat()
        else:
            listing_from[security_id] = join

    day_set = set(window_days)
    for security_id in security_ids:
        start_day = listing_from[security_id]
        end_day = window_days[-1] if window_days else start_day
        for day in open_sessions_between(start_day, end_day):
            day_set.add(day.isoformat())
    days = sorted(day_set)

    relevant = [
        dict(row) for row in (security_rows or [])
        if row.get("security_id") in security_ids
    ]
    schedule = {security_id: {} for security_id in security_ids}
    defects = list(bounds_defects)
    for day_text in days:
        day = parse_date(day_text)
        as_of = _session_visibility_as_of(day, mode)
        if as_of is None:
            defects.append({
                "defect_type": "completion_time_unavailable",
                "explanation": (
                    "The session close for %s cannot be established." % day_text
                ),
                "session_date": day_text,
                "symbol": None,
                "exchange": None,
                "observation_id": None,
                "source": "universe",
                "severity": BLOCKING,
            })
            for security_id in security_ids:
                if day_text >= listing_from[security_id]:
                    schedule[security_id][day_text] = None
            continue
        interpreted = _interpret_as_of(mode, as_of)
        if interpreted["error"] is not None:
            defects.append({
                "defect_type": interpreted["error"],
                "explanation": interpreted["explanation"],
                "session_date": day_text,
                "symbol": None,
                "exchange": None,
                "observation_id": None,
                "source": "universe",
                "severity": BLOCKING,
            })
            for security_id in security_ids:
                if day_text >= listing_from[security_id]:
                    schedule[security_id][day_text] = None
            continue
        as_of_date = interpreted["date"]
        simulated = interpreted["value"]
        if mode == "timestamp":
            known_at_blocked = False
            for row in relevant:
                problem = _known_at_problem(row)
                if problem is None:
                    continue
                known_at_blocked = True
                defects.append({
                    "defect_type": problem,
                    "explanation": (
                        "Timestamp visibility cannot be established for observation %s. "
                        "known_from was not used as a substitute."
                        % row.get("observation_id")
                    ),
                    "session_date": day_text,
                    "symbol": row.get("symbol"),
                    "exchange": row.get("exchange"),
                    "observation_id": row.get("observation_id"),
                    "source": "universe",
                    "severity": BLOCKING,
                })
            if known_at_blocked:
                for security_id in security_ids:
                    if day_text >= listing_from[security_id]:
                        schedule[security_id][day_text] = None
                continue
        visible = _visible(relevant, mode, simulated, as_of_date)
        for security_id in sorted(security_ids):
            if day_text < listing_from[security_id]:
                continue
            listing, listing_defects, _info, _docs = _listing_for(
                security_id, visible, as_of_date,
            )
            region = _listing_region(day_text, first_seen.get(security_id), last_seen.get(security_id))
            for item in listing_defects:
                finding = dict(item)
                if region == "warmup" and finding.get("defect_type") == "missing_listing":
                    finding["defect_type"] = "warmup_listing_missing"
                    finding["explanation"] = (
                        "Security %s has no visible listing covering warmup session %s."
                        % (security_id, day_text)
                    )
                finding["security_id"] = security_id
                defects.append(finding)
            if listing is None or listing_defects:
                schedule[security_id][day_text] = None
                continue
            schedule[security_id][day_text] = {
                "symbol": (listing.get("symbol") or "").upper(),
                "exchange": (listing.get("exchange") or "").upper(),
            }
    meta = {
        "first_seen": dict(first_seen),
        "last_seen": dict(last_seen),
        "listing_from": dict(listing_from),
        "warmup_bars": warmup_n,
    }
    return schedule, defects, meta


def _listing_region(day_text, first_seen, last_seen):
    if first_seen and day_text < first_seen:
        return "warmup"
    if last_seen and day_text > last_seen:
        return "post_removal"
    if first_seen and last_seen and first_seen <= day_text <= last_seen:
        return "membership"
    return "membership"


def _session_visibility_as_of(day, mode):
    if mode == "session_date":
        return day
    session = session_on(day)
    if session.close is None:
        return None
    return dt.datetime.combine(day, session.close, IST)


def _listing_series_from_schedule(schedule):
    """Unique listing series and owners from the full security listing schedule."""
    listings = {}
    listing_owners = {}
    symbol_owners = {}
    for security_id, by_day in (schedule or {}).items():
        for listing in by_day.values():
            if not listing:
                continue
            symbol = listing["symbol"]
            exchange = listing["exchange"]
            listings[(symbol, exchange)] = {
                "symbol": symbol,
                "exchange": exchange,
                "segment": "EQ",
            }
            listing_owners.setdefault((symbol, exchange), set()).add(security_id)
            symbol_owners.setdefault(symbol, set()).add(security_id)
    return (
        [listings[key] for key in sorted(listings)],
        {
            "by_listing": {
                key: frozenset(owners) for key, owners in listing_owners.items()
            },
            "by_symbol": {
                symbol: frozenset(owners) for symbol, owners in symbol_owners.items()
            },
        },
    )


def _quality_defects_from_findings(findings):
    rows = []
    for item in findings or []:
        rows.append({
            "symbol": item.get("symbol"),
            "exchange": item.get("exchange"),
            "interval": item.get("interval"),
            "session_date": item.get("session_date"),
            "kind": item.get("defect_type") or item.get("kind"),
            "timestamp": None,
            "original_epoch": None,
            "detail": item.get("explanation") or item.get("detail"),
            "null_fields": [],
            "source": item.get("source") or "universe",
        })
    return rows


def _missing_listing_price_defects(schedule, frames, interval, meta=None):
    """Blocking defects when a resolved listing day has no candle for that security."""
    meta = meta or {}
    first_seen = meta.get("first_seen") or {}
    last_seen = meta.get("last_seen") or {}
    defects = []
    for security_id, by_day in (schedule or {}).items():
        frame = (frames or {}).get(security_id)
        bar_days = set()
        if frame is not None:
            for bar in frame.bars:
                bar_days.add(bar.ts.astimezone(IST).date().isoformat())
        for day, listing in by_day.items():
            if listing is None:
                continue
            if day in bar_days:
                continue
            region = _listing_region(day, first_seen.get(security_id), last_seen.get(security_id))
            if region == "warmup":
                kind = "warmup_price_missing"
                detail = (
                    "Security %s warmup listing %s/%s has no usable %s candle on %s."
                    % (security_id, listing["symbol"], listing["exchange"], interval, day)
                )
            elif region == "post_removal":
                kind = "listing_price_missing"
                detail = (
                    "Security %s listing %s/%s has no usable %s candle on %s."
                    % (security_id, listing["symbol"], listing["exchange"], interval, day)
                )
            else:
                # Membership-session gaps are reported by Stage 5 pass-2 member_price_missing.
                continue
            defects.append({
                "symbol": listing["symbol"],
                "exchange": listing["exchange"],
                "interval": interval,
                "session_date": day,
                "kind": kind,
                "timestamp": None,
                "original_epoch": None,
                "detail": detail,
                "null_fields": [],
                "source": "universe",
            })
    return defects


def _insufficient_warmup_defects(schedule, frames, meta):
    """Blocking defect when fewer than required warmup bars exist before first membership."""
    warmup_n = int((meta or {}).get("warmup_bars") or 0)
    if warmup_n <= 0:
        return []
    first_seen = (meta or {}).get("first_seen") or {}
    defects = []
    for security_id, join in first_seen.items():
        frame = (frames or {}).get(security_id)
        warmup_count = 0
        if frame is not None:
            for bar in frame.bars:
                day = bar.ts.astimezone(IST).date().isoformat()
                if day < join:
                    warmup_count += 1
        if warmup_count >= warmup_n:
            continue
        defects.append({
            "symbol": None,
            "exchange": None,
            "interval": None,
            "session_date": join,
            "kind": "insufficient_warmup_bars",
            "timestamp": None,
            "original_epoch": None,
            "detail": (
                "Security %s requires %s warmup bars before %s but only %s are available."
                % (security_id, warmup_n, join, warmup_count)
            ),
            "null_fields": [],
            "source": "universe",
        })
    return defects


def _merge_listing_quality(quality, listing_findings, price_defects):
    quality = dict(quality or {})
    defects = list(quality.get("defects") or [])
    defects.extend(_quality_defects_from_findings(listing_findings))
    defects.extend(price_defects or [])
    quality["defects"] = defects
    blocking_findings = [
        item for item in (listing_findings or [])
        if item.get("severity", BLOCKING) == BLOCKING
    ]
    if blocking_findings or price_defects:
        quality["complete"] = False
    quality["listing_defects"] = list(listing_findings or [])
    return quality


def resolve_store_provider(provider=None):
    """Return a storage-permitted provider name for store-backed PIT.

    Default is synthetic. Yahoo and any storage_permitted=false capability are
    configuration errors refused before candle reads.
    """
    text = DEFAULT_STORE_PROVIDER if provider in (None, "") else str(provider).strip()
    if not text:
        text = DEFAULT_STORE_PROVIDER
    key = text.lower()
    if key == YAHOO_CHART_CAPABILITY.provider or key == "yahoo":
        raise UniverseError(
            "store-backed PIT refuses provider yahoo: storage_permitted=false"
        )
    if key == "synthetic":
        capability = synthetic_capability()
    else:
        raise UniverseError(
            "store-backed PIT provider %s is not a known storage-permitted provider"
            % text
        )
    if capability.storage_permitted is not True:
        raise UniverseError(
            "store-backed PIT refuses provider %s: storage_permitted=false"
            % capability.provider
        )
    return capability.provider


def _store_candle_points(rows):
    """Convert public store candles into assess_window points. No synthesis."""
    points = []
    for row in rows or []:
        raw_ts = row.get("ts_ist") or row.get("ts_original")
        try:
            moment = dt.datetime.fromisoformat(str(raw_ts))
        except (TypeError, ValueError):
            continue
        if moment.tzinfo is None or moment.tzinfo.utcoffset(moment) is None:
            continue
        ts = ensure_ist(moment).replace(microsecond=0)
        null_fields = list(row.get("null_fields") or [])
        values = {}
        for name in ("open", "high", "low", "close", "volume"):
            if name in null_fields:
                values[name] = None
                continue
            values[name] = row.get(name)
        points.append({
            "epoch": int(ts.timestamp()),
            "ts": ts,
            "open": values["open"],
            "high": values["high"],
            "low": values["low"],
            "close": values["close"],
            "volume": values["volume"],
            "null_fields": null_fields,
        })
    points.sort(key=lambda item: item["ts"])
    return points


def load_listing_from_store(store, provider, symbol, exchange, interval, start, end, now=None):
    """Load one raw listing series from HistoryStore into backtest quality shape."""
    start = parse_date(start)
    end = parse_date(end)
    assert_calendar_covers(start, end)
    rows = store.candles_between(provider, symbol, exchange, interval, start, end)
    fetched_at = ensure_ist(now).isoformat() if now is not None else None
    if not rows:
        return {
            "symbol": symbol,
            "exchange": exchange,
            "interval": interval,
            "source": "history-store",
            "fetched_at": fetched_at,
            "available_start": None,
            "available_end": None,
            "complete": False,
            "note": "store series missing for published listing",
            "defects": [{
                "symbol": symbol,
                "exchange": exchange,
                "interval": interval,
                "session_date": None,
                "kind": "store_series_missing",
                "timestamp": None,
                "original_epoch": None,
                "detail": (
                    "no HistoryStore candles for %s/%s/%s/%s from %s to %s"
                    % (provider, symbol, exchange, interval, start.isoformat(), end.isoformat())
                ),
                "null_fields": [],
            }],
            "expected_breaks": [],
            "bars": [],
            "warmup_bars": [],
            "yahoo_symbol": None,
            "live": False,
            "delayed": True,
        }
    points = _store_candle_points(rows)
    asof = default_asof(start, end, now=now)
    quality = assess_window(
        symbol, exchange, interval, points, start, end, asof,
        "history-store", fetched_at,
    )
    quality["source"] = "history-store"
    quality["yahoo_symbol"] = None
    quality["live"] = False
    quality["delayed"] = True
    return quality


def load_pit_frames(prepared, interval, start, end, offline_payloads=None, now=None,
                    opening_range_interval=None, opening_payloads=None, warmup_bars=0,
                    history_store=None, store_provider=None):
    """Load listing series, then stitch one continuous Frame per security_id.

    When history_store is set, candles come only from HistoryStore (raw). Offline
    JSON and Yahoo are refused on that path. When history_store is omitted, the
    existing offline/Yahoo research path is unchanged.
    """
    store_mode = history_store is not None
    if store_mode and offline_payloads is not None:
        raise UniverseError(
            "store-backed PIT cannot combine history_store with offline payloads"
        )
    if store_mode and opening_payloads is not None:
        raise UniverseError(
            "store-backed PIT cannot combine history_store with opening offline payloads"
        )
    provider_name = None
    if store_mode:
        provider_name = resolve_store_provider(store_provider)
        prepared["store_provider"] = provider_name
        prepared["price_source"] = "history-store"
        note = prepared.get("universe_note") or ""
        if STORE_BACKED_NOTE not in note:
            prepared["universe_note"] = (
                (note + " " if note else "") + STORE_BACKED_NOTE
            ).strip()

    payloads = offline_payloads or {}
    range_payloads = opening_payloads or {}
    sessions = (prepared.get("pass1") or {}).get("sessions") or []
    visibility = prepared.get("membership_visibility_mode") or "session_date"
    schedule, listing_findings, schedule_meta = resolve_security_listing_schedule(
        sessions, prepared.get("security_rows") or [], visibility,
        warmup_bars=warmup_bars,
    )
    listing_series, owners_doc = _listing_series_from_schedule(schedule)
    if not listing_series:
        # Fall back to membership-derived listings when the schedule is empty.
        listing_series = prepared.get("listing_series") or []
        owners_doc = prepared.get("symbol_owners") or owners_doc
    listing_owners = owners_doc.get("by_listing") or {}
    symbol_owners = owners_doc.get("by_symbol") or owners_doc
    prepared["listing_schedule"] = schedule
    prepared["listing_series"] = listing_series
    prepared["symbol_owners"] = owners_doc
    prepared["listing_schedule_meta"] = schedule_meta
    load_start = parse_date(start)
    for day_text in (schedule_meta.get("listing_from") or {}).values():
        day = parse_date(day_text)
        if day < load_start:
            load_start = day
    parts = []
    listing_bars = {}
    listing_opening = {}
    for series in listing_series:
        symbol = series["symbol"]
        exchange = series["exchange"]
        owners = listing_owners.get((symbol, exchange)) or frozenset()
        security_id = next(iter(owners)) if len(owners) == 1 else None
        if store_mode:
            if len(owners) > 1:
                for owner in sorted(owners):
                    quality = load_listing_from_store(
                        history_store, provider_name, symbol, exchange, interval,
                        load_start, end, now=now,
                    )
                    parts.append(quality)
                    listing_bars[(symbol, exchange, owner)] = (
                        list(quality["warmup_bars"]) + list(quality["bars"])
                    )
                    if opening_range_interval:
                        opening = load_listing_from_store(
                            history_store, provider_name, symbol, exchange,
                            opening_range_interval, load_start, end, now=now,
                        )
                        parts.append(opening)
                        listing_opening[(symbol, exchange, owner)] = (
                            list(opening["warmup_bars"]) + list(opening["bars"])
                        )
                continue
            key = (symbol, exchange, security_id)
            quality = load_listing_from_store(
                history_store, provider_name, symbol, exchange, interval,
                load_start, end, now=now,
            )
            parts.append(quality)
            listing_bars[key] = list(quality["warmup_bars"]) + list(quality["bars"])
            listing_bars[(symbol, exchange, None)] = listing_bars[key]
            if opening_range_interval:
                opening = load_listing_from_store(
                    history_store, provider_name, symbol, exchange,
                    opening_range_interval, load_start, end, now=now,
                )
                parts.append(opening)
                listing_opening[key] = list(opening["warmup_bars"]) + list(opening["bars"])
                listing_opening[(symbol, exchange, None)] = listing_opening[key]
            continue
        if len(owners) > 1:
            if symbol in payloads:
                raise UniverseError(
                    "offline payload for %s is ambiguous across security identities %s"
                    % (symbol, ", ".join(sorted(owners)))
                )
            for owner in sorted(owners):
                owner_payload = payloads.get(owner)
                if owner_payload is None:
                    raise UniverseError(
                        "security-specific offline payload required for %s when ticker %s is shared"
                        % (owner, symbol)
                    )
                quality = load_symbol(
                    symbol, exchange, interval, load_start, end,
                    offline_payload=owner_payload, now=now,
                )
                parts.append(quality)
                listing_bars[(symbol, exchange, owner)] = (
                    list(quality["warmup_bars"]) + list(quality["bars"])
                )
                if opening_range_interval:
                    opening_payload = range_payloads.get(owner)
                    opening = load_symbol(
                        symbol, exchange, opening_range_interval, load_start, end,
                        offline_payload=opening_payload, now=now,
                    )
                    parts.append(opening)
                    listing_opening[(symbol, exchange, owner)] = (
                        list(opening["warmup_bars"]) + list(opening["bars"])
                    )
            continue
        payload = resolve_offline_payload(
            payloads, symbol, exchange=exchange, security_id=security_id,
            book_key=security_id, symbol_owners={"by_symbol": symbol_owners},
            prefer_listing=True,
        )
        key = (symbol, exchange, security_id)
        # When an offline map was supplied but this listing is absent, do not hit the network.
        if offline_payloads is not None and payload is None:
            listing_bars[key] = []
            listing_bars[(symbol, exchange, None)] = []
            parts.append({
                "symbol": symbol,
                "exchange": exchange,
                "interval": interval,
                "source": "offline-fixture",
                "fetched_at": None,
                "available_start": None,
                "available_end": None,
                "complete": False,
                "note": "missing offline payload for published listing",
                "defects": [{
                    "symbol": symbol,
                    "exchange": exchange,
                    "interval": interval,
                    "session_date": None,
                    "kind": "missing_offline_payload",
                    "timestamp": None,
                    "original_epoch": None,
                    "detail": "no offline payload for %s/%s" % (symbol, exchange),
                    "null_fields": [],
                }],
                "expected_breaks": [],
                "bars": [],
                "warmup_bars": [],
                "yahoo_symbol": None,
                "live": False,
                "delayed": True,
            })
            continue
        quality = load_symbol(
            symbol, exchange, interval, load_start, end,
            offline_payload=payload, now=now,
        )
        parts.append(quality)
        listing_bars[key] = list(quality["warmup_bars"]) + list(quality["bars"])
        listing_bars[(symbol, exchange, None)] = listing_bars[key]
        if opening_range_interval:
            opening_payload = resolve_offline_payload(
                range_payloads, symbol, exchange=exchange, security_id=security_id,
                book_key=security_id, symbol_owners={"by_symbol": symbol_owners},
                prefer_listing=True,
            )
            opening = load_symbol(
                symbol, exchange, opening_range_interval, load_start, end,
                offline_payload=opening_payload, now=now,
            )
            parts.append(opening)
            listing_opening[key] = list(opening["warmup_bars"]) + list(opening["bars"])
            listing_opening[(symbol, exchange, None)] = listing_opening[key]
    frames = assemble_security_frames(
        sessions, listing_bars, listing_opening, listing_schedule=schedule,
    )
    price_defects = _missing_listing_price_defects(
        schedule, frames, interval, meta=schedule_meta,
    )
    price_defects.extend(_insufficient_warmup_defects(schedule, frames, schedule_meta))
    quality = _merge_listing_quality(merge_quality(parts), listing_findings, price_defects)
    return frames, quality


def assemble_security_frames(sessions, listing_bars, listing_opening=None,
                             listing_schedule=None):
    """One Frame per security_id; bars taken from the Stage 5 listing each session.

    listing_schedule maps security_id -> session_date -> {symbol, exchange} or None.
    When provided, it covers warmup sessions before membership and sessions after removal.
    A None entry means the listing could not be resolved; stale ticker bars are not used.
    Pre-membership bars are for indicators only; membership gates still block entries.
    """
    listing_opening = listing_opening or {}
    by_day = {}
    security_ids = set()
    for session in sessions:
        day = session.get("session_date")
        if not day:
            continue
        members = {}
        for member in session.get("members") or []:
            security_id = member["security_id"]
            security_ids.add(security_id)
            members[security_id] = {
                "symbol": (member.get("symbol") or "").upper(),
                "exchange": (member.get("exchange") or "").upper(),
            }
        by_day[day] = members
    if listing_schedule is None:
        days = sorted(by_day)
        listing_schedule = _membership_carry_forward_schedule(by_day, days)
    else:
        for security_id in listing_schedule:
            security_ids.add(security_id)
    frames = {}
    for security_id in sorted(security_ids):
        bars = []
        opening_bars = []
        listing_by_session = {}
        display_symbol = None
        display_exchange = None
        security_schedule = listing_schedule.get(security_id) or {}
        days = sorted(set(by_day) | set(security_schedule))
        for day in days:
            listing = security_schedule.get(day)
            if listing is None:
                # Unresolved: never invent or reuse a stale ticker.
                continue
            symbol = listing["symbol"]
            exchange = listing["exchange"]
            listing_by_session[day] = {"symbol": symbol, "exchange": exchange}
            display_symbol, display_exchange = symbol, exchange
            series = (
                listing_bars.get((symbol, exchange, security_id))
                or listing_bars.get((symbol, exchange, None))
                or []
            )
            bar = _bar_on_session(series, day)
            if bar is not None:
                bars.append(bar)
            opening_series = (
                listing_opening.get((symbol, exchange, security_id))
                or listing_opening.get((symbol, exchange, None))
                or []
            )
            for item in opening_series:
                if item.ts.astimezone(IST).date().isoformat() == day:
                    opening_bars.append(item)
        frames[security_id] = Frame(
            display_symbol or security_id,
            display_exchange or "NSE",
            bars,
            opening_bars,
            security_id=security_id,
            book_key=security_id,
            listing_by_session=listing_by_session,
        )
    return frames


def _membership_carry_forward_schedule(by_day, days):
    """Legacy fallback when no Stage 5 schedule is supplied (tests only)."""
    schedule = {}
    security_ids = set()
    for members in by_day.values():
        security_ids.update(members)
    for security_id in security_ids:
        last_listing = None
        schedule[security_id] = {}
        for day in days:
            member = by_day[day].get(security_id)
            if member is not None:
                last_listing = {
                    "symbol": member["symbol"],
                    "exchange": member["exchange"],
                }
            if last_listing is None:
                continue
            schedule[security_id][day] = dict(last_listing)
    return schedule


def _bar_on_session(series, day):
    for bar in series:
        if bar.ts.astimezone(IST).date().isoformat() == day:
            return bar
    return None


def bars_to_price_candles(frames, interval):
    """Convert Frame bars into Stage 5 price-check candle dicts with per-session tickers."""
    rows = []
    for frame in frames.values():
        listing_by_session = getattr(frame, "listing_by_session", None) or {}
        for bar in frame.bars:
            day = bar.ts.astimezone(IST).date().isoformat()
            listing = listing_by_session.get(day) or {}
            symbol = listing.get("symbol") or frame.symbol
            exchange = listing.get("exchange") or frame.exchange
            rows.append({
                "session_date": day,
                "symbol": symbol,
                "exchange": exchange,
                "interval": interval,
                "open": bar.open,
                "high": bar.high,
                "low": bar.low,
                "close": bar.close,
                "volume": bar.volume,
                "null_fields": [],
                "security_id": frame.security_id,
            })
    return rows
