"""D11, cost-basis half: a spot venue (CCXT) reports no average cost; the live book keeps its own.

Spec section 9, "Portfolio accounting": positions carry quantity and average cost. A spot venue's
balance has no cost basis, so ``CcxtAdapter.get_positions`` reports ``avg_cost`` 0. The runner
keeps a weighted-average entry price from kestrel's own fills (as the backtester's portfolio does)
and uses it whenever the broker reports none, so the stored snapshot (``state show``, Telegram)
and the strategies' position views see a real cost basis. A venue that reports one wins.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import replace
from decimal import Decimal
from pathlib import Path

import pytest

from kestrel.execution.protocol import Position
from kestrel.strategies.base import BarContext
from tests.unit.live.live_rig import RUN_ID, Rig

SYM = "SYN1/USDT"


@pytest.fixture
def rig(tmp_path: Path) -> Iterator[Rig]:
    r = Rig(tmp_path, parity=False)
    try:
        yield r
    finally:
        r.close()


def venue_without_cost_basis(rig: Rig) -> None:
    """The broker reports every position with ``avg_cost`` 0, as a spot venue through CCXT does."""
    mock = rig.mock

    def positions() -> list[Position]:
        return [replace(p, avg_cost=Decimal(0)) for p in mock.get_positions()]

    vars(rig.adapter)["get_positions"] = positions  # found before RecordingAdapter.__getattr__


def want(rig: Rig, weight: float, seen: list[BarContext] | None = None) -> None:
    """From now on the strategy wants ``weight`` of equity in ``SYM`` and nothing else."""

    def on_bar(ctx: BarContext) -> dict[str, float]:
        if seen is not None:
            seen.append(ctx)
        return {SYM: weight}

    rig.runner.strategy.on_bar = on_bar  # type: ignore[method-assign]


def buys(rig: Rig) -> list[tuple[Decimal, Decimal]]:
    """(qty, price) of every stored buy fill of ``SYM``, oldest first."""
    rows = [f for f in rig.runner.store.fills(RUN_ID) if f["symbol"] == SYM and f["side"] == "buy"]
    return [(Decimal(str(f["qty"])), Decimal(str(f["price"]))) for f in rows]


def stored_cost(rig: Rig) -> Decimal:
    snap = rig.runner.store.last_snapshot(RUN_ID)
    assert snap is not None
    return snap.avg_costs.get(SYM, Decimal(0))


def test_d11_live_cost_basis_from_own_fills_when_the_venue_reports_none(rig: Rig) -> None:
    venue_without_cost_basis(rig)
    assert all(p.avg_cost == 0 for p in rig.adapter.get_positions())
    want(rig, 0.1)
    rig.cycle()
    ((q1, p1),) = buys(rig)
    assert stored_cost(rig) == p1 > 0
    # A second buy at the next bar's price: the weighted average, as the backtester keeps it.
    want(rig, 0.3)
    rig.cycle()
    (_, (q2, p2)) = buys(rig)
    expected = (q1 * p1 + q2 * p2) / (q1 + q2)
    assert p2 != p1 and stored_cost(rig) == expected
    # The strategy sees it in its position view on the next bar.
    seen: list[BarContext] = []
    want(rig, 0.3, seen)
    rig.cycle()
    assert seen and seen[-1].positions[SYM].avg_cost == pytest.approx(float(expected))
    # A restart keeps it: the runner reloads the cost basis from the last snapshot.
    rig.restart()
    venue_without_cost_basis(rig)
    want(rig, 0.3)
    rig.cycle()
    assert stored_cost(rig) == expected
    # A partial sell leaves the average entry price as it was; selling out clears it.
    want(rig, 0.1)
    rig.cycle()
    assert rig.broker()[SYM] > 0 and stored_cost(rig) == expected
    want(rig, 0.0)
    rig.cycle()
    assert SYM not in rig.broker() and stored_cost(rig) == 0
    assert rig.problems() == []


def test_d11_a_venue_that_reports_a_cost_basis_wins(rig: Rig) -> None:
    # Alpaca and the mock broker report their own average cost; the runner stores theirs.
    want(rig, 0.1)
    rig.cycle()
    (broker,) = [p for p in rig.mock.get_positions() if p.symbol == SYM]
    assert broker.avg_cost > 0 and stored_cost(rig) == broker.avg_cost


def test_d11_a_holding_bought_before_kestrel_keeps_an_unknown_cost(rig: Rig) -> None:
    # The broker already holds SYM at a cost kestrel never saw: kestrel stores 0 (unknown) rather
    # than an average that pretends the old units were free, also after it buys more.
    rig.mock.set_position(SYM, Decimal("1"), Decimal("50"))
    venue_without_cost_basis(rig)
    want(rig, 0.4)
    rig.cycle()
    assert buys(rig) and rig.broker()[SYM] > 1
    assert stored_cost(rig) == 0
    assert rig.problems() == []
