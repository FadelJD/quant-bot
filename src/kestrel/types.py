"""Shared value types used across layers (kept dependency-free so import boundaries stay clean)."""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Literal, TypedDict

Side = Literal["buy", "sell"]
OrderReason = Literal["signal", "rebalance", "risk_exit", "eod_flat"]


@dataclass(frozen=True)
class MarketMeta:
    """Per-symbol trading rules, frozen from the adapter's market metadata."""

    symbol: str
    min_notional: float = 10.0
    lot_step: float = 1e-6
    tick_size: float = 0.01
    taker_fee: float = 0.001

    def round_qty(self, qty: float) -> float:
        """Round a quantity down to the lot step (never up, never below zero)."""
        if self.lot_step <= 0:
            return max(qty, 0.0)
        # Relative nudge: at large quantities the float spacing exceeds an absolute 1e-9, so an
        # exact multiple such as 500.0 with lot 1e-5 would otherwise lose one lot.
        steps = math.floor(qty / self.lot_step * (1 + 1e-12) + 1e-9)
        return max(min(steps * self.lot_step, qty), 0.0)


@dataclass(frozen=True)
class OrderIntent:
    """An order the risk layer has approved but nothing has executed yet."""

    symbol: str
    side: Side
    qty: float
    est_price: float
    reason: OrderReason = "signal"

    @property
    def notional(self) -> float:
        """Estimated notional at the reference price."""
        return self.qty * self.est_price


def default_meta(symbol: str, market: str) -> MarketMeta:
    """Conservative default metadata when an adapter has not supplied any."""
    if market == "equities":
        return MarketMeta(
            symbol=symbol, min_notional=1.0, lot_step=1e-6, tick_size=0.01, taker_fee=0.0
        )
    return MarketMeta(
        symbol=symbol, min_notional=10.0, lot_step=1e-5, tick_size=0.01, taker_fee=0.001
    )


# --------------------------------------------------------------------------- market_meta.json

MARKET_META_SCHEMA_VERSION = 1
"""Version of the ``market_meta.json`` format below. Bump only between waves."""


class MarketMetaEntry(TypedDict):
    """One symbol in ``market_meta.json``; the fields mirror :class:`MarketMeta`."""

    market: Literal["crypto", "equities"]
    min_notional: float
    lot_step: float
    tick_size: float
    taker_fee: float


class MarketMetaFile(TypedDict):
    """``market_meta.json``: per-symbol trading rules frozen next to the fixtures.

    Written by the fixture scripts (02a), read by the backtester's ``load_market_meta`` (02c).
    Symbols use the market's own format (``BASE/QUOTE`` for crypto, a ticker for equities), so one
    file can hold both markets. Example: ``kestrel/_templates/examples/market_meta_example.json``.
    """

    schema_version: int
    as_of: str
    """ISO date the rules were captured, e.g. ``2026-12-10``."""
    source: str
    """Where the rules came from, e.g. ``synthetic`` or ``ccxt:binance``."""
    symbols: dict[str, MarketMetaEntry]


def market_meta_from_entry(symbol: str, entry: MarketMetaEntry) -> MarketMeta:
    """Build a :class:`MarketMeta` from one ``market_meta.json`` entry.

    Args:
        symbol: The symbol the entry belongs to.
        entry: The entry.

    Returns:
        The frozen metadata.
    """
    return MarketMeta(
        symbol=symbol,
        min_notional=float(entry["min_notional"]),
        lot_step=float(entry["lot_step"]),
        tick_size=float(entry["tick_size"]),
        taker_fee=float(entry["taker_fee"]),
    )
