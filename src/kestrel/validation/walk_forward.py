"""Walk-forward analysis: fit on window k, test on window k+1, repeat. Rolling or anchored.

The period is split into ``n_windows + 1`` equal slices of bars. Window ``k`` tests out of sample
on slice ``k + 1``, so the out-of-sample windows tile slices ``1 .. n_windows`` with no overlap
(the last one takes any remainder). Rolling mode trains on slice ``k``; anchored mode on slices
``0 .. k``. With a parameter grid, each window picks the candidate with the best in-sample Sharpe
and evaluates only that one out of sample.

Reported per window: in-sample and out-of-sample Sharpe, the compounded out-of-sample return and
the parameters evaluated. Summary: the mean Sharpes, the ratio of the means
(``oos_mean / is_mean``, ``None`` when the in-sample mean is not positive), and the fraction of
windows whose out-of-sample **return** is positive (spec section 10).
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any, Literal

import pandas as pd

from kestrel.validation.schema import WalkForward, WalkForwardWindow

WalkForwardMode = Literal["rolling", "anchored"]


@dataclass(frozen=True)
class WindowScore:
    """What one windowed backtest reports to the walk-forward."""

    sharpe: float | None
    """Annualised Sharpe of the window."""
    total_return: float | None
    """Compounded return over the window (the book starts flat at the window start)."""


ScoreFn = Callable[[pd.Timestamp, pd.Timestamp, dict[str, Any]], WindowScore | float | None]
"""``score(start, end, params)``: a backtest restricted to ``[start, end]``.

Returns a :class:`WindowScore` (a bare float is read as the Sharpe), or ``None`` when the
parameters are invalid or the window has no bars.
"""


@dataclass(frozen=True)
class Window:
    """One in-sample / out-of-sample pair (inclusive bar timestamps)."""

    is_start: pd.Timestamp
    is_end: pd.Timestamp
    oos_start: pd.Timestamp
    oos_end: pd.Timestamp


def walk_forward_windows(
    index: Sequence[pd.Timestamp], n_windows: int, mode: str = "rolling"
) -> list[Window]:
    """Tile ``index`` into ``n_windows`` out-of-sample windows that do not overlap.

    The bars are split into ``n_windows + 1`` slices of ``len(index) // (n_windows + 1)`` bars.
    Window ``k`` tests on slice ``k + 1`` (the last window also takes the remainder); rolling
    mode trains on slice ``k``, anchored mode on slices ``0 .. k``.

    Args:
        index: Ordered bar timestamps of the period.
        n_windows: Number of out-of-sample windows.
        mode: ``rolling`` or ``anchored``.

    Returns:
        The windows; empty when there are fewer than two bars per slice.

    Raises:
        ValueError: For an unknown ``mode``.
    """
    if mode not in ("rolling", "anchored"):
        raise ValueError(f"walk-forward mode must be rolling or anchored, got {mode!r}")
    n = len(index)
    if n_windows < 1 or n < 2 * (n_windows + 1):
        return []
    slice_len = n // (n_windows + 1)
    out: list[Window] = []
    for k in range(n_windows):
        is_lo = 0 if mode == "anchored" else k * slice_len
        is_hi = (k + 1) * slice_len - 1
        oos_lo = (k + 1) * slice_len
        oos_hi = (k + 2) * slice_len - 1 if k < n_windows - 1 else n - 1
        out.append(Window(index[is_lo], index[is_hi], index[oos_lo], index[oos_hi]))
    return out


def _as_score(value: WindowScore | float | None) -> WindowScore | None:
    if value is None or isinstance(value, WindowScore):
        return value
    return WindowScore(float(value), None)


def _mean(values: list[float | None]) -> float | None:
    vals = [v for v in values if v is not None]
    return sum(vals) / len(vals) if vals else None


def _fraction(values: list[float | None]) -> float | None:
    vals = [v for v in values if v is not None]
    return sum(1 for v in vals if v > 0) / len(vals) if vals else None


def walk_forward(
    run: ScoreFn,
    index: Sequence[pd.Timestamp],
    *,
    n_windows: int = 6,
    mode: str = "rolling",
    params: dict[str, Any] | None = None,
    grid: list[dict[str, Any]] | None = None,
) -> WalkForward:
    """Run walk-forward analysis.

    Without a ``grid`` the fixed ``params`` are evaluated in and out of sample. With a grid, each
    window evaluates every candidate in sample, keeps the one with the highest Sharpe (the first
    in grid order on a tie; invalid candidates are skipped) and evaluates only that one out of
    sample.

    Args:
        run: Windowed backtest, see :data:`ScoreFn`.
        index: Ordered bar timestamps of the period (from the first tradable bar).
        n_windows: Number of out-of-sample windows.
        mode: ``rolling`` or ``anchored``.
        params: The fixed parameters (also the fallback when no grid candidate is valid).
        grid: Candidate parameter sets to tune over, or ``None``.

    Returns:
        The ``walk_forward`` section of the report.
    """
    base = dict(params or {})
    candidates = [dict(c) for c in grid] if grid else [base]
    rows: list[WalkForwardWindow] = []
    for w in walk_forward_windows(index, n_windows, mode):
        best_params: dict[str, Any] = base
        best_is: WindowScore | None = None
        for candidate in candidates:
            score = _as_score(run(w.is_start, w.is_end, candidate))
            if score is None or score.sharpe is None:
                continue
            if best_is is None or best_is.sharpe is None or score.sharpe > best_is.sharpe:
                best_params, best_is = candidate, score
        oos = _as_score(run(w.oos_start, w.oos_end, best_params))
        rows.append(
            {
                "is_start": w.is_start.isoformat(),
                "is_end": w.is_end.isoformat(),
                "oos_start": w.oos_start.isoformat(),
                "oos_end": w.oos_end.isoformat(),
                "is_sharpe": best_is.sharpe if best_is is not None else None,
                "oos_sharpe": oos.sharpe if oos is not None else None,
                "oos_return": oos.total_return if oos is not None else None,
                "params": dict(best_params),
            }
        )
    is_mean = _mean([r["is_sharpe"] for r in rows])
    oos_mean = _mean([r["oos_sharpe"] for r in rows])
    ratio = None
    if is_mean is not None and oos_mean is not None and is_mean > 0:
        ratio = oos_mean / is_mean
    wf_mode: WalkForwardMode = "anchored" if mode == "anchored" else "rolling"
    return {
        "mode": wf_mode,
        "windows": rows,
        "is_sharpe_mean": is_mean,
        "oos_sharpe_mean": oos_mean,
        "oos_is_ratio": ratio,
        "fraction_positive_oos": _fraction([r["oos_return"] for r in rows]),
        "fraction_positive": _fraction([r["oos_sharpe"] for r in rows]),
    }
