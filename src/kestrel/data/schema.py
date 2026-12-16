"""Canonical OHLCV frame and its validation.

One frame shape everywhere: index ``ts`` (UTC, bar open time), columns ``open, high, low, close,
volume, symbol, market, timeframe``. Validation never silently returns a gap.

Gap policy (spec section 6, D20):

- Crypto: the series must contain every UTC-aligned bar between its first and last bar; any step
  larger than one bar is a gap.
- Daily equities: the expected index is the NYSE session dates (see
  :func:`kestrel.data.calendar.expected_bars`); a missing session is a gap, a weekend or a holiday
  is not.
- Intraday equities: a step larger than one bar inside one New York session date is a gap.

With ``allow_gaps`` the missing bars are forward-filled as flat candles at the previous close with
zero volume, a boolean ``filled`` column marks them, and one log line is written per gap.
``filled`` is never written to the cache. Strategies are not meant to read it (see
:func:`strip_internal`).
"""

from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np
import pandas as pd

from kestrel.config import TIMEFRAME_SECONDS
from kestrel.data.calendar import NEW_YORK, expected_bars
from kestrel.errors import DataError
from kestrel.logsetup import get_logger

log = get_logger(__name__)

OHLCV_COLUMNS: tuple[str, ...] = ("open", "high", "low", "close", "volume")
META_COLUMNS: tuple[str, ...] = ("symbol", "market", "timeframe")
FILLED_COLUMN = "filled"
"""Boolean column set by gap filling: ``True`` on a bar the data layer made up."""
INTERNAL_COLUMNS: tuple[str, ...] = (FILLED_COLUMN,)
"""Columns the data layer adds for its own bookkeeping; dropped before features and strategies."""


def _empty_index() -> pd.DatetimeIndex:
    return pd.DatetimeIndex([], tz="UTC", name="ts")


@dataclass(frozen=True)
class GapReport:
    """Gaps found in a bar series.

    Attributes:
        n_gaps: Number of separate gaps (runs of consecutive missing bars).
        largest_bars: Most missing bars in one gap.
        locations: The first missing bar of each gap.
        missing: Every missing bar open time.
        spans: ``(first missing, last missing, count)`` per gap.
        unexpected: Bars where the calendar expects none (a daily equities bar on a holiday).
    """

    n_gaps: int
    largest_bars: int
    locations: list[pd.Timestamp]
    missing: pd.DatetimeIndex = field(default_factory=_empty_index)
    spans: list[tuple[pd.Timestamp, pd.Timestamp, int]] = field(default_factory=list)
    unexpected: pd.DatetimeIndex = field(default_factory=_empty_index)

    @property
    def has_gaps(self) -> bool:
        """Whether any bar is missing."""
        return self.n_gaps > 0

    @property
    def n_missing(self) -> int:
        """Total missing bars across every gap."""
        return len(self.missing)


def empty_ohlcv() -> pd.DataFrame:
    """Return an empty frame with the canonical columns and a UTC ``ts`` index."""
    frame = pd.DataFrame(
        {col: pd.Series(dtype="float64") for col in OHLCV_COLUMNS}
        | {col: pd.Series(dtype="object") for col in META_COLUMNS}
    )
    frame.index = _empty_index()
    return frame


def strip_internal(frame: pd.DataFrame) -> pd.DataFrame:
    """Drop the data layer's bookkeeping columns (``filled``); strategies never see them.

    Args:
        frame: A frame from :class:`kestrel.data.DataService`.

    Returns:
        The frame without :data:`INTERNAL_COLUMNS` (the same object if it had none).
    """
    present = [c for c in INTERNAL_COLUMNS if c in frame.columns]
    return frame.drop(columns=present) if present else frame


def _within_session_missing(index: pd.DatetimeIndex, timeframe: str) -> pd.DatetimeIndex:
    """Missing intraday bars between two bars of the same New York session date."""
    step = pd.Timedelta(seconds=TIMEFRAME_SECONDS[timeframe])
    if len(index) < 2:
        return _empty_index()
    local_day = index.tz_convert(NEW_YORK).normalize()
    diffs = index[1:] - index[:-1]
    same_day = local_day[1:] == local_day[:-1]
    holes = np.flatnonzero((diffs > step) & same_day)
    stamps: list[pd.Timestamp] = []
    for i in (int(h) for h in holes):
        stamps.extend(pd.date_range(index[i] + step, index[i + 1] - step, freq=step))
    return pd.DatetimeIndex(stamps, name="ts").tz_convert("UTC") if stamps else _empty_index()


