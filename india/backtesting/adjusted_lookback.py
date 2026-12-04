"""Stage 6 Checkpoint C.2-C.3.1. Rolling PIT adjusted lookback; raw execution; restatement.

Cache lifetime: in-memory for one backtest run. Entries are never mutated or
overwritten; a new cutoff or input fingerprint creates a new key. Process end
clears the cache. Invalidation is by key identity, not by in-place update.

Stage 4 lookback visibility remains known_from <= session_date (or aware
known_at <= cutoff). C.0.2 / C.3 pre-open restatement eligibility is separate:
known_from < ex_date, or aware known_at <= ex_open (no known_from fallback).

Open-position / pending boundary:

- Provably pre-open visible action crossing ex-open -> C.3 restates quantity and
  absolute prices with Stage 4 factors before the ex-date session executes.
- Action first visible on or after ex-date while an older position/pending
  remains -> freeze with corporate_action_visibility_after_ex_date (C.2.1).
- Flat books with no pending orders are not stopped solely for late visibility.
- New positions opened on/after ex-date are not treated as crossing ex-open.
- Fractional whole-share failure -> simulation halt (fractional_share_holding).
- Post-restatement factor change via correction -> simulation halt
  (corporate_action_correction_rebases_position).
- C.3.1: timestamp-wide plan/validate/apply; Fraction absolute prices; listing
  alias union for corporate-action discovery.

C.2.2 blocked Stage 4 view: never return raw bars as an adjusted strategy
prefix. Freeze the affected book and mark complete=false.

C.4.0: adjusted hash keys are composite
(security_id|symbol|exchange|interval|visibility_mode|cutoff), insert-only.
Run results expose frozen-book and restatement provenance without a manifest file.
"""

import datetime as dt
from collections import OrderedDict
from fractions import Fraction

from india.backtesting.corporate_restatement import (
    CONFLICTING_ACTION_ID_DEFECT,
    CORRECTION_REBASE_DEFECT,
    FRACTIONAL_SHARE_DEFECT,
    PENDING_INVALIDATED_DEFECT,
    apply_position_restatement,
    as_fraction,
    compound_factors,
    rebase_defect,
    records_canonically_equal,
    restate_pending_plan,
    restate_position_fields,
)
from india.backtesting.data import parse_date
from india.data.actions import METHODOLOGY, build_view, content_hash, decimal_rational, rational_text
from india.data.normalize import canonical_bytes, sha256_bytes
from india.market.calendar import IST, ensure_ist, session_on
from india.providers.yahoo import Bar

PRICE_BASIS_POLICY = "adjusted_lookback_raw_execution_v1"
AS_OF_POLICY = "rolling_pit_v1"
POSITION_BASIS_DEFECT = "unresolved_corporate_action_position_basis"
LATE_VISIBILITY_DEFECT = "corporate_action_visibility_after_ex_date"
ADJUSTED_VIEW_UNAVAILABLE = "adjusted_view_unavailable"

CACHE_LIFETIME_NOTE = (
    "Adjusted snapshots are cached in memory for a single backtest run. "
    "Cache keys include provider, listing, interval, visibility mode, exact "
    "as-of cutoff, lookback/window bounds, Stage 4 methodology, and the "
    "stored action-record fingerprint. Entries are insert-only; a later "
    "cutoff never overwrites an earlier snapshot. The cache does not persist "
    "to HistoryStore and is discarded when the run ends."
)


def cutoff_id(mode, session_date, decision_ts):
    """Deterministic cutoff identifier for the adjusted hash manifest."""
    if mode == "timestamp":
        return ensure_ist(decision_ts).replace(microsecond=0).isoformat()
    day = session_date.isoformat() if hasattr(session_date, "isoformat") else str(session_date)
    return day


def adjusted_hash_key(security_id, symbol, exchange, interval, visibility_mode, cutoff):
    """Stable composite key for per-listing, per-cutoff adjusted hashes (C.4.0).

    Distinct securities keep separate identities even when tickers match. Renames
    and exchange changes remain distinct via symbol/exchange. Insert-only storage
    keys on the full composite, never on cutoff alone.
    """
    return "|".join([
        security_id or "",
        (symbol or "").upper(),
        (exchange or "").upper(),
        interval or "",
        visibility_mode or "",
        str(cutoff),
    ])


def listing_raw_hash_key(provider, symbol, exchange, interval):
    """Stable key for a per-listing raw series hash."""
    return "|".join([
        provider or "",
        (symbol or "").upper(),
        (exchange or "").upper(),
        interval or "",
    ])


def decision_as_of(mode, session_date, decision_ts):
    """Stage 4 as_of for this decision. Timestamp mode never falls back to known_from."""
    if mode == "timestamp":
        return ensure_ist(decision_ts).replace(microsecond=0)
    if hasattr(session_date, "isoformat"):
        return session_date
    return parse_date(session_date)


def action_records_fingerprint(records):
    """Stable fingerprint of stored action records for one listing."""
    rows = []
    for record in records or []:
        rows.append({
            "action_id": record.get("action_id"),
            "event_id": record.get("event_id"),
            "symbol": record.get("symbol"),
            "exchange": record.get("exchange"),
            "method": record.get("method"),
            "terms": record.get("terms") or {},
            "ex_date": record.get("ex_date") or record.get("effective_date"),
            "effective_date": record.get("effective_date"),
            "known_from": record.get("known_from"),
            "known_at": record.get("known_at"),
            "source": record.get("source"),
            "corrects_action_id": record.get("corrects_action_id"),
            "supplied_price_factor": record.get("supplied_price_factor"),
            "supplied_volume_factor": record.get("supplied_volume_factor"),
        })
    rows.sort(key=lambda row: (row.get("action_id") or "", row.get("event_id") or ""))
    return sha256_bytes(canonical_bytes(rows))


