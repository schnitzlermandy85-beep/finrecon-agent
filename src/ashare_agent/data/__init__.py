"""Validated data adapters and append-only historical evidence storage."""

from .bars import MarketBar, load_market_csv, market_frame
from .providers import AKShareProvider, BaoStockProvider, SourceFailure, TushareProvider
from .store import RawStore, VersionConflict, make_raw_document

__all__ = [
    "AKShareProvider",
    "BaoStockProvider",
    "MarketBar",
    "RawStore",
    "SourceFailure",
    "TushareProvider",
    "VersionConflict",
    "load_market_csv",
    "make_raw_document",
    "market_frame",
]