def find_gaps(index: pd.DatetimeIndex, timeframe: str, market: str) -> GapReport:
    """Find missing bars in a sorted, unique UTC index against the market's calendar.

    Args:
        index: Sorted, unique UTC index of bar open times.
        timeframe: Bar size.
        market: ``crypto`` or ``equities``.

    Returns:
        A :class:`GapReport`. ``largest_bars`` counts missing bars.
    """
    idx = pd.DatetimeIndex(index)
    if len(idx) < 2:
        return GapReport(0, 0, [])
    idx = idx.tz_convert("UTC")
    expected = expected_bars(market, timeframe, idx[0].to_pydatetime(), idx[-1].to_pydatetime())
    if expected is None:
        missing = _within_session_missing(idx, timeframe)
        unexpected = _empty_index()
    else:
        missing = pd.DatetimeIndex(expected.difference(idx), name="ts")
        unexpected = pd.DatetimeIndex(idx.difference(expected), name="ts")
    if len(missing) == 0:
        return GapReport(0, 0, [], unexpected=unexpected)
    combined = idx.union(missing)
    pos = combined.get_indexer(missing)
    breaks = np.flatnonzero(np.diff(pos) != 1) + 1
    spans: list[tuple[pd.Timestamp, pd.Timestamp, int]] = []
    for run in np.split(np.arange(len(missing)), breaks):
        spans.append((missing[int(run[0])], missing[int(run[-1])], len(run)))
    return GapReport(
        n_gaps=len(spans),
        largest_bars=max(n for _, _, n in spans),
        locations=[first for first, _, _ in spans],
        missing=missing,
        spans=spans,
        unexpected=unexpected,
    )


def check_ohlcv(frame: pd.DataFrame) -> pd.DataFrame:
    """Structural checks only (no gap policy); used before anything is written to the cache.

    Checks: required columns, UTC-aware unique index in time order, no NaN prices, no
    non-positive prices, no negative volume, ``low <= min(open, close)`` and
    ``max(open, close) <= high``.

    Args:
        frame: Candidate frame.

    Returns:
        A clean copy with float64 OHLCV columns.

    Raises:
        DataError: On any violation, naming the first offending timestamp where possible.
    """
    missing = [c for c in OHLCV_COLUMNS if c not in frame.columns]
    if missing:
        raise DataError(f"missing OHLCV columns: {missing}")
    out = frame.copy()
    if not isinstance(out.index, pd.DatetimeIndex):
        raise DataError("index must be a DatetimeIndex named ts")
    if out.index.tz is None:
        raise DataError("index must be timezone-aware UTC; naive timestamps are rejected")
    out.index = out.index.tz_convert("UTC")
    out.index.name = "ts"
    if out.index.has_duplicates:
        dup = out.index[out.index.duplicated()][0]
        raise DataError(f"duplicate timestamp at {dup}")
    if not out.index.is_monotonic_increasing:
        idx = pd.DatetimeIndex(out.index)
        first = idx[1:][idx[1:] < idx[:-1]][0]
        raise DataError(f"timestamps not in time order at {first}")
    for col in OHLCV_COLUMNS:
        out[col] = out[col].astype("float64")
    prices = out[["open", "high", "low", "close"]]
    if prices.isna().any().any():
        first = out.index[prices.isna().any(axis=1)][0]
        raise DataError(f"NaN price at {first}")
    if (prices <= 0).any().any():
        first = out.index[(prices <= 0).any(axis=1)][0]
        raise DataError(f"non-positive price at {first}")
    if (out["volume"] < 0).any():
        first = out.index[out["volume"] < 0][0]
        raise DataError(f"negative volume at {first}")
    bad_low = out["low"] > np.minimum(out["open"], out["close"]) + 1e-12
    bad_high = out["high"] < np.maximum(out["open"], out["close"]) - 1e-12
    if bad_low.any() or bad_high.any():
        first = out.index[bad_low | bad_high][0]
        raise DataError(f"OHLC inconsistency (low <= open,close <= high violated) at {first}")
    return out


