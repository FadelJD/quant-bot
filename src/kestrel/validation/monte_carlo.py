"""Monte Carlo on trade order: the sequence is luck, the drawdown distribution is the risk.

The input is the net PnL of each FIFO round trip (``BacktestResult.round_trips["pnl"]``). Each
shuffle replays the same round trips in a random order from ``initial_equity`` and records the
maximum drawdown of the resulting equity path.
"""

from __future__ import annotations

import numpy as np

from kestrel.validation.schema import MonteCarlo

MIN_ROUND_TRIPS = 2
"""Fewer round trips than this leave nothing to shuffle; every figure is then ``None``."""


def monte_carlo_drawdown(
    trade_pnl: np.ndarray,
    *,
    initial_equity: float,
    n_resamples: int = 1000,
    ruin_drawdown: float = 0.15,
    seed: int = 42,
) -> MonteCarlo:
    """Shuffle the round-trip sequence and report the drawdown distribution.

    Args:
        trade_pnl: Net PnL per round trip, in currency (NaN values are dropped).
        initial_equity: Starting equity of every simulated path.
        n_resamples: Number of shuffles (1 000 in a full validation).
        ruin_drawdown: Drawdown fraction counted as ruin (``risk.max_drawdown``).
        seed: RNG seed (``backtest.seed``).

    Returns:
        ``n_trades`` (round trips shuffled), ``p05_max_drawdown`` (the 5th percentile, the bad
        tail, as a non-positive fraction), ``median_max_drawdown`` and ``probability_of_ruin``
        (fraction of shuffles whose drawdown reaches ``ruin_drawdown``).
    """
    pnl = np.asarray(trade_pnl, dtype=float)
    pnl = pnl[~np.isnan(pnl)]
    n = len(pnl)
    if n < MIN_ROUND_TRIPS or initial_equity <= 0 or n_resamples < 1:
        return {
            "n_trades": int(n),
            "p05_max_drawdown": None,
            "median_max_drawdown": None,
            "probability_of_ruin": None,
        }
    rng = np.random.default_rng(seed)
    mdds = np.empty(n_resamples)
    for i in range(n_resamples):
        path = initial_equity + np.cumsum(rng.permutation(pnl))
        path = np.concatenate([[initial_equity], path])
        peak = np.maximum.accumulate(path)
        with np.errstate(divide="ignore", invalid="ignore"):
            dd = np.where(peak > 0, path / peak - 1.0, -1.0)
        mdds[i] = float(dd.min())
    return {
        "n_trades": int(n),
        "p05_max_drawdown": float(np.percentile(mdds, 5)),
        "median_max_drawdown": float(np.median(mdds)),
        "probability_of_ruin": float((mdds <= -ruin_drawdown).mean()),
    }
