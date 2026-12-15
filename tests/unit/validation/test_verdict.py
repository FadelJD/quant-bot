"""The verdict rule table (spec section 10 "Verdict", plan 03a item 11).

``fail`` if the deflated Sharpe probability is below 0.90, the OOS/IS ratio below 0.3, the overfit
pattern matches, or there are fewer than 30 trades (plus no walk-forward edge, a lookahead and a
cost-stress sign flip); ``caution`` if any single check is marginal; ``pass`` otherwise. Each
reason is one sentence with the number and the threshold; fail reasons come first.
"""

from __future__ import annotations

from typing import Any

import pytest

from kestrel.config import ValidationConfig
from kestrel.validation.schema import CostStress, Sensitivity, Trials, WalkForward
from kestrel.validation.verdict import FRACTION_POSITIVE_CAUTION, PASS_REASON, decide
from tests.unit.validation.support import clean_checks

V = ValidationConfig()


def walk(is_mean: float | None, oos_mean: float | None) -> WalkForward:
    return {
        "mode": "rolling",
        "windows": [],
        "is_sharpe_mean": is_mean,
        "oos_sharpe_mean": oos_mean,
        "oos_is_ratio": None,
        "fraction_positive_oos": None,
        "fraction_positive": None,
    }


def stress(base: float | None, stressed: float | None, flag: str) -> CostStress:
    return {
        "multiplier": 2.0,
        "sharpe_base": base,
        "sharpe_stressed": stressed,
        "flag": flag,  # type: ignore[typeddict-item]
    }


def peak(centre: float | None, lowest: float | None) -> Sensitivity:
    return {
        "centre": centre,
        "min_neighbour": lowest,
        "sharp_peak": True,
        "axes": ["fast", "slow"],
        "points": [],
    }


def test_defaults_are_the_spec_thresholds() -> None:
    assert (V.dsr_fail, V.dsr_caution) == (0.90, 0.95)
    assert (V.oos_is_ratio_fail, V.oos_is_ratio_caution) == (0.3, 0.5)
    assert V.min_trades == 30
    assert V.sensitivity_drop == 0.5
    assert V.ruin_probability_caution == 0.05
    assert FRACTION_POSITIVE_CAUTION == 0.5


def test_clean_checks_pass() -> None:
    assert decide(clean_checks(), V) == ("pass", [PASS_REASON])
    assert PASS_REASON == "pass: every check is within its threshold"


