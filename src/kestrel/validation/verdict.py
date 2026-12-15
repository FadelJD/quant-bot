"""Verdict rules: ``pass | caution | fail``, each reason one sentence with number and threshold.

``fail`` on any of (spec section 10, plan 03a item 11):

- fewer round trips than ``validation.min_trades`` (a trade is an entry and its exit);
- deflated Sharpe probability below ``validation.dsr_fail``;
- walk-forward OOS/IS Sharpe ratio below ``validation.oos_is_ratio_fail``, or no edge at all in
  the walk-forward (both mean Sharpes not positive);
- the overfit pattern (implausible numbers or memorised dates);
- the lookahead audit finding a difference;
- the cost stress turning a positive Sharpe negative.

``caution`` on any marginal check: deflated Sharpe below ``dsr_caution``, OOS/IS ratio below
``oos_is_ratio_caution`` or undefined, under half the walk-forward windows with a positive
out-of-sample return, a sharp sensitivity peak, a bootstrap interval that includes zero (or no
interval), a Monte Carlo probability of ruin above ``ruin_probability_caution``, the cost stress
halving the Sharpe, or a lookahead audit that checked no bar. ``pass`` otherwise.

Fail reasons come first, then cautions, each in the order above.
"""

from __future__ import annotations

from typing import Literal

from kestrel.config import ValidationConfig
from kestrel.validation.schema import (
    Checks,
    CostStress,
    Sensitivity,
    Trials,
    Verdict,
    WalkForward,
)
from kestrel.validation.trials import SOURCE_TEXT

FRACTION_POSITIVE_CAUTION = 0.5
"""Fewer walk-forward windows than this fraction with a positive OOS return is marginal."""

PASS_REASON = "pass: every check is within its threshold"


def _num(value: float, threshold: float | None = None) -> str:
    """Two decimals, or four when two would print the value equal to the threshold."""
    text = f"{value:.2f}"
    if threshold is not None and value != threshold and text == f"{threshold:.2f}":
        return f"{value:.4f}"
    return text


def _pct(value: float, threshold: float | None = None) -> str:
    text = f"{value:.0%}"
    if threshold is not None and value != threshold and text == f"{threshold:.0%}":
        return f"{value:.2%}"
    return text


