"""``sma_cross``: long when SMA(fast) > SMA(slow), flat otherwise. Equal weight across longs."""

from __future__ import annotations

import math
from typing import Any

from pydantic import Field, model_validator

from kestrel.features import feature_name
from kestrel.strategies.base import BarContext, Strategy, StrategyParams, register_strategy


class SmaCrossParams(StrategyParams):
    """Parameters for :class:`SmaCross`."""

    fast: int = Field(default=20, ge=2, le=200, description="Fast SMA window in bars")
    slow: int = Field(
        default=50, ge=3, le=400, description="Slow SMA window in bars; must exceed fast"
    )
    max_positions: int = Field(
        default=20,
        ge=1,
        le=200,
        description="Cap on simultaneous longs; the widest fast-over-slow spreads are kept",
    )

    @model_validator(mode="after")
    def _fast_lt_slow(self) -> SmaCrossParams:
        if self.fast >= self.slow:
            raise ValueError(f"fast ({self.fast}) must be less than slow ({self.slow})")
        return self


@register_strategy
class SmaCross(Strategy):
    """Simplest possible end-to-end check: a per-symbol moving-average crossover.

    At each bar, a symbol is long when ``sma_fast > sma_slow`` on that bar; equality (a tie) or a
    NaN in either average gives no position. When more than ``max_positions`` symbols are long,
    the ones with the largest relative spread ``(sma_fast - sma_slow) / |sma_slow|`` are kept
    (ties broken by symbol). The longs share equal weight ``1 / n_longs``; the risk layer applies
    its own caps. Stateless.
    """

    name = "sma_cross"
    Params = SmaCrossParams
    description = (
        "Long when SMA(fast) > SMA(slow), flat otherwise; equal weight across longs, "
        "at most max_positions."
    )
    params: SmaCrossParams

    @property
    def requires(self) -> list[str]:
        """Fast and slow SMAs."""
        return [feature_name("sma", (self.params.fast,)), feature_name("sma", (self.params.slow,))]

    def warmup_bars(self) -> int:
        """One extra bar so the first decision has a prior state."""
        return 1

    def on_bar(self, ctx: BarContext) -> dict[str, float]:
        """Equal weight across symbols whose fast SMA is strictly above the slow SMA."""
        fast, slow = self.requires
        spreads: dict[str, float] = {}
        for sym in sorted(ctx.features):
            row = ctx.last(sym)
            f, s = float(row[fast]), float(row[slow])
            if f == f and s == s and f > s:
                spreads[sym] = (f - s) / abs(s) if s != 0 else math.inf
        longs = sorted(spreads, key=lambda sym: (-spreads[sym], sym))[: self.params.max_positions]
        if not longs:
            return {}
        w = 1.0 / len(longs)
        return dict.fromkeys(sorted(longs), w)

    def state(self) -> dict[str, Any]:
        """Stateless."""
        return {}
