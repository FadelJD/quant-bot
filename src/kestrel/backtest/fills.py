"""Fill, fee and slippage models.

For an order of ``qty`` at reference price ``p`` (the fill bar's open, or its close under the
``this_close`` diagnostic) on a *basis bar* with volume ``V`` (base units) and dollar volume ``DV``:

- Participation cap: at most ``max_participation * V`` fills; the remainder is cancelled, never
  carried to the next bar.
- Lot rounding: the filled quantity is rounded **down** to ``MarketMeta.lot_step``.
- Minimum notional: a fill below ``MarketMeta.min_notional`` (at ``p``) is dropped entirely.
- Slippage fraction: ``s = min(cap_bps / 1e4, base_bps / 1e4 + impact_k * qty * p / DV)``.
- Fill price: ``p * (1 + s)`` for a buy, ``p * (1 - s)`` for a sell.
- Fee: ``qty * fill_price * rate_bps / 1e4``; slippage cost: ``qty * p * s``.

The basis bar is chosen by ``backtest.participation_basis`` (D19, decision B09): ``prev_bar``
(default) uses the symbol's previous bar, which is fully known when the order is sent at the open,
so the fill uses nothing from the future; ``fill_bar`` uses the fill bar itself (a mild lookahead,
kept for comparison). A basis bar with no volume fills nothing (the conservative choice).
"""

from __future__ import annotations

import math
from dataclasses import dataclass

from kestrel.config import FeeConfig, SlippageConfig
from kestrel.types import MarketMeta, OrderIntent

CANCEL_NO_VOLUME = "no_volume"
"""Nothing filled: the basis bar has zero or unknown volume."""
CANCEL_BELOW_LOT = "below_lot_step"
"""Nothing filled: the quantity rounds down to zero lots."""
CANCEL_BELOW_MIN_NOTIONAL = "below_min_notional"
"""Nothing filled: the rounded quantity is below the symbol's minimum notional."""
PARTIAL_PARTICIPATION = "participation_cap"
"""Part filled: the order exceeded ``max_participation`` of the basis bar's volume."""


@dataclass(frozen=True)
class FillResult:
    """Outcome of applying the fill model to one order on one bar."""

    qty: float
    price: float
    fee: float
    slippage_cost: float
    cancelled_qty: float
    reason: str = ""

    @property
    def filled(self) -> bool:
        """Whether any quantity filled."""
        return self.qty > 0


@dataclass(frozen=True)
class FillModel:
    """Deterministic fill model parameterised by fee and slippage config."""

    fees: FeeConfig
    slippage: SlippageConfig
    max_participation: float = 0.05

    @property
    def fee_rate(self) -> float:
        """Fee as a fraction of notional."""
        return self.fees.rate_bps / 1e4

    def slippage_fraction(self, notional: float, bar_dollar_volume: float) -> float:
        """Slippage as a fraction of price.

        Args:
            notional: Order notional at the reference price.
            bar_dollar_volume: Dollar volume of the basis bar.

        Returns:
            ``min(cap, base + impact_k * notional / bar_dollar_volume)``; the cap when the dollar
            volume is zero, negative or unknown.
        """
        base = self.slippage.base_bps / 1e4
        cap = self.slippage.cap_bps / 1e4
        if not bar_dollar_volume > 0 or not math.isfinite(bar_dollar_volume):
            return cap
        impact = self.slippage.impact_k * (notional / bar_dollar_volume)
        return min(cap, base + impact)

    def fill(
        self,
        order: OrderIntent,
        *,
        ref_price: float,
        bar_volume: float,
        meta: MarketMeta,
        bar_dollar_volume: float | None = None,
        full_exit: bool = False,
    ) -> FillResult:
        """Fill one order against one bar.

        Args:
            order: The approved order.
            ref_price: Reference price (the fill bar's open under ``next_open``).
            bar_volume: Volume of the basis bar in base units (the previous bar by default).
            meta: Lot and minimum-notional rules for the symbol.
            bar_dollar_volume: Dollar volume of the basis bar; ``ref_price * bar_volume`` if
                omitted.
            full_exit: The order sells the whole position. When the participation cap does not
                bind, the exact quantity fills without lot rounding: a position is a sum of
                lot-rounded fills, so rounding it again would only strand float dust below one
                lot that could never be sold.

        Returns:
            A :class:`FillResult`. ``qty`` is 0 when nothing fills; ``cancelled_qty`` is the part
            of the order that did not fill and ``reason`` says why.
        """
        if not bar_volume > 0 or not math.isfinite(bar_volume) or not ref_price > 0:
            return FillResult(0.0, ref_price, 0.0, 0.0, order.qty, CANCEL_NO_VOLUME)
        max_qty = self.max_participation * bar_volume
        capped = order.qty > max_qty
        exact = full_exit and order.side == "sell" and not capped
        qty = order.qty if exact else meta.round_qty(min(order.qty, max_qty))
        if qty <= 0:
            return FillResult(0.0, ref_price, 0.0, 0.0, order.qty, CANCEL_BELOW_LOT)
        if qty * ref_price < meta.min_notional:
            return FillResult(0.0, ref_price, 0.0, 0.0, order.qty, CANCEL_BELOW_MIN_NOTIONAL)
        dollar_volume = ref_price * bar_volume if bar_dollar_volume is None else bar_dollar_volume
        slip = self.slippage_fraction(qty * ref_price, dollar_volume)
        price = ref_price * (1 + slip) if order.side == "buy" else ref_price * (1 - slip)
        fee = qty * price * self.fee_rate
        slippage_cost = qty * ref_price * slip
        cancelled = max(order.qty - qty, 0.0)
        reason = PARTIAL_PARTICIPATION if capped else ""
        return FillResult(qty, price, fee, slippage_cost, cancelled, reason)
