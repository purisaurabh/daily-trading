"""Derived split and bonus views.

Raw candles stay untouched. Every adjusted value is an exact reduced
rational computed from the stored terms. Session-date mode follows
known_from. Timestamp mode follows known_at and the completed-candle grid.
"""

import datetime as dt
from fractions import Fraction

from india.backtesting.data import (
    DataError,
    expected_intraday_starts,
    interval_seconds,
    parse_date,
)
from india.data.normalize import canonical_bytes, sha256_bytes
from india.market.calendar import IST, CalendarError, ensure_ist, session_on

METHODOLOGY = "corporate-actions-v1-split-bonus"
FACTOR_POLICY = {
    "arithmetic": "rational",
    "rounding": "none",
    "serialization": "reduced-integer-numerator-denominator",
    "methodology_version": METHODOLOGY,
}
OHLC = ("open", "high", "low", "close", "volume")


def rational_text(value):
    """Reduced numerator/denominator. The denominator is positive."""
    number = Fraction(value)
    return "%d/%d" % (number.numerator, number.denominator)


def decimal_rational(text):
    """Parse a stored decimal string exactly. Floats are rejected."""
    if text is None:
        return None
    if isinstance(text, bool) or isinstance(text, float):
        return None
    if isinstance(text, Fraction):
        return text
    if isinstance(text, int):
        return Fraction(text)
    value = str(text).strip()
    if not value or "e" in value.lower():
        return None
    try:
        return Fraction(value)
    except (ValueError, ZeroDivisionError):
        return None


def positive_integer(value):
    if isinstance(value, bool) or isinstance(value, float):
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, str):
        token = value.strip()
        if token.isdigit():
            number = int(token)
            return number if number > 0 else None
    return None


def split_factors(old_shares, new_shares):
    old_n = positive_integer(old_shares)
    new_n = positive_integer(new_shares)
    if old_n is None or new_n is None:
        return None
    return Fraction(old_n, new_n), Fraction(new_n, old_n)


def bonus_factors(old_shares, bonus_shares):
    old_n = positive_integer(old_shares)
    bonus_n = positive_integer(bonus_shares)
    if old_n is None or bonus_n is None:
        return None
    total = old_n + bonus_n
    return Fraction(old_n, total), Fraction(total, old_n)


def content_hash(document):
    return sha256_bytes(canonical_bytes(document))


def build_view(candles, records, mode, as_of, interval, start, end, symbol, exchange,
               lookback_start=None):
    """Adjusted view for one symbol. Candles are not modified."""
    start = parse_date(start)
    end = parse_date(end)
    lookback = parse_date(lookback_start) if lookback_start else None
    symbol = symbol.upper()
    exchange = exchange.upper()
    interpreted = _interpret_as_of(mode, as_of)
    defects = []
    if interpreted["error"] is not None:
        defects.append(_defect(
            symbol, exchange, interval, interpreted["error"], interpreted["explanation"],
        ))
        return _empty(mode, interpreted.get("text"), defects)
    simulated = interpreted["value"]
    as_of_date = interpreted["date"]
    as_of_text = interpreted["text"]
    if mode == "timestamp":
        for record in records:
            problem = _known_at_problem(record)
            if problem is not None:
                defects.append(_defect(
                    symbol, exchange, interval, problem,
                    "Timestamp visibility cannot be established for action %s. "
                    "known_from was not used as a substitute." % record.get("action_id"),
                    action_id=record.get("action_id"),
                ))
        if defects:
            eligible, extra = _select_candles(
                candles, interval, mode, simulated, as_of_date, start, end, lookback, symbol, exchange,
            )
            defects.extend(extra)
            raw_requested, raw_lookback = _split_raw(eligible, start)
            result = _empty(mode, as_of_text, defects, eligible_timestamps=_opens(eligible))
            result["raw_candles"] = raw_requested
            result["lookback_raw_candles"] = raw_lookback
            result["as_of_date"] = as_of_date.isoformat()
            return result
    visible, hidden_reason = _visible_records(records, mode, simulated, as_of_date)
    if hidden_reason is not None:
        defects.append(_defect(symbol, exchange, interval, hidden_reason[0], hidden_reason[1]))
        return _empty(mode, as_of_text, defects)
    eligible, select_defects = _select_candles(
        candles, interval, mode, simulated, as_of_date, start, end, lookback, symbol, exchange,
    )
    defects.extend(select_defects)
    active, action_defects, information, visible_documents = _resolve(visible, records, as_of_date, symbol, exchange, interval)
    defects.extend(action_defects)
    blocked = bool(defects)
    adjusted = None
    lookback_adjusted = None
    if not blocked:
        adjusted, lookback_adjusted = _apply(eligible, active, start, symbol, exchange, interval)
    raw_requested, raw_lookback = _split_raw(eligible, start)
    return {
        "blocked": blocked,
        "defects": defects,
        "information": information,
        "eligible_timestamps": _opens(eligible),
        "raw_candles": raw_requested,
        "lookback_raw_candles": raw_lookback,
        "adjusted": adjusted,
        "lookback_adjusted": lookback_adjusted,
        "visible_actions": visible_documents,
        "point_in_time": mode,
        "as_of": as_of_text,
        "as_of_date": as_of_date.isoformat(),
    }


