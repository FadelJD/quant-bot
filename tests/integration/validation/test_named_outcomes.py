"""The three named validation tests of spec section 10, with the numbers of ``docs/handoff/03a.md``.

- The overfit fixture (``tests/fixtures/overfit_strategy.py``) must produce ``fail``.
- A random-walk strategy (coin-flip signals) must produce ``fail`` or ``caution``, never ``pass``,
  across 20 seeds.
- A known-good synthetic signal (a planted drift the strategy is designed to catch) must produce
  ``pass``.

Full mode is what ``kestrel validate`` runs; quick mode is the check after ``kestrel backtest``.
Both feed the run gate (they share the config fingerprint), so both are asserted. The recipes are
copied from ``scripts/checks/03a.py`` (``tests/unit/validation/support.py``); every seed is fixed.
Numbers recorded to four decimals are asserted to within half a unit of the last decimal.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pandas as pd
import pytest

from kestrel.backtest.runner import load_frames
from kestrel.config import load_run_config
from kestrel.strategies.base import Strategy
from kestrel.validation import ValidationReport, run_validation
from tests.unit.validation.support import (
    coin_flip,
    config,
    drift_frames,
    load_overfit_module,
    random_walk_frames,
)

FOUR_DP = 5e-5
"""Half a unit in the fourth decimal: the precision of the recorded numbers."""

MODES = [pytest.param(False, id="full"), pytest.param(True, id="quick")]


def quickstart_frames(project: Path) -> dict[str, pd.DataFrame]:
    """The quickstart bars of a fresh ``kestrel init`` folder (5 symbols, 2022 to 2025)."""
    cfg = load_run_config(project / "configs" / "quickstart_synthetic.yaml")
    return load_frames(cfg, root=project)


# --------------------------------------------------------------------------- overfit fixture


@pytest.mark.slow
@pytest.mark.parametrize("quick", MODES)
def test_overfit_fixture_fails(kestrel_project: Path, quick: bool) -> None:
    frames = quickstart_frames(kestrel_project)
    module = load_overfit_module()

    def factory(params: dict[str, Any]) -> Strategy:
        strategy: Strategy = module.OverfitStrategy(
            module.OverfitParams(**params), frames, timeframe="1d"
        )
        return strategy

    rep = run_validation(
        config("overfit_lookup"),
        frames,
        strategy_factory=factory,
        root=kestrel_project,
        quick=quick,
    )
    assert rep.verdict == "fail", rep.reasons
    c = rep.checks
    assert rep.params == {"top_fraction": 0.3}
    assert c["sharpe"] == pytest.approx(13.0124, abs=FOUR_DP)
    assert c["n_round_trips"] == 3082
    assert c["dsr"] == pytest.approx(1.0, abs=FOUR_DP)
    # The overfit pattern is what catches it: implausible numbers and memorised dates.
    assert c["implausible"] is True
    assert c["memorisation"] is True
    assert rep.reasons[0] == (
        "fail: annualised Sharpe 13.01 is above the plausibility ceiling of 5.00; lookahead or "
        "memorised dates are the usual cause"
    )
    assert c["memorisation_reason"].startswith("Sharpe falls from 13.01 to a median of -")
    assert rep.reasons[1] == f"fail: {c['memorisation_reason']}"
    assert [r.split(":")[0] for r in rep.reasons] == ["fail", "fail", "caution"]
    assert "Monte Carlo probability of a 15% drawdown" in rep.reasons[2]
    # The deflated Sharpe, the walk-forward and the bootstrap alone would have passed it, and the
    # audit cannot see a lookup table built before the backtest.
    assert c["dsr"] is not None and c["dsr"] >= 0.95
    assert c["oos_is_ratio"] is not None and c["oos_is_ratio"] >= 0.5
    assert c["bootstrap_ci_low"] is not None and c["bootstrap_ci_low"] > 0
    assert c["lookahead_passed"] is True
    memo = rep.memorisation
    if quick:
        assert len(memo["resampled_sharpes"]) == 2
        assert memo["retained"] == pytest.approx(-0.0943, abs=FOUR_DP)
        assert c["oos_is_ratio"] == pytest.approx(0.9903, abs=FOUR_DP)
    else:
        assert len(memo["resampled_sharpes"]) == 5
        assert memo["retained"] == pytest.approx(-0.0715, abs=FOUR_DP)
        assert c["oos_is_ratio"] == pytest.approx(1.0024, abs=FOUR_DP)
        assert c["probability_of_ruin"] == pytest.approx(0.364)
        assert "to a median of -0.93 on block-resampled price paths" in c["memorisation_reason"]


# --------------------------------------------------------------------------- planted drift


@pytest.mark.slow
@pytest.mark.parametrize("quick", MODES)
def test_planted_drift_passes(quick: bool) -> None:
    rep = run_validation(config("sma_cross", {"fast": 5, "slow": 20}), drift_frames(), quick=quick)
    assert rep.verdict == "pass", rep.reasons
    assert rep.reasons == ["pass: every check is within its threshold"]
    c = rep.checks
    assert c["sharpe"] == pytest.approx(2.2830, abs=FOUR_DP)
    assert c["dsr"] == pytest.approx(1.0, abs=FOUR_DP)
    assert c["n_round_trips"] == 528
    assert c["cost_stress_flag"] == "ok"
    assert c["lookahead_passed"] is True
    assert not (c["implausible"] or c["memorisation"] or c["sharp_peak"])
    if quick:
        assert c["oos_is_ratio"] == pytest.approx(1.0676, abs=FOUR_DP)
        assert c["bootstrap_ci_low"] == pytest.approx(0.8309, abs=FOUR_DP)
    else:
        assert c["oos_is_ratio"] == pytest.approx(1.0848, abs=FOUR_DP)
        assert c["fraction_positive_oos"] == pytest.approx(5 / 6)
        assert c["bootstrap_ci_low"] == pytest.approx(0.7604, abs=FOUR_DP)
        assert c["probability_of_ruin"] == pytest.approx(0.005)
        assert rep.memorisation["retained"] == pytest.approx(0.986, abs=5e-4)


# --------------------------------------------------------------------------- random walk

RANDOM_WALK: dict[int, tuple[str, float, float, str]] = {
    # seed: (full verdict, Sharpe, DSR, quick verdict), docs/handoff/03a.md
    0: ("fail", 1.0236, 0.9799, "caution"),
    1: ("fail", 0.3312, 0.7460, "fail"),
    2: ("fail", -0.3159, 0.2638, "fail"),
    3: ("fail", 0.3158, 0.7364, "fail"),
    4: ("fail", 0.1956, 0.6521, "fail"),
    5: ("fail", 0.5925, 0.8820, "fail"),
    # Seeds 6 and 18 moved slightly with the risk gross-fit fix (6f3a0ca); verdicts unchanged.
    6: ("caution", 0.9534, 0.9713, "caution"),  # was 0.9538 / 0.9714
    7: ("caution", 0.8877, 0.9618, "caution"),
    8: ("fail", 0.3106, 0.7329, "fail"),
    9: ("fail", 0.3500, 0.7579, "fail"),
    10: ("fail", -0.6617, 0.0929, "fail"),
    11: ("caution", 1.1244, 0.9880, "caution"),
    12: ("caution", 1.1077, 0.9867, "caution"),
    13: ("fail", 0.2923, 0.7207, "fail"),
    14: ("fail", -0.0846, 0.4328, "fail"),
    15: ("caution", 0.9099, 0.9661, "caution"),
    16: ("caution", 0.7772, 0.9405, "caution"),
    17: ("fail", 0.3537, 0.7607, "fail"),
    18: ("caution", 0.6842, 0.9150, "caution"),  # was 0.6822 / 0.9143
    19: ("fail", -0.8278, 0.0489, "fail"),
}


def random_walk_report(seed: int, quick: bool) -> ValidationReport:
    return run_validation(
        config("coin_flip", {"coin_seed": seed, "hold_bars": 5}),
        random_walk_frames(seed),
        strategy_factory=coin_flip,
        quick=quick,
    )


def test_the_recorded_table_covers_20_seeds_and_no_pass() -> None:
    assert sorted(RANDOM_WALK) == list(range(20))
    full = [row[0] for row in RANDOM_WALK.values()]
    quick = [row[3] for row in RANDOM_WALK.values()]
    assert (full.count("fail"), full.count("caution")) == (13, 7)
    assert (quick.count("fail"), quick.count("caution")) == (12, 8)


@pytest.mark.slow
@pytest.mark.parametrize("quick", MODES)
@pytest.mark.parametrize("seed", sorted(RANDOM_WALK))
def test_random_walk_never_passes(seed: int, quick: bool) -> None:
    full_verdict, sharpe, dsr, quick_verdict = RANDOM_WALK[seed]
    rep = random_walk_report(seed, quick)
    assert rep.verdict != "pass", rep.reasons  # the spec's rule
    assert rep.verdict == (quick_verdict if quick else full_verdict), rep.reasons
    assert rep.checks["sharpe"] == pytest.approx(sharpe, abs=FOUR_DP)
    assert rep.checks["dsr"] == pytest.approx(dsr, abs=FOUR_DP)
    assert rep.checks["trials_source"] == "default"
    assert rep.reasons and all(not r.startswith("pass") for r in rep.reasons)
