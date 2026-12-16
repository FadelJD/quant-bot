"""D30: an adapter error after a fill persists the post-trade book, not the step-1 snapshot.

Spec 13: the cycle persists its positions, cash and equity in one transaction with its orders and
fills. When an ``AdapterError`` stops step 5 after an order filled, the step-1 (pre-trade)
snapshot next to that fill is a mixed state, and the next cycle would report a false
``reconcile_drift``. The runner re-reads the broker before persisting; when that re-read fails
too, it keeps the snapshot and says so (``snapshot_stale``).

The strategy is pinned to one target per cycle so the failing cycle is exactly one filled sell
followed by the balance read before the buys, which raises.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from kestrel.execution.protocol import OrderRequest
from kestrel.live.kill_switch import request_halt
from kestrel.strategies.base import BarContext
from tests.unit.live.live_rig import RUN_ID, Rig

SOLD, BOUGHT = "SYN1/USDT", "SYN2/USDT"


@pytest.fixture
def rig(tmp_path: Path) -> Iterator[Rig]:
    r = Rig(tmp_path, parity=False)
    try:
        yield r
    finally:
        r.close()


def want(rig: Rig, symbol: str) -> None:
    """From now on the strategy wants 20% of equity in ``symbol`` and nothing else."""

    def on_bar(ctx: BarContext) -> dict[str, float]:
        return {symbol: 0.2}

    rig.runner.strategy.on_bar = on_bar  # type: ignore[method-assign]


def fail_balance_reads_after_the_sell(rig: Rig, n: int) -> None:
    """Once the cycle sends its sell, the next ``n`` balance reads raise ``AdapterError``."""

    def before_place(req: OrderRequest) -> None:
        if req.side == "sell":
            rig.mock.scenario.fail_calls = ["get_balance"] * n
            rig.adapter.before_place = None

    rig.adapter.before_place = before_place


def rotate_with_an_adapter_error(rig: Rig, failed_reads: int) -> tuple[dict[str, Any], Decimal]:
    """Hold ``SOLD``, then a cycle that sells it and fails before buying ``BOUGHT``.

    Returns:
        The failing cycle's summary and the quantity it sold.
    """
    want(rig, SOLD)
    rig.cycle()
    assert set(rig.broker()) == {SOLD}
    held = rig.broker()[SOLD]
    want(rig, BOUGHT)
    fail_balance_reads_after_the_sell(rig, failed_reads)
    summary = rig.cycle()[0]
    assert summary["status"] == "adapter_error"
    assert rig.events("adapter_error")[-1]["step"] == 5
    # The sell filled at the broker and is stored with the cycle; the buy was never sent.
    assert rig.broker() == {}
    fills = [f for f in rig.runner.store.fills(RUN_ID) if f["bar_ts"] == summary["bar_ts"]]
    assert [(f["side"], f["symbol"], f["qty"]) for f in fills] == [("sell", SOLD, held)]
    assert not [r for _, r in rig.adapter.requests if r.symbol == BOUGHT]
    return summary, held


def test_d30_adapter_error_after_a_fill_persists_post_trade_positions(rig: Rig) -> None:
    summary, _ = rotate_with_an_adapter_error(rig, failed_reads=1)
    assert not summary.get("snapshot_stale")
    assert "snapshot_stale" not in rig.event_types()
    # The persisted book is the broker's after the fill: positions, cash and equity.
    snap = rig.runner.store.last_snapshot(RUN_ID)
    assert snap is not None and snap.bar_ts.isoformat() == summary["bar_ts"]
    assert {s: q for s, q in snap.positions.items() if q > 0} == rig.broker() == {}
    balance = rig.mock.get_balance()
    assert snap.cash == rig.mock.cash == balance.cash
    assert snap.equity == balance.equity
    assert rig.runner.book == {} and rig.runner._cash == balance.cash
    assert rig.problems() == []
    # The next cycle finds the broker where the store left it: no drift, and it trades on.
    nxt = rig.cycle()[0]
    assert nxt["status"] == "ok"
    assert "reconcile_drift" not in rig.event_types()
    assert set(rig.broker()) == {BOUGHT}
    assert rig.problems() == []


def test_d30_failed_reread_after_an_adapter_error_marks_the_snapshot_stale(rig: Rig) -> None:
    summary, held = rotate_with_an_adapter_error(rig, failed_reads=2)  # the re-read fails too
    assert summary["snapshot_stale"] is True
    (stale,) = rig.events("snapshot_stale")
    assert "get_balance" in stale["error"]
    assert stale["bar_ts"] == summary["bar_ts"]
    # The step-1 snapshot is kept (nothing better was read) and the cycle row says it is stale.
    snap = rig.runner.store.last_snapshot(RUN_ID)
    assert snap is not None and snap.bar_ts.isoformat() == summary["bar_ts"]
    assert {s: q for s, q in snap.positions.items() if q > 0} == {SOLD: held}
    row = rig.runner.store.last_cycle(RUN_ID)
    assert row is not None and row["status"] == "adapter_error"
    assert json.loads(row["summary_json"])["snapshot_stale"] is True
    # The broker still wins on the next cycle.
    rig.cycle()
    assert rig.runner.book == rig.broker()
    assert rig.problems() == []


def test_d30_failed_reread_after_a_halt_flatten_persists_post_trade_positions(rig: Rig) -> None:
    # Step 2's halt flatten has the same hazard: the flatten sells, then the re-read that should
    # make the snapshot post-trade raises. The stored book must not be the step-1 one.
    want(rig, SOLD)
    rig.cycle()
    assert set(rig.broker()) == {SOLD}
    with rig.side_store() as other:
        assert request_halt(other, "manual stop", rig.clock.now())
    fail_balance_reads_after_the_sell(rig, 1)
    summary = rig.cycle()[0]
    assert rig.events("adapter_error")[-1]["step"] == 2
    assert rig.broker() == {}  # the flatten's sell filled at the broker
    assert not summary.get("snapshot_stale")
    snap = rig.runner.store.last_snapshot(RUN_ID)
    assert snap is not None and snap.bar_ts.isoformat() == summary["bar_ts"]
    assert {s: q for s, q in snap.positions.items() if q > 0} == {}
    assert snap.cash == rig.mock.get_balance().cash
    assert rig.problems() == []
    # Still halted, and the next cycle finds no drift.
    assert rig.cycle()[0]["status"] == "halted"
    assert "reconcile_drift" not in rig.event_types()
