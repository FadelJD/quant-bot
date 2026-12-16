"""Validation: walk-forward, purged CV, deflated Sharpe, sensitivity, Monte Carlo, bootstrap.

Plus the overfit pattern (implausibility, memorisation), cost stress (I2) and the lookahead
audit (I3). Each method feeds the verdict; :func:`run_validation` runs them all and returns a
:class:`ValidationReport` (``validation.json``, schema version 2). :func:`latest_verdict` is the
run gate's lookup.
"""

from kestrel.validation.bootstrap import block_bootstrap_sharpe
from kestrel.validation.cost_stress import cost_stress_flag, stressed_config
from kestrel.validation.deflated_sharpe import deflated_sharpe, probabilistic_sharpe
from kestrel.validation.lookahead import lookahead_audit
from kestrel.validation.monte_carlo import monte_carlo_drawdown
from kestrel.validation.overfit import implausibility, memorisation
from kestrel.validation.purged_cv import purged_kfold
from kestrel.validation.report import ValidationReport, latest_verdict
from kestrel.validation.runner import SuitePlan, run_validation
from kestrel.validation.sensitivity import parameter_sensitivity
from kestrel.validation.trials import resolve_trials
from kestrel.validation.verdict import decide
from kestrel.validation.walk_forward import WindowScore, walk_forward, walk_forward_windows

__all__ = [
    "SuitePlan",
    "ValidationReport",
    "WindowScore",
    "block_bootstrap_sharpe",
    "cost_stress_flag",
    "decide",
    "deflated_sharpe",
    "implausibility",
    "latest_verdict",
    "lookahead_audit",
    "memorisation",
    "monte_carlo_drawdown",
    "parameter_sensitivity",
    "probabilistic_sharpe",
    "purged_kfold",
    "resolve_trials",
    "run_validation",
    "stressed_config",
    "walk_forward",
    "walk_forward_windows",
]
