"""Clocks (``kestrel.clock``): UTC at every boundary; a simulated clock moves only when told."""

from __future__ import annotations

import time
from datetime import UTC, datetime, timedelta, timezone, tzinfo

import pytest

from kestrel.clock import Clock, RealClock, SimClock, ensure_utc
from kestrel.errors import ConfigError

BANGKOK = timezone(timedelta(hours=7))


class _NoOffset(tzinfo):
    """A tzinfo that is set but has no offset: still naive for kestrel's purposes."""

    def utcoffset(self, dt: datetime | None) -> timedelta | None:
        return None

    def dst(self, dt: datetime | None) -> timedelta | None:
        return None

    def tzname(self, dt: datetime | None) -> str | None:
        return None


def test_ensure_utc_converts_any_zone_to_utc() -> None:
    local = datetime(2026, 1, 2, 7, 0, tzinfo=BANGKOK)
    out = ensure_utc(local)
    assert out == datetime(2026, 1, 2, 0, 0, tzinfo=UTC)
    assert out.utcoffset() == timedelta(0)


@pytest.mark.parametrize(
    "naive", [datetime(2026, 1, 2), datetime(2026, 1, 2, tzinfo=_NoOffset())], ids=["none", "nooff"]
)
def test_ensure_utc_refuses_naive(naive: datetime) -> None:
    with pytest.raises(ConfigError, match="naive datetime"):
        ensure_utc(naive)


def test_sim_clock_moves_only_when_told() -> None:
    sim = SimClock(datetime(2024, 3, 1, 7, 0, tzinfo=BANGKOK))
    assert sim.now() == datetime(2024, 3, 1, 0, 0, tzinfo=UTC)
    assert sim.now() == sim.now()
    sim.advance(timedelta(hours=5))
    assert sim.now() == datetime(2024, 3, 1, 5, 0, tzinfo=UTC)
    sim.sleep_until(datetime(2024, 3, 2, tzinfo=UTC))
    assert sim.now() == datetime(2024, 3, 2, tzinfo=UTC)
    sim.sleep_until(datetime(2024, 3, 1, tzinfo=UTC))  # the past: no jump back
    assert sim.now() == datetime(2024, 3, 2, tzinfo=UTC)
    sim.set(datetime(2024, 1, 1, tzinfo=UTC))  # set may move either way
    assert sim.now() == datetime(2024, 1, 1, tzinfo=UTC)


def test_sim_clock_refuses_naive_times() -> None:
    with pytest.raises(ConfigError):
        SimClock(datetime(2024, 3, 1))
    sim = SimClock(datetime(2024, 3, 1, tzinfo=UTC))
    with pytest.raises(ConfigError):
        sim.sleep_until(datetime(2024, 3, 2))
    with pytest.raises(ConfigError):
        sim.set(datetime(2024, 3, 2))


def test_real_clock_now_is_aware_utc() -> None:
    now = RealClock().now()
    assert now.tzinfo is UTC
    assert abs((datetime.now(tz=UTC) - now).total_seconds()) < 60


def test_real_clock_sleeps_in_short_slices_until_the_target(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_now = [datetime(2026, 1, 1, tzinfo=UTC)]
    slept: list[float] = []

    def sleep(seconds: float) -> None:
        slept.append(seconds)
        fake_now[0] += timedelta(seconds=seconds)

    real = RealClock()
    monkeypatch.setattr(real, "now", lambda: fake_now[0])
    monkeypatch.setattr(time, "sleep", sleep)
    real.sleep_until(datetime(2026, 1, 1, 0, 0, 2, 500_000, tzinfo=UTC))
    assert slept == [1.0, 1.0, 0.5]  # polled in slices of at most one second
    slept.clear()
    real.sleep_until(datetime(2025, 12, 31, tzinfo=UTC))  # the past: returns at once
    assert slept == []
    with pytest.raises(ConfigError):
        real.sleep_until(datetime(2026, 1, 2))


def test_both_clocks_satisfy_the_protocol() -> None:
    clocks: list[Clock] = [RealClock(), SimClock(datetime(2024, 1, 1, tzinfo=UTC))]
    for c in clocks:
        assert c.now().utcoffset() == timedelta(0)
