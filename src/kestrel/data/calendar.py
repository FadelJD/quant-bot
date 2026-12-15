"""Market calendars: crypto is 24/7, US equities follow the NYSE schedule.

Bar timestamps are bar **open** times in UTC, with two conventions:

- Crypto bars, and every intraday bar, align to UTC boundaries: a 4h bar opens at 00:00, 04:00,
  08:00 UTC and so on, a daily crypto bar at 00:00 UTC.
- A daily US equities bar is stamped with its **session date at 00:00 UTC**: the 2025-07-03
  session is ``2025-07-03T00:00:00Z``, not the 13:30 UTC open. The bar closes at the real session
  close (16:00 New York, 13:00 on early-close days), which :meth:`NyseCalendar.bar_close` and
  :meth:`NyseCalendar.next_bar_close` return.

``pandas_market_calendars`` is imported lazily so the crypto path has no dependency on it.
"""

from __future__ import annotations

import functools
import math
from datetime import UTC, datetime, timedelta
from typing import Protocol

import pandas as pd

from kestrel.clock import ensure_utc
from kestrel.config import TIMEFRAME_SECONDS

NEW_YORK = "America/New_York"


class MarketCalendar(Protocol):
    """Session and bar-boundary queries for one market."""

    def is_open(self, ts: datetime) -> bool:
        """Whether the market is in a regular session at ``ts``."""
        ...

    def next_open(self, ts: datetime) -> datetime:
        """The first session open strictly after ``ts``."""
        ...

    def next_bar_close(self, ts: datetime, timeframe: str) -> datetime:
        """The next bar boundary strictly after ``ts`` on which the market is open."""
        ...

    def sessions(self, start: datetime, end: datetime) -> pd.DatetimeIndex:
        """Session dates in ``[start, end]``: UTC midnight for crypto, session open for equities."""
        ...


def _step(timeframe: str) -> int:
    return TIMEFRAME_SECONDS[timeframe]


def utc_grid(start: datetime, end: datetime, timeframe: str) -> pd.DatetimeIndex:
    """UTC-aligned bar open times in ``[start, end]`` for a timeframe.

    Args:
        start: Window start (UTC).
        end: Window end (UTC, inclusive).
        timeframe: Bar size.

    Returns:
        Every multiple of the bar size since the Unix epoch that falls in the window.
    """
    step = _step(timeframe)
    s, e = ensure_utc(start), ensure_utc(end)
    first = math.ceil(s.timestamp() / step) * step
    last = math.floor(e.timestamp() / step) * step
    if last < first:
        return pd.DatetimeIndex([], tz="UTC", name="ts")
    return pd.date_range(
        pd.Timestamp(first, unit="s", tz="UTC"),
        pd.Timestamp(last, unit="s", tz="UTC"),
        freq=pd.Timedelta(seconds=step),
        name="ts",
    )


