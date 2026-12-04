"""Point-in-time index membership.

snapshot_as_of resolves one index at one simulated moment.
historical_range resolves each open session at that session's own cutoff.
Legacy membership_records are not used here.

Security-status observations are not membership or listing substitutes:
- listing, rename, and exchange_change supply listing identity.
- delisting, suspension, and resumption may be reported as information when
  their effective interval covers the session. They do not end index membership
  and do not create or repair prices. Membership ends only through a spell's
  exclusive end or a visible membership correction.
- merger and isin never supply listing identity. A merger successor_security_id
  never inherits the predecessor's listing or price history.
- A delisting (or other status row) with a missing or unusable effective_from
  is a blocking defect; it is not treated as a valid status event.
"""

import datetime as dt

from india.backtesting.data import assert_calendar_covers, parse_date
from india.data.normalize import canonical_bytes, load_defaults, sha256_bytes
from india.data.quality import BLOCKING, INFORMATION, calendar_version, candle_usable
from india.market.calendar import IST, CalendarError, ensure_ist, session_on

METHODOLOGY = "membership-v1-point-in-time"
LISTING_KINDS = ("listing", "rename", "exchange_change")


def snapshot_as_of(index_id, as_of, mode, membership_rows, security_rows,
                   candles=None, interval="1d", provider="synthetic"):
    """Resolve one index at one as-of. Candles are optional price checks only."""
    session = _resolve_session(
        index_id, as_of, mode, membership_rows, security_rows, candles, interval, provider,
    )
    document = _snapshot_document(index_id, mode, session)
    return {
        "operation": "snapshot_as_of",
        "index_id": index_id,
        "point_in_time": mode if mode in ("session_date", "timestamp") else None,
        "as_of": session.get("as_of"),
        "as_of_date": session.get("session_date"),
        "complete": session["complete"],
        "members": session["members"],
        "defects": session["defects"],
        "warnings": session["warnings"],
        "information": session["information"],
        "coverage_observations": session["coverage_observations"],
        "membership_observations": session["membership_observations"],
        "security_observations": session["security_observations"],
        "content_hash": sha256_bytes(canonical_bytes(document)),
        "identity": document,
        "methodology_version": METHODOLOGY,
    }


def historical_range(index_id, start, end, mode, membership_rows, security_rows,
                     candles=None, interval="1d", provider="synthetic"):
    """Resolve each open session with that session's own availability cutoff."""
    start = parse_date(start)
    end = parse_date(end)
    assert_calendar_covers(start, end)
    if mode not in ("session_date", "timestamp"):
        session = _blocked_session(
            None, None,
            [_finding(
                "unsupported_visibility_mode",
                "Visibility mode must be session_date or timestamp.",
            )],
        )
        sessions = [session]
    else:
        sessions = []
        for day in _open_sessions(start, end):
            if mode == "session_date":
                as_of = day
            else:
                session = session_on(day)
                if session.close is None:
                    blocked = _blocked_session(
                        day.isoformat(), None,
                        [_finding(
                            "completion_time_unavailable",
                            "The session close for %s cannot be established." % day.isoformat(),
                            session_date=day.isoformat(),
                        )],
                    )
                    sessions.append(blocked)
                    continue
                as_of = dt.datetime.combine(day, session.close, IST)
            sessions.append(_resolve_session(
                index_id, as_of, mode, membership_rows, security_rows, candles, interval, provider,
            ))
    document = _range_document(index_id, mode, start, end, sessions)
    return {
        "operation": "historical_range",
        "index_id": index_id,
        "point_in_time": mode if mode in ("session_date", "timestamp") else None,
        "requested_start": start.isoformat(),
        "requested_end": end.isoformat(),
        "complete": all(item["complete"] for item in sessions),
        "sessions": sessions,
        "defects": _sort_findings([item for row in sessions for item in row["defects"]]),
        "warnings": _sort_findings([item for row in sessions for item in row["warnings"]]),
        "information": _sort_findings([item for row in sessions for item in row["information"]]),
        "content_hash": sha256_bytes(canonical_bytes(document)),
        "identity": document,
        "methodology_version": METHODOLOGY,
    }


