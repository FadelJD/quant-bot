"""Causality guard: a feature at bar ``t`` may use data up to and including bar ``t`` only.

Two layers:

- **Static**: :func:`scan_source` and :func:`scan_package` reject the usual lookahead patterns in
  source code (``shift(-n)``, ``diff(-n)``, ``pct_change(-n)``, ``center=True``, ``bfill`` /
  ``backfill``, ``interpolate``, and full-series statistics such as ``.mean()`` or ``np.std(x)``
  that are not on a ``rolling``, ``ewm`` or ``expanding`` window and not row-wise ``axis=1``).
  A line may opt out with a ``# causal-ok: <reason>`` comment.
- **Dynamic**: :func:`assert_causal` recomputes a function on truncated inputs (and, by default,
  on inputs whose later rows were perturbed) and checks that the overlapping rows are unchanged.
  It works on one frame or on a dict of per-symbol frames, so the same guard serves every feature
  family (wave 5) and the engine-level lookahead audit of strategy targets (plan 03a, I3).

The public names here are stable: :func:`assert_causal`, :func:`find_lookahead`,
:func:`compare_overlap`, :func:`feature_fn`, :class:`Mismatch`, :class:`CausalityError`,
:func:`scan_source`, :func:`scan_package`.
"""

from __future__ import annotations

import ast
import math
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

import numpy as np
import pandas as pd

from kestrel.errors import KestrelError
from kestrel.features.builder import build_features
from kestrel.features.registry import outputs_of

FrameInput = pd.DataFrame | Mapping[str, pd.DataFrame]
"""One frame, or per-symbol frames sharing a timestamp axis."""

Output = pd.DataFrame | pd.Series | Mapping[str, pd.DataFrame | pd.Series]
"""What a checked function returns: a frame, a series, or one of those per key."""

PERTURB_FACTOR = 1.37
"""Numeric values after the cut are multiplied by this in the perturbation pass."""


@dataclass(frozen=True)
class Mismatch:
    """The first row where a recomputation on cut inputs disagrees with the full computation.

    Attributes:
        ts: Timestamp (index label) of the disagreeing row: ``first_mismatch_ts`` in 03a's audit.
        cut: Last timestamp kept (truncate) or left unperturbed (perturb).
        key: Symbol (dict inputs or outputs), else ``""``.
        column: Output column, or ``""`` for a series.
        full: Value from the full computation (``None`` when the row or column is absent).
        recomputed: Value from the recomputation (``None`` when absent).
        mode: ``"truncate"`` or ``"perturb"``.
    """

    ts: Any
    cut: Any
    key: str
    column: str
    full: Any
    recomputed: Any
    mode: Literal["truncate", "perturb"]

    def as_text(self) -> str:
        """One line for logs and error messages."""
        where = f"{self.key}." if self.key else ""
        return (
            f"lookahead: {where}{self.column or '<series>'} at {self.ts} changed from "
            f"{self.full!r} to {self.recomputed!r} when inputs after {self.cut} were "
            f"{'removed' if self.mode == 'truncate' else 'perturbed'}"
        )


class CausalityError(KestrelError):
    """A function's output at an earlier row depends on later rows."""

    def __init__(self, mismatch: Mismatch) -> None:
        """Wrap the first :class:`Mismatch` found."""
        super().__init__(mismatch.as_text())
        self.mismatch = mismatch


# --------------------------------------------------------------------------- dynamic guard


def feature_fn(
    names: str | Sequence[str], *, per_year: float = 365.0
) -> Callable[[pd.DataFrame], pd.DataFrame]:
    """A frame-to-frame function computing ``names`` with the builder, for :func:`assert_causal`.

    Args:
        names: One feature name or several.
        per_year: Bars per year passed to the features.

    Returns:
        ``fn(frame) -> frame`` returning only the feature output columns.
    """
    wanted = [names] if isinstance(names, str) else list(names)
    cols = outputs_of(wanted)

    def fn(frame: pd.DataFrame) -> pd.DataFrame:
        return build_features(frame, wanted, per_year=per_year)[cols]

    return fn


