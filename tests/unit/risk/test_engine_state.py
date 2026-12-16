"""``RiskEngine.state()`` and ``load_state()``: peak and start-of-day equity survive a restart.

The live loop stores ``state()`` in every cycle row and restores it with ``load_state()`` on start
(spec section 13: a restart does not lose state). The state is JSON (``schema_version`` 1).
"""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import date, timedelta
from typing import Any

import pytest

from kestrel.config import RiskConfig
from kestrel.risk import STATE_SCHEMA_VERSION, Breach, HaltState, RiskEngine
from tests.unit.risk.books import T0

HOUR, DAY = timedelta(hours=1), timedelta(days=1)
NY = "America/New_York"


def busy_engine() -> RiskEngine:
    """An engine with every part of its state set: peak, day, streak, counters, two halts."""
    e = RiskEngine(RiskConfig(), initial_equity=100_000.0, session_tz=NY)
    e.on_equity(T0, 100_000.0)
    e.on_equity(T0 + 2 * HOUR, 110_000.0)
    e.on_equity(T0 + DAY, 106_000.0)  # -3.6% on the day: a daily-loss halt
    e.clear_halt()
    e.on_adapter_error(T0 + DAY)
    e.on_adapter_error(T0 + DAY)
    e.stale_skips = 3
    e.targets_to_orders({"A": -0.1}, equity=100_000.0, positions={}, prices={}, meta={})
    e.manual_halt("owner pressed /halt", T0 + DAY + HOUR)
    return e


def test_state_round_trips_through_json() -> None:
    e = busy_engine()
    state = e.state()
    text = json.dumps(state, allow_nan=False, sort_keys=True)
    restored = RiskEngine(RiskConfig(), initial_equity=1.0, session_tz=NY)
    restored.load_state(json.loads(text))
    assert restored.state() == state
    assert json.dumps(restored.state(), allow_nan=False, sort_keys=True) == text
    # The resume re-armed the daily limit at 106 000; the peak stayed at 110 000.
    assert (restored.peak_equity, restored.sod_equity, restored.last_equity) == (
        110_000.0,
        106_000.0,
        106_000.0,
    )
    assert restored.sod_date == date(2025, 1, 7)
    assert (
        restored.halt
        == e.halt
        == HaltState(True, "owner pressed /halt", T0 + DAY + HOUR, False, "manual")
    )
    assert (restored.consecutive_adapter_errors, restored.stale_skips) == (2, 3)
    assert restored.clamped_shorts == 1
    assert [b.kind for b in restored.breach_log] == ["daily_loss", "manual"]
    assert restored.breach_log == e.breach_log
    assert restored.breaches == e.breaches


def test_state_shape() -> None:
    state = busy_engine().state()
    assert state["schema_version"] == STATE_SCHEMA_VERSION == 1
    assert state["sod_date"] == "2025-01-07"
    assert state["halt"] == {
        "halted": True,
        "kind": "manual",
        "reason": "owner pressed /halt",
        "since": "2025-01-07T15:00:00+00:00",
        "until_next_day": False,
    }


def test_a_restored_engine_behaves_like_the_original() -> None:
    e = busy_engine()
    restored = RiskEngine(RiskConfig(), initial_equity=1.0, session_tz=NY)
    restored.load_state(json.loads(json.dumps(e.state())))
    for engine in (e, restored):
        engine.clear_halt()
    marks = [(T0 + DAY + 2 * HOUR, 104_000.0), (T0 + 2 * DAY, 101_000.0), (T0 + 3 * DAY, 93_000.0)]
    assert [e.on_equity(ts, eq) for ts, eq in marks] == [
        restored.on_equity(ts, eq) for ts, eq in marks
    ]
    assert restored.state() == e.state()


def test_a_restart_keeps_the_start_of_day_so_a_crash_after_it_still_halts() -> None:
    e = RiskEngine(RiskConfig(), initial_equity=100_000.0)
    e.on_equity(T0, 100_000.0)
    e.on_equity(T0 + HOUR, 99_000.0)
    restored = RiskEngine(RiskConfig(), initial_equity=99_000.0)  # rebuilt from today's equity
    restored.load_state(e.state())
    breach = restored.on_equity(T0 + 2 * HOUR, 96_900.0)  # -3.1% from this morning's 100 000
    assert isinstance(breach, Breach) and breach.kind == "daily_loss"


