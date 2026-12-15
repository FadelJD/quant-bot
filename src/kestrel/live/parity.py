"""Backtest/paper parity monitor (I4).

After the live loop computes its targets, :class:`ParityMonitor` runs one shadow step on the same
bars the way the backtester does: features from a fresh :class:`FeatureBuilder` (no cache, no
incremental append), the engine's tradable rule (a bar at ``ts`` and
:meth:`Backtester.bars_required` bars of the symbol's own history before it, D18), the engine's
regime labels, and a copy of the strategy taken before the live ``on_bar``. Any difference in the
targets is a ``parity_drift``: the live path and the backtest path no longer feed the same
strategy code the same inputs, or the strategy keeps state that ``state()`` does not capture.
"""

from __future__ import annotations

import copy
import json
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import pandas as pd

from kestrel.backtest.engine import REGIME_FEATURES, Backtester
from kestrel.clock import ensure_utc
from kestrel.config import RunConfig
from kestrel.features.builder import FeatureBuilder
from kestrel.logsetup import get_logger
from kestrel.strategies.base import (
    BarContext,
    PositionView,
    Strategy,
    state_to_json,
    validate_targets,
)

log = get_logger(__name__)

DEFAULT_TOLERANCE = 1e-9
"""Largest absolute weight difference that is still parity."""


def strategy_snapshot(strategy: Strategy) -> Strategy:
    """An independent copy of ``strategy`` in its current state.

    A deep copy when possible; otherwise a fresh instance with the same parameters loaded from
    :func:`~kestrel.strategies.base.state_to_json` (the persistence contract).
    """
    try:
        return copy.deepcopy(strategy)
    except (TypeError, copy.Error, RecursionError):
        fresh = type(strategy)(
            strategy.params, timeframe=strategy.timeframe, universe=strategy.universe
        )
        fresh.load_state(json.loads(state_to_json(strategy)))
        return fresh


def engine_requires(cfg: RunConfig, strategy: Strategy) -> list[str]:
    """The feature list the backtester builds: the strategy's, the regimes, the vol column."""
    names = [*strategy.requires, *REGIME_FEATURES]
    if cfg.risk.sizing == "vol_target":
        names.append(f"vol_{cfg.risk.vol_lookback}")
    return list(dict.fromkeys(names))


def tradable_symbols(
    feats: Mapping[str, pd.DataFrame], ts: datetime, bars_required: int
) -> list[str]:
    """Symbols with a bar at ``ts`` and at least ``bars_required`` bars of history before it."""
    stamp = pd.Timestamp(ensure_utc(ts))
    out = []
    for sym in sorted(feats):
        frame = feats[sym]
        if (
            len(frame)
            and pd.Timestamp(frame.index[-1]) == stamp
            and len(frame) - 1 >= bars_required
        ):
            out.append(sym)
    return out


def regime_labels(
    feats: Mapping[str, pd.DataFrame], symbols: Sequence[str]
) -> dict[str, dict[str, float]]:
    """The engine's regime labels at the last bar, per symbol."""
    return {
        sym: {
            name: float(feats[sym][name].iloc[-1])
            for name in REGIME_FEATURES
            if name in feats[sym].columns
        }
        for sym in symbols
    }


@dataclass
class ParityResult:
    """Outcome of one shadow step."""

    ok: bool
    live: dict[str, float]
    shadow: dict[str, float]
    diffs: list[dict[str, Any]] = field(default_factory=list)
    error: str | None = None

    def to_event(self, ts: datetime) -> dict[str, Any]:
        """A ``parity_drift`` event for the state store."""
        return {
            "ts": ensure_utc(ts).isoformat(),
            "type": "parity_drift",
            "diffs": self.diffs,
            "error": self.error,
        }


def compare_targets(
    live: Mapping[str, float], shadow: Mapping[str, float], tolerance: float = DEFAULT_TOLERANCE
) -> list[dict[str, Any]]:
    """Per-symbol differences larger than ``tolerance`` (a missing symbol counts as 0)."""
    diffs = []
    for sym in sorted(set(live) | set(shadow)):
        a, b = live.get(sym), shadow.get(sym)
        x = 0.0 if a is None else float(a)
        y = 0.0 if b is None else float(b)
        if not (math.isfinite(x) and math.isfinite(y)) or abs(x - y) > tolerance:
            diffs.append({"symbol": sym, "live": a, "shadow": b})
    return diffs


