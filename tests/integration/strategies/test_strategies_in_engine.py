"""The three reference strategies driven by the real engine and feature builder (spec 8, 17).

- Spec 8: ``BarContext`` "carries nothing from the future; a test asserts the frame's last index
  equals ``ctx.ts``" — checked on every bar of a backtest for each strategy.
- Spec 17: weights in [0, 1], sum at most 1, and state that round-trips through ``state()`` and
  ``load_state()``: a run restarted from JSON state mid-way continues exactly as one that never
  stopped.
- D28: ``xs_rank`` deep-copies, so the engine's windowed re-runs start from a pristine copy
  instead of falling back to ``load_state``.
"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

import pandas as pd
import pytest
from structlog.testing import capture_logs

from kestrel.backtest.engine import Backtester
from kestrel.backtest.runner import load_frames, run_backtest
from kestrel.config import RunConfig
from kestrel.features import FeatureBuilder
from kestrel.strategies.base import (
    BarContext,
    Strategy,
    build_strategy,
    state_from_json,
    state_to_json,
)
from kestrel.strategies.boll_revert import BollRevert, BollRevertParams
from kestrel.strategies.sma_cross import SmaCross, SmaCrossParams
from kestrel.strategies.xs_rank import XsRank, XsRankParams
from tests.helpers import make_run_config
from tests.unit.strategies.support import calendar_of, drive

XS_FAST: dict[str, Any] = {
    "horizon": 5,
    "retrain_every": 30,
    "rebalance_every": 5,
    "top_k": 2,
    "min_train_bars": 50,
    "n_estimators": 10,
    "num_leaves": 4,
}

PARAMS: dict[str, dict[str, Any]] = {
    "sma_cross": {"fast": 10, "slow": 30, "max_positions": 3},
    "boll_revert": {
        "window": 10,
        "k": 1.0,
        "rsi_window": 5,
        "rsi_entry": 45.0,
        "max_positions": 2,
        "weight_per_position": 0.5,
        "max_hold_bars": 5,
        "vol_regime_window": 5,
        "vol_regime_lookback": 40,
    },
    "xs_rank": XS_FAST,
}
"""Small windows so a year of synthetic bars has many decisions and trades."""


class Recording(Strategy):
    """Mixin: check each context the engine builds, then record the strategy's targets."""

    seen: list[tuple[pd.Timestamp, dict[str, float]]]

    def on_bar(self, ctx: BarContext) -> dict[str, float]:
        ts = pd.Timestamp(ctx.ts)
        assert ts.tzinfo is not None and ts.utcoffset() == pd.Timedelta(0)
        assert len(ctx.features) > 0
        for sym in ctx.features:
            frame = ctx.features[sym]
            assert frame.index[-1] == ts, f"{sym}: frame ends {frame.index[-1]}, ctx.ts {ts}"
            assert frame.index.is_monotonic_increasing
        targets = super().on_bar(ctx)
        if not hasattr(self, "seen"):
            self.seen = []
        self.seen.append((ts, dict(targets)))
        return targets


class RecordingSma(Recording, SmaCross):
    pass


class RecordingBoll(Recording, BollRevert):
    pass


class RecordingXs(Recording, XsRank):
    pass


def recording(name: str, model_dir: Path) -> Recording:
    if name == "sma_cross":
        return RecordingSma(SmaCrossParams(**PARAMS[name]))
    if name == "boll_revert":
        return RecordingBoll(BollRevertParams(**PARAMS[name]))
    return RecordingXs(XsRankParams(**PARAMS[name], model_dir=str(model_dir)))


def synthetic_config(name: str, model_dir: Path) -> RunConfig:
    params = dict(PARAMS[name])
    if name == "xs_rank":
        params["model_dir"] = str(model_dir)
    return make_run_config("synthetic", strategy={"name": name, "params": params})


