"""Run the full validation suite for a config and produce a :class:`ValidationReport`.

Order of work in :func:`run_validation`:

1. The full-period backtest (reused when the caller passes ``result``).
2. Ledger pre-records (when a ledger is given): the tuned grid candidates as ``sweep`` runs and
   the full-period run as a ``backtest`` run if the ledger has not seen its parameters, so the
   trial count read next includes them (and a second identical run reads the same count).
3. Trials (I1), walk-forward, deflated Sharpe, sensitivity, Monte Carlo on round-trip PnL,
   block bootstrap, implausibility, memorisation, cost stress (I2), lookahead audit (I3).
4. The verdict, then a ``validation`` ledger row carrying it.

Speed (D05): one :class:`~kestrel.backtest.engine.Backtester` per parameter set. Its features
and arrays are built once; every walk-forward window is a windowed ``run(start, end)`` on it.

Quick mode (``quick=True`` or ``validation.quick``): at most 3 walk-forward windows, at most 200
Monte Carlo and bootstrap resamples, at most 2 memorisation resamples (none when the original
Sharpe is too low for the memorisation flag to trigger), the ``star`` sensitivity
design on the two heatmap axes (each moved alone), and a lookahead audit of at most 10 cut bars
without the perturbation pass. Every check and every verdict rule still runs.

Determinism: every random draw is seeded from ``backtest.seed``; the report's only wall-clock
value is ``generated_at``, which :meth:`ValidationReport.payload` leaves out (D24).
"""

from __future__ import annotations

import json
import math
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pandas as pd

from kestrel.backtest.engine import Backtester, BacktestResult
from kestrel.backtest.meta import load_market_meta
from kestrel.backtest.runner import market_meta_path, run_id_for
from kestrel.clock import Clock, ensure_utc
from kestrel.config import RunConfig, ValidationConfig
from kestrel.data.synthetic import resample_path
from kestrel.errors import ConfigError
from kestrel.ledger import RunLedger, frames_fingerprint
from kestrel.logsetup import get_logger
from kestrel.reporting.metrics import sharpe
from kestrel.strategies.base import Strategy, build_strategy
from kestrel.types import MarketMeta
from kestrel.validation.bootstrap import block_bootstrap_sharpe
from kestrel.validation.cost_stress import cost_stress, stressed_config
from kestrel.validation.deflated_sharpe import deflated_sharpe
from kestrel.validation.lookahead import lookahead_audit, mismatch_text
from kestrel.validation.monte_carlo import monte_carlo_drawdown
from kestrel.validation.overfit import (
    MEMORISATION_MIN_SHARPE,
    implausibility,
    memorisation,
    memorisation_block,
)
from kestrel.validation.report import (
    SCHEMA_VERSION,
    ValidationReport,
    latest_verdict,
    utc_now_iso,
)
from kestrel.validation.schema import Checks, DeflatedSharpe
from kestrel.validation.sensitivity import MAX_AXES, Design, parameter_sensitivity
from kestrel.validation.trials import ledger_knows, resolve_trials
from kestrel.validation.verdict import decide
from kestrel.validation.walk_forward import WindowScore, walk_forward

log = get_logger(__name__)

StrategyFactory = Callable[[dict[str, Any]], Strategy]
"""``params -> Strategy``; raises ``ConfigError`` or ``ValueError`` for invalid parameters."""

QUICK_WINDOWS = 3
QUICK_RESAMPLES = 200
QUICK_MEMORISATION = 2
QUICK_AUDIT_BARS = 10
QUICK_SENSITIVITY_AXES = 2
MEMORISATION_SEED_OFFSET = 1000
"""Memorisation resample ``k`` uses seed ``backtest.seed + 1000 + k``."""

__all__ = [
    "SCHEMA_VERSION",
    "SuitePlan",
    "ValidationReport",
    "latest_verdict",
    "run_validation",
    "sharpe_of",
]


