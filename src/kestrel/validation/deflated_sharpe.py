"""Probabilistic and deflated Sharpe ratio (Bailey and López de Prado, 2014).

All Sharpe ratios here are **per bar** (not annualised): divide an annualised Sharpe by
``sqrt(bars per year)``. ``probabilistic_sharpe`` gives ``P(true SR > sr_star)`` from the observed
Sharpe, the skew and (non-excess) kurtosis of the returns and the sample length;
``deflated_sharpe`` sets ``sr_star`` to the expected maximum Sharpe of ``n_trials`` strategies
with no skill whose Sharpe estimates have variance ``V``.

Formulas (``Z`` is the standard normal CDF, ``g`` Euler's constant, ``T`` the number of returns)::

    PSR(SR*)  = Z( (SR - SR*) * sqrt(T - 1) / sqrt(1 - skew * SR + (kurt - 1) / 4 * SR^2) )
    E[max SR] = sqrt(V) * ( (1 - g) * Z^-1(1 - 1/N) + g * Z^-1(1 - 1/(N e)) )
    DSR       = PSR(E[max SR])

Worked example (the paper's numerical example): ``N = 100`` trials, a best annualised Sharpe of
2.5 on ``T = 1250`` daily returns (250 a year), skew -3, kurtosis 10, and an annualised variance
of the trials' Sharpes of 0.5. Per bar: ``SR = 2.5 / sqrt(250) = 0.158114`` and
``V = 0.5 / 250 = 0.002``. Then ``E[max SR] = 0.113172`` per bar (1.789406 annualised) and::

    deflated_sharpe(0.158114, n_trials=100, n_obs=1250, skew=-3.0, kurt=10.0, sr_variance=0.002)
    -> dsr 0.900397, sr_star 0.113172, psr_vs_zero 0.999997

which reproduces the paper's DSR of 0.9004: after 100 trials a 2.5 Sharpe is only about 90%
likely to be real, below the 0.95 the spec asks for.

Variance ``V``: the validation layer passes the trial ledger's variance of per-bar Sharpe across
recorded trials when at least 5 trials exist (I1). Otherwise it is the estimator variance of a
single Sharpe, ``(1 - skew * SR + (kurt - 1) / 4 * SR^2) / (T - 1)``: under the null that no trial
has skill, the trials' Sharpes differ only by estimation noise.
"""

from __future__ import annotations

import math
from statistics import NormalDist

_N = NormalDist()
EULER_GAMMA = 0.5772156649015329


def probabilistic_sharpe(sr: float, sr_star: float, n_obs: int, skew: float, kurt: float) -> float:
    """Probability that the true per-bar Sharpe exceeds ``sr_star``.

    ``PSR = Z( (SR - SR*) sqrt(T-1) / sqrt(1 - skew*SR + (kurt-1)/4 * SR^2) )``.

    Args:
        sr: Observed per-bar Sharpe.
        sr_star: Benchmark per-bar Sharpe.
        n_obs: Number of returns ``T``.
        skew: Sample skewness of the returns.
        kurt: Sample (non-excess) kurtosis of the returns.

    Returns:
        A probability in ``[0, 1]``; 0 with fewer than 3 returns.
    """
    if n_obs < 3:
        return 0.0
    denom_sq = 1.0 - skew * sr + (kurt - 1.0) / 4.0 * sr * sr
    if denom_sq <= 0:
        return 1.0 if sr > sr_star else 0.0
    z = (sr - sr_star) * math.sqrt(n_obs - 1) / math.sqrt(denom_sq)
    return float(_N.cdf(z))


def expected_max_sharpe(n_trials: int, sr_variance: float) -> float:
    """Expected maximum Sharpe of ``n_trials`` skill-free trials with Sharpe variance ``V``.

    ``E[max SR] = sqrt(V) * ((1-g) Z^-1(1-1/N) + g Z^-1(1-1/(N e)))``; 0 for one trial.
    """
    if n_trials <= 1 or sr_variance <= 0:
        return 0.0
    a = _N.inv_cdf(1.0 - 1.0 / n_trials)
    b = _N.inv_cdf(1.0 - 1.0 / (n_trials * math.e))
    return math.sqrt(sr_variance) * ((1 - EULER_GAMMA) * a + EULER_GAMMA * b)


def estimator_variance(sr: float, n_obs: int, skew: float, kurt: float) -> float:
    """Variance of a per-bar Sharpe estimate: ``(1 - skew*SR + (kurt-1)/4 SR^2) / (T-1)``."""
    return max(1.0 - skew * sr + (kurt - 1.0) / 4.0 * sr * sr, 1e-12) / max(n_obs - 1, 1)


def deflated_sharpe(
    sr: float,
    *,
    n_trials: int,
    n_obs: int,
    skew: float,
    kurt: float,
    sr_variance: float | None = None,
) -> dict[str, float]:
    """Return the deflated Sharpe probability and its inputs.

    Args:
        sr: Observed per-bar Sharpe of the selected strategy.
        n_trials: Number of strategy variants tried (at least 1).
        n_obs: Number of return observations.
        skew: Sample skewness of returns.
        kurt: Sample (non-excess) kurtosis of returns.
        sr_variance: Variance of the trials' per-bar Sharpe ratios. ``None`` (or a non-positive
            value) uses :func:`estimator_variance`.

    Returns:
        ``dsr`` (``PSR`` against ``sr_star``), ``sr_star`` (expected maximum per-bar Sharpe),
        ``psr_vs_zero`` and ``n_trials``.
    """
    trials = max(int(n_trials), 1)
    if sr_variance is None or not sr_variance > 0:
        sr_variance = estimator_variance(sr, n_obs, skew, kurt)
    sr_star = expected_max_sharpe(trials, sr_variance)
    return {
        "dsr": probabilistic_sharpe(sr, sr_star, n_obs, skew, kurt),
        "sr_star": sr_star,
        "psr_vs_zero": probabilistic_sharpe(sr, 0.0, n_obs, skew, kurt),
        "n_trials": float(trials),
    }
