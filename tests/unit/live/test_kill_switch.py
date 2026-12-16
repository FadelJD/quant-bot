"""``kestrel.live.kill_switch``: halt, flatten, resume (spec section 11, kill-switch; D13).

Spec 11: ``risk.halt(reason)`` cancels open orders, submits market orders to flatten every
position, writes ``HALTED`` and the reason, and notifies; halting twice never double-submits;
``/resume`` needs the reason typed back.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from kestrel.errors import AdapterError
from kestrel.execution.mock_adapter import MockAdapter
from kestrel.execution.protocol import OrderRequest
from kestrel.execution.safety import client_order_id, venue_client_order_id
from kestrel.live.kill_switch import (
    FLATTEN_SEQ_BASE,
    FLATTEN_SEQ_MAX,
    FlattenResult,
    KillSwitch,
    request_halt,
    resume_halt,
)
from kestrel.live.state import StateStore
from kestrel.risk.breach import Breach
from tests.helpers import SIM_START, make_mock_adapter
from tests.unit.live.live_rig import RecordingNotifier

D = Decimal
UNIVERSE = ("BTC/USDT", "ETH/USDT", "SOL/USDT")
HELD = {"BTC/USDT": D("0.5"), "ETH/USDT": D("3.25")}


@pytest.fixture
def store(tmp_path: Path) -> Iterator[StateStore]:
    s = StateStore.open(tmp_path / "kestrel.db", config_key="test")
    yield s
    s.close()


def broker(**scenario: Any) -> MockAdapter:
    adapter = make_mock_adapter(**scenario)
    for sym, qty in HELD.items():
        adapter.set_position(sym, qty, 1)
    return adapter


def switch(
    adapter: MockAdapter, store: StateStore, **kw: Any
) -> tuple[KillSwitch, RecordingNotifier]:
    notifier = RecordingNotifier()
    args: dict[str, Any] = {"strategy": "sma_cross", "universe": UNIVERSE, "run_id": "run-1"}
    args.update(kw)
    return KillSwitch(adapter, store, notifier, adapter.clock, **args), notifier


def held(adapter: MockAdapter) -> dict[str, Decimal]:
    return {p.symbol: p.qty for p in adapter.get_positions() if p.qty > 0}


def flatten_id(symbol: str, n: int = FLATTEN_SEQ_BASE) -> str:
    return client_order_id("sma_cross", symbol, SIM_START, n)


# --------------------------------------------------------------------------- flag only


def test_request_halt_only_sets_the_flag(store: StateStore) -> None:
    adapter = broker()
    assert request_halt(store, "manual stop", SIM_START)
    assert not request_halt(store, "another", SIM_START + timedelta(hours=1))
    flag = store.get_halt()
    assert flag["halted"] and flag["reason"] == "manual stop" and flag["kind"] == "manual"
    assert flag["since"] == SIM_START.isoformat()
    assert held(adapter) == HELD and adapter.calls.count("place_order") == 0


def test_resume_needs_the_reason_typed_back(store: StateStore) -> None:
    request_halt(store, "Phone Stop", SIM_START)
    adapter = broker()
    ks, _ = switch(adapter, store)
    assert not resume_halt(store, "wrong")
    assert not ks.resume("phone")
    assert store.get_halt()["halted"]
    assert ks.resume("  phone   stop ")
    assert not store.get_halt()["halted"]


# --------------------------------------------------------------------------- halt


def test_manual_halt_sets_the_flag_notifies_and_flattens_exactly(store: StateStore) -> None:
    adapter = broker()
    ks, notifier = switch(adapter, store)
    assert ks.halt("manual stop", SIM_START)
    flag = store.get_halt()
    assert flag["halted"] and flag["reason"] == "manual stop" and flag["kind"] == "manual"
    alert = notifier.of("halt")[0]
    assert alert.level == "critical" and alert.title == "kestrel halted"
    assert "every position is sold" in alert.body
    assert "/resume manual stop" in alert.body
    assert held(adapter) == {}
    sells = [o for o in adapter._orders.values()]
    assert sorted((o.client_order_id, o.side, o.qty) for o in sells) == [
        (flatten_id("BTC/USDT"), "sell", D("0.5")),
        (flatten_id("ETH/USDT"), "sell", D("3.25")),
    ]
    rows = store.orders("run-1")
    assert {(r["client_order_id"], r["reason"], r["status"]) for r in rows} == {
        (flatten_id("BTC/USDT"), "risk_exit", "filled"),
        (flatten_id("ETH/USDT"), "risk_exit", "filled"),
    }
    assert sorted(f["qty"] for f in store.fills("run-1")) == [D("0.5"), D("3.25")]
    assert ks.flatten_count == 2
    events = store.events("run-1", ("flatten",))
    assert events[0]["submitted"] == sorted(flatten_id(s) for s in HELD)


def test_halting_twice_never_double_submits(store: StateStore) -> None:
    adapter = broker()
    ks, notifier = switch(adapter, store)
    assert ks.halt("first", SIM_START)
    n_orders = len(adapter._orders)
    adapter.set_position("SOL/USDT", 2, 1)  # even with something new to sell
    assert not ks.halt("second", SIM_START)
    other, _ = switch(adapter, StateStore.open_existing(store.path))  # another process
    assert not other.halt("third", SIM_START)
    assert len(adapter._orders) == n_orders and ks.flatten_count == 2 == n_orders
    assert other.flatten_count == 0
    assert len(notifier.of("halt")) == 1
    assert store.get_halt()["reason"] == "first"
    other.store.close()


def test_an_adapter_error_streak_halts_without_selling(store: StateStore) -> None:
    adapter = broker()
    ks, notifier = switch(adapter, store)
    breach = Breach("adapter_errors", "5 consecutive adapter errors", SIM_START)
    assert ks.halt(breach, SIM_START)
    assert store.get_halt()["kind"] == "adapter_errors"
    assert held(adapter) == HELD and adapter.calls.count("place_order") == 0
    assert "positions are kept" in notifier.of("halt")[0].body


def test_a_runner_halt_sets_the_flag_and_leaves_the_flatten_to_the_cycle(store: StateStore) -> None:
    adapter = broker()
    ks, _ = switch(adapter, store)
    breach = Breach("drawdown", "drawdown 16% > 15%", SIM_START)
    assert ks.halt(breach, SIM_START, flatten=False)
    assert store.get_halt()["kind"] == "drawdown"
    assert held(adapter) == HELD


def test_a_drawdown_breach_escalates_an_active_daily_loss_halt(store: StateStore) -> None:
    adapter = broker()
    ks, notifier = switch(adapter, store)
    daily = Breach("daily_loss", "daily loss 4%", SIM_START, until_next_day=True)
    assert ks.halt(daily, SIM_START)
    assert store.get_halt()["until_next_day"]
    drawdown = Breach("drawdown", "drawdown 16%", SIM_START)
    assert not ks.halt(drawdown, SIM_START)
    flag = store.get_halt()
    assert flag["kind"] == "drawdown" and not flag["until_next_day"]
    assert flag["reason"] == "drawdown 16%"
    assert len(notifier.of("halt")) == 1
    # A second daily-loss breach while halted changes nothing.
    assert not ks.halt(Breach("daily_loss", "again", SIM_START, until_next_day=True))
    assert store.get_halt()["reason"] == "drawdown 16%"


def test_a_failure_to_record_the_flatten_never_undoes_the_halt(
    store: StateStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    adapter = broker()
    ks, _ = switch(adapter, store)

    def broken(*_a: Any, **_k: Any) -> None:
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(store, "record_execution", broken)
    assert ks.halt("manual stop", SIM_START)
    assert held(adapter) == {} and store.get_halt()["halted"]


# --------------------------------------------------------------------------- flatten


def test_flatten_cancels_open_orders_and_records_their_fills(store: StateStore) -> None:
    adapter = broker(timeout_symbols=["SOL/USDT", "XRP/USDT", "BNB/USDT"])
    store.try_halt("stop", SIM_START)
    signal_id = client_order_id("sma_cross", "SOL/USDT", SIM_START - timedelta(days=1), 0)
    venue_id = venue_client_order_id(signal_id, "binance")
    stored = adapter.place_order(OrderRequest("SOL/USDT", "buy", D(1), venue_id))
    store.record_execution(
        "run-0",
        orders=[
            {
                "client_order_id": signal_id,
                "order_id": stored.order_id,
                "symbol": "SOL/USDT",
                "side": "buy",
                "qty": D(1),
                "status": "open",
                "reason": "signal",
                "bar_ts": (SIM_START - timedelta(days=1)).isoformat(),
            }
        ],
    )
    outside_ours = adapter.place_order(
        OrderRequest("XRP/USDT", "buy", D(5), client_order_id("other", "XRP/USDT", SIM_START, 1))
    )
    outside_theirs = adapter.place_order(OrderRequest("BNB/USDT", "buy", D(1), "manual-123"))
    ks, _ = switch(adapter, store)
    result = ks.flatten(SIM_START)
    assert sorted(result.cancelled) == sorted([venue_id, outside_ours.client_order_id])
    assert adapter.get_order(outside_theirs.order_id).status == "open"  # not kestrel's, not ours
    row = next(r for r in result.orders if r["client_order_id"] == signal_id)
    assert row["status"] == "cancelled" and row["run_id"] == "run-0"
    assert row["bar_ts"] == (SIM_START - timedelta(days=1)).isoformat()
    assert row["reason"] == "signal"
    assert sorted(result.submitted) == sorted(flatten_id(s) for s in HELD)
    assert result.changed and result.errors == []


def test_flatten_records_a_partial_fill_of_a_cancelled_order(store: StateStore) -> None:
    adapter = broker(timeout_symbols=["SOL/USDT"])
    store.try_halt("stop", SIM_START)
    cid = client_order_id("sma_cross", "SOL/USDT", SIM_START, 0)
    open_order = adapter.place_order(OrderRequest("SOL/USDT", "buy", D(2), cid))
    store.record_execution(
        "run-1",
        orders=[
            {
                "client_order_id": cid,
                "order_id": open_order.order_id,
                "symbol": "SOL/USDT",
                "side": "buy",
                "qty": D(2),
                "filled_qty": D("0.5"),
                "fee": D("0.01"),
                "status": "partially_filled",
            }
        ],
    )
    # The broker filled 1.5 of it meanwhile (0.5 already recorded).
    adapter._orders[open_order.order_id] = replace(
        open_order,
        filled_qty=D("1.5"),
        avg_fill_price=D(100),
        fee=D("0.03"),
        status="partially_filled",
    )
    ks, _ = switch(adapter, store)
    result = ks.flatten(SIM_START)
    fill = next(f for f in result.fills if f["client_order_id"] == cid)
    assert fill["qty"] == D(1) and fill["fee"] == D("0.02") and fill["reason"] == "signal"


def test_flatten_leaves_symbols_outside_the_universe_and_logs_them(store: StateStore) -> None:
    adapter = broker()
    adapter.set_position("DOGE/USDT", 100, 1)
    adapter.price_feed = lambda sym, ts: 1.0 if sym == "DOGE/USDT" else 50.0
    store.try_halt("stop", SIM_START)
    ks, _ = switch(adapter, store)
    result = ks.flatten(SIM_START)
    assert held(adapter) == {"DOGE/USDT": D(100)}
    skipped = [e for e in result.events if e["type"] == "flatten_skipped"]
    assert [e["symbol"] for e in skipped] == ["DOGE/USDT"]
    everything, _ = switch(adapter, store, universe=None)
    everything.flatten(SIM_START)
    assert held(adapter) == {}


def test_flatten_collects_errors_and_never_raises(store: StateStore) -> None:
    adapter = broker(fail_calls=["get_open_orders", "get_positions"])
    store.try_halt("stop", SIM_START)
    ks, _ = switch(adapter, store)
    result = ks.flatten(SIM_START)
    assert [e.split(":")[0] for e in result.errors] == ["get_open_orders", "get_positions"]
    assert result.submitted == [] and not result.changed
    event = result.events[-1]
    assert event["type"] == "flatten" and event["errors"] == result.errors
    # A failing cancel and a failing sell are reported per order; the rest still happens.
    adapter = broker(timeout_symbols=["SOL/USDT"])
    adapter.place_order(OrderRequest("SOL/USDT", "buy", D(1), flatten_id("SOL/USDT", 5)))
    adapter.scenario.fail_calls = ["cancel_order", "place_order"]
    ks, _ = switch(adapter, store)
    result = ks.flatten(SIM_START)
    assert [e.split(" ")[0] for e in result.errors] == ["cancel", "flatten"]
    assert len(result.submitted) == 1 and len(held(adapter)) == 1


def test_flatten_ids_move_on_only_once_the_previous_one_is_terminal(store: StateStore) -> None:
    adapter = broker()
    store.try_halt("stop", SIM_START)
    ks, _ = switch(adapter, store)
    sym = "BTC/USDT"
    assert ks.flatten_client_id(sym, SIM_START) == (flatten_id(sym), None)
    row = {
        "client_order_id": flatten_id(sym),
        "order_id": "mock-9",
        "symbol": sym,
        "side": "sell",
        "qty": D(1),
        "status": "open",
    }
    store.record_execution("run-1", orders=[row])
    cid, stored = ks.flatten_client_id(sym, SIM_START)
    assert cid == flatten_id(sym) and stored is not None and stored["order_id"] == "mock-9"
    assert ks.flatten_client_id(sym, SIM_START, cancelled=[flatten_id(sym)])[0] == flatten_id(
        sym, FLATTEN_SEQ_BASE + 1
    )
    store.record_execution("run-1", orders=[{**row, "status": "cancelled"}])
    assert ks.flatten_client_id(sym, SIM_START)[0] == flatten_id(sym, FLATTEN_SEQ_BASE + 1)


def test_a_flatten_still_working_is_followed_not_sent_again(store: StateStore) -> None:
    """Another process (or a restart) repeating a flatten re-reads the order it already sent."""
    adapter = broker(latency_seconds=600)
    store.try_halt("stop", SIM_START)
    ks, _ = switch(adapter, store, order_timeout_s=0)
    first = ks.flatten(SIM_START)
    assert first.errors == [] and len(first.submitted) == 2
    store.record_execution("run-1", orders=first.orders)
    n = len(adapter._orders)
    assert [o["status"] for o in first.orders] == ["cancelled", "cancelled"]
    # Make one of them look still open in the store, as if this process had died before the cancel.
    btc = next(o for o in first.orders if o["symbol"] == "BTC/USDT")
    store.record_execution("run-1", orders=[{**btc, "status": "open"}])
    again = ks.flatten(SIM_START)
    assert len(adapter._orders) == n + 1  # only ETH gets a new (-9001) order
    assert flatten_id("BTC/USDT") in again.submitted
    assert flatten_id("ETH/USDT", FLATTEN_SEQ_BASE + 1) in again.submitted


def test_too_many_flatten_attempts_for_one_symbol_is_an_adapter_error(store: StateStore) -> None:
    adapter = broker()
    store.try_halt("stop", SIM_START)
    ks, _ = switch(adapter, store)
    rows = [
        {
            "client_order_id": flatten_id("BTC/USDT", n),
            "order_id": f"x{n}",
            "symbol": "BTC/USDT",
            "side": "sell",
            "qty": D(1),
            "status": "rejected",
        }
        for n in range(FLATTEN_SEQ_BASE, FLATTEN_SEQ_MAX + 1)
    ]
    store.record_execution("run-1", orders=rows)
    with pytest.raises(AdapterError, match="too many flatten attempts for BTC/USDT"):
        ks.flatten_client_id("BTC/USDT", SIM_START)


def test_default_run_id_and_episode_without_a_halt(store: StateStore) -> None:
    adapter = broker()
    ks = KillSwitch(adapter, store, RecordingNotifier(), adapter.clock, strategy="boll_revert")
    assert ks.run_id == "boll_revert-halt" and ks.universe is None
    assert ks._episode() == adapter.clock.now()
    assert FlattenResult().changed is False
