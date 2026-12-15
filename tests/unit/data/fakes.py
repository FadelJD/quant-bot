"""Fake bar sources and a CCXT-shaped exchange for the data-layer tests (no network).

Each fake serves the anchored synthetic series (``kestrel.data.synthetic``), so a cache built from
several fakes joins without a jump, the way real incremental fetches do.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import numpy as np
import pandas as pd

from kestrel.data.fetchers import SyntheticSource
from kestrel.data.schema import OHLCV_COLUMNS
from kestrel.data.synthetic import anchored_synthetic_ohlcv

EPOCH = pd.Timestamp("2022-01-01", tz="UTC")


class RecordingSource:
    """The synthetic source, recording each requested window; optionally out of order."""

    def __init__(self, market: str = "crypto", *, reverse: bool = False) -> None:
        self.name = "recording"
        self.market = market
        self.reverse = reverse
        self.inner = SyntheticSource(market=market)
        self.windows: list[tuple[datetime, datetime]] = []

    @property
    def calls(self) -> int:
        return len(self.windows)

    def fetch(self, symbol: str, timeframe: str, start: datetime, end: datetime) -> pd.DataFrame:
        self.windows.append((start, end))
        frame = self.inner.fetch(symbol, timeframe, start, end)
        return frame.iloc[::-1] if self.reverse else frame


class DroppingSource:
    """Synthetic bars with some timestamps removed (a provider outage)."""

    def __init__(self, market: str, drop: set[pd.Timestamp]) -> None:
        self.name = "synthetic-holes"
        self.market = market
        self.drop = drop
        self.inner = SyntheticSource(market=market)

    def fetch(self, symbol: str, timeframe: str, start: datetime, end: datetime) -> pd.DataFrame:
        frame = self.inner.fetch(symbol, timeframe, start, end)
        return frame[~frame.index.isin(list(self.drop))]


class ScaledSource:
    """Synthetic bars with every ``every``-th day's prices scaled (a diverging provider)."""

    def __init__(self, factor: float, every: int) -> None:
        self.name = "synthetic-scaled"
        self.market = "crypto"
        self.factor = factor
        self.every = every
        self.inner = SyntheticSource()

    def fetch(self, symbol: str, timeframe: str, start: datetime, end: datetime) -> pd.DataFrame:
        frame = self.inner.fetch(symbol, timeframe, start, end).copy()
        days = (pd.DatetimeIndex(frame.index) - EPOCH).days
        hit = np.asarray(days % self.every == 0)
        for col in ("open", "high", "low", "close"):
            frame.loc[hit, col] = frame.loc[hit, col] * self.factor
        return frame


class WideSource:
    """Returns more than asked: a week either side of the window (some providers do)."""

    name = "wide"
    market = "crypto"

    def __init__(self) -> None:
        self.inner = SyntheticSource()

    def fetch(self, symbol: str, timeframe: str, start: datetime, end: datetime) -> pd.DataFrame:
        week = timedelta(days=7)
        return self.inner.fetch(symbol, timeframe, start - week, end + week)


class EmptySource:
    """A provider with no bars at all."""

    name = "empty"

    def __init__(self, market: str = "crypto") -> None:
        self.market = market
        self.calls = 0

    def fetch(self, symbol: str, timeframe: str, start: datetime, end: datetime) -> pd.DataFrame:
        self.calls += 1
        return pd.DataFrame()


class FakeExchange:
    """A CCXT-shaped exchange serving the anchored synthetic series, or raising on demand.

    ``fetch_ohlcv`` returns at most ``limit`` bars from ``since`` and never past ``last_bar``.
    """

    precisionMode = 4  # noqa: N815 - ccxt's attribute name
    enableRateLimit = True  # noqa: N815 - ccxt's attribute name

    def __init__(
        self,
        errors: list[BaseException] | None = None,
        headers: Any = None,
        last_bar: datetime = datetime(2026, 12, 9, tzinfo=UTC),
        features: dict[str, Any] | None = None,
        ignore_since: bool = False,
    ) -> None:
        self.errors = list(errors or [])
        self.last_response_headers = headers
        self.last_bar = last_bar
        self.requests: list[tuple[int | None, int | None]] = []
        self.features = features
        self.ignore_since = ignore_since

    def fetch_ohlcv(
        self, symbol: str, timeframe: str, since: int | None = None, limit: int | None = None
    ) -> list[list[float]]:
        self.requests.append((since, limit))
        if self.errors:
            raise self.errors.pop(0)
        start = datetime.fromtimestamp((since or 0) / 1000, tz=UTC)
        if self.ignore_since:
            start = EPOCH.to_pydatetime()  # always the oldest page
        step = timedelta(seconds={"1d": 86_400, "1h": 3_600, "4h": 14_400}[timeframe])
        end = min(start + step * ((limit or 500) - 1), self.last_bar)
        if end < start:
            return []
        frame = anchored_synthetic_ohlcv(symbol, timeframe, start, end)
        ms = pd.DatetimeIndex(frame.index).as_unit("ms").asi8.tolist()
        values = frame[list(OHLCV_COLUMNS)].to_numpy().tolist()
        return [[float(t), *v] for t, v in zip(ms, values, strict=True)]

    def feature_value_by_type(self, *args: Any) -> Any:
        if self.features is None:
            raise KeyError("no feature table")
        return self.features.get("limit")
