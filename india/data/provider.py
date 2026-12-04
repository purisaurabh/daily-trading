"""Historical provider contract.

A provider may be stored only when storage_permitted is true. The Yahoo
chart capability is recorded here so the store can refuse it. This module
does not call Yahoo, does not add endpoints, and does not retry a request.
"""

import datetime as dt

from india.market.calendar import IST, CalendarError, ensure_ist


class ProviderContractError(ValueError):
    """Raised when provider metadata or a fetch result is incomplete."""


class StorageNotPermitted(RuntimeError):
    """Raised when a provider is not allowed into the permanent store."""


class ProviderCapability(object):
    """Storage and licensing metadata. This is not a licence grant by itself."""

    def __init__(self, provider, storage_permitted, retention_restrictions,
                 redistribution_restrictions, source_terms):
        if not isinstance(provider, str) or not provider.strip():
            raise ProviderContractError("provider name is required")
        if not isinstance(storage_permitted, bool):
            raise ProviderContractError("storage_permitted must be true or false")
        for label, text in (
            ("retention_restrictions", retention_restrictions),
            ("redistribution_restrictions", redistribution_restrictions),
            ("source_terms", source_terms),
        ):
            if not isinstance(text, str) or not text.strip():
                raise ProviderContractError("%s is required" % label)
        self.provider = provider.strip()
        self.storage_permitted = storage_permitted
        self.retention_restrictions = retention_restrictions.strip()
        self.redistribution_restrictions = redistribution_restrictions.strip()
        self.source_terms = source_terms.strip()

    def as_dict(self):
        return {
            "provider": self.provider,
            "storage_permitted": self.storage_permitted,
            "retention_restrictions": self.retention_restrictions,
            "redistribution_restrictions": self.redistribution_restrictions,
            "source_terms": self.source_terms,
        }


YAHOO_CHART_CAPABILITY = ProviderCapability(
    provider="yahoo",
    storage_permitted=False,
    retention_restrictions=(
        "Permanent retention of Yahoo chart responses has not been established."
    ),
    redistribution_restrictions=(
        "Redistribution of Yahoo chart responses has not been established."
    ),
    source_terms=(
        "Unofficial Yahoo chart endpoint. A permanent historical archive was "
        "not cleared. The existing scanner is unchanged and is not an archive writer."
    ),
)


class FetchRequest(object):
    def __init__(self, symbol, exchange, interval, start, end, timestamps=None):
        from india.backtesting.data import interval_seconds, parse_date
        from india.market.symbols import normalize_exchange

        self.symbol = (symbol or "").strip().upper()
        self.exchange = normalize_exchange(exchange)
        self.interval = (interval or "").strip()
        self.start = parse_date(start)
        self.end = parse_date(end)
        if not self.symbol:
            raise ProviderContractError("symbol is required")
        if not self.interval:
            raise ProviderContractError("interval is required")
        interval_seconds(self.interval)
        if self.end < self.start:
            raise ProviderContractError("end date is before the start date")
        self.timestamps = _timestamp_list(timestamps, self.start, self.end)

    def as_dict(self):
        return {
            "symbol": self.symbol,
            "exchange": self.exchange,
            "interval": self.interval,
            "start": self.start.isoformat(),
            "end": self.end.isoformat(),
            "timestamps": list(self.timestamps),
        }


def _timestamp_list(timestamps, start, end):
    """Sorted unique IST timestamps inside the requested dates."""
    if not timestamps:
        return ()
    found = []
    for item in timestamps:
        if isinstance(item, str):
            try:
                item = dt.datetime.fromisoformat(item)
            except ValueError as exc:
                raise ProviderContractError("requested timestamp is not a datetime") from exc
        if not isinstance(item, dt.datetime):
            raise ProviderContractError("requested timestamp is not a datetime")
        try:
            moment = ensure_ist(item).replace(microsecond=0)
        except CalendarError as exc:
            raise ProviderContractError("requested timestamp must be timezone-aware") from exc
        if moment.date() < start or moment.date() > end:
            raise ProviderContractError("requested timestamp is outside the date range")
        found.append(moment.isoformat())
    return tuple(sorted(set(found)))


def _aware(moment):
    if isinstance(moment, str):
        moment = dt.datetime.fromisoformat(moment)
    return ensure_ist(moment).replace(microsecond=0)


class FetchResult(object):
    """One provider response. Points are raw. The store normalizes them."""

    def __init__(self, capability, request, retrieved_at, price_basis, points,
                 status="ok", error=None, limitations=None):
        if not isinstance(capability, ProviderCapability):
            raise ProviderContractError("capability metadata is required")
        if not isinstance(request, FetchRequest):
            raise ProviderContractError("request is required")
        if not isinstance(price_basis, str) or not price_basis.strip():
            raise ProviderContractError("price_basis is required")
        if status not in ("ok", "error"):
            raise ProviderContractError("status must be ok or error")
        if status == "error" and (not isinstance(error, str) or not error.strip()):
            raise ProviderContractError("an error result needs an explanation")
        if status == "ok" and error:
            raise ProviderContractError("an ok result cannot carry an error")
        if not isinstance(points, list):
            raise ProviderContractError("points must be a list")
        if status == "error" and points:
            raise ProviderContractError("an error result cannot carry candles")
        self.capability = capability
        self.request = request
        self.retrieved_at = _aware(retrieved_at)
        self.price_basis = price_basis.strip()
        self.points = [_clean_point(point) for point in points]
        self.status = status
        self.error = None if error is None else error.strip()
        self.limitations = [str(item) for item in (limitations or []) if str(item).strip()]

    def provenance(self, fetch_id, raw_sha256):
        """Identity fields for this fetch. Paths are not part of the hash."""
        return {
            "fetch_id": fetch_id,
            "provider": self.capability.provider,
            "storage_permitted": self.capability.storage_permitted,
            "retention_restrictions": self.capability.retention_restrictions,
            "redistribution_restrictions": self.capability.redistribution_restrictions,
            "source_terms": self.capability.source_terms,
            "symbol": self.request.symbol,
            "exchange": self.request.exchange,
            "interval": self.request.interval,
            "requested_start": self.request.start.isoformat(),
            "requested_end": self.request.end.isoformat(),
            "retrieved_at": self.retrieved_at.isoformat(),
            "price_basis": self.price_basis,
            "status": self.status,
            "error": self.error,
            "limitations": list(self.limitations),
            "raw_sha256": raw_sha256,
        }


def _clean_point(point):
    if not isinstance(point, dict) or "ts_original" not in point:
        raise ProviderContractError("each point needs ts_original")
    original = point["ts_original"]
    if isinstance(original, dt.datetime):
        original = _aware(original).isoformat()
    elif isinstance(original, str) and original.strip():
        original = original.strip()
    else:
        raise ProviderContractError("ts_original must be a timestamp")
    cleaned = {"ts_original": original}
    for name in ("open", "high", "low", "close", "volume"):
        cleaned[name] = point.get(name)
    return cleaned


def default_retrieved_at():
    return dt.datetime(2026, 1, 7, 16, 0, tzinfo=IST)
