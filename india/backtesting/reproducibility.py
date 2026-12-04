"""Stage 6 Checkpoint C.4.1–C.4.3. Versioned reproducibility manifests and hashes.

Builds an immutable snapshot of a completed run's inputs and provenance.
C.4.2 persists the snapshot via reports.write_run as reproducibility.json.
C.4.3 compares two manifests for input identity without mutating them.

Hashes identify captured inputs and policies. They do not by themselves prove
bit-identical outputs or future HistoryStore state.
"""

import copy
import datetime as dt
import json
import os
import secrets
from decimal import Decimal, InvalidOperation
from fractions import Fraction

from india.backtesting.assumptions import ASSUMPTIONS, DISCLAIMER
from india.data.actions import rational_text
from india.data.normalize import canonical_bytes, sha256_bytes
from india.data.quality import calendar_version

MANIFEST_SCHEMA = "india.backtest.reproducibility.v1"
PROJECT_ID = "india.backtesting"
EXECUTION_POLICY_ID = "india.execution.assumptions-v1"
WHOLE_SHARE_POLICY = "whole_shares_only_v1"
PRICE_BASIS_POLICY_DEFAULT = "adjusted_lookback_raw_execution_v1"
AS_OF_POLICY_DEFAULT = "rolling_pit_v1"


def strategy_version(strategy_name):
    """Stable strategy identity string until a strategy declares its own version."""
    name = strategy_name or "unknown"
    return "%s-v1" % name


def new_run_id(created_at_utc=None):
    """Opaque run identifier. Excluded from input_manifest_hash."""
    moment = created_at_utc or dt.datetime.now(dt.timezone.utc)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=dt.timezone.utc)
    else:
        moment = moment.astimezone(dt.timezone.utc)
    stamp = moment.strftime("%Y%m%dT%H%M%SZ")
    return "bt_%s_%s" % (stamp, secrets.token_hex(3))


