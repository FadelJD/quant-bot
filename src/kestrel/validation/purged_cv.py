"""Purged k-fold cross-validation with embargo (López de Prado, AFML chapter 7).

Folds are contiguous in time. Sample ``i`` carries a label computed over bars
``[i, i + label_horizon]``. For each test fold ``[t0, t1]``:

- **purge**: a training sample whose label window overlaps the fold
  (``i <= t1 and i + label_horizon >= t0``) is dropped, so no training label sees a test bar;
- **embargo**: the ``embargo`` samples after the fold (``t1 < i <= t1 + embargo``) are dropped,
  so serial correlation cannot carry the test fold into training. The embargo defaults to
  ``label_horizon`` (spec section 10).

The test samples themselves are never in training (their label windows overlap the fold).
Used by ``xs_rank`` (plan 03d); the signature is frozen.
"""

from __future__ import annotations

import numpy as np


def purged_kfold(
    n_samples: int,
    n_splits: int,
    *,
    label_horizon: int,
    embargo: int | None = None,
) -> list[tuple[np.ndarray, np.ndarray]]:
    """Return ``(train_idx, test_idx)`` pairs with purging and embargo.

    Args:
        n_samples: Number of ordered samples.
        n_splits: Number of contiguous folds (at least 2, at most ``n_samples``).
        label_horizon: Bars each label looks ahead (0 or more).
        embargo: Samples to drop after each test fold (0 or more; defaults to
            ``label_horizon``).

    Returns:
        One ``(train_idx, test_idx)`` pair of sorted ``int64`` arrays per fold, in time order;
        the test folds tile ``0 .. n_samples - 1``.

    Raises:
        ValueError: Fewer than two folds, more folds than samples, or a negative horizon or
            embargo.
    """
    if n_splits < 2 or n_samples < n_splits:
        raise ValueError("need at least two folds and more samples than folds")
    if label_horizon < 0:
        raise ValueError(f"label_horizon must be 0 or more, got {label_horizon}")
    emb = label_horizon if embargo is None else embargo
    if emb < 0:
        raise ValueError(f"embargo must be 0 or more, got {emb}")
    idx = np.arange(n_samples, dtype=np.int64)
    bounds = np.linspace(0, n_samples, n_splits + 1, dtype=int)
    label_end = idx + label_horizon
    out: list[tuple[np.ndarray, np.ndarray]] = []
    for k in range(n_splits):
        t0, t1 = int(bounds[k]), int(bounds[k + 1]) - 1
        test = idx[t0 : t1 + 1]
        overlaps = (label_end >= t0) & (idx <= t1)
        in_embargo = (idx > t1) & (idx <= t1 + emb)
        train = idx[~overlaps & ~in_embargo]
        out.append((train, test))
    return out
