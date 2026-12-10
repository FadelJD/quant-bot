"""Data layer: fetchers, parquet cache, universes, calendars, and the canonical OHLCV schema."""

from kestrel.data.resample import resample_ohlcv
from kestrel.data.schema import OHLCV_COLUMNS, strip_internal, validate_ohlcv
from kestrel.data.service import CrossCheckResult, DataService
from kestrel.data.synthetic import make_synthetic_ohlcv

__all__ = [
    "OHLCV_COLUMNS",
    "CrossCheckResult",
    "DataService",
    "make_synthetic_ohlcv",
    "resample_ohlcv",
    "strip_internal",
    "validate_ohlcv",
]
