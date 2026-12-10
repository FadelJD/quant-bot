"""``boll_revert``: buy below the lower Bollinger band with low RSI.

Exit at the mid band or after N bars.
"""

from __future__ import annotations

import math
from typing import Any

from pydantic import Field, model_validator

from kestrel.errors import ConfigError
from kestrel.features import feature_name
from kestrel.strategies.base import BarContext, Strategy, StrategyParams, register_strategy


class BollRevertParams(StrategyParams):
    """Parameters for :class:`BollRevert`."""

    window: int = Field(default=20, ge=5, le=200, description="Bollinger window in bars")
    k: float = Field(
        default=2.0, gt=0, le=5, description="Band width in population standard deviations"
    )
    rsi_window: int = Field(default=14, ge=2, le=100, description="Wilder RSI window in bars")
    rsi_entry: float = Field(
        default=30.0, gt=0, lt=100, description="Enter only when RSI is below this"
    )
    max_hold_bars: int = Field(
        default=10,
        ge=1,
        le=200,
        description="Time exit: flat once this many bars have closed after the entry bar",
    )
    max_positions: int = Field(default=5, ge=1, le=50, description="Cap on simultaneous positions")
    weight_per_position: float = Field(
        default=0.2,
        gt=0,
        le=1,
        description="Target weight per position; weight_per_position * max_positions <= 1",
    )
    disable_in_high_vol: bool = Field(
        default=True,
        description="Skip entries when the volatility regime is high (tercile 2) or unknown",
    )
    vol_regime_window: int = Field(
        default=20, ge=5, le=200, description="Volatility window of the regime filter in bars"
    )
    vol_regime_lookback: int = Field(
        default=250,
        ge=20,
        le=1000,
        description="Trailing bars the volatility tercile is ranked over",
    )

    @model_validator(mode="after")
    def _fits_in_equity(self) -> BollRevertParams:
        total = self.weight_per_position * self.max_positions
        if total > 1.0 + 1e-9:
            raise ValueError(
                f"weight_per_position ({self.weight_per_position}) * max_positions "
                f"({self.max_positions}) = {total:g} exceeds 1"
            )
        return self


@register_strategy
class BollRevert(Strategy):
    """Mean reversion with a time-based exit and a volatility-regime filter.

    Each bar, in this order:

    1. **Exits.** Every held symbol's bar counter goes up by one. It exits (no target) when its
       close is at or above the mid band, when the counter reaches ``max_hold_bars``, or when the
       symbol has no bar this time. The entry bar is not a held bar: its counter is 0, so with
       ``max_hold_bars = N`` the target is set on the entry bar and the ``N - 1`` bars after it,
       and the symbol is flat on the ``N``-th bar after entry.
    2. **Entries.** A symbol not held, and not exited on this bar, is a candidate when its close is
       below the lower band and its RSI is below ``rsi_entry`` (all inputs non-NaN). With
       ``disable_in_high_vol``, a candidate whose volatility regime is high (2) or unknown (NaN) is
       skipped. Free slots (``max_positions`` minus held) go to the lowest RSI first, ties by
       symbol. An exit and a fresh entry signal on the same bar resolve to flat.

    Every held symbol targets ``weight_per_position``. The bar counters are the whole state and
    round-trip through JSON.
    """

    name = "boll_revert"
    Params = BollRevertParams
    description = (
        "Enter long when close < lower band and RSI < threshold; "
        "exit at the mid band or after N bars. "
        "Entries are disabled in the high-volatility regime."
    )
    params: BollRevertParams
    _held: dict[str, int]

    def __init__(
        self, params: BollRevertParams, *, timeframe: str = "1d", universe: str = ""
    ) -> None:
        """Create the strategy with an empty holding book."""
        super().__init__(params, timeframe=timeframe, universe=universe)
        self._held = {}

    def _names(self) -> tuple[str, str, str]:
        p = self.params
        return (
            feature_name("boll", (p.window, p.k)),
            feature_name("rsi", (p.rsi_window,)),
            feature_name("vol_regime", (p.vol_regime_window, p.vol_regime_lookback)),
        )

    @property
    def requires(self) -> list[str]:
        """Bollinger bands, RSI, and (when the filter is on) the volatility regime flag."""
        boll, rsi, regime = self._names()
        return [boll, rsi, regime] if self.params.disable_in_high_vol else [boll, rsi]

    def on_bar(self, ctx: BarContext) -> dict[str, float]:
        """Manage exits first, then entries, within the position cap."""
        boll, rsi_col, regime_col = self._names()
        lower_col, mid_col = f"{boll}_lower", f"{boll}_mid"
        p = self.params
        targets: dict[str, float] = {}
        exited: set[str] = set()
        for sym in sorted(self._held):
            if sym not in ctx.features:
                del self._held[sym]
                exited.add(sym)
                continue
            row = ctx.last(sym)
            self._held[sym] += 1
            close, mid = float(row["close"]), float(row[mid_col])
            if (mid == mid and close >= mid) or self._held[sym] >= p.max_hold_bars:
                del self._held[sym]
                exited.add(sym)
            else:
                targets[sym] = p.weight_per_position
        candidates: list[tuple[float, str]] = []
        for sym in sorted(ctx.features):
            if sym in self._held or sym in exited:
                continue
            row = ctx.last(sym)
            close, lower, rsi = float(row["close"]), float(row[lower_col]), float(row[rsi_col])
            if not (math.isfinite(close) and math.isfinite(lower) and math.isfinite(rsi)):
                continue
            if p.disable_in_high_vol:
                regime = float(row[regime_col]) if regime_col in row.index else math.nan
                if not math.isfinite(regime) or regime >= 2.0:
                    continue
            if close < lower and rsi < p.rsi_entry:
                candidates.append((rsi, sym))
        free = p.max_positions - len(self._held)
        for _, sym in sorted(candidates)[: max(free, 0)]:
            self._held[sym] = 0
            targets[sym] = p.weight_per_position
        return targets

    def state(self) -> dict[str, Any]:
        """Holding book: symbol -> bars held since the entry bar (0 on the entry bar)."""
        return {"held": dict(sorted(self._held.items()))}

    def load_state(self, s: dict[str, Any]) -> None:
        """Restore the holding book.

        Raises:
            ConfigError: The saved book is malformed (non-integer or negative counters).
        """
        raw = s.get("held", {})
        if not isinstance(raw, dict):
            raise ConfigError("boll_revert state: 'held' must be an object")
        held: dict[str, int] = {}
        for sym, bars in raw.items():
            if isinstance(bars, bool) or not isinstance(bars, int) or bars < 0:
                raise ConfigError(f"boll_revert state: bad counter for {sym!r}: {bars!r}")
            held[str(sym)] = bars
        self._held = held