def assert_causal(
    fn: Callable[[Any], Output],
    frame: FrameInput,
    *,
    cuts: Sequence[int | datetime | pd.Timestamp] | None = None,
    n_cuts: int = 20,
    min_rows: int = 1,
    perturb: bool = True,
    rtol: float = 1e-9,
    atol: float = 1e-12,
) -> None:
    """Raise :class:`CausalityError` if ``fn`` uses any row after the one it reports on.

    ``fn`` is called once on the full input, then once per cut on the input truncated after the
    cut (every frame keeps rows with ``index <= cut``) and, with ``perturb``, once per cut on the
    full-length input with every numeric value after the cut scaled by :data:`PERTURB_FACTOR`.
    Rows ``<= cut`` of each recomputation must equal the full computation's (NaN equals NaN;
    numbers within ``rtol``/``atol``; a row or column missing on one side is a mismatch).

    Args:
        fn: Function of one frame (or of a dict of frames) returning a frame, a series, or a dict
            of them. It must be deterministic.
        frame: The input: one frame, or per-symbol frames.
        cuts: Cut points: positions in the sorted union of timestamps, or timestamps. Default:
            ``n_cuts`` positions spread evenly from ``min_rows - 1`` to the second-last row.
        n_cuts: Number of default cut points.
        min_rows: Smallest truncated length tried by the default cuts.
        perturb: Also run the perturbation pass.
        rtol: Relative tolerance for numeric comparisons.
        atol: Absolute tolerance for numeric comparisons.

    Raises:
        CausalityError: Carrying the earliest :class:`Mismatch` (by timestamp, then cut).
    """
    mismatch = find_lookahead(
        fn,
        frame,
        cuts=cuts,
        n_cuts=n_cuts,
        min_rows=min_rows,
        perturb=perturb,
        rtol=rtol,
        atol=atol,
    )
    if mismatch is not None:
        raise CausalityError(mismatch)


def find_lookahead(
    fn: Callable[[Any], Output],
    frame: FrameInput,
    *,
    cuts: Sequence[int | datetime | pd.Timestamp] | None = None,
    n_cuts: int = 20,
    min_rows: int = 1,
    perturb: bool = True,
    rtol: float = 1e-9,
    atol: float = 1e-12,
) -> Mismatch | None:
    """Like :func:`assert_causal`, but return the earliest :class:`Mismatch` (or ``None``)."""
    calendar = _calendar(frame)
    if len(calendar) < 2:
        return None
    cut_ts = _cut_points(calendar, cuts, n_cuts=n_cuts, min_rows=min_rows)
    full = _normalise(fn(frame))
    found: list[Mismatch] = []
    for cut in cut_ts:
        recomputed = _normalise(fn(_truncate(frame, cut)))
        hit = compare_overlap(full, recomputed, cut, mode="truncate", rtol=rtol, atol=atol)
        if hit is not None:
            found.append(hit)
        if perturb:
            moved = _normalise(fn(_perturb(frame, cut)))
            hit = compare_overlap(full, moved, cut, mode="perturb", rtol=rtol, atol=atol)
            if hit is not None:
                found.append(hit)
    if not found:
        return None
    return sorted(found, key=lambda m: (m.ts, m.cut))[0]


def compare_overlap(
    full: Output,
    recomputed: Output,
    cut: Any,
    *,
    mode: Literal["truncate", "perturb"] = "truncate",
    rtol: float = 1e-9,
    atol: float = 1e-12,
) -> Mismatch | None:
    """Earliest disagreement between ``full`` and ``recomputed`` on rows with ``index <= cut``.

    Args:
        full: Output of the full computation.
        recomputed: Output of the recomputation on cut inputs.
        cut: Last timestamp that must agree.
        mode: Recorded on the :class:`Mismatch`.
        rtol: Relative tolerance for numeric comparisons.
        atol: Absolute tolerance for numeric comparisons.

    Returns:
        The earliest :class:`Mismatch`, or ``None`` when every overlapping value agrees.
    """
    a, b = _normalise(full), _normalise(recomputed)
    best: Mismatch | None = None
    for key in sorted(set(a) | set(b)):
        fa, fb = a.get(key), b.get(key)
        if fa is not None and fb is not None:
            best = _earlier(best, _compare_frames(fa, fb, cut, key, mode, rtol, atol))
            continue
        for present in (fa, fb):
            if present is not None:
                rows = present.index[present.index <= cut]
                if len(rows):
                    best = _earlier(best, Mismatch(rows[0], cut, key, "", None, None, mode))
    return best


