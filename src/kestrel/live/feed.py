"""In-memory bar source for rehearsals: the live loop reads it through ``DataService`` (D21).

:class:`FrameSource` implements :class:`~kestrel.data.fetchers.BarSource` over frames already in
memory, so a rehearsal exercises the same cached, validated, incremental data path as a paper
run, without a network. The data layer never asks for a bar that has not closed at the
simulated time, so the frames may extend past the rehearsal without any lookahead.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime

import pandas as pd

from kestrel.clock import ensure_utc
from kestrel.data.schema import strip_internal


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