def canonicalize(value):
    """Convert a value into a JSON-safe, float-free canonical form.

    None is preserved (serialized as null). Dict keys become strings; object key
    ordering is applied later by canonical_bytes. Fraction -> n/d. Decimal and
    float -> decimal text. Aware datetimes keep timezone ISO-8601.
    """
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, Fraction):
        return rational_text(value)
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise ValueError("non-finite Decimal cannot be hashed")
        return format(value, "f")
    if isinstance(value, float):
        try:
            number = Decimal(str(value))
        except (InvalidOperation, ValueError):
            raise ValueError("float value is not a finite decimal: %r" % (value,))
        if not number.is_finite():
            raise ValueError("non-finite float cannot be hashed")
        return format(number, "f")
    if isinstance(value, int):
        return value
    if isinstance(value, dt.datetime):
        moment = value
        if moment.tzinfo is None or moment.tzinfo.utcoffset(moment) is None:
            raise ValueError("datetime for hashing must be timezone-aware")
        # Preserve the supplied timezone (UTC for created_at; IST for market times).
        return moment.replace(microsecond=0).isoformat()
    if isinstance(value, dt.date):
        return value.isoformat()
    if isinstance(value, dict):
        return {str(key): canonicalize(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [canonicalize(item) for item in value]
    if isinstance(value, str):
        return value
    raise TypeError(
        "unsupported type for reproducibility canonicalize: %s" % type(value).__name__
    )


def content_hash(document):
    """SHA-256 of the canonical JSON encoding of document."""
    return sha256_bytes(canonical_bytes(canonicalize(document)))


def _sorted_findings(rows):
    items = [canonicalize(row) for row in (rows or [])]
    items.sort(key=lambda row: canonical_bytes(row))
    return items


def _hash_or_none(document):
    if document is None:
        return None
    return content_hash(document)


def resolved_membership_document(membership_by_session):
    if membership_by_session is None:
        return None
    sessions = []
    for day in sorted(membership_by_session):
        members = membership_by_session[day] or {}
        member_rows = []
        for security_id in sorted(members):
            row = dict(members[security_id] or {})
            row["security_id"] = row.get("security_id") or security_id
            member_rows.append(canonicalize(row))
        sessions.append({"session_date": str(day), "members": member_rows})
    return {"sessions": sessions}


def listing_schedule_document(listing_schedule, listing_schedule_meta=None):
    if listing_schedule is None and listing_schedule_meta is None:
        return None
    securities = []
    schedule = listing_schedule or {}
    for security_id in sorted(schedule):
        by_day = schedule[security_id] or {}
        days = []
        for day in sorted(by_day):
            listing = by_day[day]
            days.append({
                "session_date": str(day),
                "listing": None if listing is None else canonicalize(listing),
            })
        securities.append({"security_id": security_id, "sessions": days})
    return {
        "securities": securities,
        "meta": canonicalize(listing_schedule_meta) if listing_schedule_meta else None,
    }


def configuration_document(resolved_inputs):
    """Fully resolved configuration actually used by the run."""
    inputs = resolved_inputs or {}
    strategy_config = dict(inputs.get("strategy_config") or {})
    # Internal runner markers are not strategy parameters.
    strategy_config.pop("_candle_interval", None)
    return canonicalize({
        "strategy_name": inputs.get("strategy_name"),
        "strategy_version": strategy_version(inputs.get("strategy_name")),
        "strategy_config": strategy_config,
        "initial_capital_inr": inputs.get("initial_capital_inr"),
        "risk": inputs.get("risk") or {},
        "costs": inputs.get("costs") or {},
        "portfolio_limits": {
            "max_open_positions": inputs.get("max_open_positions"),
            "max_allocation_pct": inputs.get("max_allocation_pct"),
        },
        "session_policy": inputs.get("session_policy") or {},
        "style": inputs.get("style"),
        "interval": inputs.get("interval"),
        "execution_policy_id": EXECUTION_POLICY_ID,
        "whole_share_policy": WHOLE_SHARE_POLICY,
        "paper": True,
        "live_trading": False,
        "order_sent": False,
    })


def assumptions_document(assumptions=None, disclaimer=None):
    """Assumptions and execution-policy identity for hashing."""
    return canonicalize({
        "execution_policy_id": EXECUTION_POLICY_ID,
        "whole_share_policy": WHOLE_SHARE_POLICY,
        "price_basis_policy_default": PRICE_BASIS_POLICY_DEFAULT,
        "as_of_policy_default": AS_OF_POLICY_DEFAULT,
        "assumptions": list(assumptions if assumptions is not None else ASSUMPTIONS),
        "disclaimer": disclaimer if disclaimer is not None else DISCLAIMER,
    })


def _universe_section(result, resolved_inputs):
    inputs = resolved_inputs or {}
    membership_doc = resolved_membership_document(
        inputs.get("membership_by_session", result.get("membership_by_session")),
    )
    listing_doc = listing_schedule_document(
        inputs.get("listing_schedule"),
        inputs.get("listing_schedule_meta"),
    )
    findings = _sorted_findings(
        inputs.get("universe_findings")
        or (result.get("data_quality") or {}).get("universe_defects")
        or []
    )
    return {
        "universe_mode": result.get("universe_mode"),
        "historical": result.get("historical"),
        "methodology_version": result.get("membership_methodology"),
        "index_id": result.get("index_id"),
        "membership_visibility_mode": result.get("membership_visibility_mode"),
        "universe_content_hash": result.get("universe_content_hash"),
        "resolved_membership_hash": _hash_or_none(membership_doc),
        "listing_schedule_hash": _hash_or_none(listing_doc),
        "security_identity_hash": _hash_or_none(
            None if listing_doc is None else {
                "security_ids": [row["security_id"] for row in listing_doc["securities"]],
                "meta": listing_doc.get("meta"),
            }
        ),
        "universe_note": result.get("universe_note"),
        "findings": findings,
        "resolved_membership": membership_doc,
        "listing_schedule": listing_doc,
    }


def _price_data_section(result, resolved_inputs):
    inputs = resolved_inputs or {}
    quality = result.get("data_quality") or {}
    per_listing = result.get("per_listing_raw_hashes")
    if per_listing is not None:
        # OrderedDict / dict -> plain sorted map of canonical meta.
        per_listing = {
            key: canonicalize(per_listing[key])
            for key in sorted(per_listing)
        }
    return {
        "provider": inputs.get("provider"),
        "store_hash_at_run": result.get("store_hash"),
        "raw_dataset_hash": result.get("raw_dataset_hash"),
        "per_listing_raw_hashes": per_listing,
        "requested_start": inputs.get("requested_start") or result.get("start"),
        "requested_end": inputs.get("requested_end") or result.get("end"),
        "available_ranges": inputs.get("available_ranges"),
        "findings": _sorted_findings(quality.get("defects") or []),
        "data_quality_complete": quality.get("complete"),
    }


def _adjusted_data_section(result):
    adjusted = result.get("adjusted_dataset_hashes")
    if adjusted is not None:
        adjusted = {
            key: canonicalize(adjusted[key])
            for key in sorted(adjusted)
        }
    return {
        "price_basis_policy": result.get("price_basis_policy"),
        "as_of_policy": result.get("as_of_policy"),
        "corporate_action_methodology": result.get("corporate_action_methodology"),
        "corporate_action_visibility_mode": result.get("corporate_action_visibility_mode"),
        "cache_lifetime": result.get("cache_lifetime"),
        "adjusted_dataset_hashes": adjusted,
    }


def _completion_section(result):
    quality = result.get("data_quality") or {}
    defects = list(quality.get("defects") or [])
    blocking = [
        item for item in defects
        if (item.get("severity") or "blocking") == "blocking"
    ]
    warnings = [
        item for item in defects
        if (item.get("severity") or "blocking") != "blocking"
    ]
    return {
        "complete": result.get("complete"),
        "simulation_halted": bool(result.get("simulation_halted")),
        "simulation_halt_kind": result.get("simulation_halt_kind"),
        "execution_incomplete": bool(result.get("execution_incomplete")),
        "position_basis_incomplete": bool(result.get("position_basis_incomplete")),
        "adjusted_view_incomplete": bool(result.get("adjusted_view_incomplete")),
        "corporate_action_incomplete": bool(result.get("corporate_action_incomplete")),
        "frozen_books": canonicalize(result.get("frozen_books") or []),
        "corporate_action_restatements": canonicalize(
            result.get("corporate_action_restatements") or []
        ),
        "blocking_defects": _sorted_findings(blocking),
        "warnings": _sorted_findings(warnings),
        "error": result.get("error"),
    }


def input_manifest_document(manifest_body):
    """Subset of the manifest that defines input identity (excludes run metadata/outputs)."""
    return canonicalize({
        "schema": manifest_body["schema"],
        "project": manifest_body["project"],
        "run_inputs": {
            "strategy_name": manifest_body["run"]["strategy_name"],
            "strategy_version": manifest_body["run"]["strategy_version"],
            "start": manifest_body["run"]["start"],
            "end": manifest_body["run"]["end"],
            "interval": manifest_body["run"]["interval"],
            "style": manifest_body["run"]["style"],
            "calendar_version": manifest_body["run"]["calendar_version"],
            "warmup_bars_required": manifest_body["run"]["warmup_bars_required"],
            "universe_mode": manifest_body["run"]["universe_mode"],
            "allow_incomplete": manifest_body["run"]["allow_incomplete"],
        },
        "universe": {
            key: manifest_body["universe"][key]
            for key in (
                "universe_mode",
                "historical",
                "methodology_version",
                "index_id",
                "membership_visibility_mode",
                "universe_content_hash",
                "resolved_membership_hash",
                "listing_schedule_hash",
                "security_identity_hash",
                "findings",
                "resolved_membership",
                "listing_schedule",
            )
        },
        "price_data": {
            key: manifest_body["price_data"][key]
            for key in (
                "provider",
                "raw_dataset_hash",
                "per_listing_raw_hashes",
                "requested_start",
                "requested_end",
                "available_ranges",
                "findings",
                "data_quality_complete",
            )
            # store_hash_at_run intentionally omitted from input identity
        },
        "adjusted_data": manifest_body["adjusted_data"],
        "configuration": manifest_body["configuration"],
        "assumptions": manifest_body["assumptions"],
        "configuration_hash": manifest_body["hashes"]["configuration_hash"],
        "assumptions_hash": manifest_body["hashes"]["assumptions_hash"],
    })


def build_run_manifest(result, resolved_inputs=None, created_at_utc=None, run_id=None):
    """Build a versioned reproducibility manifest for one completed (or halted) run.

    Parameters
    ----------
    result : dict
        Backtest result from engine/runner (C.4.0 provenance fields included).
    resolved_inputs : dict, optional
        Fully resolved inputs used for the run (strategy config, capital, risk,
        costs, membership, listing schedule, provider, warmup, allow_incomplete).
    created_at_utc : datetime, optional
        Aware UTC timestamp for run creation. Defaults to now(UTC).
    run_id : str, optional
        Opaque run id. Defaults to a new id.

    Returns
    -------
    dict
        Immutable JSON-safe manifest snapshot with configuration_hash,
        assumptions_hash, and input_manifest_hash.
    """
    inputs = dict(resolved_inputs or {})
    created = created_at_utc or dt.datetime.now(dt.timezone.utc)
    if created.tzinfo is None:
        created = created.replace(tzinfo=dt.timezone.utc)
    else:
        created = created.astimezone(dt.timezone.utc)
    created = created.replace(microsecond=0)
    rid = run_id or new_run_id(created)

    config_doc = configuration_document({
        "strategy_name": inputs.get("strategy_name") or result.get("strategy"),
        "strategy_config": inputs.get("strategy_config") or {},
        "initial_capital_inr": inputs.get("initial_capital_inr"),
        "risk": inputs.get("risk"),
        "costs": inputs.get("costs"),
        "max_open_positions": inputs.get("max_open_positions"),
        "max_allocation_pct": inputs.get("max_allocation_pct"),
        "session_policy": inputs.get("session_policy"),
        "style": inputs.get("style") or result.get("style"),
        "interval": inputs.get("interval") or result.get("interval"),
    })
    assumptions_doc = assumptions_document(
        assumptions=result.get("assumptions"),
        disclaimer=result.get("disclaimer"),
    )
    configuration_hash = content_hash(config_doc)
    assumptions_hash_value = content_hash(assumptions_doc)

    body = {
        "schema": MANIFEST_SCHEMA,
        "project": PROJECT_ID,
        "run": {
            "run_id": rid,
            "created_at_utc": created.isoformat(),
            "strategy_name": inputs.get("strategy_name") or result.get("strategy"),
            "strategy_version": strategy_version(
                inputs.get("strategy_name") or result.get("strategy"),
            ),
            "start": result.get("start"),
            "end": result.get("end"),
            "interval": result.get("interval"),
            "style": result.get("style"),
            "calendar_version": calendar_version(),
            "warmup_bars_required": inputs.get("warmup_bars_required"),
            "universe_mode": result.get("universe_mode"),
            "allow_incomplete": bool(inputs.get("allow_incomplete", False)),
            "paper": True,
            "live_trading": False,
            "order_sent": False,
            "currency": result.get("currency") or "INR",
        },
        "universe": _universe_section(result, inputs),
        "price_data": _price_data_section(result, inputs),
        "adjusted_data": _adjusted_data_section(result),
        "configuration": config_doc,
        "assumptions": assumptions_doc,
        "completion": _completion_section(result),
        "hashes": {
            "algorithm": "sha256",
            "canonicalization": "json-sort_keys-compact-utf8",
            "configuration_hash": configuration_hash,
            "assumptions_hash": assumptions_hash_value,
            # filled below after input document is assembled
            "input_manifest_hash": None,
            "note": (
                "Hashes identify captured inputs and policies. They do not by "
                "themselves prove bit-identical outputs or future store state. "
                "store_hash_at_run is audit-only and is excluded from input_manifest_hash."
            ),
        },
    }
    body = canonicalize(body)
    body["hashes"]["input_manifest_hash"] = content_hash(input_manifest_document(body))
    return body


def attach_reproducibility(result, resolved_inputs=None, created_at_utc=None, run_id=None):
    """Attach a reproducibility manifest onto a run result dict and return it."""
    manifest = build_run_manifest(
        result,
        resolved_inputs=resolved_inputs,
        created_at_utc=created_at_utc,
        run_id=run_id,
    )
    result["reproducibility"] = manifest
    result["input_manifest_hash"] = manifest["hashes"]["input_manifest_hash"]
    result["configuration_hash"] = manifest["hashes"]["configuration_hash"]
    result["assumptions_hash"] = manifest["hashes"]["assumptions_hash"]
    return result


class ReproducibilityCompareError(ValueError):
    """Raised when a comparison input cannot be loaded or interpreted."""


def _load_manifest(source):
    """Load a manifest from a dict or reproducibility.json path. Read-only."""
    if isinstance(source, dict):
        # Shallow structural copy so caller mutations during compare cannot affect us,
        # and we never mutate the caller's object.
        return copy.deepcopy(source)
    if isinstance(source, str):
        path = source
        if not os.path.isfile(path):
            raise ReproducibilityCompareError(
                "reproducibility manifest file not found: %s" % path
            )
        with open(path, encoding="utf-8") as handle:
            payload = json.load(handle)
        if not isinstance(payload, dict):
            raise ReproducibilityCompareError(
                "reproducibility manifest must be a JSON object: %s" % path
            )
        return payload
    raise ReproducibilityCompareError(
        "compare_reproducibility accepts a manifest dict or a file path string"
    )


def _schema_family(schema):
    if not isinstance(schema, str) or not schema:
        return None
    # india.backtest.reproducibility.v1 -> india.backtest.reproducibility
    if ".v" in schema:
        return schema.rsplit(".v", 1)[0]
    return schema


def _category_for_path(path):
    """Map a dotted field path to a comparison category."""
    if path in ("schema", "project"):
        return "metadata"
    if path.startswith("run_inputs.strategy_") or path.startswith("configuration.strategy_"):
        return "strategy"
    if path.startswith("configuration.costs") or path.startswith("configuration.risk"):
        return "configuration"
    if path.startswith("configuration.execution_policy") or path.startswith(
        "configuration.whole_share"
    ):
        return "execution_policy"
    if path.startswith("configuration"):
        return "configuration"
    if path.startswith("assumptions"):
        if "execution_policy" in path or "whole_share" in path:
            return "execution_policy"
        return "assumptions"
    if path.startswith("universe.membership_visibility") or path.endswith(
        "membership_visibility_mode"
    ):
        return "membership_visibility"
    if path.startswith("universe"):
        return "universe"
    if path.startswith("price_data"):
        return "raw_market_data"
    if path.startswith("adjusted_data.corporate_action") or path.startswith(
        "adjusted_data.price_basis"
    ) or path.startswith("adjusted_data.as_of"):
        return "corporate_actions"
    if path.startswith("adjusted_data"):
        return "adjusted_market_data"
    if path.startswith("completion"):
        return "completion_state"
    if path.startswith("run.") or path.startswith("hashes.note"):
        return "metadata"
    if path.startswith("price_data.store_hash") or "store_hash_at_run" in path:
        return "metadata"
    if path in ("configuration_hash", "assumptions_hash", "hashes.configuration_hash",
                "hashes.assumptions_hash", "hashes.input_manifest_hash"):
        # Hash digests themselves — categorize by which identity they represent.
        if "assumptions" in path:
            return "assumptions"
        if "configuration" in path:
            return "configuration"
        return "metadata"
    return "metadata"


def _diff_values(path, left, right, out):
    """Append structured differences for two canonical values."""
    if left == right:
        return
    if isinstance(left, dict) and isinstance(right, dict):
        keys = sorted(set(left) | set(right))
        for key in keys:
            child = "%s.%s" % (path, key) if path else key
            if key not in left:
                out.append({
                    "path": child,
                    "value_a": None,
                    "value_b": right[key],
                    "category": _category_for_path(child),
                    "availability": "missing_in_a",
                })
            elif key not in right:
                out.append({
                    "path": child,
                    "value_a": left[key],
                    "value_b": None,
                    "category": _category_for_path(child),
                    "availability": "missing_in_b",
                })
            else:
                _diff_values(child, left[key], right[key], out)
        return
    if isinstance(left, list) and isinstance(right, list):
        if left == right:
            return
        # Lists in manifests are already canonically ordered; report as a whole
        # when they differ, plus per-index detail when lengths allow a zip walk.
        out.append({
            "path": path,
            "value_a": left,
            "value_b": right,
            "category": _category_for_path(path),
            "availability": "both_present",
        })
        return
    availability = "both_present"
    if left is None and right is not None:
        availability = "unavailable_in_a"
    elif right is None and left is not None:
        availability = "unavailable_in_b"
    out.append({
        "path": path,
        "value_a": left,
        "value_b": right,
        "category": _category_for_path(path),
        "availability": availability,
    })


def _safe_input_document(manifest):
    """Build the input identity document, or return (None, reason) on failure."""
    if not isinstance(manifest, dict):
        return None, "manifest_not_an_object"
    try:
        return input_manifest_document(manifest), None
    except Exception as exc:
        return None, "input_document_unavailable: %s" % exc


def _input_hash(manifest, input_doc):
    stored = None
    hashes = manifest.get("hashes") if isinstance(manifest, dict) else None
    if isinstance(hashes, dict):
        stored = hashes.get("input_manifest_hash")
    if stored:
        return stored
    if input_doc is not None:
        return content_hash(input_doc)
    return None


def compare_reproducibility(a, b):
    """Compare two reproducibility manifests for input identity (C.4.3).

    Parameters
    ----------
    a, b : dict or str
        Manifest dictionaries, or filesystem paths to reproducibility.json.

    Returns
    -------
    dict
        schema_compatible, identical_inputs, input_manifest_hash_a/b,
        differences (list), summary (str). Read-only: never mutates inputs or files.

    Notes
    -----
    identical_inputs is based on canonical input_manifest identity only.
    Run id, creation time, metrics/trades/equity, and store_hash_at_run alone
    do not make inputs different. Incompatible schemas never compare as equal.
    """
    left = _load_manifest(a)
    right = _load_manifest(b)

    schema_a = left.get("schema") if isinstance(left, dict) else None
    schema_b = right.get("schema") if isinstance(right, dict) else None
    family_a = _schema_family(schema_a)
    family_b = _schema_family(schema_b)
    schema_compatible = bool(
        family_a and family_b and family_a == family_b and schema_a == schema_b
    )

    differences = []
    input_a, reason_a = _safe_input_document(left)
    input_b, reason_b = _safe_input_document(right)

    if reason_a or reason_b:
        differences.append({
            "path": "input_manifest",
            "value_a": reason_a,
            "value_b": reason_b,
            "category": "metadata",
            "availability": "unavailable",
        })

    hash_a = _input_hash(left, input_a)
    hash_b = _input_hash(right, input_b)

    if not schema_compatible:
        differences.append({
            "path": "schema",
            "value_a": schema_a,
            "value_b": schema_b,
            "category": "metadata",
            "availability": "both_present" if schema_a is not None and schema_b is not None else "unavailable",
        })
        identical_inputs = False
    elif input_a is None or input_b is None or hash_a is None or hash_b is None:
        identical_inputs = False
    else:
        identical_inputs = hash_a == hash_b
        if not identical_inputs:
            _diff_values("", input_a, input_b, differences)

    # Metadata / audit-only diffs (do not affect identical_inputs).
    meta_pairs = [
        ("run.run_id", (left.get("run") or {}).get("run_id"), (right.get("run") or {}).get("run_id")),
        (
            "run.created_at_utc",
            (left.get("run") or {}).get("created_at_utc"),
            (right.get("run") or {}).get("created_at_utc"),
        ),
        (
            "price_data.store_hash_at_run",
            (left.get("price_data") or {}).get("store_hash_at_run"),
            (right.get("price_data") or {}).get("store_hash_at_run"),
        ),
    ]
    for path, va, vb in meta_pairs:
        if va != vb:
            differences.append({
                "path": path,
                "value_a": va,
                "value_b": vb,
                "category": "metadata",
                "availability": "both_present",
            })

    # Completion state is outcome, not input identity; report when it differs.
    completion_a = left.get("completion")
    completion_b = right.get("completion")
    if completion_a != completion_b:
        _diff_values("completion", completion_a or {}, completion_b or {}, differences)

    # Stable difference ordering.
    differences.sort(key=lambda row: (row.get("path") or "", row.get("category") or ""))

    if not schema_compatible:
        summary = "Manifest schemas are incompatible; inputs are not comparable as identical."
    elif identical_inputs:
        meta_only = [row for row in differences if row.get("category") == "metadata"]
        outcome = [
            row for row in differences
            if row.get("category") == "completion_state"
        ]
        if meta_only or outcome:
            summary = (
                "Inputs are identical; run metadata and/or completion state differ."
            )
        else:
            summary = "Inputs are identical."
    else:
        categories = sorted({
            row.get("category") for row in differences
            if row.get("category") not in ("metadata", "completion_state")
        })
        if categories:
            summary = "Inputs differ in: %s." % ", ".join(categories)
        else:
            summary = "Inputs differ."

    return {
        "schema_compatible": schema_compatible,
        "identical_inputs": bool(identical_inputs),
        "input_manifest_hash_a": hash_a,
        "input_manifest_hash_b": hash_b,
        "differences": differences,
        "summary": summary,
    }