def _check_alignment(index: pd.DatetimeIndex, timeframe: str, market: str) -> None:
    if len(index) == 0:
        return
    if market == "equities" and timeframe == "1d":
        off = index[index != index.normalize()]
        if len(off):
            raise DataError(
                f"daily equities bars must be stamped with the session date at 00:00 UTC; "
                f"got {off[0]}"
            )
        return
    if market != "crypto":
        return  # intraday equities: providers align bars differently around the open
    step_ns = TIMEFRAME_SECONDS[timeframe] * 1_000_000_000
    off = index[np.asarray(index.as_unit("ns").asi8) % step_ns != 0]
    if len(off):
        raise DataError(f"bar at {off[0]} is not aligned to the {timeframe} UTC grid")


def _label(frame: pd.DataFrame) -> str:
    if "symbol" in frame.columns and len(frame):
        return str(frame["symbol"].iloc[0])
    return "?"


def validate_ohlcv(
    frame: pd.DataFrame,
    *,
    timeframe: str,
    market: str,
    allow_gaps: bool = False,
) -> pd.DataFrame:
    """Validate and normalise an OHLCV frame.

    Runs :func:`check_ohlcv`, checks bar alignment (UTC grid; 00:00 UTC session dates for daily
    equities), then applies the gap policy in the module docstring.

    Args:
        frame: Candidate frame.
        timeframe: Expected bar size, used for gap detection.
        market: ``crypto`` or ``equities``.
        allow_gaps: If True, gaps are forward-filled, marked in a boolean ``filled`` column and
            logged one line per gap, instead of raising. The column is present whenever this is
            True, all ``False`` when nothing was filled.

    Returns:
        A clean copy with float64 price columns.

    Raises:
        DataError: On any violation, naming the first offending timestamp where possible.
    """
    out = check_ohlcv(frame)
    index = pd.DatetimeIndex(out.index)
    _check_alignment(index, timeframe, market)
    gaps = find_gaps(index, timeframe, market)
    if len(gaps.unexpected):
        log.warning(
            "bars_on_closed_days",
            symbol=_label(out),
            count=len(gaps.unexpected),
            first=gaps.unexpected[0].isoformat(),
        )
    if gaps.has_gaps:
        if not allow_gaps:
            raise DataError(
                f"{_label(out)} {timeframe}: {gaps.n_gaps} gap(s), {gaps.n_missing} missing "
                f"bar(s); largest {gaps.largest_bars} bars; first missing {gaps.locations[0]}. "
                "Set data.allow_gaps: true to forward-fill."
            )
        out = fill_gaps(out, timeframe, market, gaps=gaps)
        for first, last, n in gaps.spans:
            log.warning(
                "gap_filled",
                symbol=_label(out),
                timeframe=timeframe,
                first=first.isoformat(),
                last=last.isoformat(),
                bars=n,
            )
    elif allow_gaps and FILLED_COLUMN not in out.columns:
        out[FILLED_COLUMN] = False
    return out


def fill_gaps(
    frame: pd.DataFrame,
    timeframe: str,
    market: str = "crypto",
    *,
    gaps: GapReport | None = None,
) -> pd.DataFrame:
    """Forward-fill missing bars (flat candles at the previous close, zero volume).

    Args:
        frame: A frame that passed :func:`check_ohlcv`.
        timeframe: Bar size.
        market: ``crypto`` or ``equities``; decides which bars are missing.
        gaps: A precomputed report for ``frame``; computed when omitted.

    Returns:
        The frame with the missing bars inserted and a boolean ``filled`` column.
    """
    report = gaps or find_gaps(pd.DatetimeIndex(frame.index), timeframe, market)
    full = pd.DatetimeIndex(frame.index).union(report.missing)
    full.name = "ts"
    out = frame.reindex(full)
    made_up = np.asarray(full.isin(report.missing))
    out["close"] = out["close"].ffill()
    for col in ("open", "high", "low"):
        out.loc[made_up, col] = out.loc[made_up, "close"]
    out["volume"] = out["volume"].fillna(0.0)
    for col in META_COLUMNS:
        if col in out.columns:
            out[col] = out[col].ffill()
    previous = (
        out[FILLED_COLUMN].fillna(False).astype(bool).to_numpy()
        if FILLED_COLUMN in out.columns
        else np.zeros(len(out), dtype=bool)
    )
    out[FILLED_COLUMN] = previous | made_up
    return out


def attach_meta(frame: pd.DataFrame, symbol: str, market: str, timeframe: str) -> pd.DataFrame:
    """Set the ``symbol``, ``market`` and ``timeframe`` columns on a frame (copy)."""
    out = frame.copy()
    out["symbol"] = symbol
    out["market"] = market
    out["timeframe"] = timeframe
    return out