def adjusted_document(view, quality, provenance, observations, price_basis, versions,
                      symbol, exchange, interval, provider, start, end, lookback_start,
                      quality_rules, corporate_action_records, conflicts):
    """Canonical adjusted snapshot. Adjusted candles are omitted when incomplete."""
    defects = list(view["defects"]) + list(quality.get("defects") or [])
    warnings = list(quality.get("warnings") or [])
    information = list(view["information"]) + list(quality.get("information") or [])
    complete = not any(item.get("severity") == "blocking" for item in defects)
    adjusted = view["adjusted"] if complete else None
    lookback_adjusted = view["lookback_adjusted"] if complete else None
    document = {
        "methodology_version": METHODOLOGY,
        "factor_policy": dict(FACTOR_POLICY),
        "point_in_time": view["point_in_time"],
        "as_of": view["as_of"],
        "requested_start": parse_date(start).isoformat(),
        "requested_end": parse_date(end).isoformat(),
        "lookback_start": None if not lookback_start else parse_date(lookback_start).isoformat(),
        "symbol": symbol.upper(),
        "exchange": exchange.upper(),
        "interval": interval,
        "provider": provider,
        "price_basis": sorted(set(price_basis)),
        "schema_version": versions["schema_version"],
        "normalizer_version": versions["normalizer_version"],
        "calendar_version": versions["calendar_version"],
        "quality_rules": {
            "zero_volume_run": quality_rules["zero_volume_run"],
            "discontinuity_pct": quality_rules["discontinuity_pct"],
        },
        "raw_candles": view["raw_candles"],
        "lookback_raw_candles": view["lookback_raw_candles"],
        "observations": observations,
        "provenance": provenance,
        "corporate_action_records": list(corporate_action_records),
        "actions": view["visible_actions"],
        "conflicts": list(conflicts),
        "adjusted_candles": adjusted,
        "lookback_adjusted_candles": lookback_adjusted,
        "defects": _sort_rows(defects),
        "warnings": _sort_rows(warnings),
        "information": _sort_rows(information),
        "complete": complete,
    }
    return document, complete, adjusted, lookback_adjusted


def _empty(mode, as_of_text, defects, eligible_timestamps=None):
    return {
        "blocked": True,
        "defects": defects,
        "information": [],
        "eligible_timestamps": list(eligible_timestamps or []),
        "raw_candles": [],
        "lookback_raw_candles": [],
        "adjusted": None,
        "lookback_adjusted": None,
        "visible_actions": [],
        "point_in_time": mode if mode in ("session_date", "timestamp") else None,
        "as_of": as_of_text,
        "as_of_date": None,
    }


