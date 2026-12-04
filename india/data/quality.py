"""Severity and completeness for a historical series.

Blocking defects make a dataset incomplete. Warnings and informational
records are reported and do not, by themselves, change completeness.
Phase 2 defect kinds stay blocking. This module does not fill candles and
does not infer a corporate-action factor from a price move.

Membership and corporate-action records are judged at each session date.
A record whose known time is after that session is not used to explain it.
"""

import datetime as dt
import json
from decimal import Decimal

from india.backtesting.data import (
    classify_closed,
    default_asof,
    expected_intraday_starts,
    parse_date,
)
from india.data.normalize import load_defaults, sha256_obj
from india.market.calendar import IST, load_calendar, session_on


BLOCKING = "blocking"
WARNING = "warning"
INFORMATION = "information"

# Phase 2 assess_window kinds. They remain blocking when reclassified.
PHASE2_KINDS = (
    "null_ohlcv",
    "skipped_trading_session",
    "duplicate_timestamp",
    "invalid_ohlc",
    "unexpected_candle",
    "coverage_shortfall",
    "missing_candle",
)


def calendar_version():
    """Identity of the shipped calendar. A holiday edit changes the version."""
    data = load_calendar()
    body = {
        "year": data.get("year"),
        "timezone": data.get("timezone"),
        "utc_offset": data.get("utc_offset"),
        "sources": data.get("sources"),
        "holidays": data.get("holidays"),
        "special_sessions": data.get("special_sessions"),
        "weekend_observances": data.get("weekend_observances"),
    }
    return "calendar-%s-%s" % (data.get("year"), sha256_obj(body)[:16])


def finding(symbol, exchange, interval, session_date, timestamp, defect_type,
            source, severity, explanation):
    return {
        "symbol": symbol,
        "exchange": exchange,
        "interval": interval,
        "session_date": None if session_date is None else str(session_date),
        "timestamp": None if timestamp is None else str(timestamp),
        "defect_type": defect_type,
        "source": source,
        "severity": severity,
        "explanation": explanation,
    }


def partition(findings):
    defects = [item for item in findings if item["severity"] == BLOCKING]
    warnings = [item for item in findings if item["severity"] == WARNING]
    information = [item for item in findings if item["severity"] == INFORMATION]
    return defects, warnings, information


def is_complete(defects):
    return not defects


def classify_phase2_window(window):
    """Map a Phase 2 window onto severities without changing its complete flag.

    Existing defect kinds stay blocking. Expected calendar breaks become
    information. New warning rules are not applied here, so a Phase 2 result
    keeps the same completeness.
    """
    source = window.get("source") or ""
    findings = []
    for defect in window.get("defects") or []:
        kind = defect.get("kind") or "defect"
        findings.append(finding(
            defect.get("symbol") or window.get("symbol"),
            defect.get("exchange") or window.get("exchange"),
            defect.get("interval") or window.get("interval"),
            defect.get("session_date"),
            defect.get("timestamp"),
            kind,
            source,
            BLOCKING,
            defect.get("detail") or kind,
        ))
    for item in window.get("expected_breaks") or []:
        findings.append(finding(
            item.get("symbol") or window.get("symbol"),
            window.get("exchange"),
            window.get("interval"),
            item.get("session_date"),
            None,
            item.get("kind") or "expected_break",
            source,
            INFORMATION,
            item.get("name") or "expected session break",
        ))
    defects, warnings, information = partition(findings)
    return {
        "complete": bool(window.get("complete")),
        "phase2_complete": bool(window.get("complete")),
        "defects": defects,
        "warnings": warnings,
        "information": information,
        "completeness_rule": (
            "Phase 2 complete is unchanged. Every Phase 2 defect stays blocking. "
            "Warnings are not added by this mapping."
        ),
    }


def warning_thresholds(defaults=None, overrides=None):
    """Warning thresholds only. Blocking defect rules are not read from overrides."""
    defaults = defaults or load_defaults()
    rules = {
        "zero_volume_run": int(defaults["zero_volume_run"]),
        "discontinuity_pct": str(defaults["discontinuity_pct"]),
    }
    if not overrides:
        return rules
    if "zero_volume_run" in overrides:
        rules["zero_volume_run"] = int(overrides["zero_volume_run"])
    if "discontinuity_pct" in overrides:
        rules["discontinuity_pct"] = str(overrides["discontinuity_pct"])
    return rules