class CryptoCalendar:
    """Always open; bars align to UTC boundaries."""

    def is_open(self, ts: datetime) -> bool:
        """Crypto never closes."""
        ensure_utc(ts)
        return True

    def next_open(self, ts: datetime) -> datetime:
        """Return the next bar boundary (the market is already open)."""
        return self.next_bar_close(ts, "1d")

    def next_bar_close(self, ts: datetime, timeframe: str) -> datetime:
        """Return the next UTC-aligned boundary strictly after ``ts`` for the timeframe."""
        t = ensure_utc(ts)
        step = _step(timeframe)
        epoch = int(t.timestamp())
        nxt = (epoch // step + 1) * step
        return datetime.fromtimestamp(nxt, tz=UTC)

    def bar_close(self, ts: datetime, timeframe: str) -> datetime:
        """Close time of the bar that opens at ``ts``: one bar later."""
        return ensure_utc(ts) + timedelta(seconds=_step(timeframe))

    def sessions(self, start: datetime, end: datetime) -> pd.DatetimeIndex:
        """Every UTC day between ``start`` and ``end`` inclusive."""
        s = ensure_utc(start).replace(hour=0, minute=0, second=0, microsecond=0)
        return pd.date_range(s, ensure_utc(end), freq="1D", tz="UTC", name="ts")


class NyseCalendar:
    """NYSE regular hours, early closes and holidays via ``pandas_market_calendars``.

    Schedules are computed once per calendar year and kept in a plain dict on the instance.
    """

    def __init__(self) -> None:
        """Load the XNYS calendar lazily."""
        import pandas_market_calendars as pmc

        self._cal = pmc.get_calendar("XNYS")
        self._schedules: dict[int, pd.DataFrame] = {}

    def _schedule(self, year: int) -> pd.DataFrame:
        cached = self._schedules.get(year)
        if cached is None:
            cached = self._cal.schedule(start_date=f"{year}-01-01", end_date=f"{year}-12-31")
            self._schedules[year] = cached
        return cached

    def _schedule_between(self, first_year: int, last_year: int) -> pd.DataFrame:
        frames = [self._schedule(y) for y in range(first_year, last_year + 1)]
        return pd.concat(frames) if len(frames) > 1 else frames[0]

    @staticmethod
    def _ny_day(ts: datetime) -> pd.Timestamp:
        """The New York calendar date of ``ts`` as a naive midnight timestamp."""
        local = pd.Timestamp(ensure_utc(ts)).tz_convert(NEW_YORK)
        return pd.Timestamp(local.year, local.month, local.day)

    def _row(self, day: pd.Timestamp) -> pd.Series | None:
        sched = self._schedule(day.year)
        if day not in sched.index:
            return None
        row = sched.loc[day]
        if isinstance(row, pd.DataFrame):  # duplicate session dates; take the first
            return row.iloc[0]
        return row

    def _row_for(self, ts: datetime) -> pd.Series | None:
        return self._row(self._ny_day(ts))

    def is_open(self, ts: datetime) -> bool:
        """Whether ``ts`` falls inside a regular session (open inclusive, close exclusive)."""
        row = self._row_for(ts)
        if row is None:
            return False
        t = pd.Timestamp(ensure_utc(ts))
        return bool(row["market_open"] <= t < row["market_close"])

    def next_open(self, ts: datetime) -> datetime:
        """First session open strictly after ``ts``."""
        t = pd.Timestamp(ensure_utc(ts))
        for year in (t.year, t.year + 1):
            sched = self._schedule(year)
            opens = sched["market_open"]
            later = opens[opens > t]
            if len(later):
                first: pd.Timestamp = pd.Timestamp(later.iloc[0])
                return first.to_pydatetime()
        raise ValueError("no session found within a year")  # pragma: no cover - years have sessions

    def session_close(self, session: datetime) -> datetime | None:
        """Real close of the session on ``session``'s UTC date, early closes included.

        Args:
            session: A session date, conventionally ``YYYY-MM-DDT00:00Z`` (only the UTC date is
                read).

        Returns:
            The close as a UTC datetime, or ``None`` if the exchange is shut that day.
        """
        s = ensure_utc(session)
        row = self._row(pd.Timestamp(s.year, s.month, s.day))
        if row is None:
            return None
        close: pd.Timestamp = pd.Timestamp(row["market_close"])
        return close.to_pydatetime()

    def bar_close(self, ts: datetime, timeframe: str) -> datetime:
        """Close time of the bar that opens at ``ts``.

        A daily bar (stamped with its session date at 00:00 UTC) closes at the session close; an
        intraday bar one bar later.

        Raises:
            ValueError: For a daily bar stamped on a date the exchange is shut.
        """
        if timeframe == "1d":
            close = self.session_close(ts)
            if close is None:
                raise ValueError(f"{ensure_utc(ts).date()} is not an NYSE session")
            return close
        return ensure_utc(ts) + timedelta(seconds=_step(timeframe))

    def next_bar_close(self, ts: datetime, timeframe: str) -> datetime:
        """Next bar boundary inside a session, or the next session's first boundary.

        Daily bars close at the real session close, including early closes (13:00 New York on
        the day before Independence Day, the day after Thanksgiving and Christmas Eve). Intraday
        bars close at UTC-aligned boundaries that fall within the session.
        """
        t = ensure_utc(ts)
        if timeframe == "1d":
            row = self._row_for(t)
            if row is not None and pd.Timestamp(t) < row["market_close"]:
                close: pd.Timestamp = pd.Timestamp(row["market_close"])
                return close.to_pydatetime()
            nxt_open = self.next_open(t)
            row = self._row_for(nxt_open)
            assert row is not None
            next_close: pd.Timestamp = pd.Timestamp(row["market_close"])
            return next_close.to_pydatetime()
        step = _step(timeframe)
        candidate = datetime.fromtimestamp((int(t.timestamp()) // step + 1) * step, tz=UTC)
        for _ in range(10_000):
            if self.is_open(candidate - timedelta(seconds=1)):
                return candidate
            candidate = self.next_open(candidate)
            candidate = datetime.fromtimestamp(
                (int(candidate.timestamp()) // step + 1) * step, tz=UTC
            )
        raise ValueError("no bar boundary found")  # pragma: no cover - 10 000 steps always find one

    def sessions(self, start: datetime, end: datetime) -> pd.DatetimeIndex:
        """Session open timestamps in ``[start, end]``."""
        s, e = ensure_utc(start), ensure_utc(end)
        sched = self._cal.schedule(start_date=s.date(), end_date=e.date())
        return pd.DatetimeIndex(sched["market_open"], name="ts").tz_convert("UTC")

    def session_dates(self, start: datetime, end: datetime) -> pd.DatetimeIndex:
        """Daily-bar timestamps in ``[start, end]``: each session's date at 00:00 UTC.

        This is the expected index of a complete daily equities series (D20).

        Args:
            start: Window start (UTC).
            end: Window end (UTC, inclusive).

        Returns:
            Sorted UTC timestamps, one per NYSE session.
        """
        s, e = ensure_utc(start), ensure_utc(end)
        if e < s:
            return pd.DatetimeIndex([], tz="UTC", name="ts")
        sched = self._schedule_between(s.year, e.year)
        days = pd.DatetimeIndex(sched.index).normalize().tz_localize("UTC")
        days = days[(days >= pd.Timestamp(s)) & (days <= pd.Timestamp(e))]
        return pd.DatetimeIndex(days.unique().sort_values(), name="ts")


@functools.cache
def nyse() -> NyseCalendar:
    """The shared NYSE calendar (its per-year schedules are cached on the instance)."""
    return NyseCalendar()


def calendar_for(market: str) -> MarketCalendar:
    """Return the calendar for a market name."""
    if market == "crypto":
        return CryptoCalendar()
    if market == "equities":
        return nyse()
    raise ValueError(f"unknown market {market!r}")


def expected_bars(
    market: str, timeframe: str, start: datetime, end: datetime
) -> pd.DatetimeIndex | None:
    """Bar open times a complete series must contain in ``[start, end]``.

    Crypto: the UTC-aligned grid. Daily equities: the NYSE session dates at 00:00 UTC.
    Intraday equities: ``None``, because the bars a provider emits around the open and in
    extended hours differ; gap detection then works within each session instead.

    Args:
        market: ``crypto`` or ``equities``.
        timeframe: Bar size.
        start: Window start (UTC).
        end: Window end (UTC, inclusive).

    Returns:
        The expected index, or ``None`` when the calendar cannot say.
    """
    if market == "crypto":
        return utc_grid(start, end, timeframe)
    if market == "equities":
        if timeframe == "1d":
            return nyse().session_dates(start, end)
        return None
    raise ValueError(f"unknown market {market!r}")


def bar_close_time(market: str, ts: datetime, timeframe: str) -> datetime:
    """Close time of the bar that opens at ``ts`` in ``market``."""
    if market == "equities":
        return nyse().bar_close(ts, timeframe)
    return CryptoCalendar().bar_close(ts, timeframe)


def last_closed_bar(market: str, timeframe: str, now: datetime) -> pd.Timestamp:
    """Open time of the newest bar that has fully closed at ``now``.

    The data layer never caches a bar that is still forming: a request ending after this bar is
    served up to it.

    Args:
        market: ``crypto`` or ``equities``.
        timeframe: Bar size.
        now: The current time (UTC).

    Returns:
        A bar open timestamp (UTC).
    """
    t = ensure_utc(now)
    step = _step(timeframe)
    if market == "equities" and timeframe == "1d":
        cal = nyse()
        for day in reversed(cal.session_dates(t - timedelta(days=15), t)):
            close = cal.session_close(day.to_pydatetime())
            if close is not None and close <= t:
                return pd.Timestamp(day)
        raise ValueError(  # pragma: no cover - NYSE never closes for 15 days in a row
            f"no closed NYSE session in the 15 days before {t}"
        )
    floor = math.floor(t.timestamp() / step) * step
    return pd.Timestamp(floor - step, unit="s", tz="UTC")