RULES: list[tuple[str, dict[str, Any], dict[str, Any], str, str]] = [
    # (id, checks overrides, decide() keywords, verdict, the exact first reason)
    (
        "too-few-trades",
        {"n_round_trips": 12, "n_trades": 24},
        {},
        "fail",
        "fail: only 12 round trips (24 fills), below the minimum of 30 trades",
    ),
    (
        "29-round-trips",
        {"n_round_trips": 29},
        {},
        "fail",
        "fail: only 29 round trips (120 fills), below the minimum of 30 trades",
    ),
    (
        "dsr-below-fail",
        {"dsr": 0.71},
        {},
        "fail",
        "fail: deflated Sharpe probability 0.71 is below the 0.90 threshold "
        "(3 trials, from the trial ledger)",
    ),
    (
        "dsr-missing",
        {"dsr": None},
        {},
        "fail",
        "fail: the deflated Sharpe probability could not be computed (too few returns)",
    ),
    (
        "dsr-just-below-fail",
        {"dsr": 0.8999, "n_trials": 1, "trials_source": "default"},
        {},
        "fail",
        "fail: deflated Sharpe probability 0.8999 is below the 0.90 threshold "
        "(1 trial, no trial count known, assumed 1)",
    ),
    (
        "dsr-at-fail-is-caution",
        {"dsr": 0.90, "n_trials": 6, "trials_source": "sweep"},
        {},
        "caution",
        "caution: deflated Sharpe probability 0.90 is below the 0.95 threshold "
        "(6 trials, the size of the tuned parameter grid)",
    ),
    (
        "dsr-below-caution",
        {"dsr": 0.93, "trials_source": "cli"},
        {"trials": {"n_trials": 3, "source": "cli", "sharpe_variance": 0.002}},
        "caution",
        "caution: deflated Sharpe probability 0.93 is below the 0.95 threshold "
        "(3 trials, given explicitly, ledger Sharpe variance)",
    ),
    (
        "dsr-just-below-caution",
        {"dsr": 0.9499996},
        {},
        "caution",
        "caution: deflated Sharpe probability 0.9500 is below the 0.95 threshold "
        "(3 trials, from the trial ledger)",
    ),
    (
        "no-walk-forward",
        {"n_windows": 0, "oos_is_ratio": None, "fraction_positive_oos": None},
        {},
        "caution",
        "caution: walk-forward could not run: too few bars for the requested windows",
    ),
    (
        "no-edge-in-walk-forward",
        {"oos_is_ratio": None},
        {"walk_forward": walk(-0.2, -0.1)},
        "fail",
        "fail: walk-forward shows no edge: the mean in-sample and out-of-sample Sharpes are "
        "not positive (in-sample -0.20, out-of-sample -0.10)",
    ),
    (
        "no-edge-zero-oos",
        {"oos_is_ratio": None},
        {"walk_forward": walk(-0.2, 0.0)},
        "fail",
        "fail: walk-forward shows no edge: the mean in-sample and out-of-sample Sharpes are "
        "not positive (in-sample -0.20, out-of-sample 0.00)",
    ),
    (
        "no-edge-no-section",
        {"oos_is_ratio": None},
        {},
        "fail",
        "fail: walk-forward shows no edge: the mean in-sample and out-of-sample Sharpes are "
        "not positive",
    ),
    (
        "ratio-undefined-positive-oos",
        {"oos_is_ratio": None},
        {"walk_forward": walk(-0.3, 0.4)},
        "caution",
        "caution: the mean in-sample walk-forward Sharpe is not positive, so the OOS/IS ratio is "
        "undefined (in-sample -0.30, out-of-sample 0.40)",
    ),
    (
        "ratio-below-fail",
        {"oos_is_ratio": 0.12},
        {"walk_forward": walk(1.0, 0.12)},
        "fail",
        "fail: walk-forward OOS/IS Sharpe ratio 0.12 is below the 0.30 threshold "
        "(in-sample 1.00, out-of-sample 0.12)",
    ),
    (
        "ratio-at-fail-is-caution",
        {"oos_is_ratio": 0.3},
        {},
        "caution",
        "caution: walk-forward OOS/IS Sharpe ratio 0.30 is below the 0.50 threshold",
    ),
    (
        "ratio-below-caution",
        {"oos_is_ratio": 0.4},
        {},
        "caution",
        "caution: walk-forward OOS/IS Sharpe ratio 0.40 is below the 0.50 threshold",
    ),
    (
        "ratio-just-below-caution",
        {"oos_is_ratio": 0.4999},
        {},
        "caution",
        "caution: walk-forward OOS/IS Sharpe ratio 0.4999 is below the 0.50 threshold",
    ),
    (
        "implausible",
        {"implausible": True, "implausible_reason": "annualised Sharpe 13.01 is above 5.00"},
        {},
        "fail",
        "fail: annualised Sharpe 13.01 is above 5.00",
    ),
    (
        "implausible-without-reason",
        {"implausible": True},
        {},
        "fail",
        "fail: implausible performance",
    ),
    (
        "memorised",
        {"memorisation": True, "memorisation_reason": "Sharpe falls (-7% kept)"},
        {},
        "fail",
        "fail: Sharpe falls (-7% kept)",
    ),
    (
        "memorised-without-reason",
        {"memorisation": True},
        {},
        "fail",
        "fail: the edge vanishes on resampled prices",
    ),
    (
        "lookahead",
        {"lookahead_passed": False},
        {"lookahead_detail": "target weight X at 2024 changed", "lookahead_checked": 20},
        "fail",
        "fail: lookahead audit: target weight X at 2024 changed; a feature or the strategy reads "
        "bars it could not have seen",
    ),
    (
        "lookahead-without-detail",
        {"lookahead_passed": False},
        {},
        "fail",
        "fail: lookahead audit: targets changed when later bars were removed; a feature or the "
        "strategy reads bars it could not have seen",
    ),
    (
        "lookahead-checked-nothing",
        {},
        {"lookahead_checked": 0},
        "caution",
        "caution: the lookahead audit checked no bar (the period is too short)",
    ),
    (
        "cost-stress-sign-flip",
        {"cost_stress_flag": "fail"},
        {"cost_stress": stress(0.8, -0.1, "fail")},
        "fail",
        "fail: Sharpe turns from 0.80 to -0.10 at 2.0x fees and slippage; the edge does not "
        "survive higher costs",
    ),
    (
        "cost-stress-halved",
        {"cost_stress_flag": "caution"},
        {"cost_stress": stress(0.8, 0.3, "caution")},
        "caution",
        "caution: Sharpe falls from 0.80 to 0.30 at 2.0x fees and slippage, below half the base",
    ),
    (
        "cost-stress-could-not-run",
        {"cost_stress_flag": "caution"},
        {"cost_stress": stress(0.8, None, "caution")},
        "caution",
        "caution: the 2.0x cost stress run could not run",
    ),
    (
        "fraction-positive",
        {"fraction_positive_oos": 1 / 3},
        {},
        "caution",
        "caution: only 33% of walk-forward windows have a positive out-of-sample return "
        "(threshold 50%)",
    ),
    (
        "fraction-just-below",
        {"fraction_positive_oos": 0.499},
        {},
        "caution",
        "caution: only 49.90% of walk-forward windows have a positive out-of-sample return "
        "(threshold 50%)",
    ),
    (
        "sharp-peak",
        {"sharp_peak": True},
        {"sensitivity": peak(1.0, 0.3)},
        "caution",
        "caution: parameter sensitivity shows a sharp peak; a neighbour keeps 30% of the centre "
        "Sharpe 1.00 (minimum 50%)",
    ),
    (
        "sharp-peak-without-section",
        {"sharp_peak": True},
        {},
        "caution",
        "caution: parameter sensitivity shows a sharp peak",
    ),
    (
        "sharp-peak-without-numbers",
        {"sharp_peak": True},
        {"sensitivity": peak(None, 0.3)},
        "caution",
        "caution: parameter sensitivity shows a sharp peak",
    ),
    (
        "bootstrap-includes-zero",
        {"bootstrap_ci_low": -0.68},
        {},
        "caution",
        "caution: bootstrap 95% interval on Sharpe includes zero (low -0.68)",
    ),
    (
        "bootstrap-low-at-zero",
        {"bootstrap_ci_low": 0.0},
        {},
        "caution",
        "caution: bootstrap 95% interval on Sharpe includes zero (low 0.00)",
    ),
    (
        "bootstrap-no-interval",
        {"bootstrap_ci_low": None, "bootstrap_n_obs": 8},
        {},
        "caution",
        "caution: too few returns (8) for a block bootstrap interval",
    ),
    (
        "ruin",
        {"probability_of_ruin": 0.2},
        {"ruin_drawdown": 0.15},
        "caution",
        "caution: Monte Carlo probability of a 15% drawdown is 20%, above the 5% threshold",
    ),
    (
        "ruin-just-above",
        {"probability_of_ruin": 0.0504},
        {},
        "caution",
        "caution: Monte Carlo probability is 5.04%, above the 5% threshold",
    ),
]


