"""In-memory bar source for rehearsals: the live loop reads it through ``DataService`` (D21).

:class:`FrameSource` implements :class:`~kestrel.data.fetchers.BarSource` over frames already in
memory, so a rehearsal exercises the same cached, validated, incremental data path as a paper
run, without a network. The data layer never asks for a bar that has not closed at the
simulated time, so the frames may extend past the rehearsal without any lookahead.
"""

from __future__ import annotations

from bisect import bisect_right
from collections.abc import Mapping
from datetime import datetime, timedelta

import pandas as pd

from kestrel.clock import ensure_utc
from kestrel.config import TIMEFRAME_SECONDS
from kestrel.data.calendar import bar_close_time
from kestrel.data.schema import strip_internal
from kestrel.errors import AdapterError


class FrameSource:
    """``BarSource`` serving slices of per-symbol OHLCV frames (no network)."""

    name = "frames"

    def __init__(self, frames: Mapping[str, pd.DataFrame], market: str) -> None:
        """Index the frames.

        Args:
            frames: Symbol -> canonical OHLCV frame (UTC index of bar open times).
            market: ``crypto`` or ``equities``.
        """
        self.market = market
        self._frames = {s: strip_internal(f).sort_index() for s, f in frames.items()}
        self.calls = 0

    def fetch(self, symbol: str, timeframe: str, start: datetime, end: datetime) -> pd.DataFrame:
        """Bars with open time in ``[start, end]`` (empty for an unknown symbol)."""
        self.calls += 1
        frame = self._frames.get(symbol)
        if frame is None:
            return pd.DataFrame()
        s, e = pd.Timestamp(ensure_utc(start)), pd.Timestamp(ensure_utc(end))
        idx = pd.DatetimeIndex(frame.index)
        return frame[(idx >= s) & (idx <= e)]


class CalendarPriceFeed:
    """``(symbol, ts) -> close`` of the newest bar whose real close is at or before ``ts``.

    Like :class:`~kestrel.execution.mock_adapter.BarPriceFeed`, but each bar's close time comes
    from the market calendar (:func:`kestrel.data.calendar.bar_close_time`): a daily equities
    bar, stamped with its session date at 00:00 UTC, closes at the session close (early closes
    included), not 24 hours later. Crypto bars close one bar after they open. No lookahead.
    """

    def __init__(self, frames: Mapping[str, pd.DataFrame], market: str, timeframe: str) -> None:
        """Index the frames' close times once.

        Args:
            frames: Symbol -> OHLCV frame (UTC index of bar open times, ``close`` column).
            market: ``crypto`` or ``equities``.
            timeframe: Bar size.
        """
        step = timedelta(seconds=TIMEFRAME_SECONDS[timeframe])
        self._times: dict[str, list[datetime]] = {}
        self._close: dict[str, list[float]] = {}
        for symbol, frame in frames.items():
            ordered = frame.sort_index()
            times = []
            for stamp in pd.DatetimeIndex(ordered.index):
                opened = ensure_utc(stamp.to_pydatetime())
                try:
                    times.append(bar_close_time(market, opened, timeframe))
                except ValueError:  # a bar on a day the exchange was shut
                    times.append(opened + step)
            self._times[symbol] = times
            self._close[symbol] = ordered["close"].to_numpy(dtype="float64").tolist()

    def __call__(self, symbol: str, ts: datetime) -> float:
        """Close of the newest bar closed at or before ``ts``.

        Raises:
            AdapterError: For an unknown symbol, or when no bar has closed by ``ts``.
        """
        times = self._times.get(symbol)
        if times is None:
            raise AdapterError(f"price feed: no bars for {symbol}")
        i = bisect_right(times, ensure_utc(ts)) - 1
        if i < 0:
            raise AdapterError(f"price feed: no closed bar for {symbol} at {ts.isoformat()}")
        return self._close[symbol][i]
