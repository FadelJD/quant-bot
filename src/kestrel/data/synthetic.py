"""Deterministic synthetic OHLCV for tests, fixtures, and the validation layer's resampling test."""

from __future__ import annotations

import math
from datetime import UTC, datetime

import numpy as np
import pandas as pd

from kestrel.clock import ensure_utc
from kestrel.config import TIMEFRAME_SECONDS
from kestrel.data.schema import OHLCV_COLUMNS, attach_meta, empty_ohlcv

SYNTHETIC_EPOCH = datetime(2022, 1, 1, tzinfo=UTC)
"""Bar 0 of every anchored synthetic series (:func:`anchored_synthetic_ohlcv`)."""
SYNTHETIC_BLOCK = 1461
"""Bars per generated block: four years of daily bars, 2022-01-01 to 2025-12-31.

Block 0 is exactly ``make_synthetic_ohlcv(symbol_seed(symbol), drift, vol, 1461)``, so the
quickstart window reads the same bars it always has.
"""


def make_synthetic_ohlcv(
    seed: int,
    drift: float,
    vol: float,
    n: int,
    *,
    start: datetime | None = None,
    timeframe: str = "1d",
    symbol: str = "SYN/USDT",
    market: str = "crypto",
    start_price: float = 100.0,
    regime_length: int | None = None,
    volume: float = 1_000_000.0,
) -> pd.DataFrame:
    """Generate a geometric random walk with optional alternating drift regimes.

    Args:
        seed: RNG seed; the same seed always yields the same frame.
        drift: Annualised drift of log returns.
        vol: Annualised volatility of log returns.
        n: Number of bars.
        start: UTC start timestamp (default 2022-01-01).
        timeframe: Bar size.
        symbol: Symbol label.
        market: ``crypto`` or ``equities``.
        start_price: First close.
        regime_length: If set, drift flips sign every ``regime_length`` bars, giving a trend
            strategy something real to catch.
        volume: Mean bar volume in base units.

    Returns:
        A canonical OHLCV frame.
    """
    rng = np.random.default_rng(seed)
    per_year = 365.0 * 86_400 / TIMEFRAME_SECONDS[timeframe]
    mu = drift / per_year
    sigma = vol / np.sqrt(per_year)
    sign = np.ones(n)
    if regime_length:
        sign = np.where((np.arange(n) // regime_length) % 2 == 0, 1.0, -1.0)
    rets = mu * sign + sigma * rng.standard_normal(n)
    close = start_price * np.exp(np.cumsum(rets))
    open_ = np.empty(n)
    open_[0] = start_price
    open_[1:] = close[:-1] * np.exp(sigma * 0.1 * rng.standard_normal(n - 1))
    wick = np.abs(sigma * rng.standard_normal(n)) * close
    high = np.maximum(open_, close) + wick
    low = np.minimum(open_, close) - wick
    low = np.maximum(low, 1e-6)
    vol_series = volume * np.exp(0.3 * rng.standard_normal(n))
    begin = ensure_utc(start) if start else datetime.fromisoformat("2022-01-01T00:00:00+00:00")
    index = pd.date_range(
        begin,
        periods=n,
        freq=pd.Timedelta(seconds=TIMEFRAME_SECONDS[timeframe]),
        tz="UTC",
        name="ts",
    )
    frame = pd.DataFrame(
        {"open": open_, "high": high, "low": low, "close": close, "volume": vol_series}, index=index
    )
    return attach_meta(frame, symbol, market, timeframe)


def resample_path(frame: pd.DataFrame, seed: int, block: int = 20) -> pd.DataFrame:
    """Block-bootstrap a price path: keeps the return distribution, scrambles the calendar.

    Used by the memorisation check: a strategy that keyed off specific dates loses its edge here,
    a strategy that keyed off price structure keeps most of it.

    Args:
        frame: Canonical OHLCV frame.
        seed: RNG seed.
        block: Block length in bars.

    Returns:
        A frame with the same index and the same shape statistics but a resampled path.
    """
    rng = np.random.default_rng(seed)
    n = len(frame)
    if n < 2:
        return frame.copy()
    close = frame["close"].to_numpy()
    log_ret = np.diff(np.log(close))
    ratios = {col: (frame[col].to_numpy() / close) for col in ("open", "high", "low")}
    volume = frame["volume"].to_numpy()
    n_blocks = int(np.ceil((n - 1) / block))
    starts = rng.integers(0, max(1, len(log_ret) - block + 1), size=n_blocks)
    idx = np.concatenate([np.arange(s, s + block) for s in starts])[: n - 1]
    idx = np.clip(idx, 0, len(log_ret) - 1)
    new_close = close[0] * np.exp(np.concatenate([[0.0], np.cumsum(log_ret[idx])]))
    bar_idx = np.concatenate([[0], idx + 1])
    out = frame.copy()
    out["close"] = new_close
    for col, ratio in ratios.items():
        out[col] = new_close * ratio[bar_idx]
    out["volume"] = volume[bar_idx]
    out["high"] = np.maximum(out["high"], np.maximum(out["open"], out["close"]))
    out["low"] = np.minimum(out["low"], np.minimum(out["open"], out["close"]))
    return out


def symbol_seed(symbol: str) -> int:
    """Seed of a symbol's synthetic series, so every symbol gets a different walk."""
    return sum(ord(c) for c in symbol) * 7919


def _block_seed(seed: int, block: int) -> int:
    if block == 0:
        return seed
    return (seed * 1_000_003 + (block + (1 << 32)) * 7_919) % (1 << 63)


def _growth(seed: int, drift: float, vol: float, timeframe: str) -> float:
    """Last close over start price of one block, computed exactly as make_synthetic_ohlcv does."""
    rng = np.random.default_rng(seed)
    per_year = 365.0 * 86_400 / TIMEFRAME_SECONDS[timeframe]
    mu = drift / per_year
    sigma = vol / np.sqrt(per_year)
    rets = mu * np.ones(SYNTHETIC_BLOCK) + sigma * rng.standard_normal(SYNTHETIC_BLOCK)
    return float(np.exp(np.cumsum(rets))[-1])


def _block_prices(
    seed: int, drift: float, vol: float, timeframe: str, first: int, last: int
) -> dict[int, float]:
    """Start price of blocks ``first..last``, chained so each block opens at the last close."""
    prices: dict[int, float] = {0: 100.0}
    price = 100.0
    for k in range(0, last):
        price = price * _growth(_block_seed(seed, k), drift, vol, timeframe)
        prices[k + 1] = price
    price = 100.0
    for k in range(-1, first - 1, -1):
        price = price / _growth(_block_seed(seed, k), drift, vol, timeframe)
        prices[k] = price
    return {k: prices[k] for k in range(first, last + 1)}


def _positions(
    market: str, timeframe: str, start: datetime, end: datetime
) -> tuple[int, pd.DatetimeIndex]:
    """Position of the first bar in the window relative to the epoch, and the window's index."""
    if market == "equities" and timeframe == "1d":
        from kestrel.data.calendar import nyse

        lo, hi = min(start, SYNTHETIC_EPOCH), max(end, SYNTHETIC_EPOCH)
        days = nyse().session_dates(lo, hi)
        window = days[(days >= pd.Timestamp(start)) & (days <= pd.Timestamp(end))]
        if len(window) == 0:
            return 0, window
        epoch_pos = int(days.searchsorted(pd.Timestamp(SYNTHETIC_EPOCH)))
        first = int(days.searchsorted(window[0]))
        return first - epoch_pos, pd.DatetimeIndex(window, name="ts")
    step = TIMEFRAME_SECONDS[timeframe]
    i0 = math.ceil((start - SYNTHETIC_EPOCH).total_seconds() / step)
    i1 = math.floor((end - SYNTHETIC_EPOCH).total_seconds() / step)
    if i1 < i0:
        return 0, pd.DatetimeIndex([], tz="UTC", name="ts")
    index = pd.date_range(
        SYNTHETIC_EPOCH + pd.Timedelta(seconds=step * i0),
        periods=i1 - i0 + 1,
        freq=pd.Timedelta(seconds=step),
        name="ts",
    )
    return i0, index


def anchored_synthetic_ohlcv(
    symbol: str,
    timeframe: str,
    start: datetime,
    end: datetime,
    *,
    market: str = "crypto",
    drift: float = 0.05,
    vol: float = 0.6,
) -> pd.DataFrame:
    """One infinite synthetic series per symbol, sliced to ``[start, end]``.

    Bar ``i`` (counted from :data:`SYNTHETIC_EPOCH`) has the same value whatever window asks for
    it, so a cached head or tail joins the rest of the series without a jump, and a backtest
    reads the same bars whether its data came from one request or several. The series is a chain
    of :func:`make_synthetic_ohlcv` blocks of :data:`SYNTHETIC_BLOCK` bars, each opening at the
    previous block's last close. Crypto and intraday bars sit on the UTC grid; daily equities
    bars on NYSE session dates at 00:00 UTC.

    Args:
        symbol: Symbol label; also picks the seed.
        timeframe: Bar size.
        start: Window start (UTC).
        end: Window end (UTC, inclusive).
        market: ``crypto`` or ``equities``.
        drift: Annualised drift of log returns.
        vol: Annualised volatility of log returns.

    Returns:
        A canonical OHLCV frame (empty if the window holds no bar).
    """
    s, e = ensure_utc(start), ensure_utc(end)
    i0, index = _positions(market, timeframe, s, e)
    if len(index) == 0:
        return empty_ohlcv()
    i1 = i0 + len(index) - 1
    seed = symbol_seed(symbol)
    k0, k1 = i0 // SYNTHETIC_BLOCK, i1 // SYNTHETIC_BLOCK
    prices = _block_prices(seed, drift, vol, timeframe, k0, k1)
    parts: list[np.ndarray] = []
    for k in range(k0, k1 + 1):
        block = make_synthetic_ohlcv(
            _block_seed(seed, k),
            drift,
            vol,
            SYNTHETIC_BLOCK,
            timeframe=timeframe,
            symbol=symbol,
            market=market,
            start_price=prices[k],
        )
        lo = max(i0, k * SYNTHETIC_BLOCK) - k * SYNTHETIC_BLOCK
        hi = min(i1, (k + 1) * SYNTHETIC_BLOCK - 1) - k * SYNTHETIC_BLOCK
        parts.append(block[list(OHLCV_COLUMNS)].to_numpy()[lo : hi + 1])
    frame = pd.DataFrame(np.vstack(parts), index=index, columns=list(OHLCV_COLUMNS))
    return attach_meta(frame, symbol, market, timeframe)