def _compare_frames(
    fa: pd.DataFrame,
    fb: pd.DataFrame,
    cut: Any,
    key: str,
    mode: Literal["truncate", "perturb"],
    rtol: float,
    atol: float,
) -> Mismatch | None:
    rows = fa.index[fa.index <= cut].union(fb.index[fb.index <= cut])
    if len(rows) == 0:
        return None
    best: Mismatch | None = None
    for col in list(dict.fromkeys([*fa.columns, *fb.columns])):
        if col not in fa.columns or col not in fb.columns:
            best = _earlier(best, Mismatch(rows[0], cut, key, str(col), None, None, mode))
            continue
        xa = fa[col].reindex(rows)
        xb = fb[col].reindex(rows)
        present_a = rows.isin(fa.index)
        present_b = rows.isin(fb.index)
        bad = present_a != present_b
        va, vb = xa.to_numpy(), xb.to_numpy()
        if va.dtype.kind in "fiub" and vb.dtype.kind in "fiub":
            fa_, fb_ = va.astype(float), vb.astype(float)
            both_nan = np.isnan(fa_) & np.isnan(fb_)
            close = np.isclose(fa_, fb_, rtol=rtol, atol=atol)
            bad = bad | ~(both_nan | close)
        else:
            na_a, na_b = pd.isna(xa).to_numpy(), pd.isna(xb).to_numpy()
            eq = np.array([x == y for x, y in zip(va, vb, strict=True)], dtype=bool)
            bad = bad | ~((na_a & na_b) | (~na_a & ~na_b & eq))
        idx = np.flatnonzero(bad)
        if len(idx):
            i = int(idx[0])
            hit = Mismatch(
                rows[i],
                cut,
                key,
                str(col),
                _py(va[i]) if present_a[i] else None,
                _py(vb[i]) if present_b[i] else None,
                mode,
            )
            best = _earlier(best, hit)
    return best


def _earlier(a: Mismatch | None, b: Mismatch | None) -> Mismatch | None:
    if a is None:
        return b
    if b is None:
        return a
    return b if b.ts < a.ts else a


def _py(x: Any) -> Any:
    if isinstance(x, np.generic):
        return x.item()
    return x


def _normalise(out: Output) -> dict[str, pd.DataFrame]:
    if isinstance(out, pd.Series):
        return {"": out.to_frame(name="")}
    if isinstance(out, pd.DataFrame):
        return {"": out}
    result: dict[str, pd.DataFrame] = {}
    for key, value in out.items():
        result[str(key)] = value.to_frame(name="") if isinstance(value, pd.Series) else value
    return result


def _frames(frame: FrameInput) -> dict[str, pd.DataFrame]:
    return {"": frame} if isinstance(frame, pd.DataFrame) else dict(frame)


def _calendar(frame: FrameInput) -> pd.Index:
    idx: pd.Index | None = None
    for f in _frames(frame).values():
        idx = f.index if idx is None else idx.union(f.index)
    return idx.sort_values() if idx is not None else pd.Index([])


def _cut_points(
    calendar: pd.Index,
    cuts: Sequence[int | datetime | pd.Timestamp] | None,
    *,
    n_cuts: int,
    min_rows: int,
) -> list[Any]:
    """Cut labels: index labels of the calendar (positions are looked up, timestamps kept)."""
    n = len(calendar)
    if cuts is None:
        lo = max(0, min(min_rows - 1, n - 2))
        hi = n - 2
        count = max(1, min(n_cuts, hi - lo + 1))
        positions = sorted({round(float(x)) for x in np.linspace(lo, hi, count)})
        return [calendar[p] for p in positions]
    out: list[Any] = []
    for c in cuts:
        if isinstance(c, int | np.integer) and not isinstance(c, bool):
            out.append(calendar[int(c)])
        else:
            out.append(pd.Timestamp(c))
    return out


def _truncate(frame: FrameInput, cut: Any) -> FrameInput:
    if isinstance(frame, pd.DataFrame):
        return _upto(frame, cut)
    return {k: _upto(f, cut) for k, f in frame.items()}


def _upto(f: pd.DataFrame, cut: Any) -> pd.DataFrame:
    kept: pd.DataFrame = f.loc[f.index <= cut].copy()
    return kept


def _perturb(frame: FrameInput, cut: Any) -> FrameInput:
    def one(f: pd.DataFrame) -> pd.DataFrame:
        g = f.copy()
        later = g.index > cut
        if later.any():
            numeric = [c for c in g.columns if g[c].dtype.kind in "fi"]
            for c in numeric:
                g[c] = g[c].astype(float)
            if numeric:
                g.loc[later, numeric] = g.loc[later, numeric] * PERTURB_FACTOR
        return g

    if isinstance(frame, pd.DataFrame):
        return one(frame)
    return {k: one(f) for k, f in frame.items()}


# --------------------------------------------------------------------------- static guard

