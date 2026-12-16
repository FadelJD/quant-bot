"""Frozen JSON shape of a validation result (``validation.json``), schema version 2.

Plan 01 freezes this shape so the report (03c) can render every panel while the validation layer
(03a) is still being built. 03a's ``ValidationReport.to_json()`` must produce exactly this shape;
``docs/CONTRACTS.md`` documents each field with an example, and
``kestrel/_templates/examples/validation_example.json`` is a complete instance.

Rules for every float: finite or ``null`` (NaN and infinity are written as ``null``). Timestamps
are ISO 8601 strings in UTC. ``generated_at`` is the only wall-clock field and is excluded from
any payload hash or determinism comparison (D24).

This module is standard library only so any layer may import it.
"""

from __future__ import annotations

import types
from typing import Any, Literal, TypedDict, Union, get_args, get_origin, get_type_hints

VALIDATION_SCHEMA_VERSION = 2
"""Version of the shape below. Version 1 was the skeleton's shape (no trials, cost stress,
lookahead audit, market or config fingerprint)."""

Verdict = Literal["pass", "caution", "fail"]
TrialsSource = Literal["cli", "sweep", "ledger", "default"]
CostStressFlag = Literal["ok", "caution", "fail"]


class Trials(TypedDict):
    """How many variants were tried, for the deflated Sharpe (I1)."""

    n_trials: int
    source: TrialsSource
    """Where ``n_trials`` came from, in priority order: CLI flag, sweep grid, trial ledger,
    default of 1."""
    sharpe_variance: float | None
    """Variance of per-bar Sharpe across ledger trials when at least 5 exist, else ``null``."""


class CostStress(TypedDict):
    """Re-run with fees and slippage multiplied (I2)."""

    multiplier: float
    sharpe_base: float | None
    sharpe_stressed: float | None
    flag: CostStressFlag
    """``caution`` when the stressed Sharpe is below half the base; ``fail`` when a positive base
    turns negative; ``ok`` otherwise."""


class LookaheadAudit(TypedDict):
    """Truncation-invariance audit of the strategy's targets (I3)."""

    n_bars_checked: int
    passed: bool
    first_mismatch_ts: str | None


class Memorisation(TypedDict):
    """Re-run on block-resampled price paths; a date-keyed edge does not survive."""

    flagged: bool
    original_sharpe: float | None
    resampled_sharpes: list[float | None]
    retained: float | None
    """Median resampled Sharpe as a fraction of the original."""
    reason: str
    """Empty when not flagged."""


class WalkForwardWindow(TypedDict):
    """One in-sample / out-of-sample split."""

    is_start: str
    is_end: str
    oos_start: str
    oos_end: str
    is_sharpe: float | None
    oos_sharpe: float | None
    oos_return: float | None
    """Compounded out-of-sample return of the window."""
    params: dict[str, Any]
    """Parameters evaluated out of sample (the in-sample winner when a grid is tuned)."""


class WalkForward(TypedDict):
    """Walk-forward analysis: ``n_windows + 1`` equal slices, OOS windows tile the period."""

    mode: Literal["rolling", "anchored"]
    windows: list[WalkForwardWindow]
    is_sharpe_mean: float | None
    oos_sharpe_mean: float | None
    oos_is_ratio: float | None
    fraction_positive_oos: float | None
    """Fraction of windows whose out-of-sample **return** is positive (spec section 10)."""
    fraction_positive: float | None
    """Legacy (schema 1): fraction of windows with a positive OOS Sharpe. Kept for old readers;
    renderers use ``fraction_positive_oos``."""


class SensitivityPoint(TypedDict):
    """One neighbour on the sensitivity grid."""

    params: dict[str, Any]
    sharpe: float | None
    """``null`` for an invalid parameter combination (skipped, not failed)."""


class Sensitivity(TypedDict):
    """Plus and minus 20% on up to three numeric parameters."""

    centre: float | None
    min_neighbour: float | None
    sharp_peak: bool
    axes: list[str]
    """Up to two parameter names, in the order used for the heatmap axes."""
    points: list[SensitivityPoint]


class MonteCarlo(TypedDict):
    """Trade-order shuffles of round-trip PnL."""

    n_trades: int
    """Number of round-trip PnL values shuffled."""
    p05_max_drawdown: float | None
    median_max_drawdown: float | None
    probability_of_ruin: float | None
    """Fraction of shuffles whose drawdown breaches ``risk.max_drawdown``."""


class Bootstrap(TypedDict):
    """Block bootstrap of the annualised Sharpe."""

    sharpe: float | None
    ci_low: float | None
    ci_high: float | None
    n_obs: int


class DeflatedSharpe(TypedDict):
    """Deflated Sharpe ratio (Bailey and Lopez de Prado, 2014)."""

    dsr: float | None
    psr_vs_zero: float | None
    sr_star: float | None
    n_trials: int


class Checks(TypedDict):
    """Flat summary of every check, for tables and the verdict rules."""

    sharpe: float | None
    n_trades: int
    n_round_trips: int
    n_windows: int
    oos_is_ratio: float | None
    fraction_positive_oos: float | None
    dsr: float | None
    n_trials: int
    trials_source: TrialsSource
    sharp_peak: bool
    probability_of_ruin: float | None
    bootstrap_ci_low: float | None
    bootstrap_n_obs: int
    implausible: bool
    implausible_reason: str
    memorisation: bool
    memorisation_reason: str
    cost_stress_flag: CostStressFlag
    lookahead_passed: bool


