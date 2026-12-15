"""Market calendars (``kestrel.data.calendar``): crypto 24/7 on UTC boundaries, NYSE sessions.

A daily US equities bar is stamped with its session date at 00:00 UTC and closes at the real
session close, early closes included.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone

import pandas as pd
import pytest

from kestrel.data.calendar import (
    CryptoCalendar,
    MarketCalendar,
    NyseCalendar,
    bar_close_time,
    calendar_for,
    expected_bars,
    last_closed_bar,
    nyse,
    utc_grid,
)
from kestrel.errors import ConfigError


def d(text: str) -> datetime:
    """A UTC datetime from ISO text (a bare date is midnight UTC)."""
    value = datetime.fromisoformat(text)
    return value if value.tzinfo else value.replace(tzinfo=UTC)


# --------------------------------------------------------------------------- UTC grid


def test_utc_grid_aligns_to_epoch_multiples() -> None:
    grid = utc_grid(d("2024-01-01T01:30:00"), d("2024-01-01T13:00:00"), "4h")
    assert [t.hour for t in grid] == [4, 8, 12]
    assert grid.name == "ts" and str(grid.tz) == "UTC"
    assert len(utc_grid(d("2024-01-01"), d("2024-01-31"), "1d")) == 31
    assert len(utc_grid(d("2024-01-01T00:01:00"), d("2024-01-01T00:59:00"), "1h")) == 0
    bangkok = timezone(timedelta(hours=7))
    local = utc_grid(datetime(2024, 1, 1, 7, tzinfo=bangkok), d("2024-01-01T02:00:00"), "1h")
    assert list(local) == [pd.Timestamp(f"2024-01-01 0{h}:00", tz="UTC") for h in (0, 1, 2)]
    with pytest.raises(ConfigError):
        utc_grid(datetime(2024, 1, 1), d("2024-01-02"), "1d")


# --------------------------------------------------------------------------- crypto


def test_crypto_calendar() -> None:
    cal = CryptoCalendar()
    saturday = d("2025-07-05T03:00:00")
    assert cal.is_open(saturday)
    assert cal.next_bar_close(d("2025-07-03T13:37:00"), "4h") == d("2025-07-03T16:00:00")
    assert cal.next_bar_close(d("2025-07-03T16:00:00"), "4h") == d("2025-07-03T20:00:00")
    assert cal.next_bar_close(d("2025-07-03T23:59:59"), "1d") == d("2025-07-04")
    assert cal.next_open(d("2025-07-03T10:00:00")) == d("2025-07-04")
    assert cal.bar_close(d("2025-07-03T12:00:00"), "1h") == d("2025-07-03T13:00:00")
    days = cal.sessions(d("2024-02-27T15:00:00"), d("2024-03-01T01:00:00"))
    assert [t.day for t in days] == [27, 28, 29, 1]  # leap day included
    with pytest.raises(ConfigError):
        cal.is_open(datetime(2025, 7, 5))


# --------------------------------------------------------------------------- NYSE


@pytest.mark.parametrize(
    ("session", "close"),
    [
        ("2025-07-03", "2025-07-03T17:00:00+00:00"),  # early close, 13:00 New York (EDT)
        ("2025-11-28", "2025-11-28T18:00:00+00:00"),  # early close, 13:00 New York (EST)
        ("2025-12-24", "2025-12-24T18:00:00+00:00"),  # early close
        ("2025-07-02", "2025-07-02T20:00:00+00:00"),  # normal close, 16:00 EDT
        ("2025-01-02", "2025-01-02T21:00:00+00:00"),  # normal close, 16:00 EST
    ],
)
def test_daily_bars_close_at_the_real_session_close(session: str, close: str) -> None:
    cal = nyse()
    assert cal.session_close(d(session)).isoformat() == close  # type: ignore[union-attr]
    assert cal.bar_close(d(session), "1d").isoformat() == close
    assert cal.next_bar_close(d(session), "1d").isoformat() == close
    assert bar_close_time("equities", d(session), "1d").isoformat() == close


def test_nyse_holidays_weekends_and_year_boundaries() -> None:
    cal = nyse()
    assert cal is nyse() and calendar_for("equities") is cal  # one shared instance
    assert cal.session_close(d("2025-07-04")) is None
    assert cal.session_close(d("2025-07-05")) is None
    with pytest.raises(ValueError, match="2025-07-04 is not an NYSE session"):
        cal.bar_close(d("2025-07-04"), "1d")
    # 02:00 UTC on 1 January is still 31 December in New York (a closed day then a holiday).
    assert cal.next_bar_close(d("2026-01-01T02:00:00"), "1d") == d("2026-01-02T21:00:00")
    assert not cal.is_open(d("2026-01-01T02:00:00"))
    # After today's close the next daily close is the next session's.
    assert cal.next_bar_close(d("2025-07-02T20:00:00"), "1d") == d("2025-07-03T17:00:00")
    assert cal.next_bar_close(d("2025-07-03T17:00:00"), "1d") == d("2025-07-07T20:00:00")
    assert cal.next_open(d("2025-12-31T21:30:00")) == d("2026-01-02T14:30:00")


def test_nyse_is_open_inclusive_open_exclusive_close() -> None:
    cal = nyse()
    assert not cal.is_open(d("2025-07-02T13:29:59"))
    assert cal.is_open(d("2025-07-02T13:30:00"))
    assert cal.is_open(d("2025-07-02T19:59:59"))
    assert not cal.is_open(d("2025-07-02T20:00:00"))
    assert not cal.is_open(d("2025-07-03T17:30:00"))  # after the early close
    assert cal.next_open(d("2025-07-02T13:30:00")) == d("2025-07-03T13:30:00")


def test_nyse_intraday_bar_boundaries_stay_in_session() -> None:
    cal = nyse()
    assert cal.next_bar_close(d("2025-07-02T14:10:00"), "1h") == d("2025-07-02T15:00:00")
    assert cal.next_bar_close(d("2025-07-02T13:00:00"), "1h") == d("2025-07-02T14:00:00")
    # From the close, the next boundary is in the next session.
    assert cal.next_bar_close(d("2025-07-02T20:00:00"), "1h") == d("2025-07-03T14:00:00")
    assert cal.next_bar_close(d("2025-07-03T17:00:00"), "4h") == d("2025-07-07T16:00:00")
    assert cal.bar_close(d("2025-07-02T14:00:00"), "1h") == d("2025-07-02T15:00:00")


def test_nyse_sessions_and_session_dates() -> None:
    cal = NyseCalendar()
    opens = cal.sessions(d("2025-07-01"), d("2025-07-08"))
    assert [t.isoformat() for t in opens[:2]] == [
        "2025-07-01T13:30:00+00:00",
        "2025-07-02T13:30:00+00:00",
    ]
    assert len(opens) == 5  # Jul 1, 2, 3, 7, 8
    dates = cal.session_dates(d("2024-12-30"), d("2025-01-03"))
    assert [str(t.date()) for t in dates] == [
        "2024-12-30",
        "2024-12-31",
        "2025-01-02",
        "2025-01-03",
    ]
    assert all(t == t.normalize() for t in dates) and dates.name == "ts"
    assert len(cal.session_dates(d("2025-01-03"), d("2025-01-01"))) == 0
    assert len(cal.session_dates(d("2024-01-01"), d("2025-12-31"))) == 502


def test_calendar_for_and_expected_bars() -> None:
    assert isinstance(calendar_for("crypto"), CryptoCalendar)
    with pytest.raises(ValueError, match="unknown market 'forex'"):
        calendar_for("forex")
    crypto = expected_bars("crypto", "1d", d("2024-01-01"), d("2024-01-07"))
    assert crypto is not None and len(crypto) == 7
    equities = expected_bars("equities", "1d", d("2024-01-01"), d("2024-01-07"))
    assert equities is not None and len(equities) == 4  # Jan 1 holiday, then Tue to Fri
    assert expected_bars("equities", "1h", d("2024-01-01"), d("2024-01-07")) is None
    with pytest.raises(ValueError, match="unknown market"):
        expected_bars("forex", "1d", d("2024-01-01"), d("2024-01-07"))
    assert bar_close_time("crypto", d("2024-01-01"), "1d") == d("2024-01-02")
    cals: list[MarketCalendar] = [CryptoCalendar(), nyse()]
    assert all(c.is_open(d("2025-07-02T15:00:00")) for c in cals)


def test_last_closed_bar_never_returns_a_forming_bar() -> None:
    assert last_closed_bar("crypto", "1d", d("2026-12-10T12:00:00")) == pd.Timestamp(
        "2026-12-09", tz="UTC"
    )
    assert last_closed_bar("crypto", "1d", d("2026-12-10")) == pd.Timestamp("2026-12-09", tz="UTC")
    assert last_closed_bar("crypto", "4h", d("2026-12-10T09:59:00")) == pd.Timestamp(
        "2026-12-10 04:00", tz="UTC"
    )
    # Equities daily: today's session counts only once it has closed.
    before_close = last_closed_bar("equities", "1d", d("2025-07-02T19:59:00"))
    assert before_close == pd.Timestamp("2025-07-01", tz="UTC")
    at_close = last_closed_bar("equities", "1d", d("2025-07-02T20:00:00"))
    assert at_close == pd.Timestamp("2025-07-02", tz="UTC")
    early = last_closed_bar("equities", "1d", d("2025-07-03T17:00:00"))
    assert early == pd.Timestamp("2025-07-03", tz="UTC")
    weekend = last_closed_bar("equities", "1d", d("2025-07-06T12:00:00"))
    assert weekend == pd.Timestamp("2025-07-03", tz="UTC")
    assert last_closed_bar("equities", "1h", d("2025-07-02T15:30:00")) == pd.Timestamp(
        "2025-07-02 14:00", tz="UTC"
    )
