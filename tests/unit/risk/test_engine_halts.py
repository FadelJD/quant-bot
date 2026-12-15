"""Halts: idempotent, one set of flatten orders per halt, nothing traded while halted.

Spec section 11: the risk layer is the only component allowed to flatten the book; "Halt is
idempotent: calling it twice does not double-submit flatten orders." The engine returns
``risk_exit`` orders and never executes anything: the caller flattens when a breach comes back.
"""

from __future__ import annotations

from datetime import timedelta

import pytest

from kestrel.config import RiskConfig
from kestrel.risk import Breach, HaltState, RiskEngine
from kestrel.types import OrderIntent
from tests.unit.risk.books import T0

HOUR, DAY = timedelta(hours=1), timedelta(days=1)


class Caller:
    """What the backtester and the live loop do: flatten only when a breach comes back."""

    def __init__(self, engine: RiskEngine, positions: dict[str, float], prices: dict[str, float]):
        self.engine, self.positions, self.prices = engine, positions, prices
        self.flatten_sets: list[list[OrderIntent]] = []

    def __call__(self, breach: Breach | None) -> None:
        if breach and breach.flattens:
            orders = self.engine.flatten_orders(self.positions, self.prices)
            if orders:
                self.flatten_sets.append(orders)
            self.positions.clear()  # the orders execute


def test_halting_twice_submits_one_set_of_flatten_orders() -> None:
    e = RiskEngine(RiskConfig(), initial_equity=100_000.0)
    caller = Caller(e, {"A": 10.0, "B": 5.0}, {"A": 100.0, "B": 200.0})
    caller(e.on_equity(T0, 100_000.0))
    caller(e.on_equity(T0 + HOUR, 96_000.0))  # daily-loss halt
    caller(e.on_equity(T0 + 2 * HOUR, 95_000.0))  # still breached: no second breach
    assert e.set_halt("again", T0 + 2 * HOUR, until_next_day=True, kind="daily_loss") is False
    caller(e.manual_halt("owner /halt", T0 + 3 * HOUR))  # escalates; the book is already flat
    assert len(caller.flatten_sets) == 1
    assert [(o.symbol, o.side, o.qty, o.est_price, o.reason) for o in caller.flatten_sets[0]] == [
        ("A", "sell", 10.0, 100.0, "risk_exit"),
        ("B", "sell", 5.0, 200.0, "risk_exit"),
    ]


def test_a_second_halt_of_any_kind_while_halted_returns_nothing() -> None:
    e = RiskEngine(RiskConfig(max_consecutive_adapter_errors=1), initial_equity=100_000.0)
    first = e.on_equity(T0, 84_000.0)  # drawdown: needs a resume
    assert isinstance(first, Breach) and first.kind == "drawdown"
    assert e.on_equity(T0 + HOUR, 83_000.0) is None
    assert e.on_equity(T0 + DAY, 60_000.0) is None
    assert e.manual_halt("owner /halt", T0 + DAY) is None
    assert e.on_adapter_error(T0 + DAY) is None
    assert e.set_halt("x", T0 + DAY) is False
    assert e.breach_log == [first]
    assert e.breaches == [(first.ts, first.reason)]


def test_manual_halt_twice_returns_one_breach() -> None:
    e = RiskEngine(RiskConfig(), initial_equity=1.0)
    once = e.manual_halt("owner /halt", T0)
    twice = e.manual_halt("owner /halt", T0 + HOUR)
    assert isinstance(once, Breach) and twice is None
    assert (once.kind, str(once), once.flattens, once.until_next_day) == (
        "manual",
        "owner /halt",
        True,
        False,
    )
    assert e.halt == HaltState(True, "owner /halt", T0, False, "manual")


def test_manual_halt_and_set_halt_name_an_empty_reason() -> None:
    e = RiskEngine(RiskConfig(), initial_equity=1.0)
    breach = e.manual_halt("", T0)
    assert breach is not None and str(breach) == "manual halt"
    other = RiskEngine(RiskConfig(), initial_equity=1.0)
    assert other.set_halt("", T0, kind="adapter_errors") is True
    assert (other.halt.reason, other.halt.kind) == ("adapter_errors", "adapter_errors")