@dataclass(frozen=True)
class SuitePlan:
    """How much work a validation does (full or quick)."""

    quick: bool
    n_windows: int
    mc_resamples: int
    bootstrap_resamples: int
    memorisation_resamples: int
    sensitivity_design: Design
    sensitivity_axes: int
    audit_bars: int
    audit_perturb: bool

    @classmethod
    def from_config(cls, vcfg: ValidationConfig, quick: bool) -> SuitePlan:
        """The plan for ``vcfg`` in full or quick mode (see the module docstring)."""
        if not quick:
            return cls(
                quick=False,
                n_windows=vcfg.n_windows,
                mc_resamples=vcfg.mc_resamples,
                bootstrap_resamples=vcfg.bootstrap_resamples,
                memorisation_resamples=vcfg.memorisation_resamples,
                sensitivity_design="grid",
                sensitivity_axes=MAX_AXES,
                audit_bars=vcfg.lookahead_audit_bars,
                audit_perturb=True,
            )
        return cls(
            quick=True,
            n_windows=min(vcfg.n_windows, QUICK_WINDOWS),
            mc_resamples=min(vcfg.mc_resamples, QUICK_RESAMPLES),
            bootstrap_resamples=min(vcfg.bootstrap_resamples, QUICK_RESAMPLES),
            memorisation_resamples=min(vcfg.memorisation_resamples, QUICK_MEMORISATION),
            sensitivity_design="star",
            sensitivity_axes=QUICK_SENSITIVITY_AXES,
            audit_bars=min(vcfg.lookahead_audit_bars, QUICK_AUDIT_BARS),
            audit_perturb=False,
        )


def _params_key(params: Mapping[str, Any]) -> str:
    return json.dumps(dict(params), sort_keys=True, default=str)


class _Runs:
    """Backtests for the validation methods: one :class:`Backtester` per parameter set (D05)."""

    def __init__(
        self,
        cfg: RunConfig,
        frames: dict[str, pd.DataFrame],
        meta: dict[str, MarketMeta],
        make: StrategyFactory,
        run_id: str,
    ) -> None:
        self.cfg = cfg
        self.frames = frames
        self.meta = meta
        self.make = make
        self.run_id = run_id
        self._backtesters: dict[str, Backtester | None] = {}
        self._sharpes: dict[str, float | None] = {}
        self._windows: dict[tuple[str, str, str], WindowScore | None] = {}
        self.built = 0
        """Backtesters constructed (one per parameter set used)."""

    def strategy(self, params: Mapping[str, Any]) -> Strategy | None:
        """A fresh strategy, or ``None`` when the parameters are invalid."""
        try:
            return self.make(dict(params))
        except (ConfigError, ValueError):
            return None

    def backtester(
        self,
        params: Mapping[str, Any],
        *,
        cfg: RunConfig | None = None,
        frames: dict[str, pd.DataFrame] | None = None,
        cache: bool = True,
    ) -> Backtester | None:
        """The backtester for ``params`` on the validation's own config and frames.

        Args:
            params: Strategy parameters.
            cfg: Another config (cost stress); the result is never cached.
            frames: Other frames (memorisation); the result is never cached.
            cache: Keep the backtester for later windowed runs (walk-forward parameter sets).

        Returns:
            The backtester, or ``None`` when the parameters are invalid.
        """
        key = _params_key(params)
        default_inputs = cfg is None and frames is None
        if default_inputs and key in self._backtesters:
            return self._backtesters[key]
        strat = self.strategy(params)
        bt = None
        if strat is not None:
            bt = Backtester(
                cfg or self.cfg,
                strat,
                frames if frames is not None else self.frames,
                meta=self.meta,
                run_id=self.run_id,
            )
            self.built += 1
        if default_inputs and cache:
            self._backtesters[key] = bt
        return bt

    @staticmethod
    def run(
        bt: Backtester | None, start: pd.Timestamp | None = None, end: pd.Timestamp | None = None
    ) -> BacktestResult | None:
        """``bt.run(start, end)``, or ``None`` when there is no backtester or no valid run."""
        if bt is None:
            return None
        try:
            return bt.run(
                start=start.to_pydatetime() if start is not None else None,
                end=end.to_pydatetime() if end is not None else None,
            )
        except ConfigError:
            return None

    def window(
        self, start: pd.Timestamp, end: pd.Timestamp, params: dict[str, Any]
    ) -> WindowScore | None:
        """Sharpe and compounded return of ``params`` over ``[start, end]`` (memoised).

        A rolling walk-forward without a grid tests slice ``k`` out of sample and then trains on
        it, so each slice runs once.
        """
        key = (start.isoformat(), end.isoformat(), _params_key(params))
        if key not in self._windows:
            res = self.run(self.backtester(params), start, end)
            self._windows[key] = (
                None
                if res is None
                else WindowScore(
                    _finite(res.metrics.get("sharpe")), _finite(res.metrics.get("total_return"))
                )
            )
        return self._windows[key]

    def full_sharpe(self, params: Mapping[str, Any], *, cache: bool = False) -> float | None:
        """Annualised Sharpe of ``params`` over the whole backtest window (memoised).

        Args:
            params: Strategy parameters.
            cache: Keep the backtester for later windowed runs (grid candidates).

        Returns:
            The Sharpe, or ``None`` for invalid parameters.
        """
        key = _params_key(params)
        if key not in self._sharpes:
            res = self.run(self.backtester(params, cache=cache))
            self._sharpes[key] = _finite(res.metrics.get("sharpe")) if res is not None else None
        return self._sharpes[key]

    def remember(self, params: Mapping[str, Any], value: float | None) -> None:
        """Seed the full-period Sharpe cache (the centre comes from the full result)."""
        self._sharpes[_params_key(params)] = value