def decide(
    checks: Checks,
    cfg: ValidationConfig,
    *,
    walk_forward: WalkForward | None = None,
    sensitivity: Sensitivity | None = None,
    cost_stress: CostStress | None = None,
    trials: Trials | None = None,
    lookahead_detail: str = "",
    lookahead_checked: int | None = None,
    ruin_drawdown: float | None = None,
) -> tuple[Verdict, list[str]]:
    """Apply the verdict rules.

    Args:
        checks: The flat ``checks`` section.
        cfg: Thresholds (``validation`` section).
        walk_forward: The walk-forward section, for the mean Sharpes in the reasons.
        sensitivity: The sensitivity section, for the centre Sharpe in the reasons.
        cost_stress: The cost stress section, for its Sharpes and multiplier.
        trials: The trials section, for the trial count's source.
        lookahead_detail: One sentence on the first lookahead mismatch.
        lookahead_checked: Bars the lookahead audit checked.
        ruin_drawdown: The drawdown counted as ruin (``risk.max_drawdown``).

    Returns:
        ``(verdict, reasons)``; ``reasons`` is ``[PASS_REASON]`` for a pass.
    """
    fails: list[str] = []
    cautions: list[str] = []

    def flag(level: Literal["fail", "caution"], text: str) -> None:
        (fails if level == "fail" else cautions).append(f"{level}: {text}")

    # Enough trades.
    trips, fills = checks["n_round_trips"], checks["n_trades"]
    if trips < cfg.min_trades:
        flag(
            "fail",
            f"only {trips} round trips ({fills} fills), below the minimum of {cfg.min_trades} "
            "trades",
        )

    # Deflated Sharpe.
    dsr = checks["dsr"]
    n_trials = checks["n_trials"]
    source = SOURCE_TEXT.get(checks["trials_source"], checks["trials_source"])
    plural = "trial" if n_trials == 1 else "trials"
    if trials is not None and trials["sharpe_variance"] is not None:
        source += ", ledger Sharpe variance"
    if dsr is None:
        flag("fail", "the deflated Sharpe probability could not be computed (too few returns)")
    elif dsr < cfg.dsr_fail:
        flag(
            "fail",
            f"deflated Sharpe probability {_num(dsr, cfg.dsr_fail)} is below the "
            f"{cfg.dsr_fail:.2f} threshold ({n_trials} {plural}, {source})",
        )
    elif dsr < cfg.dsr_caution:
        flag(
            "caution",
            f"deflated Sharpe probability {_num(dsr, cfg.dsr_caution)} is below the "
            f"{cfg.dsr_caution:.2f} threshold ({n_trials} {plural}, {source})",
        )

    # Walk-forward.
    ratio = checks["oos_is_ratio"]
    is_mean = walk_forward["is_sharpe_mean"] if walk_forward is not None else None
    oos_mean = walk_forward["oos_sharpe_mean"] if walk_forward is not None else None
    means = (
        f" (in-sample {is_mean:.2f}, out-of-sample {oos_mean:.2f})"
        if is_mean is not None and oos_mean is not None
        else ""
    )
    if checks["n_windows"] == 0:
        flag("caution", "walk-forward could not run: too few bars for the requested windows")
    elif ratio is None:
        if oos_mean is None or oos_mean <= 0:
            flag(
                "fail",
                "walk-forward shows no edge: the mean in-sample and out-of-sample Sharpes are "
                f"not positive{means}",
            )
        else:
            flag(
                "caution",
                f"the mean in-sample walk-forward Sharpe is not positive, so the OOS/IS ratio is "
                f"undefined{means}",
            )
    elif ratio < cfg.oos_is_ratio_fail:
        flag(
            "fail",
            f"walk-forward OOS/IS Sharpe ratio {_num(ratio, cfg.oos_is_ratio_fail)} is below the "
            f"{cfg.oos_is_ratio_fail:.2f} threshold{means}",
        )
    elif ratio < cfg.oos_is_ratio_caution:
        flag(
            "caution",
            f"walk-forward OOS/IS Sharpe ratio {_num(ratio, cfg.oos_is_ratio_caution)} is below "
            f"the {cfg.oos_is_ratio_caution:.2f} threshold{means}",
        )

    # Overfit pattern.
    if checks["implausible"]:
        flag("fail", checks["implausible_reason"] or "implausible performance")
    if checks["memorisation"]:
        flag("fail", checks["memorisation_reason"] or "the edge vanishes on resampled prices")

    # Lookahead audit.
    if not checks["lookahead_passed"]:
        detail = lookahead_detail or "targets changed when later bars were removed"
        flag(
            "fail",
            f"lookahead audit: {detail}; a feature or the strategy reads bars it could not have "
            "seen",
        )
    elif lookahead_checked == 0:
        flag("caution", "the lookahead audit checked no bar (the period is too short)")

    # Cost stress.
    base = cost_stress["sharpe_base"] if cost_stress is not None else None
    stressed = cost_stress["sharpe_stressed"] if cost_stress is not None else None
    mult = cost_stress["multiplier"] if cost_stress is not None else 0.0
    if checks["cost_stress_flag"] == "fail":
        if base is not None and stressed is not None:
            flag(
                "fail",
                f"Sharpe turns from {base:.2f} to {stressed:.2f} at {mult:.1f}x fees and "
                "slippage; the edge does not survive higher costs",
            )
        else:
            flag(
                "fail",
                "the Sharpe turns negative at stressed fees and slippage; the edge does not "
                "survive higher costs",
            )
    elif checks["cost_stress_flag"] != "ok":
        if base is not None and stressed is not None:
            flag(
                "caution",
                f"Sharpe falls from {base:.2f} to {stressed:.2f} at {mult:.1f}x fees and "
                "slippage, below half the base",
            )
        else:
            flag("caution", f"the {mult:.1f}x cost stress run could not run")

    # Marginal checks.
    frac = checks["fraction_positive_oos"]
    if checks["n_windows"] > 0 and frac is not None and frac < FRACTION_POSITIVE_CAUTION:
        flag(
            "caution",
            f"only {_pct(frac, FRACTION_POSITIVE_CAUTION)} of walk-forward windows have a "
            f"positive out-of-sample return (threshold {FRACTION_POSITIVE_CAUTION:.0%})",
        )
    if checks["sharp_peak"]:
        centre = sensitivity["centre"] if sensitivity is not None else None
        lowest = sensitivity["min_neighbour"] if sensitivity is not None else None
        keep = 1 - cfg.sensitivity_drop
        if centre is not None and lowest is not None and centre > 0:
            flag(
                "caution",
                f"parameter sensitivity shows a sharp peak; a neighbour keeps "
                f"{_pct(lowest / centre)} of the centre Sharpe {centre:.2f} (minimum {keep:.0%})",
            )
        else:
            flag("caution", "parameter sensitivity shows a sharp peak")
    ci_low = checks["bootstrap_ci_low"]
    if ci_low is None:
        flag(
            "caution",
            f"too few returns ({checks['bootstrap_n_obs']}) for a block bootstrap interval",
        )
    elif ci_low <= 0:
        flag("caution", f"bootstrap 95% interval on Sharpe includes zero (low {ci_low:.2f})")
    ruin = checks["probability_of_ruin"]
    if ruin is not None and ruin > cfg.ruin_probability_caution:
        limit = f" of a {ruin_drawdown:.0%} drawdown" if ruin_drawdown is not None else ""
        flag(
            "caution",
            f"Monte Carlo probability{limit} is {_pct(ruin, cfg.ruin_probability_caution)}, "
            f"above the {cfg.ruin_probability_caution:.0%} threshold",
        )

    if fails:
        return "fail", fails + cautions
    if cautions:
        return "caution", cautions
    return "pass", [PASS_REASON]