def _adjusted_to_bar(row):
    """Strategy Bar from Stage 4 adjusted rational text. Exact rationals stay in hashes."""
    opened = row.get("ts_ist") or row.get("ts_original")
    ts = ensure_ist(dt.datetime.fromisoformat(str(opened))).replace(microsecond=0)
    values = {}
    for name in ("open", "high", "low", "close"):
        number = decimal_rational(row.get(name))
        values[name] = float(number) if number is not None else None
    volume = decimal_rational(row.get("volume"))
    if volume is None:
        vol_i = 0
    else:
        vol_i = int(volume) if volume.denominator == 1 else int(volume)
    if None in (values["open"], values["high"], values["low"], values["close"]):
        return None
    return Bar(ts, values["open"], values["high"], values["low"], values["close"], vol_i)


def _bar_ts_key(bar):
    return bar.ts.astimezone(IST).replace(microsecond=0)


def _adjusted_rows_by_timestamp(entry):
    """Map adjusted rows to timestamps. Rejects duplicates even when OHLC matches.

    Returns (by_ts, error_detail). by_ts values are Bar instances.
    """
    by_ts = {}
    rows = list(entry.get("view", {}).get("lookback_adjusted") or []) + list(
        entry.get("view", {}).get("adjusted") or []
    )
    for row in rows:
        bar = _adjusted_to_bar(row)
        if bar is None:
            return None, (
                "Adjusted candle at %s is unusable (null or invalid OHLC)."
                % (row.get("ts_ist") or row.get("ts_original") or "unknown",)
            )
        key = _bar_ts_key(bar)
        if key in by_ts:
            return None, (
                "Duplicate adjusted candle timestamp %s; adjusted strategy prefix "
                "requires exactly one candle per timestamp."
                % key.isoformat()
            )
        by_ts[key] = bar
    return by_ts, None


def align_adjusted_prefix(raw_prefix, entry):
    """Return adjusted bars aligned 1:1 with raw_prefix, or (None, detail).

    Never substitutes raw bars. Empty, partial, missing, duplicate, or misaligned
    adjusted history is unavailable when raw_prefix is non-empty.
    """
    raw_prefix = list(raw_prefix or [])
    if entry.get("blocked") or entry.get("view", {}).get("adjusted") is None:
        return None, (
            "Stage 4 adjusted view is blocked or unavailable; raw candles were not "
            "substituted into the adjusted strategy prefix."
        )
    if raw_prefix and not (
        entry.get("view", {}).get("adjusted") or entry.get("view", {}).get("lookback_adjusted")
    ):
        return None, (
            "Adjusted candle history is empty while the strategy prefix requires "
            "aligned adjusted bars; raw candles were not substituted."
        )
    by_ts, err = _adjusted_rows_by_timestamp(entry)
    if err is not None:
        return None, err
    out = []
    for raw in raw_prefix:
        key = _bar_ts_key(raw)
        adj = by_ts.get(key)
        if adj is None:
            return None, (
                "Missing adjusted candle for strategy timestamp %s; raw candles were "
                "not substituted into the adjusted strategy prefix."
                % key.isoformat()
            )
        out.append(adj)
    return out, None


def _alignment_defect(symbol, exchange, interval, session_date, detail):
    session_text = (
        session_date.isoformat() if hasattr(session_date, "isoformat") else str(session_date)
    )
    return {
        "symbol": symbol,
        "exchange": exchange,
        "interval": interval,
        "session_date": session_text,
        "kind": ADJUSTED_VIEW_UNAVAILABLE,
        "defect_type": ADJUSTED_VIEW_UNAVAILABLE,
        "timestamp": None,
        "original_epoch": None,
        "detail": detail,
        "explanation": detail,
        "null_fields": [],
        "severity": "blocking",
        "source": "adjusted_lookback",
    }


def snapshot_document(view, provider, symbol, exchange, interval, start, end, lookback_start):
    """Canonical adjusted snapshot for hashing. Raw store bytes are not written."""
    adjusted = list(view.get("adjusted") or []) if not view.get("blocked") else None
    lookback = list(view.get("lookback_adjusted") or []) if not view.get("blocked") else None
    return {
        "methodology_version": METHODOLOGY,
        "factor_policy": {
            "arithmetic": "rational",
            "rounding": "none",
            "methodology_version": METHODOLOGY,
        },
        "point_in_time": view.get("point_in_time"),
        "as_of": view.get("as_of"),
        "requested_start": parse_date(start).isoformat(),
        "requested_end": parse_date(end).isoformat(),
        "lookback_start": (
            None if not lookback_start else parse_date(lookback_start).isoformat()
        ),
        "symbol": symbol.upper(),
        "exchange": exchange.upper(),
        "interval": interval,
        "provider": provider,
        "actions": list(view.get("visible_actions") or []),
        "adjusted_candles": adjusted,
        "lookback_adjusted_candles": lookback,
        "defects": list(view.get("defects") or []),
        "information": list(view.get("information") or []),
        "complete": not bool(view.get("blocked")),
        "price_basis_policy": PRICE_BASIS_POLICY,
        "as_of_policy": AS_OF_POLICY,
    }


