"""``kestrel.live.parity``: the backtest/paper parity shadow step (I4).

The monitor recomputes one bar's targets the way the backtester does and reports any difference
as a ``parity_drift``; it must fire on a planted mismatch and never stop the loop.
"""

from __future__ import annotations

import math
from datetime import datetime
from typing import Any

import pandas as pd
import pytest

from kestrel.backtest.engine import REGIME_FEATURES
from kestrel.features.builder import FeatureBuilder
from kestrel.live.parity import (
    DEFAULT_TOLERANCE,
    ParityMonitor,
    ParityResult,
    compare_targets,
    engine_requires,
    regime_labels,
    strategy_snapshot,
    tradable_symbols,
)
from kestrel.strategies.base import BarContext, Strategy, build_strategy
from kestrel.strategies.boll_revert import BollRevert
from kestrel.strategies.sma_cross import SmaCross
from tests.helpers import SYNTHETIC_SYMBOLS, make_run_config, synthetic_frames

PARAMS = {"fast": 5, "slow": 10}


@pytest.fixture(scope="module")
def frames() -> dict[str, pd.DataFrame]:
    return synthetic_frames(n=80, timeframe="1h")


def cfg(**kw: Any) -> Any:
    return make_run_config(timeframe="1h", strategy={"name": "sma_cross", "params": PARAMS}, **kw)


def sma() -> Strategy:
    return build_strategy("sma_cross", PARAMS, timeframe="1h")


def last_ts(frames: dict[str, pd.DataFrame]) -> datetime:
    stamp: datetime = pd.Timestamp(next(iter(frames.values())).index[-1]).to_pydatetime()
    return stamp


def shadow(
    monitor: ParityMonitor, strategy: Strategy, frames: dict[str, pd.DataFrame], **kw: Any
) -> dict[str, float]:
    args: dict[str, Any] = {
        "ts": last_ts(frames),
        "positions": {},
        "cash": 1e5,
        "equity": 1e5,
        "bar_index": 3,
        "universe": list(SYNTHETIC_SYMBOLS),
    }
    args.update(kw)
    return monitor.shadow_targets(strategy, frames, **args)


def check(
    monitor: ParityMonitor,
    live: dict[str, float],
    strategy: Strategy,
    frames: dict[str, pd.DataFrame],
    **kw: Any,
) -> ParityResult:
    return monitor.check(
        live,
        strategy,
        frames,
        ts=last_ts(frames),
        positions={},
        cash=1e5,
        equity=1e5,
        bar_index=3,
        universe=list(SYNTHETIC_SYMBOLS),
        **kw,
    )


def test_compare_targets() -> None:
    assert compare_targets({"A": 0.5}, {"A": 0.5}) == []
    assert compare_targets({"A": 0.5}, {"A": 0.5 + DEFAULT_TOLERANCE / 2}) == []
    assert compare_targets({"A": 0.5}, {"A": 0.5 + 1e-6}) == [
        {"symbol": "A", "live": 0.5, "shadow": 0.5 + 1e-6}
    ]
    assert compare_targets({"A": 0.5}, {}) == [{"symbol": "A", "live": 0.5, "shadow": None}]
    assert compare_targets({"A": 0.0}, {}) == []  # a missing symbol counts as 0
    assert compare_targets({"A": math.nan}, {"A": math.nan})[0]["symbol"] == "A"
    assert compare_targets({}, {"B": math.inf})[0]["shadow"] == math.inf
    assert compare_targets({"A": 0.5}, {"A": 0.6}, tolerance=0.2) == []


def test_matching_targets_are_parity(frames: dict[str, pd.DataFrame]) -> None:
    monitor = ParityMonitor(cfg())
    expected = shadow(monitor, sma(), frames)
    assert expected and all(w > 0 for w in expected.values())
    result = check(monitor, expected, sma(), frames)
    assert result.ok and result.diffs == [] and result.error is None
    assert result.live == expected == result.shadow
    assert (monitor.checks, monitor.drifts) == (1, 0)


def test_the_monitor_fires_on_a_planted_mismatch(frames: dict[str, pd.DataFrame]) -> None:
    monitor = ParityMonitor(cfg())
    expected = shadow(monitor, sma(), frames)
    planted = dict(expected)
    sym = sorted(planted)[0]
    planted[sym] += 1e-6  # a difference far below anything a trader would see
    planted["SYN9/USDT"] = 0.01  # and a symbol the backtest path never targets
    result = check(monitor, planted, sma(), frames)
    assert not result.ok
    assert result.diffs == [
        {"symbol": sym, "live": planted[sym], "shadow": expected[sym]},
        {"symbol": "SYN9/USDT", "live": 0.01, "shadow": None},
    ]
    assert (monitor.checks, monitor.drifts) == (1, 1)
    event = result.to_event(last_ts(frames))
    assert event == {
        "ts": last_ts(frames).isoformat(),
        "type": "parity_drift",
        "diffs": result.diffs,
        "error": None,
    }


