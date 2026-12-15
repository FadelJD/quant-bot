"""Shared helpers for the strategy tests (unit and ``tests/integration/strategies/``).

- :func:`row_ctx`: a ``BarContext`` whose feature frames are hand-written single rows, for
  crafted cases where every input value is chosen by the test.
- :func:`drive`: call ``on_bar`` over a merged calendar the way the engine does (each frame cut at
  the bar, symbols without a bar absent) and collect validated targets.
- :func:`xs_frames`: hand-made feature frames carrying every ``xs_rank`` model input, so the ML
  strategy can be tested without building features.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

import numpy as np
import pandas as pd

from kestrel.strategies.base import BarContext, PositionView, Strategy, validate_targets
from kestrel.strategies.xs_rank import FEATURE_COLS

T0 = pd.Timestamp("2024-01-01", tz="UTC")


def bar_ts(i: int) -> pd.Timestamp:
    """Daily bar ``i`` from 2024-01-01 UTC."""
    return T0 + pd.Timedelta(days=i)


def row_ctx(
    rows: Mapping[str, Mapping[str, float]],
    i: int = 0,
    *,
    positions: Mapping[str, PositionView] | None = None,
    equity: float = 1.0,
) -> BarContext:
    """A context at bar ``i`` whose feature frame per symbol is one row ending at ``ctx.ts``."""
    ts = bar_ts(i)
    index = pd.DatetimeIndex([ts], name="ts")
    feats = {s: pd.DataFrame([dict(r)], index=index) for s, r in rows.items()}
    return BarContext(
        ts=ts.to_pydatetime(),
        features=feats,
        positions=dict(positions or {}),
        cash=equity,
        equity=equity,
        bar_index=i,
    )


def calendar_of(feats: Mapping[str, pd.DataFrame]) -> list[pd.Timestamp]:
    """Sorted union of every frame's timestamps."""
    return sorted(set().union(*(set(f.index) for f in feats.values())))


def drive(
    strategy: Strategy,
    feats: Mapping[str, pd.DataFrame],
    start: int = 0,
    stop: int | None = None,
    *,
    on_step: Callable[[int, BarContext, dict[str, float]], None] | None = None,
) -> pd.DataFrame:
    """Run ``on_bar`` over calendar positions ``start:stop``; return a ts x symbol target frame.

    Every target dict passes :func:`validate_targets` (symbols in the universe, finite numbers,
    positive sum at most 1); omitted symbols are 0.
    """
    calendar = calendar_of(feats)
    pos = {s: {t: k for k, t in enumerate(f.index)} for s, f in feats.items()}
    symbols = tuple(sorted(feats))
    stamps: list[pd.Timestamp] = []
    records: list[dict[str, float]] = []
    for i, ts in enumerate(calendar[start:stop], start=start):
        views = {s: feats[s].iloc[: pos[s][ts] + 1] for s in symbols if ts in pos[s]}
        ctx = BarContext(
            ts=ts.to_pydatetime(), features=views, positions={}, cash=1.0, equity=1.0, bar_index=i
        )
        targets = validate_targets(strategy.on_bar(ctx), symbols)
        if on_step is not None:
            on_step(i, ctx, targets)
        stamps.append(ts)
        records.append(targets)
    out = pd.DataFrame(records, index=pd.DatetimeIndex(stamps), columns=list(symbols), dtype=float)
    return out.fillna(0.0)


def xs_frames(
    n: int, symbols: tuple[str, ...] = ("AAA", "BBB", "CCC"), *, start: int = 0
) -> dict[str, pd.DataFrame]:
    """``n`` daily rows per symbol with known closes and every ``xs_rank`` input finite.

    The closes trend at different speeds with a wiggle, so labels differ across symbols; the
    feature columns are smooth deterministic functions of the row, so a model can be fitted.
    """
    index = pd.date_range(bar_ts(start), periods=n, freq="D", name="ts")
    out: dict[str, pd.DataFrame] = {}
    for k, sym in enumerate(symbols):
        i = np.arange(start, start + n, dtype=float)
        close = 100.0 + 5.0 * k + i * (0.3 + 0.1 * k) + 2.0 * np.sin(i / (3.0 + k))
        data: dict[str, Any] = {
            "open": close,
            "high": close + 1.0,
            "low": close - 1.0,
            "close": close,
            "volume": 1000.0 + i,
        }
        for j, col in enumerate(FEATURE_COLS):
            data[col] = np.cos(i / (2.0 + j) + k) + 0.01 * j
        out[sym] = pd.DataFrame(data, index=index)
    return out


def last_ctx(frames: Mapping[str, pd.DataFrame], step: int = 0) -> BarContext:
    """A context at the latest timestamp of ``frames`` (each frame passed whole)."""
    ts = max(f.index[-1] for f in frames.values() if len(f))
    return BarContext(
        ts=ts.to_pydatetime(),
        features=dict(frames),
        positions={},
        cash=1.0,
        equity=1.0,
        bar_index=step,
    )
