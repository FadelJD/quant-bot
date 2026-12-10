"""Resample a canonical OHLCV frame to a coarser timeframe, so one cached series serves several.

Pure functions: no I/O, no logging, inputs are never modified.
"""

from __future__ import annotations

import pandas as pd

from kestrel.config import TIMEFRAME_SECONDS
from kestrel.data.calendar import NEW_YORK
from kestrel.data.schema import FILLED_COLUMN, OHLCV_COLUMNS, attach_meta, empty_ohlcv
from kestrel.errors import DataError

_AGG: dict[str, str] = {
    "open": "first",
    "high": "max",
    "low": "min",
    "close": "last",
    "volume": "sum",
}


def _source_timeframe(frame: pd.DataFrame) -> str:
    if "timeframe" in frame.columns and len(frame):
        values = frame["timeframe"].dropna().unique()
        if len(values) == 1 and str(values[0]) in TIMEFRAME_SECONDS:
            return str(values[0])
    if len(frame) >= 2:
        step = int(pd.Series(frame.index).diff().dropna().min().total_seconds())
        for name, seconds in TIMEFRAME_SECONDS.items():
            if seconds == step:
                return name
    raise DataError("cannot tell the source timeframe; pass from_timeframe")


def resample_ohlcv(
    frame: pd.DataFrame,
    to: str,
    *,
    from_timeframe: str | None = None,
    market: str | None = None,
    drop_partial: bool = True,
) -> pd.DataFrame:
    """Aggregate bars to a coarser timeframe (for example 1h to 4h or 1d).

    Buckets are labelled with their open time. Crypto and intraday buckets align to UTC
    boundaries; daily equities buckets are the New York session date at 00:00 UTC, the same
    convention as a daily equities bar. ``open`` is the first open, ``high`` the maximum, ``low``
    the minimum, ``close`` the last close and ``volume`` the sum. A ``filled`` column, if present,
    becomes ``True`` for a bucket that contains any filled bar.

    Args:
        frame: Canonical OHLCV frame, sorted by time.
        to: Target timeframe; a whole multiple of the source timeframe.
        from_timeframe: Source timeframe; read from the ``timeframe`` column when omitted.
        market: ``crypto`` or ``equities``; read from the ``market`` column when omitted.
        drop_partial: Drop crypto buckets with fewer source bars than the ratio, so a missing
            hour never hides inside a complete-looking 4h bar. Equities buckets are kept: the
            number of bars in a session varies.

    Returns:
        A canonical frame at timeframe ``to``.

    Raises:
        DataError: If ``to`` is not a coarser whole multiple of the source timeframe.
    """
    if to not in TIMEFRAME_SECONDS:
        raise DataError(f"unknown timeframe {to!r}")
    if frame.empty:
        return empty_ohlcv()
    src = from_timeframe or _source_timeframe(frame)
    src_s, to_s = TIMEFRAME_SECONDS[src], TIMEFRAME_SECONDS[to]
    if to_s <= src_s or to_s % src_s:
        raise DataError(f"cannot resample {src} to {to}: target must be a coarser multiple")
    mkt = market or (str(frame["market"].iloc[0]) if "market" in frame.columns else "crypto")
    index = pd.DatetimeIndex(frame.index).tz_convert("UTC")
    if mkt == "equities" and to == "1d":
        local = index.tz_convert(NEW_YORK)
        keys = pd.DatetimeIndex(local.tz_localize(None).normalize()).tz_localize("UTC")
    else:
        keys = index.floor(pd.Timedelta(seconds=to_s))
    data = frame[list(OHLCV_COLUMNS)].copy()
    data.index = index
    grouped = data.groupby(keys)
    out = grouped.agg(_AGG)
    if FILLED_COLUMN in frame.columns:
        flags = pd.Series(frame[FILLED_COLUMN].to_numpy(dtype=bool), index=index)
        out[FILLED_COLUMN] = flags.groupby(keys).any()
    if drop_partial and mkt == "crypto":
        counts = grouped.size()
        out = out[counts == to_s // src_s]
    out.index = pd.DatetimeIndex(out.index, name="ts")
    symbol = str(frame["symbol"].iloc[0]) if "symbol" in frame.columns else ""
    return attach_meta(out, symbol, mkt, to)
