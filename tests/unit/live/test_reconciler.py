"""``kestrel.live.reconciler``: the broker is always right (spec section 13, cycle step 1)."""

from __future__ import annotations

from decimal import Decimal

import pytest

from kestrel.execution.protocol import Balance, Position
from kestrel.live.reconciler import CASH_TOLERANCE, Reconciler

D = Decimal


def pos(symbol: str, qty: str, avg: str = "10", mv: str | None = None) -> Position:
    q = D(qty)
    return Position(symbol, q, D(avg), D(mv) if mv is not None else q * D(12))


def test_matching_books_have_no_drift() -> None:
    rec = Reconciler.reconcile(
        [pos("A", "2"), pos("B", "0.5")],
        Balance(D(1000), D(1030)),
        {"A": D(2), "B": D("0.5")},
        D(1000),
        {},
    )
    assert rec.diffs == [] and rec.drift_notional == 0 and rec.drift_fraction == 0.0
    assert rec.positions == {"A": D(2), "B": D("0.5")}
    assert rec.cash == D(1000) and rec.equity == D(1030)
    assert rec.price("A") == D(12) and rec.price("Z") is None


def test_drift_is_valued_at_the_broker_price_or_the_last_mark() -> None:
    # Broker: A 3 @ 12 (mv 36), C 1 @ 50. Local: A 2, B 4 (gone at the broker, last mark 7).
    rec = Reconciler.reconcile(
        [pos("A", "3"), pos("C", "1", mv="50")],
        Balance(D(500), D(586)),
        {"A": D(2), "B": D(4)},
        D(500),
        {"B": D(7)},
    )
    assert rec.diffs == [
        {"symbol": "A", "broker_qty": "3", "local_qty": "2", "notional": "12"},
        {"symbol": "B", "broker_qty": "0", "local_qty": "4", "notional": "28"},
        {"symbol": "C", "broker_qty": "1", "local_qty": "0", "notional": "50"},
    ]
    assert rec.drift_notional == D(90)
    assert rec.drift_fraction == pytest.approx(90 / 586, rel=1e-12)
    # The reconciled book is the broker's.
    assert rec.positions == {"A": D(3), "C": D(1)}
    assert rec.snapshot() == [
        {"symbol": "A", "qty": D(3), "avg_cost": D(10), "market_value": D(36)},
        {"symbol": "C", "qty": D(1), "avg_cost": D(10), "market_value": D(50)},
    ]


def test_a_symbol_without_any_price_counts_zero_notional() -> None:
    rec = Reconciler.reconcile([], Balance(D(10), D(10)), {"X": D(1)}, None, {})
    assert rec.diffs == [{"symbol": "X", "broker_qty": "0", "local_qty": "1", "notional": "0"}]
    assert rec.drift_notional == 0


def test_cash_within_tolerance_is_not_drift_and_beyond_it_is() -> None:
    small = Reconciler.reconcile([], Balance(D("1000.9"), D("1000.9")), {}, D(1000), {})
    assert small.diffs == [] and CASH_TOLERANCE == 1
    big = Reconciler.reconcile([], Balance(D(1002), D(1002)), {}, D(1000), {})
    assert big.diffs == [
        {"symbol": "CASH", "broker_qty": "1002", "local_qty": "1000", "notional": "2"}
    ]
    assert big.drift_notional == 2
    # The tolerance scales with cash: 1e-6 of 10 million is 10.
    large = Reconciler.reconcile([], Balance(D(10_000_009), D(0)), {}, D(10_000_000), {})
    assert large.diffs == [] and large.drift_fraction == 0.0  # zero equity: no fraction


def test_no_local_cash_yet_means_no_cash_diff() -> None:
    rec = Reconciler.reconcile([], Balance(D(5), D(5)), {}, None, {})
    assert rec.diffs == []


def test_only_universe_symbols_are_reconciled() -> None:
    rec = Reconciler.reconcile(
        [pos("A", "1"), pos("JUNK", "3"), pos("ZERO", "0")],
        Balance(D(0), D(48)),
        {"A": D(1)},
        D(0),
        {},
        universe=["A", "B"],
    )
    assert rec.positions == {"A": D(1)}
    assert rec.ignored == ["JUNK"]
    assert rec.diffs == []
    every = Reconciler.reconcile([pos("JUNK", "3")], Balance(D(0), D(36)), {}, D(0), {})
    assert every.positions == {"JUNK": D(3)} and every.ignored == []
