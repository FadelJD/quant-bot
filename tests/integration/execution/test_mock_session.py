"""``MockAdapter`` over simulated days on the committed fixtures, one scenario at a time.

A small rebalance loop (one order per symbol per day, a retry on failure, cancel what is still
open at the next day) runs for two weeks of ``SimClock`` time against each committed scenario.
After every day the broker's books must hold together: equity is cash plus marked positions,
cash never goes negative, every order is accounted for, and no client order id fills twice.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import timedelta
from decimal import Decimal

import pytest

from kestrel.clock import SimClock
from kestrel.errors import AdapterError
from kestrel.execution.mock_adapter import MockAdapter
from kestrel.execution.protocol import Order, OrderRequest
from kestrel.execution.safety import client_order_id
from kestrel.types import Side
from tests.helpers import SIM_START, make_sim_clock, scenario_names

MakeMock = Callable[..., MockAdapter]
SYMBOLS = ("BTC/USDT", "ETH/USDT", "SOL/USDT", "XRP/USDT")
DAYS = 14


def _day_orders(adapter: MockAdapter, day: int) -> list[Order]:
    """Buy on even days, sell half of what is held on odd days; one retry on a failure."""
    bar = adapter.clock.now()
    placed: list[Order] = []
    for n, symbol in enumerate(SYMBOLS):
        held = {p.symbol: p.qty for p in adapter.get_positions()}
        side: Side = "buy" if day % 2 == 0 else "sell"
        if side == "buy":
            price = adapter.get_quote(symbol).ask
            qty = (Decimal(1000) / price).quantize(Decimal("0.00001"))
        else:
            qty = (held.get(symbol, Decimal(0)) / 2).quantize(Decimal("0.00001"))
            if qty <= 0:
                continue
        req = OrderRequest(symbol, side, qty, client_order_id("session", symbol, bar, n))
        try:
            placed.append(adapter.place_order(req))
        except AdapterError:
            placed.append(adapter.place_order(req))  # the retry carries the same client id
    return placed


def _check_books(adapter: MockAdapter, orders: dict[str, Order]) -> None:
    balance = adapter.get_balance()
    positions = adapter.get_positions()
    assert balance.cash >= 0
    assert balance.equity == balance.cash + sum(p.market_value for p in positions)
    assert all(p.qty > 0 for p in positions)
    filled_by_cid: dict[str, int] = {}
    for order in orders.values():
        current = adapter.get_order(order.order_id)
        assert current.filled_qty <= current.qty
        if current.filled_qty > 0:
            filled_by_cid[current.client_order_id] = (
                filled_by_cid.get(current.client_order_id, 0) + 1
            )
    assert all(count == 1 for count in filled_by_cid.values())


@pytest.mark.parametrize("scenario", scenario_names())
def test_two_weeks_on_every_scenario_keep_the_books_consistent(
    scenario: str, make_mock_adapter: MakeMock
) -> None:
    clock = make_sim_clock()
    adapter = make_mock_adapter(scenario, clock=clock)
    orders: dict[str, Order] = {}
    for day in range(DAYS):
        for order in adapter.get_open_orders():
            adapter.cancel_order(order.order_id)
        for order in _day_orders(adapter, day):
            orders[order.order_id] = order
        clock.advance(timedelta(minutes=1))
        _check_books(adapter, orders)
        clock.advance(timedelta(days=1) - timedelta(minutes=1))
    statuses = {adapter.get_order(oid).status for oid in orders}
    assert statuses
    assert len(orders) >= DAYS * len(SYMBOLS) // 2


def test_rejections_leave_no_trace(make_mock_adapter: MakeMock) -> None:
    clock = make_sim_clock()
    adapter = make_mock_adapter("reject_symbol", clock=clock)
    cash = adapter.cash
    for day in range(5):
        req = OrderRequest(
            "ETH/USDT", "buy", Decimal(1), client_order_id("s", "ETH/USDT", clock.now(), day)
        )
        assert adapter.place_order(req).status == "rejected"
        clock.advance(timedelta(days=1))
    assert adapter.cash == cash and adapter.get_positions() == []


def test_timeout_then_success_fills_at_the_later_price(make_mock_adapter: MakeMock) -> None:
    clock = make_sim_clock()
    adapter = make_mock_adapter("timeout_then_fill", clock=clock)
    req = OrderRequest(
        "BTC/USDT", "buy", Decimal("0.1"), client_order_id("s", "BTC/USDT", SIM_START, 0)
    )
    first = adapter.place_order(req)
    assert first.status == "open"
    clock.advance(timedelta(days=3))
    assert adapter.place_order(req) == first  # the retry finds the open order
    later = Decimal(str(adapter.price_feed("BTC/USDT", clock.now())))
    adapter.settle_open()
    done = adapter.get_order(first.order_id)
    assert done.status == "filled" and done.avg_fill_price == later
    assert adapter.get_positions()[0].qty == Decimal("0.1")


def test_latency_orders_fill_when_their_time_comes(make_mock_adapter: MakeMock) -> None:
    clock = make_sim_clock(SIM_START + timedelta(hours=23, minutes=59, seconds=50))
    adapter = make_mock_adapter("latency", clock=clock)
    req = OrderRequest("BTC/USDT", "buy", Decimal("0.1"), "kst-lat")
    order = adapter.place_order(req)
    before = adapter.price_feed("BTC/USDT", clock.now())
    clock.advance(timedelta(seconds=40))  # due 30 s after submission, across a bar close
    due_price = adapter.price_feed("BTC/USDT", SIM_START + timedelta(days=1, seconds=20))
    assert due_price != before
    done = adapter.get_order(order.order_id)
    assert done.status == "filled" and done.avg_fill_price == Decimal(str(due_price))


def test_stale_quotes_are_older_than_the_clock(make_mock_adapter: MakeMock) -> None:
    clock = make_sim_clock()
    adapter = make_mock_adapter("stale_quote", clock=clock)
    for _ in range(3):
        quote = adapter.get_quote("SOL/USDT")
        assert clock.now() - quote.ts == timedelta(seconds=600)
        clock.advance(timedelta(hours=6))


def test_equities_scenario_on_nyse_sessions(make_mock_adapter: MakeMock) -> None:
    clock = SimClock(SIM_START)
    adapter = make_mock_adapter("partial_fill", market="equities", clock=clock)
    req = OrderRequest("AAPL", "buy", Decimal(4), "kst-aapl")
    order = adapter.place_order(req)
    assert order.status == "partially_filled" and order.filled_qty == Decimal(2)
    assert adapter.is_open(SIM_START) is False  # midnight UTC: NYSE is closed
    assert adapter.next_open(SIM_START) > SIM_START