def _resolve_session(index_id, as_of, mode, membership_rows, security_rows,
                     candles, interval, provider):
    interpreted = _interpret_as_of(mode, as_of)
    if interpreted["error"] is not None:
        return _blocked_session(
            None, interpreted.get("text"),
            [_finding(interpreted["error"], interpreted["explanation"])],
        )
    as_of_date = interpreted["date"]
    as_of_text = interpreted["text"]
    simulated = interpreted["value"]
    index_membership = [dict(row) for row in membership_rows if row.get("index_id") == index_id]
    security_ids = {
        row.get("security_id")
        for row in index_membership
        if row.get("record_kind") == "spell" and row.get("security_id")
    }
    relevant_security = [
        dict(row) for row in security_rows if row.get("security_id") in security_ids
    ]
    defects = []
    if mode == "timestamp":
        for row in index_membership + relevant_security:
            problem = _known_at_problem(row)
            if problem is not None:
                defects.append(_finding(
                    problem,
                    "Timestamp visibility cannot be established for observation %s. "
                    "known_from was not used as a substitute." % row.get("observation_id"),
                    observation_id=row.get("observation_id"),
                    session_date=as_of_date.isoformat(),
                ))
        if defects:
            return _blocked_session(as_of_date.isoformat(), as_of_text, defects)

    visible_membership = _visible(index_membership, mode, simulated, as_of_date)
    visible_security = _visible(relevant_security, mode, simulated, as_of_date)
    coverage_rows = [row for row in visible_membership if row.get("record_kind") == "coverage"]
    spell_rows = [row for row in visible_membership if row.get("record_kind") == "spell"]

    coverage_events, coverage_defects, coverage_info, coverage_docs = _resolve_coverage(
        coverage_rows, as_of_date,
    )
    defects.extend(coverage_defects)
    information = list(coverage_info)
    warnings = []

    if not coverage_defects and not _session_covered(coverage_events, as_of_date):
        defects.append(_finding(
            "membership_history_missing",
            "No visible coverage includes session %s for index %s."
            % (as_of_date.isoformat(), index_id),
            session_date=as_of_date.isoformat(),
        ))

    spell_events, spell_defects, spell_info, spell_docs = _resolve_spells(spell_rows, as_of_date)
    defects.extend(spell_defects)
    information.extend(spell_info)

    members = None
    security_docs = []
    universe_blocked = bool(defects)
    if not universe_blocked:
        built_members, listing_defects, listing_info, listing_warnings, security_docs = _resolve_members(
            spell_events, visible_security, as_of_date,
        )
        defects.extend(listing_defects)
        information.extend(listing_info)
        warnings.extend(listing_warnings)
        if not listing_defects:
            members = built_members
            defects.extend(_price_findings(members, candles, as_of_date, interval, provider))

    complete = not any(item.get("severity") == BLOCKING for item in defects)
    return {
        "session_date": as_of_date.isoformat(),
        "as_of": as_of_text,
        "complete": complete,
        "members": members,
        "defects": _sort_findings(defects),
        "warnings": _sort_findings(warnings),
        "information": _sort_findings(information),
        "coverage_observations": coverage_docs,
        "membership_observations": spell_docs,
        "security_observations": security_docs,
    }


def _resolve_members(spell_events, visible_security, as_of_date):
    defects = []
    information = []
    warnings = []
    security_docs = []
    members = []
    active = [event for event in spell_events if not event["pending"]]
    for event in active:
        if event.get("open_ended"):
            information.append(_finding(
                "open_ended_membership",
                "Event %s has no exclusive end inside the visible coverage span."
                % event["event_id"],
                session_date=as_of_date.isoformat(),
                observation_id=event["observation_ids"][0],
                severity=INFORMATION,
            ))
        listing, listing_defects, listing_info, docs = _listing_for(
            event["security_id"], visible_security, as_of_date,
        )
        defects.extend(listing_defects)
        information.extend(listing_info)
        security_docs.extend(docs)
        if listing_defects:
            continue
        members.append({
            "security_id": event["security_id"],
            "symbol": listing["symbol"],
            "exchange": listing["exchange"],
            "published_symbol": event["published_symbol"],
            "published_exchange": event["published_exchange"],
            "membership_observation_ids": list(event["observation_ids"]),
            "listing_observation_ids": list(listing["observation_ids"]),
            "event_id": event["event_id"],
        })
        for row in event.get("superseded") or []:
            information.append(_finding(
                "superseded_membership",
                "Observation %s is superseded by a visible correction."
                % row.get("observation_id"),
                session_date=as_of_date.isoformat(),
                observation_id=row.get("observation_id"),
                severity=INFORMATION,
            ))
    by_listing = {}
    for member in members:
        key = (member["symbol"], member["exchange"])
        by_listing.setdefault(key, []).append(member)
    for key, group in by_listing.items():
        security_ids = {item["security_id"] for item in group}
        if len(security_ids) > 1:
            defects.append(_finding(
                "unresolved_security_identity",
                "Symbol %s on %s is claimed by more than one security on %s."
                % (key[0], key[1], as_of_date.isoformat()),
                session_date=as_of_date.isoformat(),
                symbol=key[0],
                exchange=key[1],
            ))
    if defects:
        return None, defects, information, warnings, _unique_docs(security_docs)
    members.sort(key=lambda row: (row["security_id"], row["symbol"], row["exchange"]))
    return members, defects, information, warnings, _unique_docs(security_docs)