def candle_issue(row):
    """Why a candle cannot fill a coverage slot, or None when it can."""
    nulls = row.get("null_fields") or []
    if isinstance(nulls, str):
        nulls = json.loads(nulls)
    if nulls:
        return "null_ohlcv"
    reason = _invalid_reason(row)
    if reason == "negative volume":
        return "negative_volume"
    if reason:
        return "invalid_ohlc"
    return None


def candle_usable(row):
    return candle_issue(row) is None


def assess_series(symbol, exchange, interval, candles, start, end, source,
                  conflicts=None, corporate_actions=None, provider_limitations=None,
                  normalizer_defects=None, adjustments_required=False, asof=None,
                  warning_rules=None):
    """Classify one stored series. Candles are not modified."""
    defaults = load_defaults()
    rules = warning_thresholds(defaults, warning_rules)
    start = parse_date(start)
    end = parse_date(end)
    asof = asof or default_asof(start, end)
    actions = list(corporate_actions or [])
    findings = list(normalizer_defects or [])
    findings.extend(_conflict_findings(symbol, exchange, interval, conflicts or [], source))
    findings.extend(_candle_findings(
        symbol, exchange, interval, candles, start, end, source, asof, rules, actions,
    ))
    findings.extend(_calendar_information(symbol, exchange, interval, start, end, source))
    findings.extend(_action_information(symbol, exchange, interval, actions, end, source))
    for note in provider_limitations or []:
        findings.append(finding(
            symbol, exchange, interval, None, None, "provider_limitation", source, INFORMATION, note,
        ))
    if adjustments_required:
        findings.append(finding(
            symbol, exchange, interval, None, None, "adjustment_information_missing", source, BLOCKING,
            "An adjusted series was requested. Corporate-action factors are not applied "
            "in this version, and no factor was inferred. Raw prices were left unchanged.",
        ))
    defects, warnings, information = partition(findings)
    return {
        "symbol": symbol,
        "exchange": exchange,
        "interval": interval,
        "source": source,
        "complete": is_complete(defects),
        "defects": defects,
        "warnings": warnings,
        "information": information,
        "adjustments_required": bool(adjustments_required),
        "quality_rules": {
            "zero_volume_run": rules["zero_volume_run"],
            "discontinuity_pct": rules["discontinuity_pct"],
            "corporate_action_methodology_version": defaults["corporate_action_methodology_version"],
        },
        "completeness_rule": (
            "complete is false only when a blocking defect exists. "
            "Warnings and informational records stay visible and do not clear a blocking defect."
        ),
    }


def _conflict_findings(symbol, exchange, interval, conflicts, source):
    out = []
    for row in conflicts:
        if row.get("resolution", "unresolved") != "unresolved":
            continue
        out.append(finding(
            symbol, exchange, interval, row.get("session_date"), row.get("ts_ist"),
            "unresolved_conflict", source, BLOCKING,
            "Overlapping downloads disagree at %s. Both raw files are kept. "
            "The normalized candle was not overwritten. Existing fetch %s, new fetch %s."
            % (row.get("ts_ist"), row.get("existing_fetch_id"), row.get("new_fetch_id")),
        ))
    return out


def _calendar_information(symbol, exchange, interval, start, end, source):
    out = []
    day = start
    while day <= end:
        session = session_on(day)
        closed = classify_closed(day)
        if closed is not None:
            kind, name = closed
            out.append(finding(
                symbol, exchange, interval, day.isoformat(), None, kind, source, INFORMATION,
                "Expected session break: %s." % name,
            ))
        elif session.kind not in ("closed", "regular"):
            out.append(finding(
                symbol, exchange, interval, day.isoformat(), None, "special_session", source, INFORMATION,
                "Special session %s uses its published hours %s-%s."
                % (session.name, session.open.strftime("%H:%M"), session.close.strftime("%H:%M")),
            ))
        day += dt.timedelta(days=1)
    return out