class ParityMonitor:
    """Recompute one bar's targets on the backtest path and compare them with the live ones."""

    def __init__(self, cfg: RunConfig, *, tolerance: float = DEFAULT_TOLERANCE) -> None:
        """Bind to a run config.

        Args:
            cfg: Run config (timeframe, annualisation, risk sizing).
            tolerance: Largest absolute weight difference that still counts as parity.
        """
        self.cfg = cfg
        self.tolerance = tolerance
        self.checks = 0
        self.drifts = 0

    def shadow_targets(
        self,
        strategy: Strategy,
        frames: Mapping[str, pd.DataFrame],
        *,
        ts: datetime,
        positions: Mapping[str, PositionView],
        cash: float,
        equity: float,
        bar_index: int,
        universe: Sequence[str],
        fresh_features: Mapping[str, pd.DataFrame] | None = None,
    ) -> dict[str, float]:
        """Targets the backtest path gives for the bar at ``ts`` on ``frames``.

        Args:
            strategy: A copy of the strategy in its state before the live ``on_bar``
                (it is advanced by this call).
            frames: The same per-symbol OHLCV windows the live cycle used, ending at ``ts``.
            ts: The bar.
            positions: The live book (the shadow sees what the live strategy saw).
            cash: Live cash.
            equity: Live equity.
            bar_index: The live bar index.
            universe: Symbols targets may name.
            fresh_features: Feature frames the live builder computed from scratch on these
                same frames this cycle (no cache hit, no incremental append). The same function
                on the same bars gives the same frames, so they are reused instead of built a
                second time. Leave None whenever the live builder used its cache.

        Returns:
            Validated targets restricted to the tradable symbols, as the engine keeps them.
        """
        usable = {s: f for s, f in frames.items() if not f.empty}
        need = Backtester(self.cfg, strategy, dict(usable)).bars_required()
        if fresh_features is not None:
            feats = dict(fresh_features)
        else:
            feats = FeatureBuilder(per_year=self.cfg.annualisation).build(
                usable,
                engine_requires(self.cfg, strategy),
                timeframe=self.cfg.timeframe,
                cross_sectional=list(strategy.cross_sectional) or None,
            )
        tradable = tradable_symbols(feats, ts, need)
        if not tradable:
            return {}
        ctx = BarContext(
            ts=ensure_utc(ts),
            features={s: feats[s] for s in tradable},
            positions=dict(positions),
            cash=cash,
            equity=equity,
            regimes=regime_labels(feats, tradable),
            bar_index=bar_index,
        )
        targets = validate_targets(strategy.on_bar(ctx), list(universe))
        keep = set(tradable)
        return {s: w for s, w in targets.items() if s in keep}

    def check(
        self,
        live_targets: Mapping[str, float],
        strategy_before: Strategy,
        frames: Mapping[str, pd.DataFrame],
        *,
        ts: datetime,
        positions: Mapping[str, PositionView],
        cash: float,
        equity: float,
        bar_index: int,
        universe: Sequence[str],
        fresh_features: Mapping[str, pd.DataFrame] | None = None,
    ) -> ParityResult:
        """Run the shadow step and compare. Never raises: a failing shadow is a drift.

        Arguments are those of :meth:`shadow_targets`, plus the live targets.
        """
        self.checks += 1
        live = {s: float(w) for s, w in live_targets.items()}
        try:
            shadow = self.shadow_targets(
                strategy_before,
                frames,
                ts=ts,
                positions=positions,
                cash=cash,
                equity=equity,
                bar_index=bar_index,
                universe=universe,
                fresh_features=fresh_features,
            )
        except Exception as exc:  # noqa: BLE001 - a monitor must never stop the loop
            self.drifts += 1
            log.error("parity_shadow_failed", error=f"{type(exc).__name__}: {exc}")
            return ParityResult(False, live, {}, error=f"{type(exc).__name__}: {exc}")
        diffs = compare_targets(live, shadow, self.tolerance)
        if diffs:
            self.drifts += 1
            log.warning("parity_drift", diffs=diffs)
        return ParityResult(not diffs, live, shadow, diffs)