def _listing_for(security_id, visible_security, as_of_date):
    defects = []
    information = []
    day = as_of_date.isoformat()
    candidates = []
    for row in visible_security:
        if row.get("security_id") != security_id:
            continue
        kind = row.get("kind")
        if kind in ("delisting", "suspension", "resumption", "merger", "isin"):
            status_defect = _security_status_defect(row, day)
            if status_defect is not None:
                defects.append(status_defect)
                continue
        if kind not in LISTING_KINDS:
            if kind in ("suspension", "resumption", "delisting"):
                if _interval_contains(row.get("effective_from"), row.get("effective_to"), day):
                    information.append(_finding(
                        "security_status",
                        "Security %s has a visible %s observation on %s."
                        % (security_id, kind, day),
                        session_date=day,
                        observation_id=row.get("observation_id"),
                        severity=INFORMATION,
                    ))
            # merger and isin never become listing identity.
            continue
        if not _interval_contains(row.get("effective_from"), row.get("effective_to"), day):
            continue
        candidates.append(row)
    if not candidates:
        return None, [_finding(
            "missing_listing",
            "Security %s has no visible listing covering %s." % (security_id, day),
            session_date=day,
        )], information, []
    resolved, resolve_defects, resolve_info, docs = _resolve_listing_events(candidates, security_id, day)
    defects.extend(resolve_defects)
    information.extend(resolve_info)
    if defects or resolved is None:
        return None, defects, information, docs
    return resolved, defects, information, docs


def _resolve_listing_events(candidates, security_id, day):
    defects = []
    information = []
    by_event = {}
    for row in candidates:
        by_event.setdefault(row.get("event_id") or row["observation_id"], []).append(row)
    chosen_rows = []
    docs = []
    for event_id, rows in sorted(by_event.items()):
        active, event_defects, event_info, event_docs = _resolve_event_rows(
            rows, candidates, _listing_signature, "competing_membership_corrections",
            "conflicting_membership", event_id,
        )
        defects.extend(event_defects)
        information.extend(event_info)
        docs.extend(event_docs)
        if active:
            chosen_rows.extend(active["rows"])
    if defects:
        return None, defects, information, docs
    signatures = {_listing_signature(row) for row in chosen_rows}
    if len(signatures) != 1:
        return None, [_finding(
            "unresolved_security_identity",
            "Security %s has disagreeing visible listings on %s." % (security_id, day),
            session_date=day,
        )], information, docs
    sample = chosen_rows[0]
    return {
        "symbol": sample["symbol"],
        "exchange": sample["exchange"],
        "observation_ids": sorted(row["observation_id"] for row in chosen_rows),
    }, defects, information, docs


def _price_findings(members, candles, as_of_date, interval, provider):
    if candles is None:
        return []
    day = as_of_date.isoformat()
    defects = []
    for member in members:
        found = False
        for candle in candles:
            if candle.get("session_date") != day:
                continue
            if (candle.get("symbol") or "").upper() != member["symbol"]:
                continue
            if (candle.get("exchange") or "").upper() != member["exchange"]:
                continue
            if interval and candle.get("interval") not in (None, interval):
                continue
            if candle_usable(candle):
                found = True
                break
        if not found:
            defects.append(_finding(
                "member_price_missing",
                "Member %s (%s/%s) has no usable %s candle on %s."
                % (member["security_id"], member["symbol"], member["exchange"], interval, day),
                session_date=day,
                symbol=member["symbol"],
                exchange=member["exchange"],
                source=provider,
            ))
    return defects


