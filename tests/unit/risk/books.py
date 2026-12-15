"""Builders shared by the risk tests (``tests/unit/risk/`` and ``tests/property/``).

A *book* is what the risk layer sees on one bar: positions (symbol -> quantity), reference prices
and market metadata. The helpers below build one from weights and work out the weights the
approved orders would leave if they filled at their reference prices, which is how the spec's
limits are stated.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime

from kestrel.risk import LimitReport, LimitRow
from kestrel.types import MarketMeta, OrderIntent

T0 = datetime(2025, 1, 6, 14, 0, tzinfo=UTC)
"""A Monday, 14:00 UTC (09:00 in New York): the same trading day in UTC and in New York."""

EQUITY = 100_000.0
PRICE = 100.0
META = MarketMeta(symbol="*", min_notional=10.0, lot_step=1e-6)
"""Loose trading rules, so lot rounding and the minimum notional never get in a worked example."""


def book(
    weights: Mapping[str, float], *, equity: float = EQUITY, price: float = PRICE
) -> tuple[dict[str, float], dict[str, float], dict[str, MarketMeta]]:
    """Positions holding ``weights`` of ``equity`` at one ``price``, with prices and meta for each.

    A zero weight gives a symbol with a price and meta but no position.
    """
    positions = {s: w * equity / price for s, w in weights.items() if w > 0}
    return positions, dict.fromkeys(weights, price), dict.fromkeys(weights, META)


def usable(price: float | None) -> bool:
    """Whether a reference price is one the risk layer trades at (finite and positive)."""
    return price is not None and math.isfinite(price) and price > 0


def post_quantities(
    orders: Iterable[OrderIntent], positions: Mapping[str, float]
) -> dict[str, float]:
    """Quantities after every order fills in full."""
    qty = dict(positions)
    for o in orders:
        qty[o.symbol] = qty.get(o.symbol, 0.0) + (o.qty if o.side == "buy" else -o.qty)
    return qty


def weights_of(
    quantities: Mapping[str, float], prices: Mapping[str, float | None], equity: float
) -> dict[str, float]:
    """Weight of each long position that has a usable price (others cannot be valued)."""
    return {
        s: q * float(p) / equity
        for s, q in quantities.items()
        if q > 0 and (p := prices.get(s)) is not None and usable(p)
    }


def post_weights(
    orders: Iterable[OrderIntent],
    positions: Mapping[str, float],
    prices: Mapping[str, float | None],
    equity: float,
) -> dict[str, float]:
    """Weights after the orders fill at their reference prices."""
    return weights_of(post_quantities(orders, positions), prices, equity)


def by_symbol(orders: Iterable[OrderIntent]) -> dict[str, tuple[str, float, str]]:
    """``{symbol: (side, qty, reason)}``, for compact assertions."""
    return {o.symbol: (o.side, o.qty, o.reason) for o in orders}


def row(report: LimitReport, symbol: str) -> LimitRow:
    """The report's row for ``symbol``; fails the test when the pipeline did not see it."""
    found = report.row(symbol)
    assert found is not None, f"no row for {symbol} in {report.rows}"
    return found
