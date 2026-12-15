"""Lookahead audit (I3): targets at bar ``t`` must not change when bars after ``t`` disappear.

For each of ``validation.lookahead_audit_bars`` cut bars spread evenly over the tradable period,
:func:`kestrel.features.causality.find_lookahead` runs the strategy three ways through the real
engine (:class:`~kestrel.backtest.engine.Backtester`), each over the same short window ending at
the cut:

1. on the full input bars;
2. on the input bars truncated after the cut (features are rebuilt from the truncated bars);
3. with ``perturb``, on the full-length bars with every value after the cut scaled by 1.37.

Every target weight the strategy returned and every equity-curve value up to the cut must agree
(``rtol`` 1e-9). Any difference is a lookahead: a feature or the strategy read a bar it could not
have seen. The audit reports the earliest differing timestamp.

Each run starts flat with a fresh strategy at ``window`` bars before the cut (history before the
window still counts toward warm-up), so the cost is ``window`` bars per run instead of the whole
period, and the comparison stays exact: both sides start from the same state on the same bars.

What it cannot see: a strategy object that was built from the full data before the backtest
(the overfit fixture's lookup table). The memorisation check catches that one.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any, cast

import numpy as np
import pandas as pd

from kestrel.backtest.engine import Backtester
from kestrel.config import RunConfig
from kestrel.errors import KestrelError
from kestrel.features.causality import Mismatch, find_lookahead
from kestrel.strategies.base import BarContext, Fill, Strategy
from kestrel.types import MarketMeta
from kestrel.validation.schema import LookaheadAudit

AUDIT_WINDOW_BARS = 30
"""Bars each audit run covers before its cut. A leak of any horizon already shows at the cut bar
itself; the window lets stateful strategies (holding periods, cadences) reach a realistic state."""


class _RecordingStrategy(Strategy):
    """Delegates to a strategy and records the targets of every ``on_bar`` call."""

    def __init__(self, inner: Strategy) -> None:
        self._inner = inner
        self.records: list[tuple[datetime, dict[str, float]]] = []
        super().__init__(inner.params, timeframe=inner.timeframe, universe=inner.universe)
        vars(self)["name"] = inner.name
        vars(self)["cross_sectional"] = tuple(inner.cross_sectional)

    @property
    def requires(self) -> list[str]:
        """The wrapped strategy's features."""
        return self._inner.requires

    def warmup_bars(self) -> int:
        """The wrapped strategy's warm-up."""
        return self._inner.warmup_bars()

    def on_bar(self, ctx: BarContext) -> dict[str, float]:
        """Return the wrapped strategy's targets and remember them."""
        targets = self._inner.on_bar(ctx)
        self.records.append((ctx.ts, {str(k): float(v) for k, v in targets.items()}))
        return targets

    def on_fill(self, fill: Fill) -> None:
        """Forward fills."""
        self._inner.on_fill(fill)

    def state(self) -> dict[str, Any]:
        """The wrapped strategy's state."""
        return self._inner.state()

    def load_state(self, s: dict[str, Any]) -> None:
        """Restore the wrapped strategy's state and forget the targets of earlier runs.

        The engine calls this to reset a strategy it cannot deep-copy; keeping old records would
        compare one window's targets with another's and report a lookahead that is not there (D28).
        """
        self._inner.load_state(s)
        self.records = []


@dataclass(frozen=True)
class AuditResult:
    """The report section plus the first mismatch, for the verdict's reason."""

    section: LookaheadAudit
    mismatch: Mismatch | None
    error: str = ""
    """Set when a run on cut inputs raised instead of returning targets."""


def _targets_frame(
    records: list[tuple[datetime, dict[str, float]]], symbols: tuple[str, ...]
) -> pd.DataFrame:
    index = pd.DatetimeIndex([pd.Timestamp(ts) for ts, _ in records], tz="UTC")
    rows = [[t.get(s, 0.0) for s in symbols] for _, t in records]
    return pd.DataFrame(rows, index=index, columns=list(symbols), dtype=float)


def _first_tradable(frames: Mapping[str, pd.DataFrame], bt: Backtester) -> pd.Timestamp:
    """The engine's warm-up rule: a symbol trades from its ``bars_required()``-th own bar."""
    need = bt.bars_required()
    stamps = [pd.Timestamp(f.index[need]) for f in frames.values() if len(f) > need]
    return min(stamps) if stamps else pd.Timestamp.max.tz_localize("UTC")


