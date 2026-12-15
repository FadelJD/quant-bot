"""Probabilistic and deflated Sharpe (spec section 10, method 3)."""

from __future__ import annotations

import importlib
import math
from statistics import NormalDist

import pytest

from kestrel.validation.deflated_sharpe import (
    EULER_GAMMA,
    deflated_sharpe,
    estimator_variance,
    expected_max_sharpe,
    probabilistic_sharpe,
)

# The module docstring's worked example (Bailey and Lopez de Prado, 2014, numerical example):
# N = 100 trials, a best annualised Sharpe of 2.5 on T = 1250 daily returns (250 a year), skew -3,
# kurtosis 10, annualised variance of the trials' Sharpes 0.5.
SR_BAR = 2.5 / math.sqrt(250)
VARIANCE_BAR = 0.5 / 250


def test_worked_example_in_the_module_docstring() -> None:
    out = deflated_sharpe(
        SR_BAR, n_trials=100, n_obs=1250, skew=-3.0, kurt=10.0, sr_variance=VARIANCE_BAR
    )
    assert abs(SR_BAR - 0.158114) < 5e-7
    assert out["dsr"] == pytest.approx(0.900397, abs=5e-7)
    assert out["sr_star"] == pytest.approx(0.113172, abs=5e-7)
    assert out["sr_star"] * math.sqrt(250) == pytest.approx(1.789406, abs=5e-7)
    assert out["psr_vs_zero"] == pytest.approx(0.999997, abs=5e-7)
    assert out["n_trials"] == 100.0
    assert round(out["dsr"], 4) == 0.9004  # the paper's figure
    assert out["dsr"] < 0.95  # flagged: after 100 trials a 2.5 Sharpe is only ~90% likely real


def test_docstring_states_the_numbers_the_code_gives() -> None:
    # The package re-exports the function under the module's name, so import the module itself.
    doc = importlib.import_module("kestrel.validation.deflated_sharpe").__doc__ or ""
    for text in (
        "N = 100",
        "T = 1250",
        "skew -3",
        "kurtosis 10",
        "SR = 2.5 / sqrt(250) = 0.158114",
        "V = 0.5 / 250 = 0.002",
        "E[max SR] = 0.113172",
        "(1.789406 annualised)",
        "dsr 0.900397, sr_star 0.113172, psr_vs_zero 0.999997",
        "DSR of 0.9004",
    ):
        assert text in doc, text


def test_expected_maximum_sharpe_formula() -> None:
    z = NormalDist()
    a, b = z.inv_cdf(1 - 1 / 100), z.inv_cdf(1 - 1 / (100 * math.e))
    by_hand = math.sqrt(0.5) * ((1 - EULER_GAMMA) * a + EULER_GAMMA * b)
    assert expected_max_sharpe(100, 0.5) == pytest.approx(by_hand, rel=1e-12)
    assert expected_max_sharpe(100, 0.5) == pytest.approx(1.789406, abs=5e-7)
    assert expected_max_sharpe(1, 0.5) == 0.0  # one trial: nothing was selected
    assert expected_max_sharpe(0, 0.5) == 0.0
    assert expected_max_sharpe(10, 0.0) == 0.0
    assert expected_max_sharpe(10, -1.0) == 0.0
    assert expected_max_sharpe(10, 0.5) < expected_max_sharpe(1000, 0.5)


def test_probabilistic_sharpe_formula() -> None:
    sr, star, n, skew, kurt = 0.1, 0.02, 500, -0.5, 6.0
    z = (sr - star) * math.sqrt(n - 1) / math.sqrt(1 - skew * sr + (kurt - 1) / 4 * sr * sr)
    assert probabilistic_sharpe(sr, star, n, skew, kurt) == pytest.approx(NormalDist().cdf(z))
    assert probabilistic_sharpe(0.05, 0.05, 500, 0.0, 3.0) == pytest.approx(0.5)
    assert probabilistic_sharpe(-0.1, 0.0, 500, 0.0, 3.0) < 0.05


@pytest.mark.parametrize("n_obs", [0, 1, 2])
def test_probabilistic_sharpe_needs_three_returns(n_obs: int) -> None:
    assert probabilistic_sharpe(1.0, 0.0, n_obs, 0.0, 3.0) == 0.0


def test_probabilistic_sharpe_with_a_degenerate_denominator() -> None:
    # 1 - skew * SR + (kurt - 1) / 4 * SR^2 <= 0: the sign of SR - SR* decides.
    assert probabilistic_sharpe(1.0, 0.5, 100, 2.0, 1.0) == 1.0
    assert probabilistic_sharpe(1.0, 1.5, 100, 2.0, 1.0) == 0.0
    assert probabilistic_sharpe(1.0, 1.0, 100, 2.0, 1.0) == 0.0


def test_estimator_variance() -> None:
    assert estimator_variance(0.1, 101, 0.0, 3.0) == pytest.approx((1 + 0.5 * 0.01) / 100)
    assert estimator_variance(0.1, 101, -1.0, 5.0) == pytest.approx((1 + 0.1 + 0.01) / 100)
    assert estimator_variance(1.0, 101, 2.0, 1.0) == pytest.approx(1e-12 / 100)  # floored
    assert estimator_variance(0.1, 1, 0.0, 3.0) == pytest.approx(1.005)  # T - 1 floored at 1


def test_one_trial_does_not_deflate() -> None:
    one = deflated_sharpe(SR_BAR, n_trials=1, n_obs=1250, skew=0.0, kurt=3.0)
    assert one["sr_star"] == 0.0
    assert one["dsr"] == one["psr_vs_zero"]
    assert deflated_sharpe(SR_BAR, n_trials=0, n_obs=1250, skew=0.0, kurt=3.0) == one
    assert one["n_trials"] == 1.0


def test_more_trials_lower_the_deflated_sharpe() -> None:
    values = [
        deflated_sharpe(0.05, n_trials=n, n_obs=1000, skew=0.0, kurt=3.0)["dsr"]
        for n in (1, 2, 10, 100, 1000)
    ]
    assert values == sorted(values, reverse=True)
    assert len(set(values)) == 5


@pytest.mark.parametrize("variance", [None, 0.0, -1.0, float("nan")])
def test_missing_variance_uses_the_estimator_variance(variance: float | None) -> None:
    sr, n, skew, kurt = 0.08, 800, -0.2, 4.0
    out = deflated_sharpe(sr, n_trials=20, n_obs=n, skew=skew, kurt=kurt, sr_variance=variance)
    expected = expected_max_sharpe(20, estimator_variance(sr, n, skew, kurt))
    assert out["sr_star"] == pytest.approx(expected)
    assert out["dsr"] == pytest.approx(probabilistic_sharpe(sr, expected, n, skew, kurt))


def test_ledger_variance_replaces_the_estimator_variance() -> None:
    small = deflated_sharpe(0.08, n_trials=20, n_obs=800, skew=0.0, kurt=3.0, sr_variance=1e-4)
    large = deflated_sharpe(0.08, n_trials=20, n_obs=800, skew=0.0, kurt=3.0, sr_variance=1e-2)
    assert small["sr_star"] == pytest.approx(expected_max_sharpe(20, 1e-4))
    assert large["sr_star"] > small["sr_star"]
    assert large["dsr"] < small["dsr"]