def _interpret_as_of(mode, as_of):
    if mode not in ("session_date", "timestamp"):
        return {"error": "unsupported_visibility_mode", "explanation": "Visibility mode must be session_date or timestamp.", "value": None, "date": None, "text": None}
    if mode == "session_date":
        if isinstance(as_of, dt.datetime):
            moment = as_of
            if moment.tzinfo is not None and moment.tzinfo.utcoffset(moment) is not None:
                moment = ensure_ist(moment)
            day = moment.date()
        else:
            day = parse_date(as_of)
        return {"error": None, "value": day, "date": day, "text": day.isoformat(), "explanation": None}
    moment = as_of
    if isinstance(moment, str):
        try:
            moment = dt.datetime.fromisoformat(moment)
        except ValueError:
            return {"error": "naive_as_of", "explanation": "Timestamp mode requires a timezone-aware simulated timestamp.", "value": None, "date": None, "text": None}
    if not isinstance(moment, dt.datetime) or moment.tzinfo is None or moment.tzinfo.utcoffset(moment) is None:
        return {"error": "naive_as_of", "explanation": "Timestamp mode requires a timezone-aware simulated timestamp.", "value": None, "date": None, "text": None}
    try:
        moment = ensure_ist(moment).replace(microsecond=0)
    except CalendarError:
        return {"error": "naive_as_of", "explanation": "Timestamp mode requires a timezone-aware simulated timestamp.", "value": None, "date": None, "text": None}
    return {"error": None, "value": moment, "date": moment.date(), "text": moment.isoformat(), "explanation": None}


def _known_at_problem(record):
    raw = record.get("known_at")
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return "known_at_required"
    moment = raw
    if isinstance(moment, str):
        try:
            moment = dt.datetime.fromisoformat(moment)
        except ValueError:
            return "known_at_invalid"
    if not isinstance(moment, dt.datetime) or moment.tzinfo is None or moment.tzinfo.utcoffset(moment) is None:
        return "known_at_invalid"
    try:
        ensure_ist(moment)
    except CalendarError:
        return "known_at_invalid"
    return None


def _known_at_value(record):
    moment = record.get("known_at")
    if isinstance(moment, str):
        moment = dt.datetime.fromisoformat(moment)
    return ensure_ist(moment).replace(microsecond=0)


def _visible_records(records, mode, simulated, as_of_date):
    if mode == "session_date":
        chosen = []
        for record in records:
            known = record.get("known_from")
            if known and known <= as_of_date.isoformat():
                chosen.append(record)
        return chosen, None
    chosen = []
    for record in records:
        if _known_at_value(record) <= simulated:
            chosen.append(record)
    return chosen, None


def _select_candles(candles, interval, mode, simulated, as_of_date, start, end, lookback, symbol, exchange):
    defects = []
    if mode == "timestamp":
        try:
            interval_seconds(interval)
        except DataError:
            defects.append(_defect(
                symbol, exchange, interval, "unsupported_interval",
                "Interval %s has no completed-candle end on the exchange grid." % interval,
            ))
            return [], defects
    floor = lookback or start
    chosen = []
    blocked = False
    for candle in candles:
        session_date = parse_date(candle["session_date"])
        if session_date < floor or session_date > end or session_date > as_of_date:
            continue
        if mode == "session_date":
            chosen.append(candle)
            continue
        opened = _open_timestamp(candle)
        if opened is None:
            blocked = True
            defects.append(_defect(
                symbol, exchange, interval, "naive_timestamp",
                "Candle %s has no timezone-aware open, so its end cannot be established." % candle.get("ts_ist"),
                timestamp=candle.get("ts_ist"), session_date=candle.get("session_date"),
            ))
            continue
        try:
            session = session_on(session_date)
        except CalendarError:
            blocked = True
            defects.append(_defect(
                symbol, exchange, interval, "completion_time_unavailable",
                "The session close for %s cannot be established." % session_date.isoformat(),
                session_date=session_date.isoformat(),
            ))
            continue
        done = _candle_end(interval, opened, session)
        if done is None:
            blocked = True
            kind = "off_grid_timestamp" if session.kind != "closed" and session.close is not None and interval != "1d" else "completion_time_unavailable"
            defects.append(_defect(
                symbol, exchange, interval, kind,
                "The end of candle %s cannot be established from the session grid." % opened.isoformat(),
                timestamp=opened.isoformat(), session_date=session_date.isoformat(),
            ))
            continue
        if simulated >= done:
            chosen.append(candle)
    if blocked:
        return chosen, defects
    return chosen, defects


def _candle_end(interval, opened, session):
    if session.kind == "closed" or session.close is None or session.open is None:
        return None
    close_at = dt.datetime.combine(session.date, session.close, IST)
    if interval == "1d":
        return close_at
    full_asof = close_at
    try:
        opens = expected_intraday_starts(session, interval, full_asof)
    except DataError:
        return None
    if opened not in opens:
        return None
    step = dt.timedelta(seconds=interval_seconds(interval))
    end = opened + step
    if end > close_at:
        end = close_at
    return end


