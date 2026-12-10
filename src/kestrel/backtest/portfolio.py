"""Portfolio accounting: cash, positions, realised and unrealised PnL, equity curve, trade log.

Accounting invariants, checked when ``strict`` is on (the backtest default; each check is a few
float operations, so it stays on):

- ``cash + sum(qty * close) == equity`` to a relative 1e-9 at every mark.
- ``cash == initial_cash - gross_buys + gross_sells - fees_paid`` to a relative 1e-9 of the money
  that has moved (each side is accumulated separately, so a fill applied wrongly shows up here).
- No negative quantity; a sell never exceeds the position.
- No negative cash beyond 1e-6.
- ``fees_paid`` and ``slippage_paid`` equal the sums over the trade log (:meth:`Portfolio.verify`).

A failed check raises :class:`AccountingError` naming the bar and the numbers.

Round trips (D03) are FIFO matches of buy lots to sells per symbol; see
:func:`kestrel.reporting.metrics.match_round_trips`.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime

import numpy as np
import pandas as pd

from kestrel.errors import KestrelError
from kestrel.reporting.metrics import match_round_trips
from kestrel.strategies.base import PositionView
from kestrel.types import OrderReason, Side

REL_TOL = 1e-9
"""Relative tolerance of the equity and cash identities."""
CASH_FLOOR = -1e-6
"""Cash may dip below zero by float noise only."""
QTY_EPS = 1e-12
"""A position at or below this quantity is flat."""

TRADE_COLUMNS: tuple[str, ...] = (
    "ts_signal",
    "ts_fill",
    "symbol",
    "side",
    "qty",
    "price",
    "fee",
    "slippage_cost",
    "reason",
    "realised_pnl",
)
"""Trade log columns, in order (spec section 9 plus the average-cost ``realised_pnl``)."""

CURVE_COLUMNS: tuple[str, ...] = ("equity", "cash", "exposure", "drawdown", "n_positions")
"""Equity curve columns, in order; the index is the bar timestamp ``ts``."""


class AccountingError(KestrelError):
    """A strict accounting invariant failed: the backtest's numbers cannot be trusted."""

    exit_code = 1


@dataclass
class PositionState:
    """Mutable position: quantity and average cost."""

    qty: float = 0.0
    avg_cost: float = 0.0


@dataclass(frozen=True)
class Trade:
    """One fill recorded in the trade log."""

    ts_signal: datetime
    ts_fill: datetime
    symbol: str
    side: Side
    qty: float
    price: float
    fee: float
    slippage_cost: float
    reason: OrderReason
    realised_pnl: float = 0.0


def _close_enough(a: float, b: float, scale: float) -> bool:
    return abs(a - b) <= REL_TOL * max(1.0, abs(scale))