def _resolve_coverage(rows, as_of_date):
    defects = []
    information = []
    documents = []
    by_event = {}
    for row in rows:
        by_event.setdefault(row.get("event_id") or row["observation_id"], []).append(row)
    active = []
    for event_id, event_rows in sorted(by_event.items()):
        resolved, event_defects, event_info, event_docs = _resolve_event_rows(
            event_rows, rows, _coverage_signature, "competing_membership_corrections",
            "conflicting_coverage", event_id,
        )
        defects.extend(event_defects)
        information.extend(event_info)
        documents.extend(event_docs)
        if resolved:
            active.append(resolved)
    if defects:
        return [], defects, information, documents
    for left, right in _overlapping_unequal(active, _coverage_bounds):
        defects.append(_finding(
            "conflicting_coverage",
            "Coverage events %s and %s overlap with different bounds."
            % (left["event_id"], right["event_id"]),
            session_date=as_of_date.isoformat(),
            observation_id=left["observation_ids"][0],
        ))
    if defects:
        return [], defects, information, documents
    documents.sort(key=lambda row: row["observation_id"])
    return active, defects, information, documents


def _resolve_spells(rows, as_of_date):
    defects = []
    information = []
    documents = []
    by_event = {}
    for row in rows:
        by_event.setdefault(row.get("event_id") or row["observation_id"], []).append(row)
    active = []
    for event_id, event_rows in sorted(by_event.items()):
        resolved, event_defects, event_info, event_docs = _resolve_event_rows(
            event_rows, rows, _spell_signature, "competing_membership_corrections",
            "conflicting_membership", event_id,
        )
        defects.extend(event_defects)
        information.extend(event_info)
        documents.extend(event_docs)
        if not resolved:
            continue
        sample = resolved["rows"][0]
        day = as_of_date.isoformat()
        pending = sample["effective_from"] > day
        ended = sample.get("effective_to") not in (None, "") and sample.get("effective_to") <= day
        open_ended = sample.get("effective_to") in (None, "")
        if ended:
            continue
        active.append({
            "event_id": event_id,
            "security_id": sample["security_id"],
            "published_symbol": sample["published_symbol"],
            "published_exchange": sample["published_exchange"],
            "effective_from": sample["effective_from"],
            "effective_to": sample.get("effective_to"),
            "observation_ids": sorted(row["observation_id"] for row in resolved["rows"]),
            "pending": pending,
            "open_ended": open_ended,
            "rows": resolved["rows"],
            "superseded": resolved.get("superseded") or [],
        })
        if pending:
            information.append(_finding(
                "pending_membership",
                "Event %s is known and is not effective on %s."
                % (event_id, day),
                session_date=day,
                observation_id=active[-1]["observation_ids"][0],
                severity=INFORMATION,
            ))
    if defects:
        return [], defects, information, documents
    # Overlapping active spells for the same security with different bounds.
    live = [event for event in active if not event["pending"]]
    for left, right in _overlapping_spells(live):
        defects.append(_finding(
            "overlapping_membership",
            "Events %s and %s both claim security %s with overlapping spells."
            % (left["event_id"], right["event_id"], left["security_id"]),
            session_date=as_of_date.isoformat(),
            observation_id=left["observation_ids"][0],
        ))
    if defects:
        return [], defects, information, documents
    documents.sort(key=lambda row: row["observation_id"])
    return active, defects, information, documents


def _resolve_event_rows(rows, all_visible, signature_fn, competing_name, conflicting_name, event_id):
    defects = []
    information = []
    documents = []
    corrections = [row for row in rows if row.get("corrects_observation_id")]
    originals = [row for row in rows if not row.get("corrects_observation_id")]
    present = {
        row.get("observation_id") for row in all_visible if row.get("event_id") == event_id
    }
    present.update(row.get("observation_id") for row in rows)
    if corrections:
        missing = [
            row for row in corrections
            if row.get("corrects_observation_id") not in present
        ]
        if missing:
            defects.append(_finding(
                competing_name,
                "Correction %s does not reference a stored original for event %s."
                % (missing[0]["observation_id"], event_id),
                observation_id=missing[0]["observation_id"],
            ))
            return None, defects, information, documents
        signatures = {signature_fn(row) for row in corrections}
        if len(signatures) > 1:
            defects.append(_finding(
                competing_name,
                "Event %s has visible corrections with different terms. None were applied." % event_id,
                observation_id=corrections[0]["observation_id"],
            ))
            return None, defects, information, documents
        chosen = corrections
        role = "correction"
        superseded = originals
    else:
        if not originals:
            return None, defects, information, documents
        signatures = {signature_fn(row) for row in originals}
        if len(signatures) != 1:
            defects.append(_finding(
                conflicting_name,
                "Event %s has visible records with different terms. None were applied." % event_id,
                observation_id=originals[0]["observation_id"],
            ))
            return None, defects, information, documents
        chosen = originals
        role = "original"
        superseded = []
    for row in chosen + superseded:
        documents.append(_observation_document(
            row, role if row in chosen else "superseded", applied=row in chosen,
        ))
    return {
        "event_id": event_id,
        "rows": chosen,
        "superseded": superseded,
        "role": role,
        "observation_ids": sorted(row["observation_id"] for row in chosen),
        "coverage_from": chosen[0].get("coverage_from"),
        "coverage_to": chosen[0].get("coverage_to"),
    }, defects, information, documents