def _open_timestamp(candle):
    raw = candle.get("ts_ist")
    if isinstance(raw, dt.datetime):
        moment = raw
    elif isinstance(raw, str):
        try:
            moment = dt.datetime.fromisoformat(raw)
        except ValueError:
            return None
    else:
        return None
    if moment.tzinfo is None or moment.tzinfo.utcoffset(moment) is None:
        return None
    try:
        return ensure_ist(moment).replace(microsecond=0)
    except CalendarError:
        return None


def _resolve(visible, records, as_of_date, symbol, exchange, interval):
    defects = []
    information = []
    documents = []
    prepared = []
    for record in visible:
        checked = _prepare_record(record)
        if checked["error"] is not None:
            defects.append(_defect(
                symbol, exchange, interval, checked["error"], checked["explanation"],
                action_id=record.get("action_id"), session_date=record.get("ex_date"),
            ))
            continue
        prepared.append(checked)
    if defects:
        return [], defects, information, documents
    by_event = {}
    for item in prepared:
        by_event.setdefault(item["event_id"], []).append(item)
    all_by_event = {}
    for record in records:
        event_id = record.get("event_id")
        if event_id:
            all_by_event.setdefault(event_id, []).append(record)
    active = []
    for event_id, rows in sorted(by_event.items()):
        corrections = [row for row in rows if row["corrects_action_id"]]
        originals = [row for row in rows if not row["corrects_action_id"]]
        known_originals = [
            row for row in all_by_event.get(event_id, [])
            if not row.get("corrects_action_id")
        ]
        if corrections:
            missing_target = [
                row for row in corrections
                if row["corrects_action_id"] not in {item.get("action_id") for item in known_originals}
            ]
            if missing_target:
                defects.append(_defect(
                    symbol, exchange, interval, "competing_corrections",
                    "Correction %s does not reference a stored original for event %s."
                    % (missing_target[0]["action_id"], event_id),
                    action_id=missing_target[0]["action_id"],
                ))
                continue
            signatures = {row["signature"] for row in corrections}
            if len(signatures) > 1:
                defects.append(_defect(
                    symbol, exchange, interval, "competing_corrections",
                    "Event %s has visible corrections with different terms. None were applied." % event_id,
                    action_id=corrections[0]["action_id"],
                ))
                continue
            chosen = corrections
            role = "correction"
        else:
            signatures = {row["signature"] for row in originals}
            if len(signatures) != 1:
                defects.append(_defect(
                    symbol, exchange, interval, "conflicting_corporate_action",
                    "Event %s has visible records with different terms. None were applied." % event_id,
                    action_id=originals[0]["action_id"] if originals else None,
                ))
                continue
            chosen = originals
            role = "original"
        sample = chosen[0]
        pending = sample["ex_date"] > as_of_date.isoformat()
        active.append({
            "event_id": event_id,
            "method": sample["method"],
            "ex_date": sample["ex_date"],
            "price": sample["price"],
            "volume": sample["volume"],
            "action_ids": sorted(row["action_id"] for row in chosen),
            "pending": pending,
            "role": role,
            "terms": sample["terms"],
            "rows": chosen,
            "superseded": originals if role == "correction" else [],
        })
    if defects:
        return [], defects, information, documents
    ambiguous = _ambiguous_pairs(active)
    if ambiguous:
        for left, right in ambiguous:
            defects.append(_defect(
                symbol, exchange, interval, "ambiguous_event_identity",
                "Events %s and %s share an ex-date, method, and ratio under different event ids. Neither was applied."
                % (left["event_id"], right["event_id"]),
                action_id=left["action_ids"][0],
            ))
        return [], defects, information, documents
    for event in active:
        for row in event["rows"]:
            documents.append(_action_document(row, event))
        for row in event["superseded"]:
            documents.append(_action_document(row, event))
        if event["pending"]:
            information.append(_note(
                symbol, exchange, interval, "pending_corporate_action",
                "Event %s is known and is not effective on %s. Prices were left raw."
                % (event["event_id"], as_of_date.isoformat()),
            ))
        elif event["role"] == "correction":
            information.append(_note(
                symbol, exchange, interval, "corporate_action_correction",
                "Event %s uses the visible correction. The original record remains stored and was not applied."
                % event["event_id"],
            ))
    documents.sort(key=lambda row: (row["event_id"], row["action_id"]))
    return active, defects, information, documents


