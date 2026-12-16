"""Starter strategy: copy this file, rename the class and ``name``, then edit ``on_bar``.

Save the copy as ``src/kestrel/strategies/<name>.py`` and add ``<name>`` to the import line in
``src/kestrel/strategies/__init__.py`` so it registers. Then select it in a config with
``strategy: {name: <name>, params: {...}}`` and check it with ``kestrel strategies schema <name>``.
"""

from __future__ import annotations

from pydantic import Field

from kestrel.strategies.base import BarContext, Strategy, StrategyParams, register_strategy


class MomentumParams(StrategyParams):
    """Every field needs a description and a range: the CLI prints them and validates YAML."""

    window: int = Field(default=20, ge=2, le=400, description="Return lookback in bars")
    max_positions: int = Field(default=5, ge=1, le=50, description="Cap on simultaneous longs")


@register_strategy  # registers under `name`; a duplicate name is an error
class Momentum(Strategy):
    """Long the symbols with a positive ``window``-bar return, strongest first, equal weight."""

    name = "template_momentum"  # unique name used in configs
    Params = MomentumParams
    description = "Long positive momentum, equal weight, at most max_positions names."
    params: MomentumParams

    @property
    def requires(self) -> list[str]:
        """Registry features (`kestrel features list`); a typo fails when the strategy is built."""
        return [f"ret_{self.params.window}"]

    def on_bar(self, ctx: BarContext) -> dict[str, float]:
        """Target weights in [0, 1], summing to at most 1. Deterministic: no clock, no I/O."""
        col = self.requires[0]
        scores = {s: float(ctx.last(s)[col]) for s in sorted(ctx.features)}  # rows end at ctx.ts
        longs = [s for s, r in scores.items() if r == r and r > 0]  # `r == r` drops NaN
        longs = sorted(longs, key=lambda s: (-scores[s], s))[: self.params.max_positions]
        return {s: 1.0 / len(longs) for s in longs}  # omitted symbols mean weight 0