class ValidationResult(TypedDict):
    """The whole ``validation.json`` document (schema version 2)."""

    schema_version: int
    run_id: str
    strategy: str
    market: Literal["crypto", "equities"]
    config_fingerprint: str
    """:meth:`kestrel.config.RunConfig.fingerprint` of the validated config; the run gate only
    trusts a verdict whose fingerprint matches the config it is about to run."""
    params: dict[str, Any]
    quick: bool
    verdict: Verdict
    reasons: list[str]
    """One sentence per failing or marginal check, with the number and the threshold."""
    checks: Checks
    walk_forward: WalkForward
    sensitivity: Sensitivity
    monte_carlo: MonteCarlo
    bootstrap: Bootstrap
    deflated_sharpe: DeflatedSharpe
    memorisation: Memorisation
    trials: Trials
    cost_stress: CostStress
    lookahead_audit: LookaheadAudit
    generated_at: str
    """Wall-clock time of writing; excluded from payload hashes (D24)."""


# --------------------------------------------------------------------------- structural check


def check_validation_result(obj: object) -> list[str]:
    """Check a decoded ``validation.json`` against :class:`ValidationResult`.

    The check is structural: every key present, no unknown keys, every value of the declared
    type (``int`` is accepted where ``float`` is declared; ``bool`` is never a number).

    Args:
        obj: The decoded JSON document.

    Returns:
        One line per problem, empty when the document matches.
    """
    problems: list[str] = []
    _check(obj, ValidationResult, "$", problems)
    if not problems and isinstance(obj, dict):
        version = obj.get("schema_version")
        if version != VALIDATION_SCHEMA_VERSION:
            problems.append(
                f"$.schema_version: expected {VALIDATION_SCHEMA_VERSION}, got {version}"
            )
    return problems


def _is_typeddict(tp: object) -> bool:
    return isinstance(tp, type) and issubclass(tp, dict) and hasattr(tp, "__required_keys__")


def _check(value: object, tp: Any, path: str, problems: list[str]) -> None:
    if tp is Any:
        return
    if _is_typeddict(tp):
        if not isinstance(value, dict):
            problems.append(f"{path}: expected object, got {type(value).__name__}")
            return
        hints = get_type_hints(tp)
        for key in sorted(set(hints) - set(value)):
            problems.append(f"{path}.{key}: missing")
        for key in sorted(set(value) - set(hints)):
            problems.append(f"{path}.{key}: unknown key")
        for key, sub in hints.items():
            if key in value:
                _check(value[key], sub, f"{path}.{key}", problems)
        return
    origin = get_origin(tp)
    if origin is Literal:
        if value not in get_args(tp):
            problems.append(f"{path}: {value!r} not one of {list(get_args(tp))}")
        return
    if origin in (Union, types.UnionType):
        options = get_args(tp)
        for option in options:
            trial: list[str] = []
            _check(value, option, path, trial)
            if not trial:
                return
        problems.append(f"{path}: {value!r} matches none of {options}")
        return
    if origin is list:
        if not isinstance(value, list):
            problems.append(f"{path}: expected array, got {type(value).__name__}")
            return
        (item,) = get_args(tp)
        for i, v in enumerate(value):
            _check(v, item, f"{path}[{i}]", problems)
        return
    if origin is dict:
        if not isinstance(value, dict):
            problems.append(f"{path}: expected object, got {type(value).__name__}")
            return
        _, item = get_args(tp)
        for k, v in value.items():
            if not isinstance(k, str):
                problems.append(f"{path}: non-string key {k!r}")
            _check(v, item, f"{path}.{k}", problems)
        return
    if tp is type(None):
        if value is not None:
            problems.append(f"{path}: expected null, got {type(value).__name__}")
        return
    if tp is bool:
        if not isinstance(value, bool):
            problems.append(f"{path}: expected boolean, got {type(value).__name__}")
        return
    if tp is int:
        if isinstance(value, bool) or not isinstance(value, int):
            problems.append(f"{path}: expected integer, got {type(value).__name__}")
        return
    if tp is float:
        if isinstance(value, bool) or not isinstance(value, int | float):
            problems.append(f"{path}: expected number, got {type(value).__name__}")
        elif value != value or value in (float("inf"), float("-inf")):
            problems.append(f"{path}: non-finite number; write null instead")
        return
    if tp is str:
        if not isinstance(value, str):
            problems.append(f"{path}: expected string, got {type(value).__name__}")
        return
    problems.append(  # pragma: no cover - defensive: every frozen schema type is handled above
        f"{path}: unsupported schema type {tp!r}"
    )


__all__ = [
    "VALIDATION_SCHEMA_VERSION",
    "Bootstrap",
    "Checks",
    "CostStress",
    "CostStressFlag",
    "DeflatedSharpe",
    "LookaheadAudit",
    "Memorisation",
    "MonteCarlo",
    "Sensitivity",
    "SensitivityPoint",
    "Trials",
    "TrialsSource",
    "ValidationResult",
    "Verdict",
    "WalkForward",
    "WalkForwardWindow",
    "check_validation_result",
]