def _prepare_record(record):
    method = (record.get("method") or "").strip()
    event_id = record.get("event_id")
    if not event_id or not str(event_id).strip():
        return {"error": "event_identity_missing", "explanation": "Action %s has no event id." % record.get("action_id")}
    if method not in ("split", "bonus"):
        return {
            "error": "unsupported_corporate_action",
            "explanation": "Action %s uses method %s. Only split and bonus are applied." % (record.get("action_id"), method or "missing"),
        }
    terms = dict(record.get("terms") or {})
    if method == "split":
        required = ("old_shares", "new_shares")
        factors = split_factors(terms.get("old_shares"), terms.get("new_shares"))
    else:
        required = ("old_shares", "bonus_shares")
        factors = bonus_factors(terms.get("old_shares"), terms.get("bonus_shares"))
    if any(name not in terms or terms.get(name) in (None, "") for name in required):
        return {
            "error": "adjustment_terms_missing",
            "explanation": "Action %s does not have usable integer terms. No factor was inferred." % record.get("action_id"),
        }
    if factors is None:
        return {
            "error": "invalid_adjustment_factor",
            "explanation": "Action %s has a non-positive or non-integer term. No factor was inferred." % record.get("action_id"),
        }
    price, volume = factors
    if price <= 0 or volume <= 0:
        return {
            "error": "invalid_adjustment_factor",
            "explanation": "Action %s produced a non-positive factor." % record.get("action_id"),
        }
    mismatch = _supplied_mismatch(record, price, volume)
    if mismatch is not None:
        return {"error": "factor_terms_mismatch", "explanation": mismatch}
    ex_date = record.get("ex_date") or record.get("effective_date")
    try:
        ex_day = parse_date(ex_date)
    except (TypeError, ValueError):
        return {"error": "ex_date_not_a_session", "explanation": "Action %s has no ex-date." % record.get("action_id")}
    if ex_day.year != 2026:
        return {
            "error": "ex_date_not_a_session",
            "explanation": "Action %s ex-date %s is outside the shipped calendar." % (record.get("action_id"), ex_day.isoformat()),
        }
    session = session_on(ex_day)
    if session.kind == "closed" or session.close is None:
        return {
            "error": "ex_date_not_a_session",
            "explanation": "Action %s ex-date %s is not an open session." % (record.get("action_id"), ex_day.isoformat()),
        }
    signature = (
        method,
        ex_day.isoformat(),
        rational_text(price),
        rational_text(volume),
        _terms_text(terms),
    )
    return {
        "error": None,
        "action_id": record.get("action_id"),
        "event_id": str(event_id).strip(),
        "method": method,
        "terms": {key: terms[key] for key in sorted(terms)},
        "ex_date": ex_day.isoformat(),
        "known_from": record.get("known_from"),
        "known_at": _known_at_text(record),
        "source": record.get("source"),
        "corrects_action_id": record.get("corrects_action_id"),
        "price": price,
        "volume": volume,
        "signature": signature,
    }


def _supplied_mismatch(record, price, volume):
    supplied_price = record.get("supplied_price_factor")
    supplied_volume = record.get("supplied_volume_factor")
    if supplied_price not in (None, "") and str(supplied_price) != rational_text(price):
        return "Action %s stores price factor %s, which is not the ratio of its terms." % (record.get("action_id"), supplied_price)
    if supplied_volume not in (None, "") and str(supplied_volume) != rational_text(volume):
        return "Action %s stores volume factor %s, which is not the ratio of its terms." % (record.get("action_id"), supplied_volume)
    return None


def _known_at_text(record):
    if _known_at_problem(record) is not None:
        return None
    return _known_at_value(record).isoformat()


def _terms_text(terms):
    return "|".join("%s=%s" % (key, terms[key]) for key in sorted(terms))


def _ambiguous_pairs(active):
    found = []
    applied = list(active)
    for index, left in enumerate(applied):
        for right in applied[index + 1:]:
            if left["event_id"] == right["event_id"]:
                continue
            if left["ex_date"] != right["ex_date"] or left["method"] != right["method"]:
                continue
            if rational_text(left["price"]) == rational_text(right["price"]) and rational_text(left["volume"]) == rational_text(right["volume"]):
                found.append((left, right))
    return found