class RollingAdjustedLookback(object):
    """Per-run rolling PIT adjusted prefixes for strategy context only."""

    def __init__(self, store, provider, mode, interval, window_start, window_end,
                 lookback_start=None):
        if mode not in ("session_date", "timestamp"):
            raise ValueError("corporate_action_visibility_mode must be session_date or timestamp")
        self.store = store
        self.provider = provider
        self.mode = mode
        self.interval = interval
        self.window_start = parse_date(window_start)
        self.window_end = parse_date(window_end)
        self.lookback_start = parse_date(lookback_start) if lookback_start else self.window_start
        self._raw_cache = {}
        self._action_cache = {}
        self._snapshot_cache = {}
        self._hashes = OrderedDict()
        self.defects = []
        self.frozen_books = set()
        self._frozen_kind = {}
        self._frozen_detail = {}
        self.raw_rows_for_hash = []
        # book -> ex_date -> {price_factor_text, volume_factor_text, action_ids}
        self._restated = {}
        self.simulation_halt = False
        self.simulation_halt_kind = None

    def mark_frozen(self, book, kind, detail=None):
        """Record a frozen book once. Kind/detail are insert-only for that book."""
        self.frozen_books.add(book)
        if book not in self._frozen_kind:
            self._frozen_kind[book] = kind
        if book not in self._frozen_detail and detail is not None:
            self._frozen_detail[book] = detail

    def adjustment_records(self, symbol, exchange):
        key = (symbol.upper(), exchange.upper())
        if key not in self._action_cache:
            self._action_cache[key] = list(self.store.adjustment_records(symbol, exchange))
        return self._action_cache[key]

    def listing_aliases(self, frame):
        """Explicit (symbol, exchange) aliases from the security listing schedule."""
        aliases = []
        seen = set()
        for day in sorted(frame.listing_by_session or {}):
            listing = frame.listing_by_session.get(day) or {}
            symbol = (listing.get("symbol") or "").strip().upper()
            exchange = (listing.get("exchange") or "").strip().upper()
            if not symbol or not exchange:
                continue
            key = (symbol, exchange)
            if key in seen:
                continue
            seen.add(key)
            aliases.append(key)
        if not aliases:
            symbol = (frame.symbol or "").strip().upper()
            exchange = (frame.exchange or "").strip().upper()
            if symbol and exchange:
                aliases.append((symbol, exchange))
        return aliases

    def union_adjustment_records(self, frame):
        """Union Stage 4 records across listing aliases; dedupe by action_id only.

        Returns (records, defect_or_none). Conflicting same action_id fails closed.
        Distinct action_ids that share an event_id are preserved for Stage 4.
        """
        aliases = self.listing_aliases(frame)
        if not aliases:
            detail = (
                "No explicit listing aliases for security %s; corporate-action discovery "
                "cannot proceed." % (frame.security_id or frame.book_key or frame.symbol,)
            )
            return None, {
                "symbol": frame.symbol,
                "exchange": frame.exchange,
                "interval": self.interval,
                "session_date": None,
                "kind": CONFLICTING_ACTION_ID_DEFECT,
                "defect_type": CONFLICTING_ACTION_ID_DEFECT,
                "timestamp": None,
                "original_epoch": None,
                "detail": detail,
                "explanation": detail,
                "null_fields": [],
                "severity": "blocking",
                "source": "corporate_action",
            }
        by_id = {}
        for symbol, exchange in aliases:
            for record in self.adjustment_records(symbol, exchange):
                action_id = record.get("action_id")
                if not action_id:
                    continue
                prior = by_id.get(action_id)
                if prior is None:
                    by_id[action_id] = record
                    continue
                if records_canonically_equal(prior, record):
                    continue
                detail = (
                    "Conflicting corporate-action rows share action_id %s across listings "
                    "for security %s; none were applied."
                    % (action_id, frame.security_id or frame.book_key or frame.symbol)
                )
                return None, {
                    "symbol": symbol,
                    "exchange": exchange,
                    "interval": self.interval,
                    "session_date": None,
                    "kind": CONFLICTING_ACTION_ID_DEFECT,
                    "defect_type": CONFLICTING_ACTION_ID_DEFECT,
                    "timestamp": None,
                    "original_epoch": None,
                    "detail": detail,
                    "explanation": detail,
                    "null_fields": [],
                    "severity": "blocking",
                    "source": "corporate_action",
                    "action_ids": [action_id],
                }
        return list(by_id.values()), None

    def raw_candles(self, symbol, exchange):
        key = (self.provider, symbol.upper(), exchange.upper(), self.interval)
        if key not in self._raw_cache:
            rows = self.store.candles_between(
                self.provider, symbol, exchange, self.interval,
                self.lookback_start, self.window_end,
            )
            self._raw_cache[key] = list(rows)
            self.raw_rows_for_hash.extend(rows)
        return self._raw_cache[key]

    def _cache_key(self, symbol, exchange, as_of_text, action_fp, snap_end):
        return (
            self.provider,
            symbol.upper(),
            exchange.upper(),
            self.interval,
            self.mode,
            as_of_text,
            self.lookback_start.isoformat(),
            self.window_start.isoformat(),
            parse_date(snap_end).isoformat(),
            METHODOLOGY,
            action_fp,
        )

    def snapshot(self, symbol, exchange, as_of, snap_end=None, records=None):
        """Build or reuse an adjusted snapshot. Never mutates an existing entry."""
        if records is None:
            records = self.adjustment_records(symbol, exchange)
        else:
            records = list(records)
        action_fp = action_records_fingerprint(records)
        candles = self.raw_candles(symbol, exchange)
        # Convert public candles into the shape build_view expects (session_date/ts).
        view_candles = []
        for row in candles:
            item = dict(row)
            if "null_fields" not in item:
                item["null_fields"] = []
            view_candles.append(item)
        end = parse_date(snap_end or self.window_end)
        view = build_view(
            view_candles, records, self.mode, as_of, self.interval,
            self.window_start, end, symbol, exchange, self.lookback_start,
        )
        as_of_text = view.get("as_of")
        key = self._cache_key(symbol, exchange, as_of_text, action_fp, end)
        if key in self._snapshot_cache:
            return self._snapshot_cache[key]
        document = snapshot_document(
            view, self.provider, symbol, exchange, self.interval,
            self.window_start, end, self.lookback_start,
        )
        digest = content_hash(document)
        entry = {
            "key": key,
            "view": view,
            "document": document,
            "content_hash": digest,
            "as_of": as_of_text,
            "blocked": bool(view.get("blocked")),
            "defects": list(view.get("defects") or []),
        }
        self._snapshot_cache[key] = entry
        for item in entry["defects"]:
            if item not in self.defects:
                self.defects.append(item)
        return entry

    def snapshot_for_frame(self, frame, session_date, decision_ts, snap_end=None):
        """Snapshot using the security listing alias union for corporate actions."""
        symbol, exchange = frame.published_on(session_date)
        as_of = decision_as_of(self.mode, session_date, decision_ts)
        end = snap_end if snap_end is not None else session_date
        records, err = self.union_adjustment_records(frame)
        if err is not None:
            if err not in self.defects:
                self.defects.append(err)
            # Fail-closed empty view: blocked, no adjusted series.
            return {
                "key": None,
                "view": {
                    "blocked": True,
                    "adjusted": None,
                    "defects": [err],
                    "visible_actions": [],
                    "as_of": (
                        as_of.isoformat() if hasattr(as_of, "isoformat") else str(as_of)
                    ),
                },
                "document": None,
                "content_hash": None,
                "as_of": as_of.isoformat() if hasattr(as_of, "isoformat") else str(as_of),
                "blocked": True,
                "defects": [err],
            }
        return self.snapshot(symbol, exchange, as_of, snap_end=end, records=records)

    def record_cutoff_hash(self, cutoff, symbol, exchange, as_of, snap_end=None,
                           records=None, security_id=None):
        entry = self.snapshot(symbol, exchange, as_of, snap_end=snap_end, records=records)
        # Insert-only manifest: an identical composite key keeps its first hash.
        # Later-known corporate actions never overwrite an earlier recorded key.
        key = adjusted_hash_key(
            security_id, symbol, exchange, self.interval, self.mode, cutoff,
        )
        if key not in self._hashes and entry.get("content_hash"):
            self._hashes[key] = {
                "key": key,
                "security_id": security_id or "",
                "symbol": symbol.upper(),
                "exchange": exchange.upper(),
                "interval": self.interval,
                "visibility_mode": self.mode,
                "cutoff": str(cutoff),
                "content_hash": entry["content_hash"],
                "as_of": entry["as_of"],
                "complete": not entry["blocked"],
                "action_ids": sorted({
                    action.get("action_id")
                    for action in (entry["view"].get("visible_actions") or [])
                    if action.get("action_id")
                }),
                "blocking_findings": [
                    item.get("defect_type") or item.get("kind")
                    for item in entry["defects"]
                ],
            }
        return entry

    def _frame_records_or_defect(self, frame):
        records, err = self.union_adjustment_records(frame)
        if err is not None:
            if err not in self.defects:
                self.defects.append(err)
            return None, err
        return records, None

    def _snapshot_entry_for_frame(self, frame, session_date, decision_ts):
        """Build the Stage 4 snapshot entry used for strategy and freeze checks."""
        symbol, exchange = frame.published_on(session_date)
        as_of = decision_as_of(self.mode, session_date, decision_ts)
        cutoff = cutoff_id(self.mode, session_date, decision_ts)
        snap_end = session_date if hasattr(session_date, "isoformat") else parse_date(session_date)
        records, err = self._frame_records_or_defect(frame)
        if err is not None:
            return {
                "view": {
                    "blocked": True,
                    "adjusted": None,
                    "defects": [err],
                    "visible_actions": [],
                },
                "blocked": True,
                "defects": [err],
                "as_of": as_of.isoformat() if hasattr(as_of, "isoformat") else str(as_of),
                "content_hash": None,
            }, symbol, exchange
        entry = self.record_cutoff_hash(
            cutoff, symbol, exchange, as_of, snap_end=snap_end, records=records,
            security_id=frame.security_id,
        )
        return entry, symbol, exchange

    def strategy_prefix(self, frame, raw_prefix, session_date, decision_ts):
        """Adjusted Bars aligned to raw_prefix timestamps. Execution still uses raw bars.

        When Stage 4 blocks the view or adjusted bars cannot be aligned 1:1 with the
        raw prefix, returns (None, entry). Never substitutes raw bars into an
        adjusted prefix and never labels raw bars as adjusted_lookback.
        """
        entry, symbol, exchange = self._snapshot_entry_for_frame(
            frame, session_date, decision_ts,
        )
        aligned, detail = align_adjusted_prefix(raw_prefix, entry)
        if aligned is None:
            # Preserve original Stage 4 findings; otherwise record alignment failure.
            if entry.get("blocked") and entry.get("defects"):
                for item in entry["defects"]:
                    if item not in self.defects:
                        self.defects.append(item)
            else:
                defect = _alignment_defect(
                    symbol, exchange, self.interval, session_date, detail,
                )
                if defect not in self.defects:
                    self.defects.append(defect)
            entry = dict(entry)
            entry["blocked"] = True
            entry["alignment_detail"] = detail
            return None, entry
        return aligned, entry

    def freeze_if_blocked_view(self, frame, session_date, decision_ts, raw_prefix=None):
        """Freeze the book when Stage 4 adjusted view is blocked or unalignable.

        C.3.1.1: empty, partial, missing, duplicate, or misaligned adjusted history
        freezes the book before fills, stops, targets, or strategy. Preserves Stage 4
        findings. Returns the snapshot entry when frozen; None when usable.
        """
        entry, symbol, exchange = self._snapshot_entry_for_frame(
            frame, session_date, decision_ts,
        )
        prefix = list(raw_prefix) if raw_prefix is not None else []
        if raw_prefix is None:
            # Fallback: all frame bars through the decision session (daily-safe).
            day = parse_date(session_date)
            prefix = [
                bar for bar in frame.bars
                if bar.ts.astimezone(IST).date() <= day
            ]
        aligned, detail = align_adjusted_prefix(prefix, entry)
        if aligned is not None:
            return None
        if entry.get("blocked") and entry.get("defects"):
            for item in entry["defects"]:
                if item not in self.defects:
                    self.defects.append(item)
        else:
            defect = _alignment_defect(
                symbol, exchange, self.interval, session_date, detail,
            )
            if defect not in self.defects:
                self.defects.append(defect)
        book = frame.book_key
        self.mark_frozen(book, ADJUSTED_VIEW_UNAVAILABLE, detail)
        entry = dict(entry)
        entry["blocked"] = True
        entry["alignment_detail"] = detail
        return entry

    def visible_actions_at(self, symbol, exchange, session_date, decision_ts, records=None):
        """Stage 4-visible actions at the decision cutoff (lookback visibility only)."""
        as_of = decision_as_of(self.mode, session_date, decision_ts)
        entry = self.snapshot(symbol, exchange, as_of, snap_end=session_date, records=records)
        return list(entry["view"].get("visible_actions") or []), entry

    def visible_actions_for_frame(self, frame, session_date, decision_ts):
        """Visible actions using the security listing alias union."""
        symbol, exchange = frame.published_on(session_date)
        records, err = self._frame_records_or_defect(frame)
        if err is not None:
            return [], {
                "view": {"blocked": True, "adjusted": None, "defects": [err], "visible_actions": []},
                "blocked": True,
                "defects": [err],
            }
        return self.visible_actions_at(
            symbol, exchange, session_date, decision_ts, records=records,
        )

    def actions_becoming_effective(self, symbol, exchange, session_date, decision_ts):
        """Visible actions with ex_date on this session (compat helper for on-time checks)."""
        day = session_date.isoformat() if hasattr(session_date, "isoformat") else str(session_date)
        visible, _entry = self.visible_actions_at(symbol, exchange, session_date, decision_ts)
        return [
            action for action in visible
            if (action.get("ex_date") or action.get("effective_date")) == day
        ]

    def pre_open_visible(self, action, ex_date):
        """C.0.2 pre-open eligibility. Distinct from Stage 4 lookback visibility.

        session_date: known_from < ex_date (equality does not prove pre-open knowledge).
        timestamp: aware known_at <= ex_open; never falls back to known_from.
        """
        ex_day = parse_date(ex_date)
        if self.mode == "session_date":
            known = action.get("known_from")
            if not known:
                return False
            return parse_date(known) < ex_day
        raw = action.get("known_at")
        if raw is None or (isinstance(raw, str) and not str(raw).strip()):
            return False
        try:
            moment = raw if isinstance(raw, dt.datetime) else dt.datetime.fromisoformat(str(raw))
        except ValueError:
            return False
        if moment.tzinfo is None or moment.tzinfo.utcoffset(moment) is None:
            return False
        moment = ensure_ist(moment).replace(microsecond=0)
        session = session_on(ex_day)
        if session.open is None:
            return False
        ex_open = dt.datetime.combine(ex_day, session.open, IST)
        return moment <= ex_open

    def _crossed_ex_open(self, ex_date, session_date, entry_session, pending_signal_session,
                         has_position, has_pending):
        """True when an older position or pending order remains exposed across ex-open."""
        ex_day = parse_date(ex_date)
        session_day = parse_date(session_date)
        if session_day < ex_day:
            return False
        if has_position and entry_session not in (None, ""):
            # Positions opened on/after ex-date are not "crossing" the ex-open.
            if parse_date(entry_session) < ex_day:
                return True
        if has_pending and pending_signal_session not in (None, ""):
            if parse_date(pending_signal_session) < ex_day:
                return True
        return False

    def _applied_actions_for_ex(self, visible, ex_date):
        """Visible, non-pending, applied Stage 4 actions for one ex-date."""
        day = parse_date(ex_date).isoformat()
        out = []
        for action in visible or []:
            if action.get("pending"):
                continue
            if action.get("applied") is False:
                continue
            ex_text = action.get("ex_date") or action.get("effective_date")
            if not ex_text or parse_date(ex_text).isoformat() != day:
                continue
            if action.get("price_factor") in (None, "") or action.get("volume_factor") in (None, ""):
                continue
            # Superseded originals are documented with role superseded and applied false;
            # keep only economically applied rows (corrections or originals).
            if action.get("role") == "superseded":
                continue
            out.append(action)
        return out

    def compound_factors_for_ex(self, symbol, exchange, session_date, decision_ts, ex_date):
        visible, _entry = self.visible_actions_at(symbol, exchange, session_date, decision_ts)
        actions = self._applied_actions_for_ex(visible, ex_date)
        if not actions:
            return None
        return compound_factors(actions)

    def check_correction_rebase(self, frame, session_date, decision_ts):
        """Halt when a later-visible correction changes factors already restated."""
        book = frame.book_key
        recorded = self._restated.get(book) or {}
        if not recorded:
            return None
        symbol, exchange = frame.published_on(session_date)
        session_text = (
            session_date.isoformat() if hasattr(session_date, "isoformat") else str(session_date)
        )
        visible, entry = self.visible_actions_for_frame(frame, session_date, decision_ts)
        if entry.get("blocked") and not visible:
            # Alias/identity failure is handled as blocked view elsewhere.
            return None
        for ex_date, prior in recorded.items():
            actions = self._applied_actions_for_ex(visible, ex_date)
            if not actions:
                continue
            current = compound_factors(actions)
            if (
                current["price_factor_text"] == prior["price_factor_text"]
                and current["volume_factor_text"] == prior["volume_factor_text"]
            ):
                continue
            detail = (
                "Corporate-action correction for %s/%s changes restated factors on ex-date %s "
                "from price=%s volume=%s to price=%s volume=%s. Earlier portfolio snapshots "
                "are not rewritten (C.3)."
                % (
                    symbol, exchange, ex_date,
                    prior["price_factor_text"], prior["volume_factor_text"],
                    current["price_factor_text"], current["volume_factor_text"],
                )
            )
            defect = rebase_defect(symbol, exchange, self.interval, session_text, detail)
            self.defects.append(defect)
            self.simulation_halt = True
            self.simulation_halt_kind = CORRECTION_REBASE_DEFECT
            return defect
        return None

    def check_position_basis(self, frame, session_date, decision_ts, has_position, has_pending,
                             entry_session=None, pending_signal_session=None):
        """Late-known / unresolved position-basis freeze (C.2.1). Ontime ex uses C.3 restate."""
        if not (has_position or has_pending):
            return None
        book = frame.book_key
        if book in self.frozen_books:
            return self._frozen_kind.get(book) or POSITION_BASIS_DEFECT
        symbol, exchange = frame.published_on(session_date)
        visible, _entry = self.visible_actions_for_frame(frame, session_date, decision_ts)
        session_day = parse_date(session_date)
        hits = []
        kind = None
        for action in visible:
            if action.get("pending"):
                continue
            ex_text = action.get("ex_date") or action.get("effective_date")
            if not ex_text:
                continue
            ex_day = parse_date(ex_text)
            if session_day < ex_day:
                continue
            if not self._crossed_ex_open(
                ex_text, session_date, entry_session, pending_signal_session,
                has_position, has_pending,
            ):
                continue
            pre_open = self.pre_open_visible(action, ex_text)
            if pre_open and session_day == ex_day:
                # C.3 restates on this boundary; do not freeze here.
                continue
            restated = (self._restated.get(book) or {}).get(ex_day.isoformat())
            if not pre_open:
                # Already restated this ex: later-visible corrections are handled by
                # check_correction_rebase (identical factors are allowed).
                if restated is not None:
                    continue
                hit_kind = LATE_VISIBILITY_DEFECT
            else:
                # Pre-open visible after ex without a recorded restatement - fail closed.
                if restated is not None:
                    continue
                hit_kind = POSITION_BASIS_DEFECT
            hits.append(action)
            kind = hit_kind if kind is None else (
                LATE_VISIBILITY_DEFECT
                if LATE_VISIBILITY_DEFECT in (kind, hit_kind)
                else kind
            )
        if not hits:
            return None
        if kind == LATE_VISIBILITY_DEFECT:
            detail = (
                "Corporate action for %s/%s became visible on or after ex-date %s while a "
                "position or pending order that crossed the ex-date open remains; "
                "adjusted lookback and raw position basis are incompatible. "
                "C.2.1 stops the book without restating quantity, entry, stop, or target."
                % (
                    symbol,
                    exchange,
                    hits[0].get("ex_date") or hits[0].get("effective_date"),
                )
            )
        else:
            detail = (
                "Corporate action is effective after ex-date open for %s/%s without a C.3 "
                "restatement; unresolved_corporate_action_position_basis remains blocking."
                % (symbol, exchange)
            )
        self.mark_frozen(book, kind, detail)
        defect = {
            "symbol": symbol,
            "exchange": exchange,
            "interval": self.interval,
            "session_date": (
                session_date.isoformat() if hasattr(session_date, "isoformat") else str(session_date)
            ),
            "kind": kind,
            "defect_type": kind,
            "timestamp": None,
            "original_epoch": None,
            "detail": detail,
            "explanation": detail,
            "null_fields": [],
            "severity": "blocking",
            "source": "corporate_action",
            "action_ids": sorted({item.get("action_id") for item in hits if item.get("action_id")}),
        }
        self.defects.append(defect)
        return defect

    def plan_book_restatement(self, frame, session_date, decision_ts, portfolio, pending,
                              entry_session=None, pending_signal_session=None):
        """Side-effect-free restatement plan for one book at the current timestamp.

        Does not mutate portfolio, pending, defects, or _restated.
        Returns a plan dict with action 'none' | 'plan' | 'fractional' | 'blocked_identity'.
        """
        book = frame.book_key
        if self.simulation_halt or book in self.frozen_books:
            return {"action": "none", "book": book}
        has_position = book in portfolio.positions
        has_pending = book in pending
        if not (has_position or has_pending):
            return {"action": "none", "book": book}
        symbol, exchange = frame.published_on(session_date)
        visible, entry = self.visible_actions_for_frame(frame, session_date, decision_ts)
        if entry.get("blocked") and not visible and entry.get("defects"):
            kinds = {
                item.get("defect_type") or item.get("kind")
                for item in entry.get("defects") or []
            }
            if CONFLICTING_ACTION_ID_DEFECT in kinds:
                return {
                    "action": "blocked_identity",
                    "book": book,
                    "symbol": symbol,
                    "exchange": exchange,
                    "defects": list(entry.get("defects") or []),
                }
        session_day = parse_date(session_date)
        session_text = session_day.isoformat()
        by_ex = {}
        for action in visible:
            if action.get("pending"):
                continue
            ex_text = action.get("ex_date") or action.get("effective_date")
            if not ex_text:
                continue
            ex_day = parse_date(ex_text)
            if session_day != ex_day:
                continue
            if not self.pre_open_visible(action, ex_text):
                continue
            if not self._crossed_ex_open(
                ex_text, session_date, entry_session, pending_signal_session,
                has_position, has_pending,
            ):
                continue
            by_ex.setdefault(ex_day.isoformat(), []).append(action)
        if not by_ex:
            return {"action": "none", "book": book}
        prior = dict(self._restated.get(book) or {})
        steps = []
        # Plan against a virtual position/pending copy so multi-ex same-day compounds
        # stay side-effect-free and consistent.
        virtual_position = (
            dict(portfolio.positions[book]) if book in portfolio.positions else None
        )
        virtual_pending = dict(pending[book]) if book in pending else None
        have_pending = book in pending
        for ex_date, actions in sorted(by_ex.items()):
            if ex_date in prior:
                continue
            applied = [
                action for action in self._applied_actions_for_ex(actions, ex_date)
            ]
            if not applied:
                applied = [
                    action for action in actions
                    if action.get("role") != "superseded"
                    and action.get("price_factor") not in (None, "")
                    and action.get("volume_factor") not in (None, "")
                ]
            if not applied:
                continue
            factors = compound_factors(applied)
            position_updates = None
            if virtual_position is not None:
                position_updates, err = restate_position_fields(
                    virtual_position,
                    factors["price_factor"],
                    factors["volume_factor"],
                )
                if err is not None:
                    defect = {
                        "symbol": symbol,
                        "exchange": exchange,
                        "interval": self.interval,
                        "session_date": session_text,
                        "kind": FRACTIONAL_SHARE_DEFECT,
                        "defect_type": FRACTIONAL_SHARE_DEFECT,
                        "timestamp": None,
                        "original_epoch": None,
                        "detail": err["detail"],
                        "explanation": err["detail"],
                        "null_fields": [],
                        "severity": "blocking",
                        "source": "corporate_action",
                        "action_ids": list(factors["action_ids"]),
                    }
                    return {
                        "action": "fractional",
                        "book": book,
                        "symbol": symbol,
                        "exchange": exchange,
                        "defect": defect,
                    }
                virtual_position = dict(virtual_position)
                virtual_position.update(position_updates)
            pending_status = "unchanged"
            pending_updated = virtual_pending
            pending_defect = None
            if have_pending and virtual_pending is not None:
                pending_status, pending_updated, pending_defect = restate_pending_plan(
                    virtual_pending, factors["price_factor"],
                )
                if pending_status == "invalidate":
                    virtual_pending = None
                    have_pending = False
                elif pending_status == "ok":
                    virtual_pending = pending_updated
            steps.append({
                "ex_date": ex_date,
                "factors": factors,
                "position_updates": position_updates,
                "pending_status": pending_status,
                "pending_updated": pending_updated if pending_status == "ok" else None,
                "pending_defect": pending_defect,
                "invalidate_pending": pending_status == "invalidate",
            })
            prior[ex_date] = {
                "price_factor_text": factors["price_factor_text"],
                "volume_factor_text": factors["volume_factor_text"],
                "action_ids": list(factors["action_ids"]),
            }
        if not steps:
            return {"action": "none", "book": book}
        return {
            "action": "plan",
            "book": book,
            "symbol": symbol,
            "exchange": exchange,
            "session_date": session_text,
            "steps": steps,
            "had_pending": book in pending,
        }

    def restate_at_timestamp(self, book_contexts, portfolio, pending):
        """C.3.1: plan -> validate -> apply restatement for every book at one timestamp.

        book_contexts: iterable of dicts with frame, session_date, decision_ts,
        entry_session, pending_signal_session. Applies nothing when any plan is
        fractional. Earlier timestamps' restatements remain intact.
        """
        if self.simulation_halt:
            return {"action": "none"}
        plans = []
        for ctx in book_contexts:
            plan = self.plan_book_restatement(
                ctx["frame"], ctx["session_date"], ctx["decision_ts"],
                portfolio, pending,
                entry_session=ctx.get("entry_session"),
                pending_signal_session=ctx.get("pending_signal_session"),
            )
            if plan.get("action") == "none":
                continue
            plans.append(plan)
        if not plans:
            return {"action": "none"}
        # Validate: any fractional or identity block aborts the whole timestamp.
        for plan in plans:
            if plan.get("action") == "fractional":
                defect = plan["defect"]
                self.defects.append(defect)
                self.simulation_halt = True
                self.simulation_halt_kind = FRACTIONAL_SHARE_DEFECT
                return {"action": "fractional_stop", "defect": defect}
            if plan.get("action") == "blocked_identity":
                for item in plan.get("defects") or []:
                    if item not in self.defects:
                        self.defects.append(item)
                self.simulation_halt = True
                self.simulation_halt_kind = CONFLICTING_ACTION_ID_DEFECT
                return {"action": "identity_stop", "defects": plan.get("defects")}
        # Apply all planned steps together.
        pending_defects = []
        for plan in plans:
            book = plan["book"]
            prior = self._restated.setdefault(book, {})
            for step in plan["steps"]:
                if step["position_updates"] is not None and book in portfolio.positions:
                    apply_position_restatement(
                        portfolio.positions[book], step["position_updates"],
                    )
                if step["invalidate_pending"]:
                    defect = {
                        "symbol": plan["symbol"],
                        "exchange": plan["exchange"],
                        "interval": self.interval,
                        "session_date": plan["session_date"],
                        "kind": PENDING_INVALIDATED_DEFECT,
                        "defect_type": PENDING_INVALIDATED_DEFECT,
                        "timestamp": None,
                        "original_epoch": None,
                        "detail": step["pending_defect"]["detail"],
                        "explanation": step["pending_defect"]["detail"],
                        "null_fields": [],
                        "severity": "blocking",
                        "source": "corporate_action",
                        "action_ids": list(step["factors"]["action_ids"]),
                    }
                    pending_defects.append(defect)
                    self.defects.append(defect)
                    pending.pop(book, None)
                elif step["pending_status"] == "ok" and plan.get("had_pending"):
                    pending[book] = step["pending_updated"]
                prior[step["ex_date"]] = {
                    "price_factor_text": step["factors"]["price_factor_text"],
                    "volume_factor_text": step["factors"]["volume_factor_text"],
                    "action_ids": list(step["factors"]["action_ids"]),
                }
        if pending_defects:
            return {"action": "pending_invalidated", "defects": pending_defects}
        return {"action": "restated", "books": [plan["book"] for plan in plans]}

    def restate_book_at_ex(self, frame, session_date, decision_ts, portfolio, pending,
                           entry_session=None, pending_signal_session=None):
        """Compatibility wrapper: single-book timestamp transaction."""
        return self.restate_at_timestamp(
            [{
                "frame": frame,
                "session_date": session_date,
                "decision_ts": decision_ts,
                "entry_session": entry_session,
                "pending_signal_session": pending_signal_session,
            }],
            portfolio,
            pending,
        )

    def adjusted_dataset_hashes(self):
        """Composite-key -> hash meta, ordered for stable serialization (C.4.0)."""
        return OrderedDict(
            (key, self._hashes[key])
            for key in sorted(self._hashes)
        )

    def _raw_row_document(self, row):
        return {
            "provider": row.get("provider"),
            "symbol": row.get("symbol"),
            "exchange": row.get("exchange"),
            "interval": row.get("interval"),
            "ts_ist": row.get("ts_ist"),
            "session_date": row.get("session_date"),
            "open": row.get("open"),
            "high": row.get("high"),
            "low": row.get("low"),
            "close": row.get("close"),
            "volume": row.get("volume"),
            "null_fields": list(row.get("null_fields") or []),
            "price_basis": row.get("price_basis"),
        }

    def raw_dataset_hash(self):
        rows = [self._raw_row_document(row) for row in self.raw_rows_for_hash]
        rows.sort(key=lambda item: (
            item.get("provider") or "",
            item.get("symbol") or "",
            item.get("exchange") or "",
            item.get("interval") or "",
            item.get("ts_ist") or "",
        ))
        return sha256_bytes(canonical_bytes(rows))

    def per_listing_raw_hashes(self):
        """Per-listing raw series hashes for listings loaded into this lookback."""
        grouped = {}
        for row in self.raw_rows_for_hash:
            key = listing_raw_hash_key(
                row.get("provider") or self.provider,
                row.get("symbol"),
                row.get("exchange"),
                row.get("interval") or self.interval,
            )
            grouped.setdefault(key, []).append(self._raw_row_document(row))
        out = OrderedDict()
        for key in sorted(grouped):
            rows = grouped[key]
            rows.sort(key=lambda item: (item.get("ts_ist") or "", item.get("session_date") or ""))
            sample = rows[0]
            out[key] = {
                "key": key,
                "provider": sample.get("provider") or self.provider,
                "symbol": sample.get("symbol"),
                "exchange": sample.get("exchange"),
                "interval": sample.get("interval") or self.interval,
                "content_hash": sha256_bytes(canonical_bytes(rows)),
                "bar_count": len(rows),
            }
        return out

    def frozen_book_summaries(self):
        """Structured freeze provenance for the run result."""
        rows = []
        for book in sorted(self.frozen_books):
            rows.append({
                "book_key": book,
                "kind": self._frozen_kind.get(book),
                "detail": self._frozen_detail.get(book),
            })
        return rows

    def restatement_event_summaries(self):
        """Corporate-action restatement events applied during the run."""
        rows = []
        for book in sorted(self._restated):
            by_ex = self._restated.get(book) or {}
            for ex_date in sorted(by_ex):
                meta = by_ex[ex_date]
                rows.append({
                    "book_key": book,
                    "ex_date": ex_date,
                    "price_factor_text": meta.get("price_factor_text"),
                    "volume_factor_text": meta.get("volume_factor_text"),
                    "action_ids": list(meta.get("action_ids") or []),
                })
        return rows

    def provenance(self):
        adjusted = OrderedDict()
        for key, meta in self.adjusted_dataset_hashes().items():
            adjusted[key] = {
                "key": key,
                "security_id": meta["security_id"],
                "symbol": meta["symbol"],
                "exchange": meta["exchange"],
                "interval": meta["interval"],
                "visibility_mode": meta["visibility_mode"],
                "cutoff": meta["cutoff"],
                "content_hash": meta["content_hash"],
                "as_of": meta["as_of"],
                "complete": meta["complete"],
                "action_ids": list(meta["action_ids"]),
                "blocking_findings": list(meta["blocking_findings"]),
            }
        return {
            "price_basis_policy": PRICE_BASIS_POLICY,
            "as_of_policy": AS_OF_POLICY,
            "corporate_action_methodology": METHODOLOGY,
            "corporate_action_visibility_mode": self.mode,
            "cache_lifetime": CACHE_LIFETIME_NOTE,
            "raw_dataset_hash": self.raw_dataset_hash(),
            "per_listing_raw_hashes": self.per_listing_raw_hashes(),
            "adjusted_dataset_hashes": adjusted,
            "frozen_books": self.frozen_book_summaries(),
            "corporate_action_restatements": self.restatement_event_summaries(),
            "simulation_halt": bool(self.simulation_halt),
            "simulation_halt_kind": self.simulation_halt_kind,
        }