@dataclass
class Portfolio:
    """Cash plus long-only positions, with an equity curve and a trade log."""

    initial_cash: float
    strict: bool = False
    cash: float = field(init=False)
    positions: dict[str, PositionState] = field(default_factory=dict)
    trades: list[Trade] = field(default_factory=list)
    realised_pnl: float = 0.0
    fees_paid: float = 0.0
    slippage_paid: float = 0.0
    gross_buys: float = 0.0
    gross_sells: float = 0.0
    _curve_ts: list[datetime] = field(default_factory=list)
    _curve_rows: list[tuple[float, float, float, float, int]] = field(default_factory=list)
    _peak: float = field(init=False)

    def __post_init__(self) -> None:
        """Start with all cash."""
        self.cash = float(self.initial_cash)
        self._peak = float(self.initial_cash)

    # ------------------------------------------------------------------ fills

    def apply_fill(
        self,
        *,
        ts_signal: datetime,
        ts_fill: datetime,
        symbol: str,
        side: Side,
        qty: float,
        price: float,
        fee: float,
        slippage_cost: float,
        reason: OrderReason,
    ) -> Trade:
        """Apply a fill to cash and positions and append it to the trade log.

        A sell larger than the position is clamped to the position (no shorting in v1); under
        ``strict`` it raises instead, because the caller should never send one.

        Returns:
            The recorded :class:`Trade`.

        Raises:
            AccountingError: Under ``strict``, on an oversized sell, a non-positive quantity or
                price, or cash below the floor after the fill.
        """
        if self.strict and (not qty > 0 or not price > 0 or fee < 0):
            raise AccountingError(
                f"invalid fill {side} {qty} {symbol} @ {price} fee {fee} at {ts_fill}"
            )
        pos = self.positions.setdefault(symbol, PositionState())
        realised = 0.0
        if side == "buy":
            notional = qty * price
            new_qty = pos.qty + qty
            pos.avg_cost = (pos.qty * pos.avg_cost + notional) / new_qty if new_qty > 0 else 0.0
            pos.qty = new_qty
            self.cash -= notional + fee
            self.gross_buys += notional
        else:
            if self.strict and qty > pos.qty * (1 + REL_TOL) + QTY_EPS:
                raise AccountingError(
                    f"sell of {qty} {symbol} exceeds the position {pos.qty} at {ts_fill}"
                )
            qty = min(qty, pos.qty)
            notional = qty * price
            realised = qty * (price - pos.avg_cost) - fee
            pos.qty -= qty
            if pos.qty <= QTY_EPS:
                pos.qty = 0.0
                pos.avg_cost = 0.0
            self.cash += notional - fee
            self.gross_sells += notional
            self.realised_pnl += realised
        self.fees_paid += fee
        self.slippage_paid += slippage_cost
        if self.strict and self.cash < CASH_FLOOR:
            raise AccountingError(f"cash {self.cash:.6f} below zero after {side} {symbol}")
        trade = Trade(
            ts_signal, ts_fill, symbol, side, qty, price, fee, slippage_cost, reason, realised
        )
        self.trades.append(trade)
        return trade

    # ------------------------------------------------------------------ valuation

    def held(self) -> list[str]:
        """Symbols with an open position, sorted."""
        return sorted(s for s, p in self.positions.items() if p.qty > 0)

    def market_value(self, prices: Mapping[str, float]) -> float:
        """Sum of position values at ``prices`` (average cost for a symbol with no price)."""
        return math.fsum(
            self.positions[s].qty * prices.get(s, self.positions[s].avg_cost) for s in self.held()
        )

    def equity(self, prices: Mapping[str, float]) -> float:
        """Cash plus market value."""
        return self.cash + self.market_value(prices)

    def views(self, prices: Mapping[str, float]) -> dict[str, PositionView]:
        """Read-only position views for the strategy context, in sorted symbol order."""
        out: dict[str, PositionView] = {}
        for s in self.held():
            p = self.positions[s]
            out[s] = PositionView(s, p.qty, p.avg_cost, p.qty * prices.get(s, p.avg_cost))
        return out

    def qtys(self) -> dict[str, float]:
        """Symbol -> quantity for open positions, in sorted symbol order."""
        return {s: self.positions[s].qty for s in self.held()}

    def mark(self, ts: datetime, prices: Mapping[str, float]) -> float:
        """Value the book at ``prices``, append a point to the equity curve, return equity.

        Args:
            ts: Bar timestamp (the equity is marked at this bar's close).
            prices: Latest close per symbol; every held symbol should be present.

        Returns:
            Equity.

        Raises:
            AccountingError: Under ``strict``, when an invariant in the module docstring fails.
        """
        held = self.held()
        values = [self.positions[s].qty * prices.get(s, self.positions[s].avg_cost) for s in held]
        mv = math.fsum(values)
        eq = self.cash + mv
        if self.strict:
            self._check(ts, held, values, mv, eq, prices)
        self._peak = max(self._peak, eq)
        dd = eq / self._peak - 1.0 if self._peak > 0 else 0.0
        exposure = mv / eq if eq > 0 else 0.0
        self._curve_ts.append(ts)
        self._curve_rows.append((eq, self.cash, exposure, dd, len(held)))
        return eq

    def _check(
        self,
        ts: datetime,
        held: list[str],
        values: list[float],
        mv: float,
        eq: float,
        prices: Mapping[str, float],
    ) -> None:
        for s, p in self.positions.items():
            if p.qty < -QTY_EPS:
                raise AccountingError(f"negative quantity {p.qty} for {s} at {ts}")
        missing = [s for s in held if s not in prices]
        if missing:
            raise AccountingError(f"no price to mark {missing} at {ts}")
        if self.cash < CASH_FLOOR:
            raise AccountingError(f"cash {self.cash:.6f} below zero at {ts}")
        recomputed = self.cash + sum(
            self.positions[s].qty * prices[s] for s in sorted(held, reverse=True)
        )
        if not _close_enough(eq, recomputed, eq):
            raise AccountingError(
                f"equity identity broken at {ts}: equity {eq!r} != cash + sum(qty * close) "
                f"{recomputed!r}"
            )
        flows = self.initial_cash - self.gross_buys + self.gross_sells - self.fees_paid
        moved = self.initial_cash + self.gross_buys + self.gross_sells
        if not _close_enough(self.cash, flows, moved):
            raise AccountingError(
                f"cash {self.cash!r} != initial - buys + sells - fees {flows!r} at {ts}"
            )
        if any(not math.isfinite(v) for v in values) or not math.isfinite(mv):
            raise AccountingError(f"non-finite position value at {ts}")

    def verify(self) -> None:
        """Check that the fee and slippage totals equal the sums over the trade log.

        Raises:
            AccountingError: When they differ by more than a relative 1e-9.
        """
        fees = math.fsum(t.fee for t in self.trades)
        slips = math.fsum(t.slippage_cost for t in self.trades)
        if not _close_enough(self.fees_paid, fees, fees):
            raise AccountingError(f"fees_paid {self.fees_paid!r} != trade-log sum {fees!r}")
        if not _close_enough(self.slippage_paid, slips, slips):
            raise AccountingError(
                f"slippage_paid {self.slippage_paid!r} != trade-log sum {slips!r}"
            )

    # ------------------------------------------------------------------ frames

    def equity_curve(self) -> pd.DataFrame:
        """Equity curve indexed by bar timestamp (equity is marked at that bar's close)."""
        rows = np.array(self._curve_rows, dtype=float).reshape(-1, len(CURVE_COLUMNS))
        frame = pd.DataFrame(
            {
                "equity": rows[:, 0],
                "cash": rows[:, 1],
                "exposure": rows[:, 2],
                "drawdown": rows[:, 3],
                "n_positions": rows[:, 4].astype(np.int64),
            },
            index=pd.DatetimeIndex(self._curve_ts, name="ts"),
        )
        return normalise_curve(frame)

    def trade_log(self) -> pd.DataFrame:
        """Trade log as a DataFrame with the canonical column order and dtypes."""
        frame = pd.DataFrame(
            {c: [getattr(t, c) for t in self.trades] for c in TRADE_COLUMNS},
            columns=list(TRADE_COLUMNS),
        )
        return normalise_trades(frame)

    def round_trips(self, calendar: pd.DatetimeIndex | None = None) -> pd.DataFrame:
        """FIFO round trips of this portfolio's trade log; see :func:`match_round_trips`."""
        return match_round_trips(self.trade_log(), calendar)


