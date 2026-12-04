"""Synthetic historical provider for offline tests.

The candles are invented. This provider is the only writer the store tests
use. It does not read Yahoo, NSE, or any network endpoint.
"""

import json

from india.data.provider import (
    FetchRequest,
    FetchResult,
    ProviderCapability,
    ProviderContractError,
    default_retrieved_at,
)
from india.market.calendar import IST, ensure_ist

SYNTHETIC_TERMS = (
    "Invented OHLCV for offline tests. Not a market-data provider and not "
    "a copy of a vendor response."
)


def synthetic_capability():
    return ProviderCapability(
        provider="synthetic",
        storage_permitted=True,
        retention_restrictions="Synthetic fixture. Retain only inside the test store.",
        redistribution_restrictions="Test fixture only. Not market data.",
        source_terms=SYNTHETIC_TERMS,
    )


class SyntheticProvider(object):
    """Returns scripted points for the requested date window, or one error."""

    def __init__(self, points=None, error=None, limitations=None, price_basis="synthetic_unadjusted",
                 capability=None, retrieved_at=None):
        self.capability = capability or synthetic_capability()
        self.points = list(points or [])
        self.error = error
        self.limitations = list(limitations or ["synthetic fixture is not market data"])
        self.price_basis = price_basis
        self.retrieved_at = retrieved_at or default_retrieved_at()
        self.calls = []

    def fetch(self, request):
        if not isinstance(request, FetchRequest):
            raise ProviderContractError("synthetic fetch expects a FetchRequest")
        self.calls.append(request)
        if self.error:
            return FetchResult(
                self.capability, request, self.retrieved_at, self.price_basis, [],
                status="error", error=self.error, limitations=self.limitations,
            )
        allowed = set(request.timestamps)
        window = []
        for point in self.points:
            moment = ensure_ist(point["ts_original"]) if not isinstance(point["ts_original"], str) else _parse(point["ts_original"])
            if allowed:
                if moment is None:
                    continue
                iso = moment.astimezone(IST).replace(microsecond=0).isoformat()
                if iso in allowed:
                    window.append(point)
                continue
            if moment is None:
                window.append(point)
                continue
            if request.start <= moment.astimezone(IST).date() <= request.end:
                window.append(point)
        return FetchResult(
            self.capability, request, self.retrieved_at, self.price_basis, window,
            status="ok", limitations=self.limitations,
        )


def _parse(value):
    try:
        from datetime import datetime
        moment = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    if moment.tzinfo is None:
        return None
    return moment


def load_fixture(path):
    """Build a provider from an invented JSON fixture. No network."""
    with open(path, encoding="utf-8") as handle:
        payload = json.load(handle)
    capability = ProviderCapability(
        provider=payload["provider"],
        storage_permitted=payload["storage_permitted"],
        retention_restrictions=payload["retention_restrictions"],
        redistribution_restrictions=payload["redistribution_restrictions"],
        source_terms=payload["source_terms"],
    )
    return SyntheticProvider(
        points=payload.get("points") or [],
        error=payload.get("error"),
        limitations=payload.get("limitations") or [],
        price_basis=payload.get("price_basis") or "synthetic_unadjusted",
        capability=capability,
        retrieved_at=payload.get("retrieved_at"),
    )
