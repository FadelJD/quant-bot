"""Block bootstrap interval on Sharpe (spec section 10, method 6), on fixed seeds."""

from __future__ import annotations

import numpy as np
import pytest

from kestrel.reporting.metrics import sharpe
from kestrel.validation.bootstrap import MIN_OBSERVATIONS, block_bootstrap_sharpe


def reference(r: np.ndarray, per_year: float, block: int, n: int, seed: int) -> tuple[float, float]:
    """Contiguous blocks drawn with replacement, written out independently."""
    gen = np.random.default_rng(seed)
    samples = []
    n_blocks = -(-len(r) // block)
    for _ in range(n):
        starts = gen.integers(0, len(r) - block + 1, size=n_blocks)
        idx = np.concatenate([np.arange(s, s + block) for s in starts])[: len(r)]
        samples.append(sharpe(r[idx], per_year))
    return float(np.percentile(samples, 2.5)), float(np.percentile(samples, 97.5))


RETURNS = np.random.default_rng(1).normal(0.001, 0.02, 1000)


def test_fixed_seed_matches_an_independent_recomputation() -> None:
    b = block_bootstrap_sharpe(RETURNS, per_year=365, block=20, n_resamples=1000, seed=42)
    low, high = reference(RETURNS, 365, 20, 1000, 42)
    assert b["ci_low"] == pytest.approx(low, rel=1e-12)
    assert b["ci_high"] == pytest.approx(high, rel=1e-12)
    assert b["sharpe"] == pytest.approx(sharpe(RETURNS, 365))
    assert b["n_obs"] == 1000
    ci_low, base, ci_high = b["ci_low"], b["sharpe"], b["ci_high"]
    assert ci_low is not None and base is not None and ci_high is not None
    assert ci_low < base < ci_high


def test_spec_defaults_are_block_20_and_1000_resamples() -> None:
    default = block_bootstrap_sharpe(RETURNS, per_year=365)
    explicit = block_bootstrap_sharpe(RETURNS, per_year=365, block=20, n_resamples=1000, seed=42)
    assert default == explicit


def test_same_seed_same_interval_other_seed_other_interval() -> None:
    a = block_bootstrap_sharpe(RETURNS, per_year=365, n_resamples=300, seed=7)
    assert block_bootstrap_sharpe(RETURNS, per_year=365, n_resamples=300, seed=7) == a
    assert block_bootstrap_sharpe(RETURNS, per_year=365, n_resamples=300, seed=8) != a


def test_one_block_as_long_as_the_series_resamples_the_series_itself() -> None:
    # With block == n the only start is 0, so every resample is the original series.
    r = RETURNS[:60]
    b = block_bootstrap_sharpe(r, per_year=252, block=60, n_resamples=50, seed=5)
    assert b["ci_low"] == pytest.approx(sharpe(r, 252))
    assert b["ci_high"] == pytest.approx(sharpe(r, 252))


def test_nan_returns_are_dropped() -> None:
    with_nan = np.concatenate([[np.nan], RETURNS[:200], [np.nan]])
    assert block_bootstrap_sharpe(with_nan, per_year=365) == block_bootstrap_sharpe(
        RETURNS[:200], per_year=365
    )


@pytest.mark.parametrize(
    ("n", "block", "n_resamples"),
    [(15, 20, 1000), (9, 5, 1000), (0, 20, 1000), (200, 20, 0)],
)
def test_too_short_a_series_gives_no_interval(n: int, block: int, n_resamples: int) -> None:
    r = RETURNS[:n]
    b = block_bootstrap_sharpe(r, per_year=365, block=block, n_resamples=n_resamples)
    assert b == {"sharpe": sharpe(r, 365), "ci_low": None, "ci_high": None, "n_obs": n}
    assert MIN_OBSERVATIONS == 10


def test_block_shorter_than_one_bar_is_one_bar() -> None:
    a = block_bootstrap_sharpe(RETURNS[:100], per_year=365, block=0, n_resamples=100, seed=2)
    b = block_bootstrap_sharpe(RETURNS[:100], per_year=365, block=1, n_resamples=100, seed=2)
    assert a == b
    assert a["ci_low"] is not None
