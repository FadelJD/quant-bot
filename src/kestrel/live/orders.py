"""Order plumbing shared by the runner and the kill switch: polling, rows for the store.

Quantities and prices stay :class:`~decimal.Decimal` from the adapter to the store (D22). Rows
carry the canonical client order id kestrel generated (the adapter may report a venue-shortened
form, see :func:`kestrel.execution.safety.client_order_id_matches`).
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

from kestrel.clock import Clock, ensure_utc
from kestrel.errors import AdapterError
from kestrel.execution.protocol import MarketAdapter, Order
from kestrel.logsetup import get_logger

log = get_logger(__name__)

TERMINAL_STATUSES = frozenset({"filled", "cancelled", "rejected", "expired"})


@dataclass
class PollOutcome:
    """Final broker state of a batch of orders after polling."""

    orders: list[Order]
    timed_out: list[str] = field(default_factory=list)
    """Client ids cancelled because they were still open at the deadline."""
    errors: list[str] = field(default_factory=list)
    """Adapter errors met while polling or cancelling (the last known state is kept)."""


def poll_orders(
    adapter: MarketAdapter,
    clock: Clock,
    orders: Sequence[Order],
    *,
    timeout_s: float,
    interval_s: float,
    on_error: Callable[[AdapterError], None] | None = None,
) -> PollOutcome:
    """Poll until every order is terminal or the timeout passes; then cancel and log the rest.

    Sleeps through ``clock`` (instant under ``SimClock``). An adapter error while polling keeps
    the order's last known state and is reported, never raised, so the caller can still record
    what it submitted.

    Args:
        adapter: The broker.
        clock: Time source.
        orders: Orders as returned by ``place_order``.
        timeout_s: Seconds from now before open orders are cancelled.
        interval_s: Seconds between polls.
        on_error: Called with each adapter error.

    Returns:
        The final state of each order, in the input order.
    """
    current: dict[str, Order] = {o.order_id: o for o in orders}
    outcome = PollOutcome(orders=[])
    deadline = clock.now() + timedelta(seconds=timeout_s)
    step = timedelta(seconds=max(interval_s, 0.001))

    def fail(exc: AdapterError, what: str, order: Order) -> None:
        outcome.errors.append(f"{what} {order.client_order_id}: {exc}")
        log.error(
            "order_poll_failed", what=what, client_order_id=order.client_order_id, error=str(exc)
        )
        if on_error is not None:
            on_error(exc)

    while True:
        pending = [o for o in current.values() if not o.terminal]
        if not pending:
            break
        if clock.now() >= deadline:
            for o in pending:
                try:
                    adapter.cancel_order(o.order_id)
                    current[o.order_id] = adapter.get_order(o.order_id)
                except AdapterError as exc:
                    fail(exc, "cancel", o)
                outcome.timed_out.append(o.client_order_id)
                log.warning(
                    "order_timeout_cancelled",
                    client_order_id=o.client_order_id,
                    status=current[o.order_id].status,
                    filled_qty=str(current[o.order_id].filled_qty),
                )
            break
        clock.sleep_until(min(deadline, clock.now() + step))
        for o in pending:
            try:
                current[o.order_id] = adapter.get_order(o.order_id)
            except AdapterError as exc:
                fail(exc, "poll", o)
    outcome.orders = [current[o.order_id] for o in orders]
    return outcome


def order_row(
    order: Order,
    *,
    client_order_id: str,
    reason: str,
    bar_ts: datetime | None,
    run_id: str | None = None,
) -> dict[str, Any]:
    """A row for the ``orders`` table (money as ``Decimal``)."""
    row: dict[str, Any] = {
        "client_order_id": client_order_id,
        "order_id": order.order_id,
        "symbol": order.symbol,
        "side": order.side,
        "qty": order.qty,
        "filled_qty": order.filled_qty,
        "avg_fill_price": order.avg_fill_price,
        "fee": order.fee,
        "status": order.status,
        "reason": reason,
        "submitted_at": ensure_utc(order.submitted_at).isoformat(),
        "updated_at": ensure_utc(order.updated_at).isoformat(),
    }
    if bar_ts is not None:
        row["bar_ts"] = ensure_utc(bar_ts).isoformat()
    if run_id is not None:
        row["run_id"] = run_id
    return row


def fill_row(
    order: Order,
    *,
    client_order_id: str,
    reason: str,
    already_filled: Decimal = Decimal(0),
    already_fee: Decimal = Decimal(0),
    bar_ts: datetime | None = None,
) -> dict[str, Any] | None:
    """A ``fills`` row for the quantity filled since ``already_filled``, or None.

    The price is the order's average fill price (the best a broker reports for the increment).
    """
    delta = order.filled_qty - already_filled
    if delta <= 0 or order.avg_fill_price is None:
        return None
    row: dict[str, Any] = {
        "client_order_id": client_order_id,
        "symbol": order.symbol,
        "side": order.side,
        "qty": delta,
        "price": order.avg_fill_price,
        "fee": max(order.fee - already_fee, Decimal(0)),
        "ts": ensure_utc(order.updated_at).isoformat(),
        "reason": reason,
    }
    if bar_ts is not None:
        row["bar_ts"] = ensure_utc(bar_ts).isoformat()
    return row


def is_terminal(status: str) -> bool:
    """Whether a stored status is terminal."""
    return status in TERMINAL_STATUSES
