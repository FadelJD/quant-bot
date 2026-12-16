"""``run_validation`` end to end on tiny synthetic bars: every method, quick and full, the ledger.

Two symbols of 200 daily bars and small resample counts keep each run under half a second. The
named outcomes on the spec's 4-year bars are in ``test_named_outcomes.py``.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pandas as pd
import pytest
from pydantic import Field

from kestrel.backtest.engine import Backtester
from kestrel.backtest.runner import run_backtest, run_id_for
from kestrel.clock import SimClock
from kestrel.errors import ConfigError
from kestrel.ledger import SqliteRunLedger
from kestrel.strategies.base import BarContext, Strategy, StrategyParams
from kestrel.types import default_meta
from kestrel.validation import ValidationReport, latest_verdict, run_validation
from kestrel.validation.schema import check_validation_result
from tests.helpers import make_run_config
from tests.unit.validation.support import (
    TINY_SYMBOLS,
    NoParams,
    Peeker,
    alternator,
    register_peek,
    tiny_config,
    tiny_frames,
)

CLOCK_AT = datetime(2031, 7, 4, 12, 0, tzinfo=UTC)

# Alternator's full-period Sharpe on these bars (2 symbols, 200 days, vol 0.3):
NEGATIVE = {"drift": -1.0, "seed": 7}  # about -4.98
MODEST = {"drift": 0.8, "seed": 7}  # about 0.87: positive, below the memorisation floor of 1
STRONG = {"drift": 0.8, "seed": 8}  # about 1.72


def frames_for(case: dict[str, Any]) -> dict[str, pd.DataFrame]:
    return tiny_frames(case["drift"], seed=case["seed"])


@pytest.fixture
def feature_builds() -> Iterator[list[int]]:
    builds: list[int] = []
    original = Backtester._build

    def counting(self: Backtester) -> Any:
        builds.append(1)
        return original(self)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(Backtester, "_build", counting)
        yield builds


def test_quick_report_matches_the_schema_and_the_quick_plan(tmp_path: Path) -> None:
    cfg = tiny_config()
    rep = run_validation(
        cfg, frames_for(STRONG), strategy_factory=alternator, quick=True, clock=SimClock(CLOCK_AT)
    )
    assert check_validation_result(rep.to_dict()) == []
    assert rep.problems() == []
    assert rep.schema_version == 2
    assert rep.quick is True
    assert (rep.strategy, rep.market) == ("alternator", "crypto")
    assert rep.run_id == run_id_for(cfg, "alternator")
    assert rep.config_fingerprint == cfg.fingerprint()
    assert rep.params == {"hold_bars": 3, "weight": 1.0}  # the full validated params
    assert rep.generated_at == CLOCK_AT.isoformat()
    # Quick plan: at most 3 windows, the star design on two axes, a 3-cut audit (config), no
    # more than 2 memorisation runs, 50 resamples (config).
    assert rep.checks["n_windows"] == 3
    assert len(rep.sensitivity["points"]) == 5
    assert rep.sensitivity["axes"] == ["hold_bars", "weight"]
    assert rep.lookahead_audit["n_bars_checked"] == 3
    assert len(rep.memorisation["resampled_sharpes"]) == 2
    assert rep.bootstrap["n_obs"] == 199
    assert rep.monte_carlo["n_trades"] == rep.checks["n_round_trips"] == 66
    assert rep.verdict in ("pass", "caution", "fail")
    assert rep.reasons
    path = rep.save(tmp_path / rep.run_id / "validation.json")
    assert ValidationReport.load(path) == rep
    gate = latest_verdict("alternator", "crypto", tmp_path, cfg.fingerprint())
    assert gate is not None and gate.payload_hash() == rep.payload_hash()


def test_d24_identical_runs_give_identical_payloads_whatever_the_clock() -> None:
    cfg = tiny_config()
    a = run_validation(cfg, frames_for(STRONG), strategy_factory=alternator, quick=True)
    b = run_validation(
        cfg, frames_for(STRONG), strategy_factory=alternator, quick=True, clock=SimClock(CLOCK_AT)
    )
    assert a.generated_at != b.generated_at  # wall clock against SimClock
    assert b.generated_at == "2031-07-04T12:00:00+00:00"
    assert a.payload_json() == b.payload_json()
    assert a.payload_hash() == b.payload_hash()
    assert a.to_json() != b.to_json()


def test_full_mode_runs_every_method() -> None:
    cfg = tiny_config()
    rep = run_validation(cfg, frames_for(STRONG), strategy_factory=alternator, quick=False)
    assert rep.quick is False
    c = rep.checks
    assert c["n_windows"] == 3  # validation.n_windows of the tiny config
    assert len(rep.walk_forward["windows"]) == 3
    assert len(rep.sensitivity["points"]) == 9  # 3 x 3 over hold_bars and weight
    assert rep.lookahead_audit == {"n_bars_checked": 3, "passed": True, "first_mismatch_ts": None}
    assert c["lookahead_passed"] is True
    assert c["sharpe"] == pytest.approx(1.719, abs=5e-4)
    assert rep.memorisation["original_sharpe"] == c["sharpe"]
    assert len(rep.memorisation["resampled_sharpes"]) == 2
    assert rep.cost_stress["multiplier"] == 2.0
    assert rep.cost_stress["sharpe_base"] == c["sharpe"]
    base, stressed = c["sharpe"], rep.cost_stress["sharpe_stressed"]
    assert base is not None and stressed is not None and stressed < base
    assert c["cost_stress_flag"] == rep.cost_stress["flag"]
    assert rep.deflated_sharpe["n_trials"] == c["n_trials"] == 1
    assert c["trials_source"] == "default"
    assert c["dsr"] == rep.deflated_sharpe["dsr"]
    assert c["probability_of_ruin"] == rep.monte_carlo["probability_of_ruin"]
    assert c["bootstrap_ci_low"] == rep.bootstrap["ci_low"]
    assert c["oos_is_ratio"] == rep.walk_forward["oos_is_ratio"]
    assert c["fraction_positive_oos"] == rep.walk_forward["fraction_positive_oos"]
    assert c["sharp_peak"] is rep.sensitivity["sharp_peak"]


def test_memorisation_runs_only_where_its_flag_can_trigger() -> None:
    cfg = tiny_config()
    quick_modest = run_validation(cfg, frames_for(MODEST), strategy_factory=alternator, quick=True)
    modest = quick_modest.checks["sharpe"]
    assert modest is not None and 0 < modest <= 1.0
    assert quick_modest.memorisation["resampled_sharpes"] == []
    assert quick_modest.memorisation["flagged"] is False
    full_modest = run_validation(cfg, frames_for(MODEST), strategy_factory=alternator, quick=False)
    assert len(full_modest.memorisation["resampled_sharpes"]) == 2  # a full run reports them
    full_negative = run_validation(
        cfg, frames_for(NEGATIVE), strategy_factory=alternator, quick=False
    )
    negative = full_negative.checks["sharpe"]
    assert negative is not None and negative < 0
    assert full_negative.memorisation["resampled_sharpes"] == []
    assert full_negative.memorisation["retained"] is None
    assert full_negative.verdict == "fail"


def test_quick_none_reads_the_config() -> None:
    cfg = tiny_config(validation={"quick": True})
    rep = run_validation(cfg, frames_for(MODEST), strategy_factory=alternator)
    assert rep.quick is True
    assert rep.lookahead_audit["n_bars_checked"] == 3


def test_leaky_strategy_fails_with_the_mismatch_in_the_reason() -> None:
    register_peek()
    cfg = tiny_config("peeker")
    rep = run_validation(
        cfg, frames_for(STRONG), strategy_factory=lambda p: Peeker(NoParams(**p)), quick=True
    )
    assert rep.verdict == "fail"
    first = rep.lookahead_audit["first_mismatch_ts"]
    assert first is not None
    assert rep.checks["lookahead_passed"] is False
    reason = [r for r in rep.reasons if r.startswith("fail: lookahead audit: ")]
    assert len(reason) == 1
    assert f"at {first} changed from" in reason[0]
    assert reason[0].endswith("a feature or the strategy reads bars it could not have seen")
    assert rep.sensitivity["axes"] == []  # no parameters: only the centre is evaluated
    assert len(rep.sensitivity["points"]) == 1


def test_a_full_period_backtest_that_cannot_run_is_a_config_error() -> None:
    later = tiny_frames(n=50, start=datetime(2030, 1, 1, tzinfo=UTC))
    with pytest.raises(ConfigError, match="the full-period backtest could not run"):
        run_validation(tiny_config(), later, strategy_factory=alternator, quick=True)


def test_invalid_configured_parameters_are_a_config_error() -> None:
    cfg = make_run_config(strategy={"name": "sma_cross", "params": {"fast": 30, "slow": 10}})
    with pytest.raises(ConfigError, match="fast"):
        run_validation(cfg, tiny_frames(), quick=True)


def test_registry_strategy_with_its_market_meta_and_explicit_params_first() -> None:
    cfg = make_run_config(
        strategy={"name": "sma_cross", "params": {"slow": 12, "fast": 5}},
        validation={"n_windows": 2, "mc_resamples": 20, "bootstrap_resamples": 20},
    )
    rep = run_validation(cfg, frames_for(STRONG), quick=True)
    assert rep.strategy == "sma_cross"
    assert rep.params == {"fast": 5, "slow": 12, "max_positions": 20}
    assert rep.sensitivity["axes"] == ["slow", "fast"]  # set in the config, in config order
    assert rep.checks["n_windows"] == 2
    assert rep.run_id == run_id_for(cfg, "sma_cross")


def test_a_given_backtest_result_and_meta_are_reused() -> None:
    cfg = make_run_config(strategy={"name": "sma_cross", "params": {"fast": 5, "slow": 12}})
    frames = frames_for(STRONG)
    res = run_backtest(cfg, frames=frames)
    meta = {s: default_meta(s, "crypto") for s in TINY_SYMBOLS}
    full_runs: list[Any] = []
    original = Backtester.run

    def spy(self: Backtester, start: Any = None, end: Any = None) -> Any:
        if start is None and end is None and self.cfg is cfg and self.frames is frames:
            full_runs.append(self.strategy.params)
        return original(self, start, end)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(Backtester, "run", spy)
        rep = run_validation(
            cfg,
            frames,
            result=res,
            meta=meta,
            quick=True,
            n_trials=4,
        )
    assert rep.run_id == res.run_id
    assert rep.checks["sharpe"] == pytest.approx(res.metrics["sharpe"])
    centre = {"fast": 5, "slow": 12, "max_positions": 20}
    assert full_runs  # the spy sees the sensitivity neighbours' full-period runs
    assert all(p.model_dump() != centre for p in full_runs)  # but never the centre's
    assert rep.trials == {"n_trials": 4, "source": "cli", "sharpe_variance": None}


def test_validation_n_trials_counts_as_an_explicit_count() -> None:
    cfg = tiny_config(validation={"n_trials": 5})
    rep = run_validation(cfg, frames_for(MODEST), strategy_factory=alternator, quick=True)
    assert (rep.trials["n_trials"], rep.trials["source"]) == (5, "cli")
    flagged = run_validation(
        cfg, frames_for(MODEST), strategy_factory=alternator, quick=True, n_trials=9
    )
    assert flagged.trials["n_trials"] == 9  # the CLI flag overrides the config


def test_ledger_records_this_run_before_counting(tmp_path: Path) -> None:
    cfg = tiny_config()
    ledger = SqliteRunLedger(tmp_path / "ledger.db")
    frames = frames_for(MODEST)
    first = run_validation(cfg, frames, strategy_factory=alternator, quick=True, ledger=ledger)
    second = run_validation(cfg, frames, strategy_factory=alternator, quick=True, ledger=ledger)
    rows = ledger.list_runs("alternator")
    assert sorted(r["kind"] for r in rows) == ["backtest", "validation", "validation"]
    assert {r["verdict"] for r in rows if r["kind"] == "validation"} == {first.verdict}
    assert all(r["sharpe_per_bar"] is not None for r in rows)
    assert first.trials == {"n_trials": 1, "source": "ledger", "sharpe_variance": None}
    assert first.payload_json() == second.payload_json()  # a re-run reads the same count
    fingerprints = {r["data_fingerprint"] for r in rows}  # hashed from the frames
    assert len(fingerprints) == 1 and None not in fingerprints


def test_tuned_grid_counts_as_trials_and_is_recorded_as_a_sweep(tmp_path: Path) -> None:
    cfg = tiny_config()
    ledger = SqliteRunLedger(tmp_path / "ledger.db")
    grid: list[dict[str, Any]] = [
        {"hold_bars": h, "weight": w} for h in (2, 3, 4) for w in (0.5, 1.0)
    ]
    grid.append({"hold_bars": 0})  # invalid: skipped, never recorded
    rep = run_validation(
        cfg,
        frames_for(STRONG),
        strategy_factory=alternator,
        quick=True,
        ledger=ledger,
        grid=grid,
        data_fingerprint="data-fp",
    )
    rows = ledger.list_runs("alternator")
    sweeps = [r for r in rows if r["kind"] == "sweep"]
    assert len(sweeps) == 6
    assert {r["data_fingerprint"] for r in rows} == {"data-fp"}
    # The centre {hold_bars 3, weight 1.0} is one of the grid points: no separate backtest row.
    assert sorted({r["kind"] for r in rows}) == ["sweep", "validation"]
    # An explicit grid of 7 beats the ledger's 6 distinct sets; 6 trials give a variance.
    assert rep.trials["source"] == "sweep"
    assert rep.trials["n_trials"] == 7
    assert rep.trials["sharpe_variance"] is not None
    assert "Sharpe variance" in rep.trials_text()
    assert {tuple(sorted(w["params"].items())) for w in rep.walk_forward["windows"]} <= {
        tuple(sorted(c.items())) for c in grid[:6]
    }


def test_grid_without_a_ledger_tunes_in_sample() -> None:
    cfg = tiny_config()
    grid = [{"hold_bars": 2}, {"hold_bars": 5}]
    rep = run_validation(
        cfg, frames_for(STRONG), strategy_factory=alternator, grid=grid, quick=True
    )
    assert rep.trials == {"n_trials": 2, "source": "sweep", "sharpe_variance": None}
    for w in rep.walk_forward["windows"]:
        assert w["params"] in ({"hold_bars": 2, "weight": 1.0}, {"hold_bars": 5, "weight": 1.0})


class SpikeParams(StrategyParams):
    """One integer whose chosen value is the only good one."""

    period: int = Field(default=10, ge=1, le=100, description="Only 10 trades")


class Spike(Strategy):
    """Long everything at ``period == 10``, flat at any other value: a planted peak."""

    name = "spike"
    Params = SpikeParams
    description = "Test fixture: a sharp peak at the chosen parameter."
    params: SpikeParams

    @property
    def requires(self) -> list[str]:
        """One cheap feature."""
        return ["ret_1"]

    def on_bar(self, ctx: BarContext) -> dict[str, float]:
        """Hold everything at the chosen value, nothing elsewhere."""
        if self.params.period != 10:
            return {}
        return dict.fromkeys(sorted(ctx.features), 1.0 / len(ctx.features))


def test_planted_peak_is_a_caution_with_its_numbers() -> None:
    cfg = tiny_config("spike")
    rep = run_validation(
        cfg,
        tiny_frames(2.0),
        strategy_factory=lambda p: Spike(SpikeParams(**p)),
        quick=False,
    )
    s = rep.sensitivity
    assert s["sharp_peak"] is True
    assert s["axes"] == ["period"]
    assert [p["params"]["period"] for p in s["points"]] == [8, 10, 12]
    assert s["centre"] is not None and s["centre"] > 0
    assert s["min_neighbour"] == 0.0
    assert rep.checks["sharp_peak"] is True
    peak = [r for r in rep.reasons if "sharp peak" in r]
    assert peak == [
        "caution: parameter sensitivity shows a sharp peak; a neighbour keeps 0% of the centre "
        f"Sharpe {s['centre']:.2f} (minimum 50%)"
    ]


@pytest.mark.parametrize("n_windows", [3, 8])
def test_d05_feature_builds_do_not_depend_on_the_window_count(
    n_windows: int, feature_builds: list[int]
) -> None:
    # Builds: the centre 1, the valid sensitivity neighbours 5 (of the 3 x 3 grid over hold_bars
    # and weight, weight 1.2 is invalid), memorisation 2, cost stress 1, and the audit 1 + 2 per
    # cut (3 cuts, truncated and perturbed). The walk-forward windows add none.
    cfg = tiny_config(validation={"n_windows": n_windows})
    rep = run_validation(cfg, frames_for(STRONG), strategy_factory=alternator, quick=False)
    assert rep.checks["n_windows"] == n_windows
    assert sum(p["sharpe"] is not None for p in rep.sensitivity["points"]) == 6
    assert len(feature_builds) == 1 + 5 + 2 + 1 + 1 + 2 * 3
