"""``RiskEngine`` monitoring: daily-loss and drawdown halts, the trading day, resume, errors.

Spec section 11: max daily loss 3% of start-of-day equity (flatten all, halt until next day);
max drawdown from peak 15% (flatten all, halt until the owner resumes); max consecutive adapter
errors 5 (halt, notify); stale data is a last bar older than 2 bar lengths. "A synthetic crash
day triggers the daily-loss halt within the same bar."

D07 was the start-of-day logic (``_sod_date`` set before the ``None`` check, ``_last_equity``
read through ``hasattr``): the two ``test_d07_*`` tests fail if it comes back.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import pytest

from kestrel.config import RiskConfig
from kestrel.errors import ConfigError, DataError
from kestrel.risk import EQUITIES_SESSION_TZ, Breach, RiskEngine, session_tz_for
from tests.unit.risk.books import T0

HOUR, DAY = timedelta(hours=1), timedelta(days=1)


def engine(equity: float = 100_000.0, **cfg: object) -> RiskEngine:
    return RiskEngine(RiskConfig(**cfg), initial_equity=equity)


# --------------------------------------------------------------------------- daily loss


def test_daily_loss_halt_fires_on_the_same_bar_as_the_crash() -> None:
    e = engine()
    crash_day = [(T0, 100_000.0), (T0 + HOUR, 99_000.0), (T0 + 2 * HOUR, 96_900.0)]
    results = [e.on_equity(ts, eq) for ts, eq in crash_day]
    assert results[:2] == [None, None]
    breach = results[2]
    assert isinstance(breach, Breach)
    assert (breach.kind, breach.ts, breach.until_next_day) == ("daily_loss", T0 + 2 * HOUR, True)
    assert str(breach) == "daily loss -3.10% exceeds 3%"
    assert breach.flattens
    halt = e.halt
    assert (halt.halted, halt.kind, halt.since, halt.until_next_day) == (
        True,
        "daily_loss",
        T0 + 2 * HOUR,
        True,
    )
    assert halt.active and halt.reason == str(breach)


def test_a_loss_inside_the_daily_limit_does_not_halt() -> None:
    e = engine()
    assert e.on_equity(T0, 97_100.0) is None  # -2.9%
    assert not e.halt.halted


def test_daily_loss_is_measured_from_the_start_of_day_not_the_peak() -> None:
    e = engine()
    assert e.on_equity(T0, 110_000.0) is None
    assert e.on_equity(T0 + DAY, 107_000.0) is None  # -2.73% from 110 000
    breach = e.on_equity(T0 + DAY + HOUR, 106_600.0)  # -3.09%
    assert isinstance(breach, Breach) and breach.kind == "daily_loss"
    assert e.peak_equity == 110_000.0


def test_daily_loss_halt_lasts_the_day_and_a_new_day_is_a_new_episode() -> None:
    e = engine()
    first = e.on_equity(T0, 96_000.0)
    assert isinstance(first, Breach)
    assert e.on_equity(T0 + HOUR, 99_000.0) is None
    assert e.halt.halted  # a recovery the same day does not lift it
    # Next day: the halt lifts at the rollover, and a 3.5% loss from the 99 000 the day ended
    # on is a new halt with its own breach (and its own set of flatten orders).
    second = e.on_equity(T0 + DAY, 95_500.0)
    assert isinstance(second, Breach)
    assert (second.kind, second.ts, e.sod_equity) == ("daily_loss", T0 + DAY, 99_000.0)
    assert e.breach_log == [first, second]


def test_daily_loss_halt_lifts_at_the_rollover_without_a_resume() -> None:
    e = engine()
    e.on_equity(T0, 96_000.0)
    assert e.on_equity(T0 + DAY, 96_000.0) is None
    assert not e.halt.halted
    assert (e.sod_equity, e.sod_date) == (96_000.0, date(2025, 1, 7))


# --------------------------------------------------------------------------- drawdown


def test_drawdown_halt_fires_on_the_mark_that_crosses_15_percent() -> None:
    # 2% down a day from a 110 000 peak (never a 3% day): 0.98 ** 9 = 0.834 is the first close
    # below 0.85 of the peak.
    e = engine()
    e.on_equity(T0, 110_000.0)
    results = [e.on_equity(T0 + n * DAY, 110_000.0 * 0.98**n) for n in range(1, 12)]
    first = next(i for i, r in enumerate(results, start=1) if r is not None)
    assert first == 9
    breach = results[8]
    assert isinstance(breach, Breach)
    assert (breach.kind, breach.until_next_day, breach.ts) == ("drawdown", False, T0 + 9 * DAY)
    assert str(breach) == f"drawdown {0.98**9 - 1:.2%} exceeds 15%"
    assert results[9:] == [None, None]
    assert e.halt.halted and e.halt.kind == "drawdown"


def test_drawdown_halt_needs_a_resume() -> None:
    e = engine()
    assert isinstance(e.on_equity(T0, 84_000.0), Breach)
    for day in range(1, 4):
        assert e.on_equity(T0 + day * DAY, 100_000.0) is None
        assert e.halt.halted  # neither a new day nor a recovery lifts it
    e.clear_halt()
    assert not e.halt.halted


def test_drawdown_is_checked_before_daily_loss() -> None:
    breach = engine().on_equity(T0, 80_000.0)  # -20%: both limits at once
    assert isinstance(breach, Breach)
    assert (breach.kind, breach.until_next_day) == ("drawdown", False)


def test_the_peak_is_the_highest_equity_seen_including_the_start() -> None:
    e = engine()
    for eq in (99_000.0, 120_000.0, 118_000.0):
        e.on_equity(T0, eq)
    assert (e.peak_equity, e.last_equity) == (120_000.0, 118_000.0)


# --------------------------------------------------------------------------- D07


def test_d07_first_day_start_of_day_is_the_initial_equity() -> None:
    e = engine()
    assert e.state()["sod_date"] is None  # no trading day before the first mark
    breach = e.on_equity(T0, 96_000.0)  # the very first mark is a 4% loss on the day
    assert isinstance(breach, Breach) and breach.kind == "daily_loss"
    assert (e.sod_equity, e.sod_date) == (100_000.0, date(2025, 1, 6))


def test_d07_new_day_starts_from_the_previous_days_last_equity() -> None:
    e = engine()
    assert e.on_equity(T0, 100_000.0) is None
    assert e.on_equity(T0 + 6 * HOUR, 102_000.0) is None
    # No record_equity call: on_equity alone carries the last equity into the rollover.
    crash = e.on_equity(T0 + DAY, 98_500.0)  # -3.43% from 102 000
    assert (e.sod_equity, e.sod_date) == (102_000.0, date(2025, 1, 7))
    assert isinstance(crash, Breach) and crash.kind == "daily_loss"


def test_record_equity_seeds_the_next_start_of_day_without_checking_limits() -> None:
    e = engine()
    e.on_equity(T0, 100_000.0)
    e.record_equity(50_000.0)  # seeding after a restart: no halt, no peak change
    assert not e.halt.halted
    assert (e.last_equity, e.peak_equity) == (50_000.0, 100_000.0)
    e.on_equity(T0 + DAY, 50_000.0)
    assert e.sod_equity == 50_000.0


# --------------------------------------------------------------------------- the trading day


def test_trading_day_is_the_utc_date_by_default_or_the_session_date() -> None:
    utc = RiskEngine(RiskConfig(), initial_equity=1.0)
    ny = RiskEngine(RiskConfig(), initial_equity=1.0, session_tz=EQUITIES_SESSION_TZ)
    late = datetime(2025, 1, 7, 3, 0, tzinfo=UTC)  # 22:00 on the 6th in New York
    assert utc.day_of(late) == date(2025, 1, 7)
    assert ny.day_of(late) == date(2025, 1, 6)
    for e in (utc, ny):
        e.on_equity(datetime(2025, 1, 6, 20, 0, tzinfo=UTC), 100.0)
        e.on_equity(late, 101.0)
    assert utc.sod_equity == 100.0  # rolled over at midnight UTC
    assert ny.sod_equity == 1.0  # still the first New York day


def test_session_zone_for_each_market() -> None:
    assert session_tz_for("equities") == "America/New_York" == EQUITIES_SESSION_TZ
    assert session_tz_for("crypto") is None


@pytest.mark.parametrize("zone", ["Mars/Olympus_Mons", "../../etc/passwd"])
def test_an_unknown_session_zone_is_a_config_error(zone: str) -> None:
    with pytest.raises(ConfigError, match="unknown session time zone"):
        RiskEngine(RiskConfig(), initial_equity=1.0, session_tz=zone)


def test_a_naive_mark_time_is_refused() -> None:
    with pytest.raises(ConfigError, match="naive"):
        engine().on_equity(datetime(2025, 1, 6, 14, 0), 1.0)  # naive on purpose


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf")])
def test_a_non_finite_mark_raises_and_changes_nothing(bad: float) -> None:
    e = engine()
    e.on_equity(T0, 101_000.0)
    before = e.state()
    with pytest.raises(DataError, match="not a finite number"):
        e.on_equity(T0 + DAY, bad)
    assert e.state() == before


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf")])
def test_a_non_finite_start_or_seed_equity_is_refused(bad: float) -> None:
    """A NaN start would switch the drawdown limit off for the whole run: refuse it.

    The peak is ``max(peak, equity)``, and ``max(nan, x)`` stays NaN, so an engine started from
    a NaN equity (an unreadable broker balance, say) would never halt on a drawdown again. A
    seed through ``record_equity`` would do the same to the next day's start-of-day equity.
    """
    with pytest.raises(DataError, match="not a finite number"):
        RiskEngine(RiskConfig(), initial_equity=bad)
    e = engine()
    e.on_equity(T0, 101_000.0)
    before = e.state()
    with pytest.raises(DataError, match="not a finite number"):
        e.record_equity(bad)
    assert e.state() == before


# --------------------------------------------------------------------------- resume


def test_resume_below_the_drawdown_limit_restarts_the_peak_there() -> None:
    e = engine()
    e.on_equity(T0, 84_000.0)
    e.clear_halt()
    # Both limits were still breached at 84 000, so both references restart there; without
    # this the next mark would halt again and a resume could never take effect.
    assert (e.peak_equity, e.sod_equity) == (84_000.0, 84_000.0)
    assert e.on_equity(T0 + HOUR, 84_000.0) is None
    assert not e.halt.halted


def test_resume_keeps_the_reference_of_a_limit_no_longer_breached() -> None:
    e = engine()
    e.on_equity(T0, 96_900.0)  # daily-loss halt
    e.on_equity(T0 + HOUR, 98_000.0)  # recovered to -2% while halted
    e.clear_halt()
    assert (e.peak_equity, e.sod_equity) == (100_000.0, 100_000.0)
    again = e.on_equity(T0 + 2 * HOUR, 96_500.0)
    assert isinstance(again, Breach) and again.kind == "daily_loss"


def test_resume_after_a_manual_halt_changes_no_reference() -> None:
    e = engine()
    e.on_equity(T0, 101_000.0)
    assert e.manual_halt("owner /halt", T0 + HOUR) is not None
    e.clear_halt()
    assert (e.peak_equity, e.sod_equity, e.halt.halted) == (101_000.0, 100_000.0, False)


def test_resume_when_not_halted_does_nothing() -> None:
    e = engine()
    e.on_adapter_error(T0)
    e.on_adapter_error(T0)
    before = e.state()
    e.clear_halt()
    assert e.state() == before
    assert e.consecutive_adapter_errors == 2


# --------------------------------------------------------------------------- adapter errors


def test_five_consecutive_adapter_errors_halt_without_flattening() -> None:
    e = engine()
    assert e.cfg.max_consecutive_adapter_errors == 5
    assert [e.on_adapter_error(T0) for _ in range(4)] == [None] * 4
    breach = e.on_adapter_error(T0 + HOUR)
    assert isinstance(breach, Breach)
    assert (breach.kind, str(breach), breach.flattens) == (
        "adapter_errors",
        "5 consecutive adapter errors",
        False,
    )
    assert e.halt.halted and e.halt.kind == "adapter_errors"
    assert e.on_adapter_error(T0 + HOUR) is None  # already halted: one breach
    e.clear_halt()
    assert (e.consecutive_adapter_errors, e.halt.halted) == (0, False)


def test_a_success_resets_the_adapter_error_streak() -> None:
    e = engine()
    for _ in range(4):
        e.on_adapter_error(T0)
    e.on_adapter_ok()
    assert e.consecutive_adapter_errors == 0
    assert [e.on_adapter_error(T0) for _ in range(4)] == [None] * 4
    assert not e.halt.halted


# --------------------------------------------------------------------------- stale data


def test_stale_when_the_last_bar_closed_more_than_two_bar_lengths_ago() -> None:
    e = engine()
    now = datetime(2025, 1, 6, 12, 0, 30, tzinfo=UTC)
    hour = 3600
    just_closed = now - timedelta(hours=1, seconds=30)  # the 11:00 bar opened 10:59:00
    edge = now - timedelta(hours=3)  # its close is exactly 2 bar lengths before now
    assert not e.is_stale(just_closed, now, hour)
    assert not e.is_stale(edge, now, hour)
    assert e.is_stale(edge - timedelta(seconds=1), now, hour)
    assert engine(stale_data_bars=5).is_stale(edge, now, hour) is False


def test_backtest_halts_mode_is_exposed() -> None:
    assert engine().enforce_backtest_halts is False  # "record" by default
    assert engine(backtest_halts="enforce").enforce_backtest_halts is True
