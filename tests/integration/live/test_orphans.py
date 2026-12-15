"""Orders left open by a previous run (spec section 13, restart safety; section 12 idempotency).

Spec 13: "Open orders from a previous run are looked up by client id; filled ones are recorded,
stale ones cancelled." The orphans here are made the way a real outage makes them: an order that
does not fill before ``live.order_timeout_s`` and whose cancel fails, then the process dies.
"""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from pathlib import Path

from kestrel.execution.mock_adapter import Scenario
from kestrel.execution.protocol import OrderRequest
from kestrel.execution.safety import client_order_id, venue_client_order_id
from tests.unit.live.live_rig import RUN_ID, START, SYMBOLS, Rig, live_config, store_vs_broker

D = Decimal


def orphaning_rig(tmp_path: Path, scenario: Scenario) -> Rig:
    cfg = live_config(tmp_path, live={"order_timeout_s": 4})
    return Rig(tmp_path, cfg=cfg, scenario=scenario)


def until_open_orders(rig: Rig, limit: int = 48) -> list[dict[str, object]]:
    for _ in range(limit):
        rig.cycle()
        rows = rig.runner.store.open_orders(RUN_ID)
        if rows:
            return rows
    raise AssertionError("no order was left open")


def test_stale_orphans_are_cancelled_and_unknown_kestrel_orders_too(tmp_path: Path) -> None:
    rig = orphaning_rig(
        tmp_path, Scenario(timeout_symbols=list(SYMBOLS), fail_calls=["cancel_order"] * 50)
    )
    try:
        orphans = until_open_orders(rig)
        assert all(r["status"] == "open" for r in orphans)
        assert rig.events("order_timeout")
        # Also at the broker, never stored: one of our own orders sent just before a crash
        # (in the venue's shortened id form), plus orders kestrel must not touch.
        rig.mock.scenario.fail_calls = []
        ours = client_order_id("sma_cross", "SYN4/USDT", START, 77)
        unknown = rig.mock.place_order(
            OrderRequest("SYN4/USDT", "buy", D(1), venue_client_order_id(ours, "binance"))
        )
        manual = rig.mock.place_order(OrderRequest("SYN4/USDT", "buy", D(1), "manual-123"))
        theirs = rig.mock.place_order(
            OrderRequest(
                "SYN4/USDT", "buy", D(1), client_order_id("boll_revert", "SYN4/USDT", START, 0)
            )
        )
        rig.mock.scenario.timeout_symbols = []

        rig.clock.advance(timedelta(minutes=30))
        rig.restart()

        for row in orphans:
            order = rig.mock.get_order(str(row["order_id"]))
            assert order.status == "cancelled"
            stored = rig.runner.store.order(str(row["client_order_id"]))
            assert stored is not None and stored["status"] == "cancelled"
        assert rig.runner.store.open_orders(RUN_ID) == []
        assert rig.mock.get_order(unknown.order_id).status == "cancelled"
        assert rig.mock.get_order(manual.order_id).status == "open"
        assert rig.mock.get_order(theirs.order_id).status == "open"
        cancelled = rig.events("orphan_order_cancelled")
        assert {e["client_order_id"] for e in cancelled} == {
            *(str(r["client_order_id"]) for r in orphans),
            unknown.client_order_id,
        }
        assert rig.cycle()[0]["status"] == "ok"
        assert rig.problems() == []
    finally:
        rig.close()


