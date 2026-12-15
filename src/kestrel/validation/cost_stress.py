"""Cost stress (I2): does the edge survive higher fees and slippage?

The full-period backtest is re-run with the fee rate and the whole slippage curve (base, impact
coefficient and cap) multiplied by ``validation.cost_stress_multiplier`` (2 by default).
"""

from __future__ import annotations

from kestrel.config import RunConfig
from kestrel.validation.schema import CostStress, CostStressFlag


def stressed_config(cfg: RunConfig, multiplier: float) -> RunConfig:
    """A copy of ``cfg`` with fees and slippage multiplied by ``multiplier``.

    Args:
        cfg: The run config.
        multiplier: Factor for ``fees.rate_bps``, ``slippage.base_bps``, ``slippage.impact_k`` and
            ``slippage.cap_bps``.

    Returns:
        A new config; ``cfg`` is not changed.
    """
    out = cfg.model_copy(deep=True)
    fees = out.backtest.fees
    slip = out.backtest.slippage
    out.backtest.fees = fees.model_copy(update={"rate_bps": fees.rate_bps * multiplier})
    out.backtest.slippage = slip.model_copy(
        update={
            "base_bps": slip.base_bps * multiplier,
            "impact_k": slip.impact_k * multiplier,
            "cap_bps": slip.cap_bps * multiplier,
        }
    )
    return out


def cost_stress_flag(base: float | None, stressed: float | None) -> CostStressFlag:
    """``fail`` when a positive Sharpe turns negative, ``caution`` when it falls below half.

    A strategy with no positive base Sharpe has no edge for costs to remove, so it is ``ok`` here
    (it fails elsewhere). A stressed run that could not run at all is ``caution``.

    Args:
        base: Annualised Sharpe at normal costs.
        stressed: Annualised Sharpe at stressed costs.

    Returns:
        ``ok``, ``caution`` or ``fail``.
    """
    if base is None or base <= 0:
        return "ok"
    if stressed is None:
        return "caution"
    if stressed < 0:
        return "fail"
    if stressed < base / 2:
        return "caution"
    return "ok"


def cost_stress(multiplier: float, base: float | None, stressed: float | None) -> CostStress:
    """The ``cost_stress`` section of the report."""
    return {
        "multiplier": float(multiplier),
        "sharpe_base": base,
        "sharpe_stressed": stressed,
        "flag": cost_stress_flag(base, stressed),
    }
