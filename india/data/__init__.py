"""Local historical-data interfaces for paper research.

The store accepts a provider only when that provider's metadata says
permanent storage is permitted. Yahoo chart data does not have that
permission. Nothing here downloads market data or sends an order.
"""

from india.data.provider import (
    ProviderContractError,
    StorageNotPermitted,
    YAHOO_CHART_CAPABILITY,
)

__all__ = [
    "ProviderContractError",
    "StorageNotPermitted",
    "YAHOO_CHART_CAPABILITY",
]
