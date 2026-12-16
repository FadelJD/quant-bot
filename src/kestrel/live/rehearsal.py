"""Rehearsal helpers (I5): compare the runner's book, the state store and the mock broker.

:meth:`kestrel.live.runner.LiveRunner.rehearse` runs the loop on ``SimClock`` + ``MockAdapter``
and uses these to prove, at the end, that nothing drifted: every position the broker holds is
the one the runner and the store think it holds, and every stored order matches the broker's
record of it (same client id, same status, same filled quantity).
"""

from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal

from kestrel.errors import AdapterError
from kestrel.execution.protocol import MarketAdapter
from kestrel.execution.safety import client_order_id_matches
from kestrel.live.state import StateStore


def positions_problems(
    broker: Mapping[str, Decimal], other: Mapping[str, Decimal], label: str
) -> list[str]:
    """Symbols whose quantity differs between the broker and ``other``."""
    out = []
    for sym in sorted(set(broker) | set(other)):
        b, o = broker.get(sym, Decimal(0)), other.get(sym, Decimal(0))
        if b != o:
            out.append(f"{sym}: broker {b} != {label} {o}")
    return out


def orders_problems(
    store: StateStore, run_id: str, adapter: MarketAdapter
) -> tuple[int, list[str]]:
    """Every stored order of the run against the broker's record of it.

    Returns:
        ``(number of stored orders, problems)``.
    """
    rows = store.orders(run_id)
    problems: list[str] = []
    for row in rows:
        cid, oid = str(row["client_order_id"]), row.get("order_id")
        if not oid:
            problems.append(f"order {cid}: stored without a broker order id ({row['status']})")
            continue
        try:
            broker = adapter.get_order(str(oid))
        except AdapterError as exc:
            problems.append(f"order {cid}: broker lookup failed: {exc}")
            continue
        if not client_order_id_matches(cid, broker.client_order_id):
            problems.append(f"order {cid}: broker has client id {broker.client_order_id}")
        if broker.status != row["status"]:
            problems.append(f"order {cid}: stored status {row['status']} != broker {broker.status}")
        if broker.filled_qty != row["filled_qty"]:
            problems.append(
                f"order {cid}: stored filled {row['filled_qty']} != broker {broker.filled_qty}"
            )
    return len(rows), problems
