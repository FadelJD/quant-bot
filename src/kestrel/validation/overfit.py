"""The overfit pattern: two checks that catch a backtest too good to be true.

- **Implausibility**: an annualised Sharpe above ``validation.max_plausible_sharpe`` (5), or a
  hit rate above ``validation.max_plausible_hit_rate`` (90%) over at least
  :data:`IMPLAUSIBLE_MIN_ROUND_TRIPS` round trips. Real edges are not that clean; lookahead and
  memorised dates are.
- **Memorisation**: re-run the strategy on block-resampled price paths and compare Sharpes. A
  resampled path keeps each symbol's return distribution and its local structure but moves every
  bar's return to another date, so an edge keyed to the calendar (a lookup table of good days)
  dies while an edge keyed to price behaviour survives. Flagged when the original Sharpe is above
  :data:`MEMORISATION_MIN_SHARPE` and the median resampled Sharpe keeps less than
  ``validation.memorisation_retention`` (25%) of it.

Block length of the memorisation resamples: ``max(validation.bootstrap_block, bars // 4)``. A
20-bar block would also break genuine multi-month trends and flag an honest trend follower as
memorised; quarter-length blocks keep months of structure while still moving every date (a
block lands on its own dates with probability about ``1 / bars``).
"""

from __future__ import annotations

import numpy as np

from kestrel.config import ValidationConfig
from kestrel.validation.schema import Memorisation

IMPLAUSIBLE_MIN_ROUND_TRIPS = 30
"""The hit-rate test needs at least this many round trips (plan 03a item 8)."""

MEMORISATION_MIN_SHARPE = 1.0
"""Below this original Sharpe the retention ratio is mostly noise, so memorisation is not
flagged (a weak strategy fails on the deflated Sharpe instead)."""

MEMORISATION_BLOCK_DIVISOR = 4
"""Memorisation resamples use blocks of ``bars // 4`` bars (at least the bootstrap block)."""


def implausibility(
    sharpe: float, hit_rate: float, n_round_trips: int, vcfg: ValidationConfig
) -> tuple[bool, str]:
    """Whether the headline numbers are too good to be true, with the reason.

    Args:
        sharpe: Annualised Sharpe of the full-period backtest.
        hit_rate: Fraction of winning round trips.
        n_round_trips: Number of FIFO round trips.
        vcfg: Thresholds.

    Returns:
        ``(flagged, reason)``; the reason is one sentence with the number and the threshold, or
        ``""``.
    """
    if sharpe > vcfg.max_plausible_sharpe:
        return (
            True,
            f"annualised Sharpe {sharpe:.2f} is above the plausibility ceiling of "
            f"{vcfg.max_plausible_sharpe:.2f}; lookahead or memorised dates are the usual cause",
        )
    if n_round_trips >= IMPLAUSIBLE_MIN_ROUND_TRIPS and hit_rate > vcfg.max_plausible_hit_rate:
        return (
            True,
            f"hit rate {hit_rate:.0%} over {n_round_trips} round trips is above the plausibility "
            f"ceiling of {vcfg.max_plausible_hit_rate:.0%}; lookahead or memorised dates are the "
            "usual cause",
        )
    return False, ""


def memorisation_block(n_bars: int, vcfg: ValidationConfig) -> int:
    """Block length of the memorisation resamples (see the module docstring)."""
    return max(int(vcfg.bootstrap_block), int(n_bars) // MEMORISATION_BLOCK_DIVISOR, 1)


def memorisation(
    original: float, resampled: list[float | None], vcfg: ValidationConfig
) -> Memorisation:
    """Summarise the resampled Sharpes and decide the memorisation flag.

    Args:
        original: Annualised Sharpe on the real price paths.
        resampled: Annualised Sharpe on each resampled path (``None`` when a run failed).
        vcfg: Thresholds.

    Returns:
        The ``memorisation`` section of the report.
    """
    valid = [s for s in resampled if s is not None]
    median = float(np.median(valid)) if valid else None
    retained = median / original if median is not None and original > 0 else None
    flagged = bool(
        original > MEMORISATION_MIN_SHARPE
        and retained is not None
        and retained < vcfg.memorisation_retention
    )
    reason = ""
    if flagged and median is not None and retained is not None:
        reason = (
            f"Sharpe falls from {original:.2f} to a median of {median:.2f} on block-resampled "
            f"price paths ({retained:.0%} kept, minimum {vcfg.memorisation_retention:.0%}); the "
            "edge is tied to the calendar, not to price behaviour"
        )
    return {
        "flagged": flagged,
        "original_sharpe": original,
        "resampled_sharpes": list(resampled),
        "retained": retained,
        "reason": reason,
    }
