"""Cross-sectional features: per-timestamp rank and z-score across the universe.

These are computed over a dict of per-symbol frames after the per-symbol features exist. They are
causal because each timestamp only looks at the same timestamp across symbols.
"""

from __future__ import annotations

from collections.abc import Iterable

import numpy as np
import pandas as pd

MIN_SYMBOLS = 2
"""Fewest symbols with a valid value at a timestamp for a rank or z-score to be reported."""


def cross_sectional_outputs(columns: Iterable[str]) -> list[str]:
    """Columns :func:`add_cross_sectional` adds: ``xs_rank_<col>`` and ``xs_z_<col>`` per column."""
    out: list[str] = []
    for col in columns:
        out.extend((f"xs_rank_{col}", f"xs_z_{col}"))
    return out


def add_cross_sectional(
    frames: dict[str, pd.DataFrame], columns: list[str]
) -> dict[str, pd.DataFrame]:
    """Add ``xs_rank_<col>`` (percentile rank) and ``xs_z_<col>`` (z-score) for each column.

    At each timestamp, only the symbols that have a row there and a non-NaN value in ``col`` take
    part. A symbol with a NaN input gets NaN outputs and is excluded from the others' ranks (it is
    not ranked last). With fewer than :data:`MIN_SYMBOLS` participants, both outputs are NaN.

    Formula, over the ``K`` participants at timestamp ``t``: ``xs_rank = (#below + (#equal + 1) /
    2) / K`` (ties averaged, so ranks are in ``(0, 1]``); ``xs_z = (x - mean) / pstdev`` with the
    population standard deviation, NaN when it is 0.

    Worked example (column ``m``; symbol ``C`` is missing at ``t1`` and NaN at ``t2``)::

        ts   A     B     C      xs_rank_m (A, B, C)       xs_z_m (A, B, C)
        t0   1.0   3.0   2.0    0.333333 1.0 0.666667     -1.224745 1.224745 0.0
        t1   5.0   4.0   -      1.0 0.5 -                 1.0 -1.0 -
        t2   2.0   2.0   NaN    0.75 0.75 NaN             NaN NaN NaN

    Args:
        frames: Per-symbol feature frames.
        columns: Columns to rank across symbols at each timestamp.

    Returns:
        The same dict, with the new columns added to every frame that has the column.
    """
    if not frames:
        return frames
    for col in columns:
        wide = pd.DataFrame({sym: f[col] for sym, f in frames.items() if col in f.columns})
        if wide.empty:
            continue
        count = wide.notna().sum(axis=1)
        enough = count >= MIN_SYMBOLS
        rank = wide.rank(axis=1, pct=True, na_option="keep").where(enough, axis=0)
        mean = wide.mean(axis=1, skipna=True)
        sd = wide.std(axis=1, ddof=0, skipna=True)
        sd = sd.where(sd > 0).where(enough)
        z = wide.sub(mean, axis=0).div(sd, axis=0)
        for sym, frame in frames.items():
            if sym in wide.columns:
                frame[f"xs_rank_{col}"] = rank[sym].reindex(frame.index).astype(float)
                frame[f"xs_z_{col}"] = z[sym].reindex(frame.index).astype(float)
            else:
                frame[f"xs_rank_{col}"] = np.nan
                frame[f"xs_z_{col}"] = np.nan
    return frames