@pytest.mark.parametrize("name", ["sma_cross", "boll_revert", "xs_rank"])
def test_every_context_ends_at_its_bar_and_targets_stay_in_bounds(
    name: str, tmp_path: Path
) -> None:
    cfg = synthetic_config(name, tmp_path)
    frames = load_frames(cfg)
    strat = recording(name, tmp_path)
    result = run_backtest(cfg, strategy=strat, frames=frames)
    assert result.strategy == name
    assert len(strat.seen) > 100
    stamps = [ts for ts, _ in strat.seen]
    assert stamps == sorted(stamps) and len(set(stamps)) == len(stamps)
    universe = set(frames)
    invested = 0
    for _, targets in strat.seen:
        assert set(targets) <= universe
        assert all(0.0 <= w <= 1.0 for w in targets.values())
        assert math.fsum(targets.values()) <= 1.0 + 1e-9
        invested += bool(targets)
    assert invested > 0, f"{name} never invested on a year of synthetic bars"
    assert int(result.metrics["n_trades"]) > 0


def _features(name: str, strat: Strategy, frames: dict[str, pd.DataFrame]) -> Any:
    return FeatureBuilder(per_year=365.0).build(
        frames,
        strat.requires,
        timeframe="1d",
        cross_sectional=list(strat.cross_sectional) or None,
    )


@pytest.mark.parametrize("name", ["sma_cross", "boll_revert", "xs_rank"])
def test_a_restart_from_json_state_continues_like_an_uninterrupted_run(
    name: str, tmp_path: Path
) -> None:
    cfg = synthetic_config(name, tmp_path)
    frames = load_frames(cfg)

    def fresh(folder: str) -> Strategy:
        params = dict(PARAMS[name])
        if name == "xs_rank":
            params["model_dir"] = str(tmp_path / folder)
        return build_strategy(name, params, timeframe="1d", universe=cfg.universe)

    probe = fresh("probe")
    feats = _features(name, probe, frames)
    warm = FeatureBuilder.warmup(probe.requires) + probe.warmup_bars()
    half = (warm + len(calendar_of(feats))) // 2

    whole = drive(fresh("whole"), feats, warm)
    first = fresh("split")
    head = drive(first, feats, warm, half)
    text = state_to_json(first)
    second = fresh("split")
    state_from_json(second, text)
    tail = drive(second, feats, half)

    assert (whole.to_numpy() > 0).any()
    pd.testing.assert_frame_equal(pd.concat([head, tail]), whole)


def test_d28_backtester_reruns_xs_rank_from_a_deep_copy(tmp_path: Path) -> None:
    """Windowed re-runs (walk-forward, sensitivity) each start from a pristine deep copy: the
    engine never falls back to ``load_state``, and a window re-run equals a fresh backtester."""
    cfg = synthetic_config("xs_rank", tmp_path)
    frames = load_frames(cfg)

    def strategy() -> Strategy:
        return build_strategy("xs_rank", {**XS_FAST, "model_dir": str(tmp_path)}, universe="u")

    windows = [(None, None), (cfg.backtest.start, pd.Timestamp("2022-09-30").date())]
    bt = Backtester(cfg, strategy(), frames, run_id="d28")
    with capture_logs() as logs:
        reruns = [bt.run(start, end) for start, end in windows]
        again = bt.run(*windows[1])
    assert not [e for e in logs if e["event"] == "strategy_not_copyable"]
    assert isinstance(bt.strategy, XsRank) and bt.strategy.train_count > 0
    fresh = Backtester(cfg, strategy(), frames, run_id="d28").run(*windows[1])
    for res in (reruns[1], again):
        pd.testing.assert_frame_equal(res.equity_curve, fresh.equity_curve)
    assert not reruns[0].equity_curve.equals(reruns[1].equity_curve)


class ColumnSpy(SmaCross):
    """Collects every column name a strategy is shown."""

    columns: set[str]

    def on_bar(self, ctx: BarContext) -> dict[str, float]:
        if not hasattr(self, "columns"):
            self.columns = set()
        for sym in ctx.features:
            self.columns.update(map(str, ctx.features[sym].columns))
        return super().on_bar(ctx)


def test_strategies_never_see_the_data_layers_filled_flag(tmp_path: Path) -> None:
    """The data layer marks forward-filled bars in a ``filled`` column; features drop it."""
    cfg = synthetic_config("sma_cross", tmp_path)
    frames = {s: f.assign(filled=False) for s, f in load_frames(cfg).items()}
    spy = ColumnSpy(SmaCrossParams(**PARAMS["sma_cross"]))
    run_backtest(cfg, strategy=spy, frames=frames)
    assert "filled" not in spy.columns and {"sma_10", "sma_30", "close"} <= spy.columns
