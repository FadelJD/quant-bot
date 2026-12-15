"""Execution adapters: one protocol, a scriptable mock, CCXT sandbox, and Alpaca paper.

There is no live mode: every real adapter passes the paper-only gate in
:mod:`kestrel.execution.safety` before its SDK client exists.
"""

from kestrel.execution.factory import build_adapter
from kestrel.execution.mock_adapter import BarPriceFeed, MockAdapter, Scenario
from kestrel.execution.money import to_decimal, to_float
from kestrel.execution.protocol import Balance, MarketAdapter, Order, OrderRequest, Position, Quote
from kestrel.execution.safety import (
    assert_paper_endpoint,
    client_order_id,
    client_order_id_matches,
    venue_client_order_id,
)

__all__ = [
    "Balance",
    "BarPriceFeed",
    "MarketAdapter",
    "MockAdapter",
    "Order",
    "OrderRequest",
    "Position",
    "Quote",
    "Scenario",
    "assert_paper_endpoint",
    "build_adapter",
    "client_order_id",
    "client_order_id_matches",
    "to_decimal",
    "to_float",
    "venue_client_order_id",
]