def _action_document(row, event):
    return {
        "action_id": row["action_id"],
        "event_id": row["event_id"],
        "method": row["method"],
        "terms": row["terms"],
        "ex_date": row["ex_date"],
        "known_from": row["known_from"],
        "known_at": row["known_at"],
        "source": row["source"],
        "corrects_action_id": row["corrects_action_id"],
        "price_factor": rational_text(row["price"]),
        "volume_factor": rational_text(row["volume"]),
        "applied": (not event["pending"]) and row["action_id"] in event["action_ids"],
        "pending": event["pending"],
        "role": "superseded" if row["action_id"] not in event["action_ids"] else event["role"],
    }


def _apply(candles, active, start, symbol, exchange, interval):
    requested = []
    lookback = []
    for candle in sorted(candles, key=lambda row: (row["session_date"], row["ts_ist"])):
        adjusted = _scale_candle(candle, active, symbol, exchange, interval)
        if parse_date(candle["session_date"]) < start:
            lookback.append(adjusted)
        else:
            requested.append(adjusted)
    return requested, lookback


def _scale_candle(candle, active, symbol, exchange, interval):
    price_factor = Fraction(1)
    volume_factor = Fraction(1)
    applied = []
    session_date = candle["session_date"]
    for event in active:
        if event["pending"]:
            continue
        if session_date < event["ex_date"]:
            price_factor *= event["price"]
            volume_factor *= event["volume"]
            applied.extend(event["action_ids"])
    adjusted = {
        "provider": candle.get("provider"),
        "symbol": symbol,
        "exchange": exchange,
        "interval": interval,
        "ts_ist": _open_timestamp(candle).isoformat() if _open_timestamp(candle) else candle.get("ts_ist"),
        "session_date": session_date,
        "null_fields": list(candle.get("null_fields") or []),
        "applied_action_ids": sorted(set(applied)),
        "price_factor": rational_text(price_factor),
        "volume_factor": rational_text(volume_factor),
    }
    for name in OHLC:
        if name in adjusted["null_fields"] or candle.get(name) is None:
            adjusted[name] = None
            continue
        raw = decimal_rational(candle.get(name))
        factor = volume_factor if name == "volume" else price_factor
        adjusted[name] = None if raw is None else rational_text(raw * factor)
    return adjusted


def _split_raw(candles, start):
    requested = []
    lookback = []
    for candle in sorted(candles, key=lambda row: (row["session_date"], row.get("ts_ist") or "")):
        public = _raw_public(candle)
        if parse_date(candle["session_date"]) < start:
            lookback.append(public)
        else:
            requested.append(public)
    return requested, lookback


def _raw_public(candle):
    opened = _open_timestamp(candle)
    return {
        "provider": candle.get("provider"),
        "ts_ist": opened.isoformat() if opened else candle.get("ts_ist"),
        "session_date": candle.get("session_date"),
        "open": candle.get("open"),
        "high": candle.get("high"),
        "low": candle.get("low"),
        "close": candle.get("close"),
        "volume": candle.get("volume"),
        "null_fields": list(candle.get("null_fields") or []),
        "price_basis": candle.get("price_basis"),
        "fetch_id": candle.get("fetch_id"),
    }


def _opens(candles):
    found = []
    for candle in candles:
        opened = _open_timestamp(candle)
        found.append(opened.isoformat() if opened else candle.get("ts_ist"))
    return sorted(item for item in found if item)


def _defect(symbol, exchange, interval, defect_type, explanation, action_id=None, session_date=None, timestamp=None):
    return {
        "symbol": symbol,
        "exchange": exchange,
        "interval": interval,
        "session_date": session_date,
        "timestamp": timestamp,
        "defect_type": defect_type,
        "source": METHODOLOGY,
        "severity": "blocking",
        "explanation": explanation,
        "action_id": action_id,
    }


def _note(symbol, exchange, interval, defect_type, explanation):
    return {
        "symbol": symbol,
        "exchange": exchange,
        "interval": interval,
        "session_date": None,
        "timestamp": None,
        "defect_type": defect_type,
        "source": METHODOLOGY,
        "severity": "information",
        "explanation": explanation,
        "action_id": None,
    }


def _sort_rows(rows):
    import json
    return sorted(rows, key=lambda row: json.dumps(row, sort_keys=True, default=str))
