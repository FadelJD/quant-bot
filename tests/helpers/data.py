"""Bars for tests: seeded synthetic OHLCV, hand-written frames, and the committed fixtures.

Every function returns a new frame each call, so a test may change what it gets.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import pandas as pd

from kestrel.backtest.meta import load_market_meta
from kestrel.clock import ensure_utc
from kestrel.config import TIMEFRAME_SECONDS
from kestrel.data.fixtures import (
    FIXTURE_CRYPTO,
    FIXTURE_END,
    FIXTURE_START,
    FIXTURE_STOCKS,
    FIXTURE_TIMEFRAME,
    read_fixture,
)
from kestrel.data.schema import OHLCV_COLUMNS, attach_meta
from kestrel.data.synthetic import make_synthetic_ohlcv
from kestrel.types import MarketMeta
from tests.helpers.paths import FIXTURES_DIR

SYNTHETIC_SYMBOLS: tuple[str, ...] = (
    "SYN1/USDT",
    "SYN2/USDT",
    "SYN3/USDT",
    "SYN4/USDT",
    "SYN5/USDT",
)
"""The symbols of the packaged ``synthetic_5`` universe."""
DEFAULT_SEED = 7

_FIXTURE_CACHE: dict[tuple[Path, str, str], pd.DataFrame] = {}

__all__ = [
    "DEFAULT_SEED",
    "FIXTURE_CRYPTO",
    "FIXTURE_END",
    "FIXTURE_START",
    "FIXTURE_STOCKS",
    "SYNTHETIC_SYMBOLS",
    "fixture_market_meta",
    "load_fixture_frames",
    "ohlcv_frame",
    "synthetic_frames",
    "synthetic_ohlcv",
    "to_utc",
]


def to_utc(value: str | date | datetime) -> pd.Timestamp:
    """A UTC timestamp from a bare ISO date, an ISO string with an offset, a date or a datetime.

    A bare date (``"2024-03-01"`` or a ``date``) means midnight UTC.

    Raises:
        kestrel.errors.ConfigError: For a naive datetime or a time of day without an offset.
    """
    if isinstance(value, datetime):
        return pd.Timestamp(ensure_utc(value))
    if isinstance(value, date):
        return pd.Timestamp(datetime(value.year, value.month, value.day, tzinfo=UTC))
    if len(value) == 10:
        return pd.Timestamp(date.fromisoformat(value)).tz_localize("UTC")
    return pd.Timestamp(ensure_utc(datetime.fromisoformat(value)))


def synthetic_ohlcv(
    seed: int = DEFAULT_SEED,
    drift: float = 0.1,
    vol: float = 0.4,
    n: int = 250,
    **kwargs: Any,
) -> pd.DataFrame:
    """A seeded random-walk OHLCV frame (``kestrel.data.synthetic.make_synthetic_ohlcv``).

    Args:
        seed: RNG seed; the same arguments always give the same frame.
        drift: Annualised drift of log returns.
        vol: Annualised volatility of log returns.
        n: Number of bars.
        **kwargs: Passed through: ``start`` (default 2022-01-01 UTC; anything :func:`to_utc`
            takes, so ``"2024-03-01"`` works too), ``timeframe``, ``symbol``, ``market``,
            ``start_price``, ``regime_length``, ``volume``.

    Returns:
        A canonical frame: UTC ``ts`` index of bar open times, OHLCV and meta columns.
    """
    start = kwargs.get("start")
    if isinstance(start, str | date):
        kwargs["start"] = to_utc(start).to_pydatetime()
    return make_synthetic_ohlcv(seed, drift, vol, n, **kwargs)


def synthetic_frames(
    symbols: Iterable[str] = SYNTHETIC_SYMBOLS,
    *,
    seed: int = DEFAULT_SEED,
    n: int = 250,
    drift: float = 0.1,
    vol: float = 0.4,
    **kwargs: Any,
) -> dict[str, pd.DataFrame]:
    """One synthetic frame per symbol, seeded ``seed``, ``seed + 1``, ... in the order given.

    These are not the bars of ``data.source: synthetic`` (that source derives each symbol's seed
    from its name: ``kestrel.data.synthetic.anchored_synthetic_ohlcv``).
    """
    return {
        sym: synthetic_ohlcv(seed + i, drift, vol, n, symbol=sym, **kwargs)
        for i, sym in enumerate(symbols)
    }


def ohlcv_frame(
    rows: Sequence[Sequence[float]],
    *,
    start: str | date | datetime = "2024-01-01",
    timeframe: str = "1d",
    symbol: str = "TEST/USDT",
    market: str = "crypto",
    index: Sequence[Any] | pd.DatetimeIndex | None = None,
) -> pd.DataFrame:
    """A frame from hand-written ``(open, high, low, close, volume)`` rows, for worked examples.

    Nothing is validated, so a test can build a bad frame on purpose (duplicates, bad OHLC).

    Args:
        rows: One ``(open, high, low, close, volume)`` per bar.
        start: Open time of the first bar (bare dates are midnight UTC).
        timeframe: Bar size; consecutive bars are one bar apart.
        symbol: Value of the ``symbol`` column.
        market: Value of the ``market`` column.
        index: Explicit bar open times instead of ``start`` and ``timeframe`` (for example NYSE
            session dates); each must be UTC-aware or a bare ISO date.

    Returns:
        A frame with the canonical columns and a ``ts`` index.
    """
    if index is None:
        ts = pd.date_range(
            to_utc(start),
            periods=len(rows),
            freq=pd.Timedelta(seconds=TIMEFRAME_SECONDS[timeframe]),
            name="ts",
        )
    else:
        ts = pd.DatetimeIndex([to_utc(v) if isinstance(v, str) else v for v in index], name="ts")
    frame = pd.DataFrame(
        [[float(v) for v in row] for row in rows], index=ts, columns=list(OHLCV_COLUMNS)
    )
    return attach_meta(frame, symbol, market, timeframe)


def load_fixture_frames(
    market: str = "crypto",
    symbols: Iterable[str] | None = None,
    *,
    start: str | date | datetime | None = None,
    end: str | date | datetime | None = None,
    root: Path = FIXTURES_DIR,
) -> dict[str, pd.DataFrame]:
    """The committed daily fixtures under ``tests/fixtures/`` (2024-01-01 to 2025-12-31).

    Args:
        market: ``crypto`` (5 pairs, every UTC day) or ``equities`` (10 stocks, NYSE sessions).
        symbols: Subset to load; default every fixture symbol of the market.
        start: First bar open time to keep (inclusive).
        end: Last bar open time to keep (inclusive).
        root: Fixtures root.

    Returns:
        ``{symbol: frame}`` in float64 with meta columns; a fresh copy on every call.
    """
    names = tuple(symbols) if symbols is not None else _fixture_symbols(market)
    lo = to_utc(start) if start is not None else None
    hi = to_utc(end) if end is not None else None
    out: dict[str, pd.DataFrame] = {}
    for sym in names:
        key = (root, market, sym)
        if key not in _FIXTURE_CACHE:
            _FIXTURE_CACHE[key] = read_fixture(root, market, sym, FIXTURE_TIMEFRAME)
        frame = _FIXTURE_CACHE[key]
        if lo is not None:
            frame = frame[frame.index >= lo]
        if hi is not None:
            frame = frame[frame.index <= hi]
        out[sym] = frame.copy(deep=True)
    return out


def fixture_market_meta(
    symbols: Iterable[str] = (), market: str = "crypto", *, root: Path = FIXTURES_DIR
) -> dict[str, MarketMeta]:
    """Trading rules from ``tests/fixtures/market_meta.json``, plus defaults for ``symbols``."""
    return load_market_meta(root, symbols=tuple(symbols), market=market)


def _fixture_symbols(market: str) -> tuple[str, ...]:
    if market == "crypto":
        return FIXTURE_CRYPTO
    if market == "equities":
        return FIXTURE_STOCKS
    raise ValueError(f"market must be crypto or equities, not {market!r}")
