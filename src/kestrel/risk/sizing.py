"""Position sizing: fixed fraction or volatility targeting. Pure functions over weights.

Both methods are long-only: they take positive target weights (the pipeline clamps negatives
first) and never return a weight below zero.
"""

from __future__ import annotations

import math
from collections.abc import Mapping

_EPS = 1e-12


def scale_to_gross(weights: Mapping[str, float], max_gross: float) -> dict[str, float]:
    """Scale every weight down pro rata so their sum is at most ``max_gross``.

    Args:
        weights: Non-negative weights.
        max_gross: Gross exposure cap.

    Returns:
        The weights, unchanged when their sum is already within the cap.
    """
    out = dict(weights)
    total = sum(out.values())
    if total > max_gross + _EPS and total > 0:
        scale = max_gross / total
        out = {s: w * scale for s, w in out.items()}
    return out


def size_fixed_fraction(targets: Mapping[str, float], max_gross: float) -> dict[str, float]:
    """Use positive weights as given, scaled down pro rata if their sum exceeds ``max_gross``.

    Args:
        targets: Strategy target weights; zero and negative weights are left out.
        max_gross: Gross exposure cap.

    Returns:
        Sized weights.
    """
    return scale_to_gross({s: w for s, w in targets.items() if w > 0}, max_gross)


def vol_target_weights(
    targets: Mapping[str, float],
    vols: Mapping[str, float],
    *,
    target_vol: float,
    max_weight: float,
) -> dict[str, float]:
    """Per-symbol volatility-target weights before the gross cap.

    ``w_i = (target_vol / n) / vol_i`` over the ``n`` symbols with a positive target, capped at
    ``max_weight``. A symbol whose volatility is unknown (missing or NaN), zero or negative keeps
    its raw weight, capped. An infinite volatility sizes to zero.

    This ignores correlation between symbols (a v1 simplification): the portfolio's realised
    volatility is ``target_vol`` only when the symbols are uncorrelated, and higher otherwise.

    Args:
        targets: Strategy target weights (only membership matters for symbols with a known vol).
        vols: Annualised realised volatility per symbol (``vol_<risk.vol_lookback>``, 20 bars).
        target_vol: Annualised portfolio volatility target.
        max_weight: Per-symbol cap.

    Returns:
        Weights per active symbol.
    """
    active = {s: w for s, w in targets.items() if w > 0}
    n = len(active)
    out: dict[str, float] = {}
    for s, raw in active.items():
        v = vols.get(s)
        unknown = v is None or math.isnan(v) or v <= 0
        w = raw if unknown or v is None else (target_vol / n) / v
        out[s] = min(w, max_weight)
    return out


def size_vol_target(
    targets: Mapping[str, float],
    vols: Mapping[str, float],
    *,
    target_vol: float,
    max_weight: float,
    max_gross: float,
) -> dict[str, float]:
    """Scale each position so its volatility contribution matches an equal share of ``target_vol``.

    ``w_i = (target_vol / n) / vol_i`` capped at ``max_weight``, then the gross is capped at
    ``max_gross`` pro rata. Symbols with unknown or zero volatility get the raw weight capped.
    Correlation is ignored (v1 simplification, see :func:`vol_target_weights`).

    Args:
        targets: Strategy target weights (used for membership and the unknown-vol fallback).
        vols: Annualised realised volatility per symbol.
        target_vol: Annualised portfolio volatility target.
        max_weight: Per-symbol cap.
        max_gross: Gross exposure cap.

    Returns:
        Sized weights.
    """
    weights = vol_target_weights(targets, vols, target_vol=target_vol, max_weight=max_weight)
    return scale_to_gross(weights, max_gross)
