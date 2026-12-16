"""``kestrel.live.orders``: polling to a terminal state and the rows the store keeps.

Spec section 13, cycle step 5: poll until filled, cancelled or timeout (then cancel and log).
"""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from typing import Any

import pytest

from kestrel.errors import AdapterError
from kestrel.execution.mock_adapter import MockAdapter
from kestrel.execution.protocol import Order, OrderRequest
from kestrel.live.orders import fill_row, is_terminal, order_row, poll_orders
from tests.helpers import SIM_START, make_mock_adapter

D = Decimal


def submit(adapter: MockAdapter, symbol: str = "BTC/USDT", qty: str = "0.1", n: int = 0) -> Order:
    cid = f"kst-t-{symbol.replace('/', '-')}-20240301T000000-{n}"
    return adapter.place_order(OrderRequest(symbol, "buy", D(qty), cid))


def test_terminal_orders_return_at_once_without_sleeping() -> None:
    adapter = make_mock_adapter()
    order = submit(adapter)
    assert order.status == "filled"
    out = poll_orders(adapter, adapter.clock, [order], timeout_s=60, interval_s=2)
    assert out.orders == [order] and out.timed_out == [] and out.errors == []
    assert adapter.clock.now() == SIM_START


def test_an_order_with_latency_is_polled_until_it_fills() -> None:
    adapter = make_mock_adapter("latency")
    order = submit(adapter)
    assert order.status == "open"
    out = poll_orders(adapter, adapter.clock, [order], timeout_s=60, interval_s=2)
    final = out.orders[0]
    assert final.status == "filled" and final.filled_qty == D("0.1")
    assert out.timed_out == [] and out.errors == []
    # 30 s of scripted latency, polled every 2 s: the fill is seen at the first poll after it.
    assert adapter.clock.now() == SIM_START + timedelta(seconds=30)
    assert final.submitted_at == SIM_START


def test_an_order_still_open_at_the_deadline_is_cancelled_and_reported() -> None:
    adapter = make_mock_adapter("timeout_then_fill")
    stuck = submit(adapter, "BTC/USDT", n=0)
    fine = submit(adapter, "ETH/USDT", "1", n=1)
    out = poll_orders(adapter, adapter.clock, [stuck, fine], timeout_s=10, interval_s=3)
    assert [o.status for o in out.orders] == ["cancelled", "filled"]
    assert out.timed_out == [stuck.client_order_id]
    assert adapter.clock.now() == SIM_START + timedelta(seconds=10)
    assert adapter.get_open_orders() == []


def test_adapter_errors_keep_the_last_known_state_and_are_reported() -> None:
    adapter = make_mock_adapter("timeout_then_fill", fail_calls=["get_order", "cancel_order"])
    order = submit(adapter)
    seen: list[AdapterError] = []
    out = poll_orders(
        adapter, adapter.clock, [order], timeout_s=4, interval_s=2, on_error=seen.append
    )
    assert len(out.errors) == 2 and len(seen) == 2
    assert out.errors[0].startswith(f"poll {order.client_order_id}: ")
    assert out.errors[1].startswith(f"cancel {order.client_order_id}: ")
    assert out.orders[0].status == "open"  # the cancel failed: last known state kept
    assert out.timed_out == [order.client_order_id]


def test_a_zero_interval_still_advances_the_clock() -> None:
    adapter = make_mock_adapter("latency", latency_seconds=0.004)
    order = submit(adapter)
    out = poll_orders(adapter, adapter.clock, [order], timeout_s=1, interval_s=0)
    assert out.orders[0].status == "filled"


def filled(**kw: Any) -> Order:
    base: dict[str, Any] = {
        "order_id": "o1",
        "client_order_id": "venue-form",
        "symbol": "A/USDT",
        "side": "sell",
        "qty": D(4),
        "filled_qty": D(3),
        "avg_fill_price": D("10.5"),
        "status": "partially_filled",
        "submitted_at": SIM_START,
        "updated_at": SIM_START + timedelta(seconds=5),
        "fee": D("0.03"),
    }
    base.update(kw)
    return Order(**base)


def test_order_row_keeps_the_canonical_id_and_decimals() -> None:
    row = order_row(filled(), client_order_id="kst-canonical", reason="signal", bar_ts=SIM_START)
    assert row == {
        "client_order_id": "kst-canonical",
        "order_id": "o1",
        "symbol": "A/USDT",
        "side": "sell",
        "qty": D(4),
        "filled_qty": D(3),
        "avg_fill_price": D("10.5"),
        "fee": D("0.03"),
        "status": "partially_filled",
        "reason": "signal",
        "submitted_at": SIM_START.isoformat(),
        "updated_at": (SIM_START + timedelta(seconds=5)).isoformat(),
        "bar_ts": SIM_START.isoformat(),
    }
    bare = order_row(filled(), client_order_id="c", reason="risk_exit", bar_ts=None, run_id="r")
    assert "bar_ts" not in bare and bare["run_id"] == "r"


def test_fill_row_records_only_the_new_increment() -> None:
    first = fill_row(filled(), client_order_id="c", reason="signal", bar_ts=SIM_START)
    assert first == {
        "client_order_id": "c",
        "symbol": "A/USDT",
        "side": "sell",
        "qty": D(3),
        "price": D("10.5"),
        "fee": D("0.03"),
        "ts": (SIM_START + timedelta(seconds=5)).isoformat(),
        "reason": "signal",
        "bar_ts": SIM_START.isoformat(),
    }
    later = filled(filled_qty=D(4), fee=D("0.04"), status="filled")
    delta = fill_row(
        later, client_order_id="c", reason="x", already_filled=D(3), already_fee=D("0.03")
    )
    assert delta is not None
    assert delta["qty"] == D(1) and delta["fee"] == D("0.01") and "bar_ts" not in delta
    # A fee the broker revised down never records a negative fee.
    cheaper = fill_row(
        later, client_order_id="c", reason="x", already_filled=D(3), already_fee=D(1)
    )
    assert cheaper is not None and cheaper["fee"] == 0


@pytest.mark.parametrize(
    ("order", "already"),
    [
        (filled(), D(3)),  # nothing new
        (filled(filled_qty=D(0), avg_fill_price=None, status="open"), D(0)),  # nothing at all
        (filled(avg_fill_price=None), D(0)),  # a broker that reports no price
    ],
)
def test_fill_row_is_none_without_a_new_priced_fill(order: Order, already: Decimal) -> None:
    assert fill_row(order, client_order_id="c", reason="x", already_filled=already) is None


def test_terminal_statuses() -> None:
    assert all(is_terminal(s) for s in ("filled", "cancelled", "rejected", "expired"))
    assert not any(is_terminal(s) for s in ("new", "open", "partially_filled"))