def _action_information(symbol, exchange, interval, actions, end, source):
    out = []
    for action in _visible_actions(actions, symbol, end.isoformat()):
        out.append(finding(
            symbol, exchange, interval, action.get("effective_date"), None,
            "known_corporate_action", action.get("source") or source, INFORMATION,
            "Corporate action %s is known from %s with effective date %s. "
            "Method %s. Prices and volume were not adjusted, and no factor was inferred."
            % (
                action.get("method") or "recorded",
                action.get("known_from"),
                action.get("effective_date"),
                action.get("method") or "recorded",
            ),
        ))
    return out


def _visible_actions(actions, symbol, session_date):
    """Actions knowable on session_date. Later known_from values stay hidden."""
    found = []
    for action in actions:
        if action.get("symbol") != symbol:
            continue
        known = action.get("known_from") or action.get("effective_date")
        effective = action.get("effective_date")
        if not known or not effective:
            continue
        if known <= session_date and effective <= session_date:
            found.append(action)
    return found


def _candle_findings(symbol, exchange, interval, candles, start, end, source, asof, thresholds, actions):
    findings = []
    window = [row for row in candles if start.isoformat() <= row["session_date"] <= end.isoformat()]
    grouped = {}
    occupied_days = set()
    occupied_stamps = set()
    for row in window:
        grouped.setdefault(row["ts_ist"], []).append(row)
        occupied_days.add(row["session_date"])
        if row["ts_ist"]:
            occupied_stamps.add(dt.datetime.fromisoformat(row["ts_ist"]))
    usable = []
    for ts_ist, group in sorted(grouped.items()):
        if len(group) > 1:
            for row in group:
                findings.append(finding(
                    symbol, exchange, interval, row["session_date"], ts_ist,
                    "duplicate_timestamp", source, BLOCKING,
                    "More than one candle shares timestamp %s. The rows were not merged." % ts_ist,
                ))
            continue
        row = group[0]
        session = session_on(row["session_date"])
        if session.kind == "closed":
            if row["null_fields"]:
                findings.append(finding(
                    symbol, exchange, interval, row["session_date"], ts_ist,
                    "null_ohlcv", source, BLOCKING,
                    "Null fields: %s. The candle was not filled." % ", ".join(row["null_fields"]),
                ))
            else:
                findings.append(finding(
                    symbol, exchange, interval, row["session_date"], ts_ist,
                    "unexpected_candle", source, BLOCKING,
                    "A candle arrived on closed session %s (%s)." % (row["session_date"], session.name),
                ))
            continue
        if row["null_fields"]:
            findings.append(finding(
                symbol, exchange, interval, row["session_date"], ts_ist,
                "null_ohlcv", source, BLOCKING,
                "Null fields: %s. The candle was not filled." % ", ".join(row["null_fields"]),
            ))
            continue
        invalid = _invalid_reason(row)
        if invalid:
            kind = "negative_volume" if invalid == "negative volume" else "invalid_ohlc"
            findings.append(finding(
                symbol, exchange, interval, row["session_date"], ts_ist, kind, source, BLOCKING, invalid,
            ))
            continue
        if interval != "1d":
            expected = set(expected_intraday_starts(session, interval, asof))
            stamp = dt.datetime.fromisoformat(ts_ist)
            if stamp not in expected:
                findings.append(finding(
                    symbol, exchange, interval, row["session_date"], ts_ist,
                    "session_misaligned", source, BLOCKING,
                    "Timestamp %s is not an expected %s open for the published session." % (ts_ist, interval),
                ))
                continue
        usable.append(row)
    findings.extend(_missing(
        symbol, exchange, interval, start, end, source, asof, occupied_days, occupied_stamps,
    ))
    findings.extend(_zero_volume(symbol, exchange, interval, usable, source, int(thresholds["zero_volume_run"])))
    findings.extend(_jumps(
        symbol, exchange, interval, usable, source, Decimal(str(thresholds["discontinuity_pct"])), actions,
    ))
    return findings