def _session_covered(coverage_events, as_of_date):
    day = as_of_date.isoformat()
    for event in coverage_events:
        if _interval_contains(event.get("coverage_from"), event.get("coverage_to"), day):
            return True
    return False


def _interval_contains(start, end, day):
    if not start:
        return False
    if start > day:
        return False
    if end in (None, ""):
        return True
    return end > day


def _security_status_defect(row, day):
    """Reject status rows that cannot be placed on the calendar."""
    kind = row.get("kind")
    start = row.get("effective_from")
    end = row.get("effective_to")
    if not isinstance(start, str) or not start.strip():
        return _finding(
            "invalid_security_status_date",
            "Observation %s (%s) has no usable effective_from."
            % (row.get("observation_id"), kind),
            session_date=day,
            observation_id=row.get("observation_id"),
        )
    if end not in (None, "") and end <= start:
        return _finding(
            "invalid_security_status_date",
            "Observation %s (%s) has an exclusive end on or before its start."
            % (row.get("observation_id"), kind),
            session_date=day,
            observation_id=row.get("observation_id"),
        )
    return None


def _coverage_bounds(event):
    return event.get("coverage_from"), event.get("coverage_to")


def _overlapping_unequal(events, bounds_fn):
    found = []
    for index, left in enumerate(events):
        left_from, left_to = bounds_fn(left)
        for right in events[index + 1:]:
            right_from, right_to = bounds_fn(right)
            if (left_from, left_to) == (right_from, right_to):
                continue
            if _intervals_overlap(left_from, left_to, right_from, right_to):
                found.append((left, right))
    return found


def _overlapping_spells(events):
    found = []
    for index, left in enumerate(events):
        for right in events[index + 1:]:
            if left["security_id"] != right["security_id"]:
                continue
            if (left["effective_from"], left.get("effective_to")) == (
                right["effective_from"], right.get("effective_to")
            ) and left["published_symbol"] == right["published_symbol"] and left["published_exchange"] == right["published_exchange"]:
                continue
            if _intervals_overlap(
                left["effective_from"], left.get("effective_to"),
                right["effective_from"], right.get("effective_to"),
            ):
                found.append((left, right))
    return found


def _intervals_overlap(a_from, a_to, b_from, b_to):
    a_end = a_to or "9999-12-31"
    b_end = b_to or "9999-12-31"
    return a_from < b_end and b_from < a_end


def _coverage_signature(row):
    return (row.get("coverage_from"), row.get("coverage_to") or "")


def _spell_signature(row):
    return (
        row.get("security_id"),
        row.get("effective_from"),
        row.get("effective_to") or "",
        row.get("published_symbol"),
        row.get("published_exchange"),
    )


def _listing_signature(row):
    return (row.get("kind"), row.get("symbol"), row.get("exchange"),
            row.get("effective_from"), row.get("effective_to") or "")


def _visible(rows, mode, simulated, as_of_date):
    chosen = []
    for row in rows:
        if mode == "session_date":
            known = row.get("known_from")
            if known and known <= as_of_date.isoformat():
                chosen.append(row)
            continue
        if _known_at_value(row) <= simulated:
            chosen.append(row)
    return chosen


def _interpret_as_of(mode, as_of):
    if mode not in ("session_date", "timestamp"):
        return {
            "error": "unsupported_visibility_mode",
            "explanation": "Visibility mode must be session_date or timestamp.",
            "value": None, "date": None, "text": None,
        }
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
            return {
                "error": "naive_as_of",
                "explanation": "Timestamp mode requires a timezone-aware simulated timestamp.",
                "value": None, "date": None, "text": None,
            }
    if not isinstance(moment, dt.datetime) or moment.tzinfo is None or moment.tzinfo.utcoffset(moment) is None:
        return {
            "error": "naive_as_of",
            "explanation": "Timestamp mode requires a timezone-aware simulated timestamp.",
            "value": None, "date": None, "text": None,
        }
    try:
        moment = ensure_ist(moment).replace(microsecond=0)
    except CalendarError:
        return {
            "error": "naive_as_of",
            "explanation": "Timestamp mode requires a timezone-aware simulated timestamp.",
            "value": None, "date": None, "text": None,
        }
    return {
        "error": None, "value": moment, "date": moment.date(),
        "text": moment.isoformat(), "explanation": None,
    }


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