def test_a_restored_daily_loss_halt_still_lifts_the_next_day() -> None:
    e = RiskEngine(RiskConfig(), initial_equity=100_000.0)
    e.on_equity(T0, 96_000.0)
    restored = RiskEngine(RiskConfig(), initial_equity=1.0)
    restored.load_state(e.state())
    assert restored.halt.halted and restored.halt.until_next_day
    assert restored.on_equity(T0 + DAY, 96_000.0) is None
    assert not restored.halt.halted


def test_a_fresh_engine_round_trips() -> None:
    e = RiskEngine(RiskConfig(), initial_equity=5_000.0)
    state = e.state()
    assert (state["sod_date"], state["halt"]["since"], state["breaches"]) == (None, None, [])
    restored = RiskEngine(RiskConfig(), initial_equity=1.0)
    restored.load_state(json.loads(json.dumps(state)))
    assert restored.state() == state
    assert restored.sod_date is None


def test_missing_optional_fields_take_their_defaults() -> None:
    restored = RiskEngine(RiskConfig(), initial_equity=1.0)
    restored.load_state(
        {
            "schema_version": 1,
            "peak_equity": 10.0,
            "sod_equity": 9.0,
            "last_equity": 8.0,
            "halt": {"halted": True, "reason": "x"},
        }
    )
    assert restored.halt == HaltState(True, "x", None, False, None)
    assert (restored.consecutive_adapter_errors, restored.stale_skips, restored.breaches) == (
        0,
        0,
        [],
    )
    restored.load_state({"schema_version": 1, "peak_equity": 1, "sod_equity": 1, "last_equity": 1})
    assert restored.halt == HaltState(False)


# --------------------------------------------------------------------------- bad state


def _set(path: str, value: Any) -> Callable[[dict[str, Any]], None]:
    def change(state: dict[str, Any]) -> None:
        node = state
        *parents, leaf = path.split(".")
        for key in parents:
            node = node[key]
        node[leaf] = value

    return change


def _drop(key: str) -> Callable[[dict[str, Any]], None]:
    return lambda state: state.pop(key)


BAD_STATES = {
    "schema-version": _set("schema_version", 99),
    "no-schema-version": _drop("schema_version"),
    "breach-kind": _set("halt.kind", "bogus"),
    "since": _set("halt.since", "yesterday"),
    "since-naive": _set("halt.since", "2025-01-07T15:00:00"),
    "halt-not-a-mapping": _set("halt", "yes"),
    "peak": _set("peak_equity", "lots"),
    "peak-missing": _drop("peak_equity"),
    "peak-nan": _set("peak_equity", float("nan")),
    "last-inf": _set("last_equity", float("inf")),
    "sod-date": _set("sod_date", "the seventh"),
    "streak": _set("consecutive_adapter_errors", "many"),
    "stale-skips": _set("stale_skips", None),
    "breach-entry": _set("breaches", [{"kind": "manual"}]),
    "breach-ts-naive": _set(
        "breaches", [{"kind": "manual", "reason": "x", "ts": "2025-01-07T15:00:00"}]
    ),
}


@pytest.mark.parametrize("bad", BAD_STATES.values(), ids=list(BAD_STATES))
def test_load_state_refuses_a_malformed_state_and_changes_nothing(
    bad: Callable[[dict[str, Any]], None],
) -> None:
    """``load_state`` raises ``ValueError`` on a malformed field and changes nothing (its contract).

    The live loop catches ``ValueError`` and starts a fresh engine; anything else would stop it,
    and a half-applied state (a new peak with the old day, say) would measure limits wrongly. A
    NaN peak would switch the drawdown limit off for good (``max(nan, x)`` is NaN).
    """
    good = busy_engine().state()
    state = json.loads(json.dumps(good))
    bad(state)
    engine = RiskEngine(RiskConfig(), initial_equity=50_000.0)
    engine.on_equity(T0, 50_000.0)
    before = engine.state()
    with pytest.raises(ValueError):
        engine.load_state(state)
    assert engine.state() == before
