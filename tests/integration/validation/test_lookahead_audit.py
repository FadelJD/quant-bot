"""Lookahead audit (I3) on the quickstart bars: real strategies pass, a leaky one fails (D28)."""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

import pandas as pd
import pytest
import structlog

from kestrel.backtest.runner import load_frames
from kestrel.config import RunConfig, load_run_config
from kestrel.strategies.base import Strategy, build_strategy
from kestrel.strategies.xs_rank import XsRank, XsRankParams
from kestrel.validation import lookahead_audit, run_validation
from kestrel.validation.runner import QUICK_AUDIT_BARS
from tests.unit.validation.support import NoParams, Peeker, config, register_peek


def quickstart(project: Path) -> tuple[RunConfig, dict[str, pd.DataFrame]]:
    cfg = load_run_config(project / "configs" / "quickstart_synthetic.yaml")
    return cfg, load_frames(cfg, root=project)


def test_leaky_strategy_fails_the_audit_and_the_validation(kestrel_project: Path) -> None:
    register_peek()
    cfg, frames = quickstart(kestrel_project)
    leaky = lookahead_audit(cfg, frames, lambda: Peeker(NoParams()), n_bars=5)
    first = leaky.section["first_mismatch_ts"]
    assert leaky.section["passed"] is False
    assert leaky.section["n_bars_checked"] == 5
    assert leaky.mismatch is not None and leaky.mismatch.key == "targets"
    assert first == pd.Timestamp(leaky.mismatch.cut).isoformat()  # caught at the first cut
    rep = run_validation(
        config("peeker"),
        frames,
        strategy_factory=lambda p: Peeker(NoParams(**p)),
        quick=True,
        root=kestrel_project,
    )
    assert rep.verdict == "fail"
    assert rep.lookahead_audit["first_mismatch_ts"] is not None
    reason = [r for r in rep.reasons if r.startswith("fail: lookahead audit: ")]
    assert len(reason) == 1 and rep.lookahead_audit["first_mismatch_ts"] in reason[0]


@pytest.mark.parametrize("name", ["sma_cross", "boll_revert"])
def test_spec_strategies_pass_the_audit(kestrel_project: Path, name: str) -> None:
    cfg, frames = quickstart(kestrel_project)
    result = lookahead_audit(
        cfg,
        frames,
        lambda: build_strategy(name, cfg.strategy.params_for(name)),
        n_bars=QUICK_AUDIT_BARS,
        perturb=name == "sma_cross",
    )
    assert result.section == {
        "n_bars_checked": QUICK_AUDIT_BARS,
        "passed": True,
        "first_mismatch_ts": None,
    }


def xs_rank_params(project: Path) -> dict[str, Any]:
    return {"model_dir": str(project / "artifacts" / "models")}


@pytest.mark.slow
def test_d28_xs_rank_passes_the_audit(kestrel_project: Path) -> None:
    # D28: xs_rank failed its own audit on the quickstart (a false lookahead).
    cfg, frames = quickstart(kestrel_project)
    params = xs_rank_params(kestrel_project)
    result = lookahead_audit(
        cfg,
        frames,
        lambda: build_strategy("xs_rank", params),
        n_bars=QUICK_AUDIT_BARS,
        perturb=False,
    )
    assert result.section == {
        "n_bars_checked": QUICK_AUDIT_BARS,
        "passed": True,
        "first_mismatch_ts": None,
    }


class ModuleHoldingXsRank(XsRank):
    """``xs_rank`` as it was before D28: it holds the LightGBM module, so it cannot be deep-copied
    and the engine resets it between runs with ``load_state``."""

    def __init__(self, params: XsRankParams) -> None:
        super().__init__(params)
        import lightgbm

        self.held_module = lightgbm


@pytest.mark.slow
def test_d28_audit_recorder_resets_a_strategy_restored_by_load_state(
    kestrel_project: Path,
) -> None:
    cfg, frames = quickstart(kestrel_project)
    params = XsRankParams(**xs_rank_params(kestrel_project))

    def make() -> Strategy:
        return ModuleHoldingXsRank(params)

    with pytest.raises(TypeError):
        copy.deepcopy(make())
    with structlog.testing.capture_logs() as logs:
        result = lookahead_audit(cfg, frames, make, n_bars=3, perturb=False)
    assert any(e["event"] == "strategy_not_copyable" for e in logs)
    assert result.section == {"n_bars_checked": 3, "passed": True, "first_mismatch_ts": None}