def _finite(value: object) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        f = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _full_params(make: StrategyFactory, candidate: Mapping[str, Any]) -> dict[str, Any]:
    """A grid candidate with the strategy's defaults filled in (unchanged when invalid).

    ``{"fast": 10, "slow": 30}`` and the full parameter set it stands for are one trial, so the
    ledger must see them alike.
    """
    try:
        full: dict[str, Any] = make(dict(candidate)).params.model_dump(mode="json")
    except (ConfigError, ValueError):
        return dict(candidate)
    return full


def _first_tradable(result: BacktestResult, fallback: pd.Timestamp) -> pd.Timestamp:
    """The first bar any symbol was tradable (from the engine's ``warmup`` events)."""
    stamps = [
        pd.Timestamp(e["ts"])
        for e in result.events
        if e.get("type") == "warmup" and e.get("ts") is not None
    ]
    return max(min(stamps), fallback) if stamps else fallback


def run_validation(
    cfg: RunConfig,
    frames: dict[str, pd.DataFrame],
    *,
    result: BacktestResult | None = None,
    strategy_factory: StrategyFactory | None = None,
    n_trials: int | None = None,
    grid: list[dict[str, Any]] | None = None,
    ledger: RunLedger | None = None,
    quick: bool | None = None,
    meta: dict[str, MarketMeta] | None = None,
    root: Path | None = None,
    clock: Clock | None = None,
    data_fingerprint: str | None = None,
) -> ValidationReport:
    """Run every validation method and decide the verdict.

    Args:
        cfg: Run config; its ``validation`` section holds the thresholds. The report carries
            ``cfg.fingerprint()``, so pass quick mode with ``quick=True`` rather than editing the
            config if quick and full verdicts should share a fingerprint.
        frames: Symbol -> OHLCV frames for the full period.
        result: The full-period backtest of ``cfg`` to reuse; run here if omitted.
        strategy_factory: ``params -> Strategy`` (test fixtures); default builds
            ``cfg.strategy.name`` from the registry.
        n_trials: Variants tried, from the CLI flag; overrides ``validation.n_trials``.
        grid: Parameter sets to tune over in the walk-forward (a sweep grid), or ``None``. Each
            is completed with the strategy's defaults before use.
        ledger: Trial ledger to read ``n_trials`` from and record this validation into.
        quick: Quick mode; ``None`` reads ``validation.quick``.
        meta: Market metadata; read like :func:`kestrel.backtest.runner.run_backtest` if omitted.
        root: Project root for a relative fixtures folder (market metadata lookup).
        clock: Source of ``generated_at`` (wall clock if omitted).
        data_fingerprint: Data fingerprint for the ledger rows; hashed from ``frames`` if omitted.

    Returns:
        A :class:`ValidationReport` (schema version 2).

    Raises:
        ConfigError: If the strategy cannot be built or the full-period backtest cannot run.
    """
    vcfg = cfg.validation
    plan = SuitePlan.from_config(vcfg, vcfg.quick if quick is None else quick)
    explicit = cfg.strategy.params_for(cfg.strategy.name)

    def make(params: dict[str, Any]) -> Strategy:
        if strategy_factory is not None:
            return strategy_factory(params)
        return build_strategy(
            cfg.strategy.name, params, timeframe=cfg.timeframe, universe=cfg.universe
        )

    centre = make(dict(explicit))
    params: dict[str, Any] = centre.params.model_dump(mode="json")
    grid = [_full_params(make, candidate) for candidate in grid] if grid else None
    rules = meta or load_market_meta(
        market_meta_path(cfg, root=root), symbols=sorted(frames), market=cfg.market
    )
    run_id = result.run_id if result is not None else run_id_for(cfg, centre.name)
    runs = _Runs(cfg, frames, rules, make, run_id)
    full = result if result is not None else runs.run(runs.backtester(params))
    if full is None:
        raise ConfigError("validation: the full-period backtest could not run")
    strategy_name = full.strategy
    per_year = cfg.annualisation
    metrics = full.metrics
    sr_ann = _finite(metrics.get("sharpe")) or 0.0
    runs.remember(params, sr_ann)
    fingerprint = cfg.fingerprint()
    start = pd.Timestamp(cfg.backtest.start_ts)
    first = _first_tradable(full, start)

    # Ledger pre-records, so the trial count includes this run and its grid (I1).
    data_fp: str | None = None
    if ledger is not None:
        data_fp = data_fingerprint or frames_fingerprint(frames)
        for candidate in grid or []:
            cand_sharpe = runs.full_sharpe(candidate, cache=True)
            if cand_sharpe is not None:
                ledger.record_run(
                    "sweep",
                    strategy_name,
                    candidate,
                    fingerprint,
                    {"sharpe": cand_sharpe, "periods_per_year": per_year},
                    data_fingerprint=data_fp,
                )
        if not ledger_knows(ledger, strategy_name, params):
            ledger.record_run(
                "backtest",
                strategy_name,
                params,
                fingerprint,
                {**metrics, "periods_per_year": per_year},
                data_fingerprint=data_fp,
            )
    trials = resolve_trials(
        strategy_name,
        cli=n_trials if n_trials is not None else vcfg.n_trials,
        grid_size=len(grid) if grid else None,
        ledger=ledger,
    )

    # Walk-forward.
    index = [pd.Timestamp(ts) for ts in full.equity_curve.index if pd.Timestamp(ts) >= first]
    wf = walk_forward(
        runs.window,
        index,
        n_windows=plan.n_windows,
        mode=vcfg.walk_forward_mode,
        params=params,
        grid=grid,
    )

    # Deflated Sharpe on per-bar Sharpe.
    returns = full.returns.to_numpy(dtype=float)
    sr_bar = sr_ann / math.sqrt(per_year) if per_year > 0 else 0.0
    raw_dsr = deflated_sharpe(
        sr_bar,
        n_trials=trials["n_trials"],
        n_obs=len(returns),
        skew=_finite(metrics.get("skew")) or 0.0,
        kurt=_finite(metrics.get("kurtosis")) or 3.0,
        sr_variance=trials["sharpe_variance"],
    )
    dsr: DeflatedSharpe = {
        "dsr": _finite(raw_dsr["dsr"]),
        "psr_vs_zero": _finite(raw_dsr["psr_vs_zero"]),
        "sr_star": _finite(raw_dsr["sr_star"]),
        "n_trials": trials["n_trials"],
    }

    # Parameter sensitivity.
    sens = parameter_sensitivity(
        runs.full_sharpe,
        params,
        step=vcfg.sensitivity_step,
        drop_threshold=vcfg.sensitivity_drop,
        explicit=list(explicit),
        design=plan.sensitivity_design,
        max_axes=plan.sensitivity_axes,
    )

    # Monte Carlo on round-trip PnL, block bootstrap on returns.
    pnl = full.round_trips["pnl"].to_numpy(dtype=float) if len(full.round_trips) else returns[:0]
    mc = monte_carlo_drawdown(
        pnl,
        initial_equity=cfg.backtest.initial_cash,
        n_resamples=plan.mc_resamples,
        ruin_drawdown=cfg.risk.max_drawdown,
        seed=cfg.backtest.seed,
    )
    boot = block_bootstrap_sharpe(
        returns,
        per_year=per_year,
        block=vcfg.bootstrap_block,
        n_resamples=plan.bootstrap_resamples,
        seed=cfg.backtest.seed,
    )

    # Overfit pattern: implausibility and memorisation.
    implausible, implausible_reason = implausibility(
        sr_ann,
        _finite(metrics.get("hit_rate")) or 0.0,
        int(metrics.get("n_round_trips", len(full.round_trips))),
        vcfg,
    )
    resampled: list[float | None] = []
    # Quick mode only resamples when the flag can trigger; a full run always reports them.
    if sr_ann > 0 and (not plan.quick or sr_ann > MEMORISATION_MIN_SHARPE):
        n_bars = max((len(f) for f in frames.values()), default=0)
        block = memorisation_block(n_bars, vcfg)
        for k in range(plan.memorisation_resamples):
            seed = cfg.backtest.seed + MEMORISATION_SEED_OFFSET + k
            paths = {s: resample_path(f, seed=seed, block=block) for s, f in frames.items()}
            res = runs.run(runs.backtester(params, frames=paths))
            resampled.append(_finite(res.metrics.get("sharpe")) if res is not None else None)
    memo = memorisation(sr_ann, resampled, vcfg)

    # Cost stress (I2).
    stressed_res = runs.run(
        runs.backtester(params, cfg=stressed_config(cfg, vcfg.cost_stress_multiplier))
    )
    stressed = _finite(stressed_res.metrics.get("sharpe")) if stressed_res is not None else None
    cs = cost_stress(vcfg.cost_stress_multiplier, sr_ann, stressed)

    # Lookahead audit (I3).
    audit = lookahead_audit(
        cfg,
        frames,
        lambda: make(dict(params)),
        meta=rules,
        n_bars=plan.audit_bars,
        perturb=plan.audit_perturb,
        first_bar=first,
    )

    checks: Checks = {
        "sharpe": sr_ann,
        "n_trades": int(metrics.get("n_trades", len(full.trades))),
        "n_round_trips": int(metrics.get("n_round_trips", len(full.round_trips))),
        "n_windows": len(wf["windows"]),
        "oos_is_ratio": wf["oos_is_ratio"],
        "fraction_positive_oos": wf["fraction_positive_oos"],
        "dsr": dsr["dsr"],
        "n_trials": trials["n_trials"],
        "trials_source": trials["source"],
        "sharp_peak": sens["sharp_peak"],
        "probability_of_ruin": mc["probability_of_ruin"],
        "bootstrap_ci_low": boot["ci_low"],
        "bootstrap_n_obs": boot["n_obs"],
        "implausible": implausible,
        "implausible_reason": implausible_reason,
        "memorisation": memo["flagged"],
        "memorisation_reason": memo["reason"],
        "cost_stress_flag": cs["flag"],
        "lookahead_passed": audit.section["passed"],
    }
    verdict, reasons = decide(
        checks,
        vcfg,
        walk_forward=wf,
        sensitivity=sens,
        cost_stress=cs,
        trials=trials,
        lookahead_detail=mismatch_text(audit),
        lookahead_checked=audit.section["n_bars_checked"],
        ruin_drawdown=cfg.risk.max_drawdown,
    )
    log.info(
        "validation_verdict",
        verdict=verdict,
        reasons=reasons,
        run_id=run_id,
        n_trials=trials["n_trials"],
        trials_source=trials["source"],
        quick=plan.quick,
        backtesters=runs.built,
    )
    if ledger is not None:
        ledger.record_run(
            "validation",
            strategy_name,
            params,
            fingerprint,
            {**metrics, "periods_per_year": per_year},
            data_fingerprint=data_fp,
            verdict=verdict,
        )
    return ValidationReport(
        schema_version=SCHEMA_VERSION,
        run_id=run_id,
        strategy=strategy_name,
        market=cfg.market,
        config_fingerprint=fingerprint,
        params=params,
        quick=plan.quick,
        verdict=verdict,
        reasons=reasons,
        checks=checks,
        walk_forward=wf,
        sensitivity=sens,
        monte_carlo=mc,
        bootstrap=boot,
        deflated_sharpe=dsr,
        memorisation=memo,
        trials=trials,
        cost_stress=cs,
        lookahead_audit=audit.section,
        generated_at=ensure_utc(clock.now()).isoformat() if clock is not None else utc_now_iso(),
    )


def sharpe_of(returns: Any, per_year: float) -> float:
    """Re-export for callers that only need the Sharpe helper."""
    return sharpe(returns, per_year)