# --------------------------------------------------------------------------- dtypes


def _utc(values: object) -> pd.DatetimeIndex:
    idx = pd.DatetimeIndex(pd.to_datetime(values, utc=True))  # type: ignore[call-overload]
    return idx.as_unit("ns")


def normalise_curve(frame: pd.DataFrame) -> pd.DataFrame:
    """Give an equity curve the canonical columns, dtypes and a UTC ``ts`` index."""
    out = frame.reindex(columns=list(CURVE_COLUMNS))
    for col in ("equity", "cash", "exposure", "drawdown"):
        out[col] = out[col].astype("float64")
    out["n_positions"] = out["n_positions"].fillna(0).astype("int64")
    out.index = _utc(out.index)
    out.index.name = "ts"
    return out


def normalise_trades(frame: pd.DataFrame) -> pd.DataFrame:
    """Give a trade log the canonical columns and dtypes (the same before and after a save)."""
    out = frame.reindex(columns=list(TRADE_COLUMNS))
    for col in ("ts_signal", "ts_fill"):
        out[col] = _utc(out[col])
    for col in ("symbol", "side", "reason"):
        out[col] = out[col].astype(str)
    for col in ("qty", "price", "fee", "slippage_cost", "realised_pnl"):
        out[col] = out[col].astype("float64")
    return out.reset_index(drop=True)