def _open_sessions(start, end):
    days = []
    day = start
    while day <= end:
        if session_on(day).kind != "closed":
            days.append(day)
        day += dt.timedelta(days=1)
    return days


def _blocked_session(session_date, as_of_text, defects):
    return {
        "session_date": session_date,
        "as_of": as_of_text,
        "complete": False,
        "members": None,
        "defects": _sort_findings(defects),
        "warnings": [],
        "information": [],
        "coverage_observations": [],
        "membership_observations": [],
        "security_observations": [],
    }


def _observation_document(row, role, applied):
    return {
        "observation_id": row.get("observation_id"),
        "event_id": row.get("event_id"),
        "record_kind": row.get("record_kind") or row.get("kind"),
        "security_id": row.get("security_id"),
        "index_id": row.get("index_id"),
        "symbol": row.get("symbol") or row.get("published_symbol"),
        "exchange": row.get("exchange") or row.get("published_exchange"),
        "published_symbol": row.get("published_symbol"),
        "published_exchange": row.get("published_exchange"),
        "kind": row.get("kind"),
        "effective_from": row.get("effective_from"),
        "effective_to": row.get("effective_to"),
        "coverage_from": row.get("coverage_from"),
        "coverage_to": row.get("coverage_to"),
        "known_from": row.get("known_from"),
        "known_at": row.get("known_at"),
        "source": row.get("source"),
        "corrects_observation_id": row.get("corrects_observation_id"),
        "role": role,
        "applied": bool(applied),
    }


def _unique_docs(docs):
    found = {}
    for row in docs:
        found[row["observation_id"]] = row
    return [found[key] for key in sorted(found)]


def _finding(defect_type, explanation, session_date=None, observation_id=None,
             symbol=None, exchange=None, source="universe", severity=BLOCKING):
    return {
        "symbol": symbol,
        "exchange": exchange,
        "interval": None,
        "session_date": session_date,
        "timestamp": None,
        "defect_type": defect_type,
        "source": source,
        "severity": severity,
        "explanation": explanation,
        "observation_id": observation_id,
    }


def _sort_findings(findings):
    return sorted(findings, key=lambda row: canonical_bytes(row))


def _versions():
    defaults = load_defaults()
    return {
        "schema_version": defaults["schema_version"],
        "calendar_version": calendar_version(),
        "methodology_version": METHODOLOGY,
    }


def _snapshot_document(index_id, mode, session):
    versions = _versions()
    return {
        "operation": "snapshot_as_of",
        "index_id": index_id,
        "point_in_time": mode if mode in ("session_date", "timestamp") else None,
        "as_of": session.get("as_of"),
        "session_date": session.get("session_date"),
        "methodology_version": versions["methodology_version"],
        "schema_version": versions["schema_version"],
        "calendar_version": versions["calendar_version"],
        "coverage_observations": session.get("coverage_observations") or [],
        "membership_observations": session.get("membership_observations") or [],
        "security_observations": session.get("security_observations") or [],
        "members": session.get("members"),
        "defects": session.get("defects") or [],
        "warnings": session.get("warnings") or [],
        "information": session.get("information") or [],
        "complete": bool(session.get("complete")),
    }


def _range_document(index_id, mode, start, end, sessions):
    versions = _versions()
    return {
        "operation": "historical_range",
        "index_id": index_id,
        "point_in_time": mode if mode in ("session_date", "timestamp") else None,
        "requested_start": start.isoformat(),
        "requested_end": end.isoformat(),
        "methodology_version": versions["methodology_version"],
        "schema_version": versions["schema_version"],
        "calendar_version": versions["calendar_version"],
        "sessions": [
            {
                "session_date": row.get("session_date"),
                "as_of": row.get("as_of"),
                "complete": bool(row.get("complete")),
                "members": row.get("members"),
                "coverage_observations": row.get("coverage_observations") or [],
                "membership_observations": row.get("membership_observations") or [],
                "security_observations": row.get("security_observations") or [],
                "defects": row.get("defects") or [],
                "warnings": row.get("warnings") or [],
                "information": row.get("information") or [],
            }
            for row in sessions
        ],
        "complete": all(row.get("complete") for row in sessions),
    }
