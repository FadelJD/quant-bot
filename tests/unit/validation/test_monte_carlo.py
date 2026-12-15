"""Monte Carlo on trade order (spec section 10, method 5), on fixed seeds."""

from __future__ import annotations

import numpy as np
import pytest

from kestrel.validation.monte_carlo import MIN_ROUND_TRIPS, monte_carlo_drawdown


def reference(
    pnl: np.ndarray, equity: float, n: int, ruin: float, seed: int
) -> tuple[float, float, float]:
    """Shuffle-and-replay written out independently: (p05, median, ruin probability)."""
    rng = np.random.default_rng(seed)
    mdds = []
    for _ in range(n):
        path = np.concatenate([[equity], equity + np.cumsum(rng.permutation(pnl))])
        mdds.append(float(np.min(path / np.maximum.accumulate(path) - 1.0)))
    arr = np.array(mdds)
    return float(np.percentile(arr, 5)), float(np.median(arr)), float(np.mean(arr <= -ruin))


def test_two_round_trips_by_hand() -> None:
    # +10 then -20 from 100: 100, 110, 90 -> drawdown 90/110 - 1 = -0.1818...
    # -20 then +10:          100,  80, 90 -> drawdown -0.20.
    mc = monte_carlo_drawdown(
        np.array([10.0, -20.0]), initial_equity=100.0, n_resamples=400, ruin_drawdown=0.19, seed=3
    )
    rng = np.random.default_rng(3)
    worse = sum(rng.permutation(np.array([10.0, -20.0]))[0] < 0 for _ in range(400))
    assert mc["n_trades"] == 2
    assert mc["probability_of_ruin"] == pytest.approx(worse / 400)
    assert 0.3 < worse / 400 < 0.7
    assert mc["p05_max_drawdown"] == pytest.approx(-0.2)
    assert mc["median_max_drawdown"] in (pytest.approx(-0.2), pytest.approx(-2 / 11))


def test_ruin_counts_reaching_the_limit() -> None:
    mc = monte_carlo_drawdown(np.array([10.0, -20.0]), initial_equity=100.0, ruin_drawdown=0.15)
    assert mc["probability_of_ruin"] == 1.0  # both orders breach 15%
    exact = monte_carlo_drawdown(np.array([-50.0, 0.0]), initial_equity=100.0, ruin_drawdown=0.5)
    assert exact["probability_of_ruin"] == 1.0  # a drawdown of exactly the limit is ruin
    short = monte_carlo_drawdown(np.array([-50.0, 0.0]), initial_equity=100.0, ruin_drawdown=0.51)
    assert short["probability_of_ruin"] == 0.0


def test_winners_only_never_draw_down() -> None:
    mc = monte_carlo_drawdown(np.array([1.0, 2.0, 3.0]), initial_equity=50.0, seed=1)
    assert mc == {
        "n_trades": 3,
        "p05_max_drawdown": 0.0,
        "median_max_drawdown": 0.0,
        "probability_of_ruin": 0.0,
    }


def test_fixed_seed_matches_an_independent_recomputation() -> None:
    pnl = np.random.default_rng(11).normal(5.0, 120.0, 150)
    mc = monte_carlo_drawdown(
        pnl, initial_equity=10_000.0, n_resamples=1000, ruin_drawdown=0.03, seed=42
    )
    p05, median, ruin = reference(pnl, 10_000.0, 1000, 0.03, 42)
    assert mc["n_trades"] == 150
    assert mc["p05_max_drawdown"] == pytest.approx(p05, rel=1e-12)
    assert mc["median_max_drawdown"] == pytest.approx(median, rel=1e-12)
    assert mc["probability_of_ruin"] == pytest.approx(ruin, rel=1e-12)
    p05_mdd, median_mdd = mc["p05_max_drawdown"], mc["median_max_drawdown"]
    assert p05_mdd is not None and median_mdd is not None
    assert p05_mdd <= median_mdd <= 0.0  # p05 is the bad tail
    # Same seed, same answer; another seed, another sample.
    again = monte_carlo_drawdown(
        pnl, initial_equity=10_000.0, n_resamples=1000, ruin_drawdown=0.03, seed=42
    )
    assert again == mc
    other = monte_carlo_drawdown(
        pnl, initial_equity=10_000.0, n_resamples=1000, ruin_drawdown=0.03, seed=43
    )
    assert other != mc


def test_nan_round_trips_are_dropped() -> None:
    with_nan = monte_carlo_drawdown(np.array([5.0, np.nan, -3.0, 2.0]), initial_equity=100.0)
    clean = monte_carlo_drawdown(np.array([5.0, -3.0, 2.0]), initial_equity=100.0)
    assert with_nan == clean
    assert with_nan["n_trades"] == 3


@pytest.mark.parametrize(
    ("pnl", "equity", "n_resamples", "n_trades"),
    [
        ([], 100.0, 1000, 0),
        ([7.0], 100.0, 1000, 1),
        ([7.0, np.nan], 100.0, 1000, 1),
        ([7.0, -2.0], 0.0, 1000, 2),
        ([7.0, -2.0], 100.0, 0, 2),
    ],
)
def test_too_little_to_shuffle_gives_null_figures(
    pnl: list[float], equity: float, n_resamples: int, n_trades: int
) -> None:
    mc = monte_carlo_drawdown(np.array(pnl), initial_equity=equity, n_resamples=n_resamples)
    assert mc == {
        "n_trades": n_trades,
        "p05_max_drawdown": None,
        "median_max_drawdown": None,
        "probability_of_ruin": None,
    }
    assert MIN_ROUND_TRIPS == 2