def _invalid_reason(row):
    try:
        open_ = Decimal(row["open"])
        high = Decimal(row["high"])
        low = Decimal(row["low"])
        close = Decimal(row["close"])
        volume = Decimal(row["volume"])
    except Exception:
        return "non-numeric OHLC"
    if volume < 0:
        return "negative volume"
    if min(open_, high, low, close) <= 0:
        return "non-positive price"
    if high < low or high < open_ or high < close or low > open_ or low > close:
        return "high/low does not contain open and close"
    return None


def _missing(symbol, exchange, interval, start, end, source, asof, occupied_days, occupied_stamps):
    findings = []
    day = start
    missing_any = False
    while day <= end:
        session = session_on(day)
        if session.kind == "closed":
            day += dt.timedelta(days=1)
            continue
        key = day.isoformat()
        if interval == "1d":
            if key not in occupied_days:
                missing_any = True
                opened = dt.datetime.combine(day, session.open, IST)
                findings.append(finding(
                    symbol, exchange, interval, key, opened.isoformat(),
                    "skipped_trading_session", source, BLOCKING,
                    "No daily candle for open session %s. The session was not filled." % key,
                ))
        else:
            expected = expected_intraday_starts(session, interval, asof)
            day_stamps = [stamp for stamp in occupied_stamps if stamp.date() == day]
            if expected and not day_stamps:
                missing_any = True
                findings.append(finding(
                    symbol, exchange, interval, key,
                    dt.datetime.combine(day, session.open, IST).isoformat(),
                    "skipped_trading_session", source, BLOCKING,
                    "No candles for open session %s. The session was not filled." % key,
                ))
            else:
                for stamp in expected:
                    if stamp not in occupied_stamps:
                        missing_any = True
                        findings.append(finding(
                            symbol, exchange, interval, key, stamp.isoformat(),
                            "missing_candle", source, BLOCKING,
                            "Expected %s candle at %s was not in the series. It was not filled."
                            % (interval, stamp.isoformat()),
                        ))
        day += dt.timedelta(days=1)
    if missing_any:
        findings.append(finding(
            symbol, exchange, interval, None, None, "coverage_shortfall", source, BLOCKING,
            "Requested %s to %s is missing required candles. Those candles were not filled."
            % (start.isoformat(), end.isoformat()),
        ))
    return findings


def _zero_volume(symbol, exchange, interval, usable, source, run_length):
    findings = []
    run = []
    ordered = sorted(usable, key=lambda row: row["ts_ist"])

    def flush():
        if len(run) >= run_length:
            findings.append(finding(
                symbol, exchange, interval, run[0]["session_date"], run[0]["ts_ist"],
                "zero_volume_run", source, WARNING,
                "Volume is zero for %d consecutive candles from %s to %s. "
                "The candles were not removed and no volume was invented."
                % (len(run), run[0]["ts_ist"], run[-1]["ts_ist"]),
            ))

    for row in ordered:
        if Decimal(row["volume"]) == 0:
            run.append(row)
        else:
            flush()
            run = []
    flush()
    return findings


def _jumps(symbol, exchange, interval, usable, source, threshold_pct, actions):
    findings = []
    ordered = sorted(usable, key=lambda row: row["ts_ist"])
    for left, right in zip(ordered, ordered[1:]):
        previous = Decimal(left["close"])
        current = Decimal(right["close"])
        if previous == 0:
            continue
        move = abs(current - previous) / previous * Decimal("100")
        if move < threshold_pct:
            continue
        visible = [
            action for action in _visible_actions(actions, symbol, right["session_date"])
            if action.get("effective_date") == right["session_date"]
        ]
        if visible:
            continue
        findings.append(finding(
            symbol, exchange, interval, right["session_date"], right["ts_ist"],
            "unexplained_price_discontinuity", source, WARNING,
            "Close moved %s%% from %s to %s, at or above the %s%% review threshold. "
            "No corporate action known on %s explains it. No adjustment factor was inferred."
            % (
                format(move, "f"), left["close"], right["close"],
                format(threshold_pct, "f"), right["session_date"],
            ),
        ))
    return findings