def test_a_drawdown_during_a_daily_loss_halt_escalates_once() -> None:
    e = RiskEngine(RiskConfig(), initial_equity=100_000.0)
    caller = Caller(e, {"A": 10.0}, {"A": 100.0})
    daily = e.on_equity(T0, 96_000.0)
    caller(daily)
    assert isinstance(daily, Breach) and daily.until_next_day
    escalated = e.on_equity(T0 + HOUR, 84_000.0)
    caller(escalated)
    assert isinstance(escalated, Breach)
    assert (escalated.kind, escalated.until_next_day) == ("drawdown", False)
    assert (e.halt.kind, e.halt.until_next_day) == ("drawdown", False)
    assert e.on_equity(T0 + 2 * HOUR, 83_000.0) is None
    # It no longer lifts at the rollover, and the book was flattened once.
    assert e.on_equity(T0 + DAY, 83_000.0) is None
    assert e.halt.halted
    assert len(caller.flatten_sets) == 1
    assert [b.kind for b in e.breach_log] == ["daily_loss", "drawdown"]


def test_a_manual_halt_during_a_daily_loss_halt_needs_a_resume() -> None:
    e = RiskEngine(RiskConfig(), initial_equity=100_000.0)
    e.on_equity(T0, 96_000.0)
    manual = e.manual_halt("owner /halt", T0 + HOUR)
    assert isinstance(manual, Breach)
    assert e.on_equity(T0 + DAY, 96_000.0) is None
    assert e.halt.halted and e.halt.kind == "manual"


def test_flatten_orders_sell_every_long_position_in_full() -> None:
    e = RiskEngine(RiskConfig(), initial_equity=1.0)
    orders = e.flatten_orders(
        {"C": 3.0, "A": 1.5, "B": 0.0, "D": -2.0, "E": 7.0, "F": 1.0, "G": 2.0, "H": 4.0},
        {"A": 100.0, "C": 30.0, "E": float("nan"), "F": 0.0, "G": -1.0, "H": float("inf")},
    )
    # Sorted by symbol; B is flat and D is not long. A position without a usable price is still
    # sold, at an estimated price of 0.0: a halt never leaves a position open for want of one.
    assert [(o.symbol, o.side, o.qty, o.est_price, o.reason) for o in orders] == [
        ("A", "sell", 1.5, 100.0, "risk_exit"),
        ("C", "sell", 3.0, 30.0, "risk_exit"),
        ("E", "sell", 7.0, 0.0, "risk_exit"),
        ("F", "sell", 1.0, 0.0, "risk_exit"),
        ("G", "sell", 2.0, 0.0, "risk_exit"),
        ("H", "sell", 4.0, 0.0, "risk_exit"),
    ]
    assert e.flatten_orders({}, {}) == []


def test_nothing_trades_while_halted_and_trading_resumes_after() -> None:
    e = RiskEngine(RiskConfig(), initial_equity=100_000.0)
    e.manual_halt("owner /halt", T0)
    orders, report = e.targets_to_orders(
        {"A": 0.2, "B": -0.1}, equity=100_000.0, positions={}, prices={"A": 100.0}, meta={}
    )
    assert orders == []
    assert report.notes == ["halted: owner /halt"]
    assert (report.steps, report.rows, e.clamped_shorts) == ([], [], 0)
    e.clear_halt()
    orders, report = e.targets_to_orders(
        {"A": 0.2, "B": -0.1}, equity=100_000.0, positions={}, prices={"A": 100.0}, meta={}
    )
    assert [(o.symbol, o.side, o.qty) for o in orders] == [("A", "buy", pytest.approx(200.0))]
    assert (report.clamped_shorts, e.clamped_shorts) == (1, 1)
    e.targets_to_orders({"B": -0.5}, equity=1.0, positions={}, prices={}, meta={})
    assert e.clamped_shorts == 2


def test_targets_to_orders_passes_vols_and_reason_through() -> None:
    e = RiskEngine(RiskConfig(sizing="vol_target"), initial_equity=100_000.0)
    orders, report = e.targets_to_orders(
        {"A": 0.5},
        equity=100_000.0,
        positions={"A": 100.0},
        prices={"A": 100.0},
        meta={},
        vols={"A": 0.75},
        reason="risk_exit",
    )
    # n = 1: 0.15 / 0.75 = 0.2 of equity is 200 units; 100 are held.
    assert report.row("A")["sized"] == pytest.approx(0.2)  # type: ignore[index]
    assert [(o.side, o.qty, o.reason) for o in orders] == [
        ("buy", pytest.approx(100.0), "risk_exit")
    ]


def test_halt_state_active_is_an_alias_of_halted() -> None:
    assert HaltState(True).active is True
    assert HaltState(False).active is False
    assert HaltState(False) == RiskEngine(RiskConfig(), initial_equity=1.0).halt