@pytest.mark.parametrize(
    ("over", "kwargs", "verdict", "reason"),
    [pytest.param(o, k, v, r, id=i) for i, o, k, v, r in RULES],
)
def test_rule_table(
    over: dict[str, Any], kwargs: dict[str, Any], verdict: str, reason: str
) -> None:
    got, reasons = decide(clean_checks(**over), V, **kwargs)
    assert got == verdict
    assert reasons == [reason]


@pytest.mark.parametrize(
    ("over", "kwargs"),
    [
        ({"n_round_trips": 30}, {}),  # 30 trades is enough
        ({"dsr": 0.95}, {}),  # at the caution threshold is not below it
        ({"oos_is_ratio": 0.5}, {}),
        ({"fraction_positive_oos": 0.5}, {}),
        ({"fraction_positive_oos": None}, {}),
        ({"probability_of_ruin": 0.05}, {}),  # at the threshold is not above it
        ({"probability_of_ruin": None}, {}),
        ({"bootstrap_ci_low": 1e-9}, {}),
        ({}, {"lookahead_checked": 20}),
        ({}, {"lookahead_checked": None}),
        ({"cost_stress_flag": "ok"}, {"cost_stress": stress(0.8, 0.5, "ok")}),
    ],
)
def test_boundaries_that_pass(over: dict[str, Any], kwargs: dict[str, Any]) -> None:
    assert decide(clean_checks(**over), V, **kwargs) == ("pass", [PASS_REASON])