def test_a_failing_shadow_is_a_drift_and_never_raises(frames: dict[str, pd.DataFrame]) -> None:
    class Broken(SmaCross):
        def on_bar(self, ctx: BarContext) -> dict[str, float]:
            raise ZeroDivisionError("shadow bug")

    monitor = ParityMonitor(cfg())
    broken = Broken(SmaCross.Params(**PARAMS), timeframe="1h")
    result = check(monitor, {"SYN1/USDT": 0.2}, broken, frames)
    assert not result.ok and result.shadow == {}
    assert result.error == "ZeroDivisionError: shadow bug"
    assert monitor.drifts == 1


def test_live_features_built_from_scratch_are_reused(frames: dict[str, pd.DataFrame]) -> None:
    config = cfg()
    strategy = sma()
    feats = FeatureBuilder(per_year=config.annualisation).build(
        frames, engine_requires(config, strategy), timeframe="1h"
    )
    monitor = ParityMonitor(config)
    assert shadow(monitor, sma(), frames, fresh_features=feats) == shadow(monitor, sma(), frames)
    # The reused frames really are what the shadow reads: empty ones leave nothing tradable.
    empty = {s: f.iloc[:0] for s, f in feats.items()}
    assert shadow(monitor, sma(), frames, fresh_features=empty) == {}


def test_no_tradable_symbol_gives_no_targets(frames: dict[str, pd.DataFrame]) -> None:
    monitor = ParityMonitor(cfg())
    early = {s: f.iloc[:8] for s, f in frames.items()}  # shorter than the warm-up
    assert shadow(monitor, sma(), early) == {}
    stale = shadow(monitor, sma(), frames, ts=last_ts(frames) + pd.Timedelta(hours=1))
    assert stale == {}


def test_tradable_symbols_need_a_bar_at_ts_and_enough_history() -> None:
    idx = pd.date_range("2024-01-01", periods=5, freq="h", tz="UTC")
    feats = {
        "A": pd.DataFrame({"x": range(5)}, index=idx),
        "B": pd.DataFrame({"x": range(4)}, index=idx[:4]),  # no bar at ts
        "C": pd.DataFrame({"x": range(3)}, index=idx[2:]),  # 2 bars of history before ts
        "D": pd.DataFrame({"x": []}, index=idx[:0]),
    }
    ts = idx[-1].to_pydatetime()
    assert tradable_symbols(feats, ts, 2) == ["A", "C"]
    assert tradable_symbols(feats, ts, 3) == ["A"]


def test_regime_labels_and_engine_requires() -> None:
    idx = pd.date_range("2024-01-01", periods=2, freq="h", tz="UTC")
    feats = {
        "A": pd.DataFrame(
            {REGIME_FEATURES[0]: [0.0, 2.0], REGIME_FEATURES[1]: [1.0, -1.0]}, index=idx
        ),
        "B": pd.DataFrame({"close": [1.0, 2.0]}, index=idx),
    }
    assert regime_labels(feats, ["A", "B"]) == {
        "A": {REGIME_FEATURES[0]: 2.0, REGIME_FEATURES[1]: -1.0},
        "B": {},
    }
    strategy = sma()
    assert engine_requires(cfg(), strategy) == [*strategy.requires, *REGIME_FEATURES]
    vol = cfg(risk={"sizing": "vol_target", "vol_lookback": 20})
    names = engine_requires(vol, strategy)
    assert names[-1] == "vol_20" and len(names) == len(set(names))


def test_strategy_snapshot_is_independent_of_the_live_strategy() -> None:
    live = BollRevert(BollRevert.Params())
    live.load_state({"held": {"SYN1/USDT": 2}})
    copy_ = strategy_snapshot(live)
    copy_.load_state({"held": {}})
    assert live.state() == {"held": {"SYN1/USDT": 2}}


def test_strategy_snapshot_falls_back_to_the_persistence_contract() -> None:
    class NoCopy(BollRevert):
        def __deepcopy__(self, memo: dict[int, Any]) -> NoCopy:
            raise TypeError("holds a handle that cannot be copied")

    live = NoCopy(BollRevert.Params(window=12), timeframe="4h", universe="u")
    live.load_state({"held": {"SYN2/USDT": 1}})
    copy_ = strategy_snapshot(live)
    assert type(copy_) is NoCopy and copy_ is not live
    assert copy_.params == live.params and copy_.timeframe == "4h" and copy_.universe == "u"
    assert copy_.state() == {"held": {"SYN2/USDT": 1}}