def test_an_orphan_that_filled_while_the_process_was_down_is_recorded(tmp_path: Path) -> None:
    # Orders fill 10 minutes after they are sent; the loop gives up after 4 s and its cancel fails.
    rig = orphaning_rig(tmp_path, Scenario(latency_seconds=600, fail_calls=["cancel_order"] * 50))
    try:
        orphans = until_open_orders(rig)
        assert rig.runner.store.fills(RUN_ID) == []
        rig.mock.scenario.fail_calls = []
        rig.mock.scenario.latency_seconds = 0
        rig.clock.advance(timedelta(hours=1))  # the broker filled them meanwhile

        runner = rig.restart()

        resolved = rig.events("orphan_order_resolved")
        assert {e["client_order_id"]: e["status"] for e in resolved} == {
            str(r["client_order_id"]): "filled" for r in orphans
        }
        for row in orphans:
            stored = rig.runner.store.order(str(row["client_order_id"]))
            broker = rig.mock.get_order(str(row["order_id"]))
            assert stored is not None and stored["status"] == "filled"
            assert stored["filled_qty"] == broker.filled_qty == broker.qty
        fills = rig.runner.store.fills(RUN_ID)
        assert sorted(f["client_order_id"] for f in fills) == sorted(
            str(r["client_order_id"]) for r in orphans
        )
        assert all(f["reason"] == "signal" for f in fills)
        assert store_vs_broker(rig.runner.store, RUN_ID, rig.mock) == []
        assert runner.book == rig.broker()
        rig.cycle(2)
        assert rig.problems() == []
    finally:
        rig.close()


def test_a_stored_order_is_matched_in_the_venues_short_id_form(tmp_path: Path) -> None:
    rig = orphaning_rig(tmp_path, Scenario(timeout_symbols=["SYN2/USDT"]))
    try:
        rig.cycle()
        cid = client_order_id("sma_cross", "SYN2/USDT", START - timedelta(hours=2), 3)
        short = venue_client_order_id(cid, "binance")
        assert short != cid and len(short) <= 36
        open_order = rig.mock.place_order(OrderRequest("SYN2/USDT", "buy", D(1), short))
        rig.runner.store.record_execution(
            RUN_ID,
            orders=[
                {
                    "client_order_id": cid,
                    "order_id": open_order.order_id,
                    "symbol": "SYN2/USDT",
                    "side": "buy",
                    "qty": D(1),
                    "status": "open",
                    "reason": "signal",
                    "bar_ts": (START - timedelta(hours=2)).isoformat(),
                }
            ],
        )
        rig.mock.scenario.timeout_symbols = []
        rig.restart()
        assert rig.mock.get_order(open_order.order_id).status == "cancelled"
        stored = rig.runner.store.order(cid)
        assert stored is not None and stored["status"] == "cancelled"
        events = rig.events("orphan_order_cancelled")
        assert [e["client_order_id"] for e in events] == [cid]  # one event, under the canonical id
    finally:
        rig.close()


def test_an_orphan_whose_lookup_fails_is_resolved_at_the_next_cycle(tmp_path: Path) -> None:
    rig = orphaning_rig(tmp_path, Scenario(latency_seconds=600, fail_calls=["cancel_order"] * 50))
    try:
        orphans = until_open_orders(rig)
        rig.mock.scenario.latency_seconds = 0
        rig.clock.advance(timedelta(hours=1))
        rig.mock.scenario.fail_calls = ["get_order"]  # the broker lookup fails at the restart
        rig.restart()
        failed = rig.events("orphan_order_failed")
        assert [e["client_order_id"] for e in failed] == [str(orphans[0]["client_order_id"])]
        assert len(rig.runner.store.open_orders(RUN_ID)) == 1
        summary = rig.cycle()[0]  # the first cycle reconciles and looks again
        assert summary["status"] == "ok"
        assert rig.runner.store.open_orders(RUN_ID) == []
        assert store_vs_broker(rig.runner.store, RUN_ID, rig.mock) == []
    finally:
        rig.close()


def test_a_stored_order_without_a_broker_id_is_reported_and_left(tmp_path: Path) -> None:
    rig = orphaning_rig(tmp_path, Scenario())
    try:
        rig.cycle()
        cid = client_order_id("sma_cross", "SYN5/USDT", START - timedelta(hours=1), 9)
        rig.runner.store.record_execution(
            RUN_ID,
            orders=[
                {
                    "client_order_id": cid,
                    "order_id": None,  # never acknowledged by the broker
                    "symbol": "SYN5/USDT",
                    "side": "buy",
                    "qty": D(1),
                    "status": "new",
                }
            ],
        )
        rig.restart()
        assert [e["client_order_id"] for e in rig.events("orphan_order_unknown")] == [cid]
        assert rig.cycle()[0]["status"] == "ok"  # the loop goes on; nothing was sent for it
        assert not [r for _, r in rig.adapter.requests if r.client_order_id == cid]
    finally:
        rig.close()