def audit_positions(
    calendar: pd.DatetimeIndex,
    first: pd.Timestamp,
    last: pd.Timestamp,
    n_bars: int,
    window: int = AUDIT_WINDOW_BARS,
) -> list[int]:
    """Calendar positions of the cut bars, evenly spread and deterministic.

    Args:
        calendar: The merged bar calendar.
        first: First tradable bar of the audited period.
        last: Last bar of the audited period.
        n_bars: Number of cuts wanted.
        window: Bars before a cut each run covers; cuts start ``window`` bars in when possible.

    Returns:
        Sorted distinct positions; the last bar is never a cut (nothing would be removed).
    """
    i_first = int(calendar.searchsorted(first, side="left"))
    i_last = int(calendar.searchsorted(last, side="right")) - 1
    hi = i_last - 1
    lo = min(i_first + window, hi)
    lo = max(lo, i_first)
    if n_bars < 1 or hi < lo:
        return []
    count = min(n_bars, hi - lo + 1)
    return sorted({round(float(x)) for x in np.linspace(lo, hi, count)})


def lookahead_audit(
    cfg: RunConfig,
    frames: Mapping[str, pd.DataFrame],
    make_strategy: Callable[[], Strategy],
    *,
    meta: dict[str, MarketMeta] | None = None,
    n_bars: int = 20,
    window: int = AUDIT_WINDOW_BARS,
    perturb: bool = True,
    first_bar: pd.Timestamp | None = None,
) -> AuditResult:
    """Run the truncation-invariance audit on ``n_bars`` cut bars.

    Args:
        cfg: Run config (the backtest window bounds the cuts).
        frames: Symbol -> OHLCV bars, as given to the full backtest.
        make_strategy: Builds a fresh strategy with the validated parameters.
        meta: Market metadata for the backtester.
        n_bars: Cut bars to check (``validation.lookahead_audit_bars``).
        window: Bars before each cut that each run covers.
        perturb: Also compare against bars perturbed after the cut (stricter, one more run).
        first_bar: First tradable bar of the full backtest, when known; cuts start after it
            (and after the engine's warm-up rule either way).

    Returns:
        The ``lookahead_audit`` section and the earliest :class:`Mismatch`, if any.
    """
    full_input = dict(frames)
    symbols = tuple(sorted(full_input))
    full_bt = Backtester(
        cfg, _RecordingStrategy(make_strategy()), full_input, meta=meta, run_id="lookahead-audit"
    )
    calendar = full_bt.prepare()
    start = max(pd.Timestamp(cfg.backtest.start_ts), _first_tradable(full_input, full_bt))
    if first_bar is not None:
        start = max(start, pd.Timestamp(first_bar))
    positions = audit_positions(calendar, start, pd.Timestamp(cfg.backtest.end_ts), n_bars, window)
    i_first = int(calendar.searchsorted(start, side="left"))
    found: list[Mismatch] = []
    error = ""
    for p in positions:
        lo = calendar[max(i_first, p - window)].to_pydatetime()
        hi = calendar[p].to_pydatetime()

        def run(fr: Any, lo: datetime = lo, hi: datetime = hi) -> dict[str, pd.DataFrame]:
            bt = (
                full_bt
                if fr is full_input
                else Backtester(
                    cfg,
                    _RecordingStrategy(make_strategy()),
                    dict(fr),
                    meta=meta,
                    run_id="lookahead-audit",
                )
            )
            res = bt.run(start=lo, end=hi)
            recorder = cast(_RecordingStrategy, bt.strategy)
            return {
                "targets": _targets_frame(recorder.records, symbols),
                "equity": res.equity_curve,
            }

        try:
            hit = find_lookahead(run, full_input, cuts=[calendar[p]], perturb=perturb)
        except (KestrelError, ArithmeticError, LookupError, ValueError) as exc:
            # A run that crashes on the cut bars fails the audit instead of the validation.
            error = f"the run on bars cut at {calendar[p].isoformat()} raised: {exc}"
            found.append(Mismatch(calendar[p], calendar[p], "", "", None, None, "truncate"))
            break
        if hit is not None:
            found.append(hit)
    first = min(found, key=lambda m: pd.Timestamp(m.ts)) if found else None
    section: LookaheadAudit = {
        "n_bars_checked": len(positions),
        "passed": first is None,
        "first_mismatch_ts": pd.Timestamp(first.ts).isoformat() if first is not None else None,
    }
    return AuditResult(section, first, error)


def mismatch_text(result: AuditResult) -> str:
    """One sentence on the first mismatch, for the verdict."""
    m = result.mismatch
    if m is None:
        return ""
    if result.error:
        return result.error
    what = "target weight" if m.key == "targets" else "equity curve"
    where = f"{what} {m.column}" if m.column else what
    return (
        f"{where} at {pd.Timestamp(m.ts).isoformat()} changed from {m.full!r} to "
        f"{m.recomputed!r} when the bars after {pd.Timestamp(m.cut).isoformat()} were "
        f"{'removed' if m.mode == 'truncate' else 'altered'}"
    )
