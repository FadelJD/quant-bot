"""Block bootstrap confidence interval on the annualised Sharpe ratio.

Contiguous blocks of ``block`` returns are drawn with replacement until the resample is as long
as the original series, which keeps the short-range autocorrelation a plain bootstrap would
destroy. The interval is the 2.5th to 97.5th percentile of the resampled annualised Sharpes.
"""

from __future__ import annotations

import numpy as np

from kestrel.reporting.metrics import sharpe
from kestrel.validation.schema import Bootstrap

MIN_OBSERVATIONS = 10
"""A series shorter than ``max(block, MIN_OBSERVATIONS)`` gets no interval (``None``)."""


def block_bootstrap_sharpe(
    returns: np.ndarray,
    *,
    per_year: float,
    block: int = 20,
    n_resamples: int = 1000,
    seed: int = 42,
) -> Bootstrap:
    """Resample contiguous blocks of returns; return the 95% interval of the Sharpe.

    Args:
        returns: Per-bar simple returns (NaN values are dropped).
        per_year: Bars per year, for annualising.
        block: Block length in bars (20 by default).
        n_resamples: Number of resamples (1 000 in a full validation).
        seed: RNG seed (``backtest.seed``).

    Returns:
        ``sharpe`` (of the original series), ``ci_low``, ``ci_high`` and ``n_obs``. The interval
        is ``None`` when the series is too short to resample.
    """
    r = np.asarray(returns, dtype=float)
    r = r[~np.isnan(r)]
    n = len(r)
    base = sharpe(r, per_year)
    block = max(int(block), 1)
    if n < max(block, MIN_OBSERVATIONS) or n_resamples < 1:
        return {"sharpe": base, "ci_low": None, "ci_high": None, "n_obs": int(n)}
    rng = np.random.default_rng(seed)
    n_blocks = int(np.ceil(n / block))
    offsets = np.arange(block)
    samples = np.empty(n_resamples)
    for i in range(n_resamples):
        starts = rng.integers(0, n - block + 1, size=n_blocks)
        idx = (starts[:, None] + offsets).ravel()[:n]
        samples[i] = sharpe(r[idx], per_year)
    return {
        "sharpe": base,
        "ci_low": float(np.percentile(samples, 2.5)),
        "ci_high": float(np.percentile(samples, 97.5)),
        "n_obs": int(n),
    }
