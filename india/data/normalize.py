"""Normalize raw points into Asia/Kolkata candles.

Nulls and malformed timestamps are preserved as defects. No candle is invented.
Prices are decimal strings. This module does not adjust for corporate actions.
"""

import datetime as dt
import hashlib
import json
from decimal import Decimal, InvalidOperation

from india.market.calendar import IST, ensure_ist

OHLC_FIELDS = ("open", "high", "low", "close", "volume")


def load_defaults():
    import os
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "defaults.json")
    with open(path, encoding="utf-8") as handle:
        return json.load(handle)


def canonical_bytes(payload):
    text = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return text.encode("utf-8")


def sha256_bytes(body):
    return hashlib.sha256(body).hexdigest()


def sha256_obj(payload):
    return sha256_bytes(canonical_bytes(payload))


def decimal_text(value):
    if value is None:
        return None
    if isinstance(value, str) and not value.strip():
        return None
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    if not number.is_finite():
        return None
    return format(number, "f")


def normalize_points(points, symbol, exchange, interval, price_basis, source):
    """Return (candles, defects). A bad timestamp does not become a candle."""
    candles = []
    defects = []
    for point in points:
        original = point.get("ts_original")
        parsed, problem = _parse_original(original)
        if problem is not None:
            defects.append({
                "symbol": symbol,
                "exchange": exchange,
                "interval": interval,
                "session_date": None,
                "timestamp": original if isinstance(original, str) else None,
                "defect_type": "malformed_timestamp",
                "source": source,
                "severity": "blocking",
                "explanation": problem,
                "price_basis": price_basis,
            })
            continue
        ist = parsed.astimezone(IST).replace(microsecond=0)
        values = {}
        null_fields = []
        for name in OHLC_FIELDS:
            text = decimal_text(point.get(name))
            values[name] = text
            if text is None:
                null_fields.append(name)
        candles.append({
            "symbol": symbol,
            "exchange": exchange,
            "interval": interval,
            "ts_original": original if isinstance(original, str) else parsed.isoformat(),
            "ts_ist": ist.isoformat(),
            "session_date": ist.date().isoformat(),
            "open": values["open"],
            "high": values["high"],
            "low": values["low"],
            "close": values["close"],
            "volume": values["volume"],
            "null_fields": null_fields,
            "price_basis": price_basis,
        })
    candles.sort(key=lambda row: (row["ts_ist"], row["ts_original"]))
    return candles, defects


def values_equal(left, right):
    keys = ("open", "high", "low", "close", "volume", "null_fields", "price_basis", "ts_original")
    for key in keys:
        if left.get(key) != right.get(key):
            return False
    return True


def raw_document(result, schema_version, normalizer_version):
    """Canonical raw body. Retrieval time stays in the catalog, not in the bytes."""
    points = []
    for point in result.points:
        item = {"ts_original": point["ts_original"]}
        for name in OHLC_FIELDS:
            item[name] = point.get(name)
        points.append(item)
    points.sort(key=lambda row: ("" if row["ts_original"] is None else str(row["ts_original"])))
    return {
        "schema_version": schema_version,
        "normalizer_version": normalizer_version,
        "provider": result.capability.provider,
        "symbol": result.request.symbol,
        "exchange": result.request.exchange,
        "interval": result.request.interval,
        "price_basis": result.price_basis,
        "requested_start": result.request.start.isoformat(),
        "requested_end": result.request.end.isoformat(),
        "status": result.status,
        "error": result.error,
        "limitations": list(result.limitations),
        "points": points,
    }


def _parse_original(original):
    if isinstance(original, dt.datetime):
        try:
            return ensure_ist(original), None
        except Exception as exc:
            return None, "timestamp is not usable: %s" % exc
    if not isinstance(original, str) or not original.strip():
        return None, "timestamp is missing"
    text = original.strip()
    try:
        moment = dt.datetime.fromisoformat(text)
    except ValueError:
        return None, "timestamp could not be parsed: %s" % text
    if moment.tzinfo is None or moment.tzinfo.utcoffset(moment) is None:
        return None, "timestamp has no timezone: %s" % text
    return moment, None