_REDUCTIONS = frozenset(
    {
        "mean",
        "std",
        "var",
        "sum",
        "min",
        "max",
        "median",
        "quantile",
        "rank",
        "describe",
        "idxmax",
        "idxmin",
        "nunique",
        "mode",
        "skew",
        "kurt",
        "kurtosis",
        "sem",
        "prod",
        "cov",
        "corr",
        "agg",
        "aggregate",
        "nanmean",
        "nanstd",
        "nanvar",
        "nansum",
        "nanmin",
        "nanmax",
        "nanmedian",
        "percentile",
        "nanpercentile",
        "nanquantile",
        "average",
        "amax",
        "amin",
        "ptp",
        "argmax",
        "argmin",
    }
)
_WINDOWS = frozenset({"rolling", "ewm", "expanding"})
_NUMPY = frozenset({"np", "numpy"})
_BACKFILL = frozenset({"bfill", "backfill", "interpolate"})
_SHIFTERS = frozenset({"shift", "diff", "pct_change"})
OPT_OUT = "causal-ok:"


def scan_source(source: str, filename: str = "<string>") -> list[str]:
    """Find lookahead patterns in Python source.

    Args:
        source: Python source code.
        filename: Used in the messages.

    Returns:
        One ``"<file>:<line>: <pattern>"`` message per finding, in line order. Lines carrying a
        ``# causal-ok: <reason>`` comment are skipped.
    """
    tree = ast.parse(source, filename=filename)
    lines = source.splitlines()
    found: list[tuple[int, str]] = []

    def flag(node: ast.AST, what: str) -> None:
        line = getattr(node, "lineno", 0)
        text = lines[line - 1] if 0 < line <= len(lines) else ""
        if OPT_OUT not in text:
            found.append((line, what))

    for node in ast.walk(tree):
        if isinstance(node, ast.keyword) and node.arg == "center" and _is_true(node.value):
            flag(node.value, "center=True looks at later rows")
        if isinstance(node, ast.Attribute) and node.attr in _BACKFILL:
            flag(node, f".{node.attr} fills from later rows")
        if not isinstance(node, ast.Call):
            continue
        for kw in node.keywords:
            if kw.arg == "method" and _const_in(kw.value, {"bfill", "backfill"}):
                flag(node, "method='bfill' fills from later rows")
        func = node.func
        if isinstance(func, ast.Attribute) and func.attr in _SHIFTERS:
            arg = node.args[0] if node.args else _kwarg(node, "periods")
            if arg is not None and _is_negative(arg):
                flag(node, f".{func.attr}() with a negative period reads later rows")
        if not isinstance(func, ast.Attribute) or func.attr not in _REDUCTIONS:
            continue
        if _row_wise(node):
            continue
        receiver = func.value
        if isinstance(receiver, ast.Name) and receiver.id in _NUMPY:
            flag(node, f"np.{func.attr}() over a whole array is a full-series statistic")
            continue
        if _is_window(receiver):
            continue
        flag(node, f".{func.attr}() outside rolling/ewm/expanding is a full-series statistic")
    return [f"{filename}:{line}: {what}" for line, what in sorted(found)]


def scan_package(paths: Iterable[Path] | None = None) -> list[str]:
    """Run :func:`scan_source` over every ``.py`` file of the features package (or ``paths``)."""
    files = sorted(Path(__file__).parent.glob("*.py")) if paths is None else sorted(paths)
    out: list[str] = []
    for path in files:
        out.extend(scan_source(path.read_text(encoding="utf-8"), filename=path.name))
    return out


def _kwarg(node: ast.Call, name: str) -> ast.expr | None:
    for kw in node.keywords:
        if kw.arg == name:
            return kw.value
    return None


def _is_true(node: ast.expr) -> bool:
    return isinstance(node, ast.Constant) and node.value is True


def _const_in(node: ast.expr, values: set[str]) -> bool:
    return isinstance(node, ast.Constant) and node.value in values


def _is_negative(node: ast.expr) -> bool:
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
        return True
    return (
        isinstance(node, ast.Constant)
        and isinstance(node.value, int | float)
        and not isinstance(node.value, bool)
        and (node.value < 0 or (isinstance(node.value, float) and math.copysign(1, node.value) < 0))
    )


def _row_wise(node: ast.Call) -> bool:
    axis = _kwarg(node, "axis")
    return isinstance(axis, ast.Constant) and axis.value in (1, "columns")


def _is_window(node: ast.expr) -> bool:
    """True for ``x.rolling(...)``, ``x.ewm(...)``, ``x.expanding(...)`` receivers."""
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr in _WINDOWS
    )