@pytest.mark.parametrize(
    "over",
    [
        pytest.param({"n_round_trips": 3}, id="trades"),
        pytest.param({"dsr": 0.5}, id="dsr"),
        pytest.param({"dsr": None}, id="dsr-missing"),
        pytest.param({"oos_is_ratio": 0.1}, id="ratio"),
        pytest.param({"oos_is_ratio": None}, id="no-walk-forward-edge"),
        pytest.param({"implausible": True}, id="implausible"),
        pytest.param({"memorisation": True}, id="memorised"),
        pytest.param({"lookahead_passed": False}, id="lookahead"),
        pytest.param({"cost_stress_flag": "fail"}, id="cost-stress-sign-flip"),
    ],
)
def test_every_fail_rule_fails_from_the_checks_alone(over: dict[str, Any]) -> None:
    # decide() applies the rules to the flat checks; the optional sections only put numbers into
    # the reasons, so a caller holding just a saved checks section gets the same verdict.
    verdict, reasons = decide(clean_checks(**over), V)
    assert verdict == "fail"
    assert len(reasons) == 1
    assert reasons[0].startswith("fail: ")


def test_cost_stress_reason_without_the_section() -> None:
    _, reasons = decide(clean_checks(cost_stress_flag="fail"), V)
    assert reasons == [
        "fail: the Sharpe turns negative at stressed fees and slippage; the edge does not "
        "survive higher costs"
    ]


def test_fail_reasons_come_first_in_rule_order() -> None:
    checks = clean_checks(
        n_round_trips=5,
        n_trades=9,
        dsr=0.5,
        oos_is_ratio=0.1,
        implausible=True,
        implausible_reason="too good",
        memorisation=True,
        memorisation_reason="memorised",
        lookahead_passed=False,
        cost_stress_flag="fail",
        fraction_positive_oos=0.2,
        sharp_peak=True,
        bootstrap_ci_low=-1.0,
        probability_of_ruin=0.5,
    )
    verdict, reasons = decide(checks, V, cost_stress=stress(0.5, -0.5, "fail"))
    assert verdict == "fail"
    assert [r.split(":")[0] for r in reasons] == ["fail"] * 7 + ["caution"] * 4
    order = ["round trips", "deflated", "OOS/IS", "too good", "memorised", "lookahead", "turns"]
    assert [next(i for i, r in enumerate(reasons) if k in r) for k in order] == list(range(7))
    assert "walk-forward windows" in reasons[7]
    assert "sharp peak" in reasons[8]
    assert "bootstrap" in reasons[9]
    assert "Monte Carlo" in reasons[10]


def test_a_caution_alone_never_fails_and_cautions_keep_their_order() -> None:
    verdict, reasons = decide(clean_checks(dsr=0.93, sharp_peak=True, bootstrap_ci_low=-0.1), V)
    assert verdict == "caution"
    assert [r.split(" ")[1] for r in reasons] == ["deflated", "parameter", "bootstrap"]


def test_thresholds_come_from_the_config() -> None:
    strict = ValidationConfig(min_trades=100, dsr_fail=0.995, oos_is_ratio_fail=0.9)
    verdict, reasons = decide(clean_checks(), strict)
    assert verdict == "fail"
    assert reasons[0] == "fail: only 60 round trips (120 fills), below the minimum of 100 trades"
    assert "below the 0.99 threshold" in reasons[1] or "below the 1.00 threshold" in reasons[1]
    assert "OOS/IS Sharpe ratio 0.80 is below the 0.90 threshold" in reasons[2]


def test_trials_text_uses_the_source_name_and_plural() -> None:
    trials: Trials = {"n_trials": 9, "source": "ledger", "sharpe_variance": None}
    _, reasons = decide(clean_checks(dsr=0.5, n_trials=9), V, trials=trials)
    assert reasons[0].endswith("(9 trials, from the trial ledger)")
    _, unknown = decide(clean_checks(dsr=0.5, trials_source="other"), V)
    assert unknown[0].endswith("(3 trials, other)")
