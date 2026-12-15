"""Reconcile local state with the broker. The broker is always right.

Quantities, prices, cash and equity stay :class:`~decimal.Decimal` here (D22); only the drift
fraction, a ratio for logging and the notify threshold, is a ``float``. Only universe symbols are
reconciled: a testnet account can hold assets the strategy never traded, and those are reported
as ``ignored`` instead of being adopted.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from kestrel.execution.money import to_float
from kestrel.execution.protocol import Balance, Position

CASH_TOLERANCE = Decimal(1)
"""Cash differences up to this amount (or 1e-6 of cash, whichever is larger) are not drift."""


@dataclass
class ReconcileResult:
    """What the broker says versus what we thought."""

    positions: dict[str, Decimal]
    avg_costs: dict[str, Decimal]
    market_values: dict[str, Decimal]
    cash: Decimal
    equity: Decimal
    drift_notional: Decimal
    diffs: list[dict[str, Any]] = field(default_factory=list)
    ignored: list[str] = field(default_factory=list)

    @property
    def drift_fraction(self) -> float:
        """Drift as a fraction of equity."""
        return to_float(self.drift_notional / self.equity) if self.equity > 0 else 0.0

    def price(self, symbol: str) -> Decimal | None:
        """The broker's mark price for a held symbol (market value / quantity), or None."""
        qty = self.positions.get(symbol)
        mv = self.market_values.get(symbol)
        if qty is None or mv is None or qty <= 0:
            return None
        return mv / qty

    def snapshot(self) -> list[dict[str, Any]]:
        """Positions snapshot rows for the state store, sorted by symbol."""
        return [
            {
                "symbol": s,
                "qty": q,
                "avg_cost": self.avg_costs.get(s, Decimal(0)),
                "market_value": self.market_values.get(s, Decimal(0)),
            }
            for s, q in sorted(self.positions.items())
        ]


class Reconciler:
    """Compare broker positions and balance to the last local book."""

    @staticmethod
    def reconcile(
        broker_positions: list[Position],
        broker_balance: Balance,
        local_positions: Mapping[str, Decimal],
        local_cash: Decimal | None,
        prices: Mapping[str, Decimal],
        *,
        universe: Collection[str] | None = None,
    ) -> ReconcileResult:
        """Return the broker's view plus the diff against the local book.

        Args:
            broker_positions: From ``adapter.get_positions()``.
            broker_balance: From ``adapter.get_balance()``.
            local_positions: Symbol -> quantity the store last recorded.
            local_cash: Cash the store last recorded, or None before the first snapshot.
            prices: Reference prices for symbols the broker no longer holds (to value a diff).
            universe: Symbols to reconcile; others are listed in ``ignored``. None means all.

        Returns:
            The reconciled book (the broker's numbers) and the diffs.
        """
        keep = set(universe) if universe is not None else None
        held = [p for p in broker_positions if p.qty > 0]
        ignored = sorted(p.symbol for p in held if keep is not None and p.symbol not in keep)
        held = [p for p in held if keep is None or p.symbol in keep]
        bp = {p.symbol: p.qty for p in held}
        costs = {p.symbol: p.avg_cost for p in held}
        values = {p.symbol: p.market_value for p in held}
        diffs: list[dict[str, Any]] = []
        drift = Decimal(0)
        for sym in sorted(set(bp) | {s for s, q in local_positions.items() if q > 0}):
            b = bp.get(sym, Decimal(0))
            local = local_positions.get(sym, Decimal(0))
            if b != local:
                price = values[sym] / b if b > 0 else prices.get(sym, Decimal(0))
                notional = abs(b - local) * price
                drift += notional
                diffs.append(
                    {
                        "symbol": sym,
                        "broker_qty": str(b),
                        "local_qty": str(local),
                        "notional": str(notional),
                    }
                )
        cash = broker_balance.cash
        if local_cash is not None:
            tolerance = max(CASH_TOLERANCE, abs(cash) * Decimal("1e-6"))
            gap = abs(cash - local_cash)
            if gap > tolerance:
                diffs.append(
                    {
                        "symbol": "CASH",
                        "broker_qty": str(cash),
                        "local_qty": str(local_cash),
                        "notional": str(gap),
                    }
                )
                drift += gap
        return ReconcileResult(
            positions=bp,
            avg_costs=costs,
            market_values=values,
            cash=cash,
            equity=broker_balance.equity,
            drift_notional=drift,
            diffs=diffs,
            ignored=ignored,
        )
