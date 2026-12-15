"""The engine around the loop: input frames, the merged calendar, per-symbol warm-up (D18),
windowed re-runs on prepared data (D05), pristine state per run, and regime labels.
"""

from __future__ import annotations

import copy
import threading
from collections import Counter
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pytest
import structlog.testing

from kestrel.backtest import Backtester
from kestrel.backtest import engine as engine_module
from kestrel.backtest.engine import REGIME_FEATURES
from kestrel.errors import ConfigError
from kestrel.features.builder import FeatureBuilder
from kestrel.strategies.base import BarContext
from kestrel.types import MarketMeta, default_meta
from tests.helpers import synthetic_frames
from tests.unit.backtest.support import (
    Scripted,
    bt_config,
    day,
    events_of,
    flat_frame,
    hold_or,
    series_frame,
)

A, B, C = "AAA/USDT", "BBB/USDT", "CCC/USDT"


def nothing(ctx: BarContext) -> dict[str, float]:
    return {}


# --------------------------------------------------------------------------- input frames


def test_needs_at_least_one_symbol() -> None:
    with pytest.raises(ConfigError, match="at least one symbol"):
        Backtester(bt_config(), Scripted(nothing), {})


def test_needs_at_least_one_symbol_with_bars() -> None:
    empty = flat_frame(3).iloc[0:0]
    with pytest.raises(ConfigError, match="at least one symbol with data"):
        Backtester(bt_config(), Scripted(nothing), {A: empty}).run()


def test_naive_index_is_refused() -> None:
    frame = flat_frame(5)
    frame.index = frame.index.tz_localize(None)
    with pytest.raises(ConfigError, match="timezone-aware DatetimeIndex"):
        Backtester(bt_config(), Scripted(nothing), {A: frame}).run()


def test_non_datetime_index_is_refused() -> None:
    frame = flat_frame(5).reset_index(drop=True)
    with pytest.raises(ConfigError, match="timezone-aware DatetimeIndex"):
        Backtester(bt_config(), Scripted(nothing), {A: frame}).run()


@pytest.mark.parametrize("change", ["duplicate", "reverse"])
def test_index_must_be_unique_and_increasing(change: str) -> None:
    frame = flat_frame(5)
    frame = pd.concat([frame, frame.iloc[-1:]]) if change == "duplicate" else frame.iloc[::-1]
    with pytest.raises(ConfigError, match="unique and increasing"):
        Backtester(bt_config(), Scripted(nothing), {A: frame}).run()


def test_missing_ohlcv_column_is_named() -> None:
    frame = flat_frame(5).drop(columns=["volume"])
    with pytest.raises(ConfigError, match=r"missing columns \['volume'\]"):
        Backtester(bt_config(), Scripted(nothing), {A: frame}).run()


def test_frames_in_another_zone_are_converted_to_utc() -> None:
    frame = flat_frame(5)
    frame.index = frame.index.tz_convert("Asia/Bangkok")
    res = Backtester(bt_config(), Scripted(nothing), {A: frame}).run()
    assert str(res.equity_curve.index.tz) == "UTC"
    assert list(res.equity_curve.index) == [day(k) for k in range(5)]


def test_empty_frame_is_skipped_and_never_tradable() -> None:
    frames = {A: flat_frame(5), B: flat_frame(5, symbol=B).iloc[0:0]}
    bt = Backtester(bt_config(), Scripted(nothing), frames)
    res = bt.run()
    warm = {e["symbol"]: e["ts"] for e in events_of(res.events, "warmup")}
    assert warm == {A: day(1).isoformat(), B: None}
    assert list(res.features) == [A]


def test_calendar_is_the_union_of_every_symbols_bars() -> None:
    frames = {A: flat_frame(3), B: flat_frame(3, symbol=B, start="2024-01-03")}
    bt = Backtester(bt_config(), Scripted(nothing), frames)
    assert list(bt.prepare()) == [day(k) for k in range(5)]
    assert bt.prepare() is bt.prepare()  # built once


def test_metadata_defaults_and_extra_symbols() -> None:
    given = {A: MarketMeta(A, min_notional=1.0, lot_step=1.0), "ZZZ/USDT": MarketMeta("ZZZ/USDT")}
    bt = Backtester(
        bt_config(), Scripted(nothing), {A: flat_frame(3), B: flat_frame(3)}, meta=given
    )
    assert bt.meta[A] is given[A]
    assert bt.meta[B] == default_meta(B, "crypto")
    assert bt.meta["ZZZ/USDT"] is given["ZZZ/USDT"]


def test_strategy_learns_the_run_id_before_the_first_run() -> None:
    class Binding(Scripted):
        bound: list[str]

        def bind_run(self, run_id: str) -> None:
            self.bound = [*getattr(self, "bound", []), run_id]

    strat = Binding(nothing)
    Backtester(bt_config(), strat, {A: flat_frame(3)}, run_id="r-42")
    assert strat.bound == ["r-42"]


# --------------------------------------------------------------------------- warm-up (D18)


def test_d18_warmup_counts_each_symbols_own_history() -> None:
    # AAA from day 0 (200 bars), BBB listed on day 100 (100 bars), CCC on day 150 (10 bars).
    a = series_frame(list(100 + np.sin(np.arange(200) / 7.0) * 5))
    b = series_frame(list(50 + np.cos(np.arange(100) / 5.0) * 3), symbol=B, start=day(100))
    c = flat_frame(10, 20.0, symbol=C, start=day(150))
    frames = {A: a, B: b, C: c}
    bad: list[str] = []

    def check(ctx: BarContext) -> dict[str, float]:
        for sym, frame in ctx.features.items():
            if pd.Timestamp(frame.index[-1]) != pd.Timestamp(ctx.ts):
                bad.append(f"{sym} frame does not end at {ctx.ts}")
            if not np.isfinite(float(ctx.last(sym)["sma_20"])):
                bad.append(f"{sym} has a NaN sma_20 at {ctx.ts}")
        return {}

    strat = Scripted(check, requires=("sma_20",), warmup=5)
    bt = Backtester(bt_config(), strat, frames)
    res = bt.run()
    # lookback 20 (sma_20) + 5 warm-up bars of the symbol's own history before it is tradable.
    assert bt.bars_required() == 25
    assert bad == []
    first = strat.first_seen()
    assert pd.Timestamp(first[A]) == a.index[25]
    assert pd.Timestamp(first[B]) == b.index[25]  # day 125, not day 25 of the merged calendar
    assert C not in first  # 10 bars never reach 25
    warm = events_of(res.events, "warmup")
    assert [(e["symbol"], e["ts"]) for e in warm] == [
        (A, a.index[25].isoformat()),
        (B, b.index[25].isoformat()),
        (C, None),
    ]
    assert all(e["bars_required"] == 25 for e in warm)


def test_bars_required_is_at_least_one_plus_warmup() -> None:
    assert Backtester(bt_config(), Scripted(nothing), {A: flat_frame(3)}).bars_required() == 1
    strat = Scripted(nothing, warmup=-3)  # a negative warm-up counts as none
    assert Backtester(bt_config(), strat, {A: flat_frame(3)}).bars_required() == 1


def test_bars_with_no_tradable_symbol_skip_the_strategy() -> None:
    strat = Scripted(nothing, requires=("sma_5",))
    res = Backtester(bt_config(), strat, {A: flat_frame(8)}).run()
    assert [pd.Timestamp(c.ts) for c in strat.seen] == [day(5), day(6), day(7)]
    assert len(res.equity_curve) == 8  # every bar is still marked
    assert res.regimes is not None and list(res.regimes.index) == [day(5), day(6), day(7)]


def test_feature_view_is_lazy_and_limited_to_tradable_symbols() -> None:
    # BBB's first bar is day 3: present but not tradable there, tradable from day 4.
    frames = {A: flat_frame(6), B: flat_frame(3, symbol=B, start="2024-01-04")}
    views: list[Any] = []

    def look(ctx: BarContext) -> dict[str, float]:
        views.append(ctx.features)
        return {}

    Backtester(bt_config(), Scripted(look), frames).run()
    at3, at5 = views[2], views[4]  # days 3 and 5
    assert list(at3) == [A] and len(at3) == 1 and B not in at3 and A in at3
    with pytest.raises(KeyError):
        at3[B]
    assert list(at5) == [A, B]
    first = at5[A]
    assert at5[A] is first  # built once per bar
    assert len(first) == 6 and pd.Timestamp(first.index[-1]) == day(5)
    assert len(at5[B]) == 3 and pd.Timestamp(at5[B].index[0]) == day(3)


# --------------------------------------------------------------------------- windows (D05)


def test_d05_features_built_once_for_many_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[int] = []
    original = FeatureBuilder.build

    def counting(self: FeatureBuilder, *args: Any, **kwargs: Any) -> Any:
        calls.append(1)
        return original(self, *args, **kwargs)

    monkeypatch.setattr(FeatureBuilder, "build", counting)
    frames = synthetic_frames([A, B], n=120, start=datetime(2024, 1, 1, tzinfo=UTC))
    bt = Backtester(bt_config(), Scripted(nothing, requires=("sma_10",)), frames)
    bt.run()
    bt.run(date(2024, 2, 1), date(2024, 2, 29))
    bt.run(datetime(2024, 3, 1, tzinfo=UTC), datetime(2024, 3, 31, tzinfo=UTC))
    assert len(calls) == 1
    # The loop reads arrays only: no label lookups in the engine, features are iloc views.
    text = Path(engine_module.__file__).read_text(encoding="utf-8")
    assert ".loc[" not in text and ".at[" not in text


def test_window_bounds_dates_cover_whole_days() -> None:
    hourly = flat_frame(24 * 4, start="2024-01-01")
    hourly.index = pd.date_range("2024-01-01", periods=96, freq="1h", tz="UTC", name="ts")
    cfg = bt_config(timeframe="1h")
    res = Backtester(cfg, Scripted(nothing), {A: hourly}).run(date(2024, 1, 2), date(2024, 1, 3))
    idx = res.equity_curve.index
    assert idx[0] == pd.Timestamp("2024-01-02T00:00Z")
    assert idx[-1] == pd.Timestamp("2024-01-03T23:00Z")
    assert len(idx) == 48


def test_window_bounds_datetimes_are_inclusive() -> None:
    bt = Backtester(bt_config(), Scripted(nothing), {A: flat_frame(10)})
    res = bt.run(day(2).to_pydatetime(), day(5).to_pydatetime())
    assert list(res.equity_curve.index) == [day(k) for k in range(2, 6)]


def test_default_window_is_the_configs() -> None:
    cfg = bt_config(backtest={"start": "2024-01-03", "end": "2024-01-05"})
    res = Backtester(cfg, Scripted(nothing), {A: flat_frame(10)}).run()
    assert list(res.equity_curve.index) == [day(2), day(3), day(4)]


@pytest.mark.parametrize(
    ("start", "match"),
    [
        (datetime(2024, 1, 2), "naive datetime"),
        ("2024-01-02", "must be a date or a UTC datetime"),
    ],
)
def test_bad_window_bounds_are_refused(start: Any, match: str) -> None:
    bt = Backtester(bt_config(), Scripted(nothing), {A: flat_frame(5)})
    with pytest.raises(ConfigError, match=match):
        bt.run(start)


def test_window_without_bars_is_refused() -> None:
    bt = Backtester(bt_config(), Scripted(nothing), {A: flat_frame(5)})
    with pytest.raises(ConfigError, match="no bars inside the backtest window"):
        bt.run(date(2025, 1, 1), date(2025, 2, 1))


def test_history_before_the_window_counts_toward_warmup() -> None:
    strat = Scripted(nothing, requires=("sma_5",))
    bt = Backtester(bt_config(), strat, {A: flat_frame(20)})
    bt.run(day(10).to_pydatetime(), day(12).to_pydatetime())
    assert [pd.Timestamp(c.ts) for c in bt.strategy.seen] == [day(10), day(11), day(12)]  # type: ignore[attr-defined]
    assert bt.strategy.seen[0].bar_index == 0  # type: ignore[attr-defined]


class Counting(Scripted):
    """Buys on its 2nd decision and sells on its 6th; the decision count is its state."""

    def __init__(self) -> None:
        self.n = 0
        super().__init__(self._plan)

    def _plan(self, ctx: BarContext) -> dict[str, float]:
        self.n += 1
        return {A: 0.5} if 2 <= self.n < 6 else {}

    def state(self) -> dict[str, Any]:
        return {"n": self.n}

    def load_state(self, s: dict[str, Any]) -> None:
        self.n = int(s["n"])


def test_each_run_starts_flat_with_pristine_strategy_and_risk_state() -> None:
    frames = {A: series_frame([100.0] * 5 + [60.0] * 15)}
    cfg = bt_config(risk={"max_drawdown": 0.15, "rebalance_band": 0.05})
    bt = Backtester(cfg, Counting(), frames)
    first_strategy = bt.strategy
    full = bt.run()
    w1 = bt.run(day(8).to_pydatetime(), day(16).to_pydatetime())
    w2 = bt.run(day(8).to_pydatetime(), day(16).to_pydatetime())
    assert bt.strategy is not first_strategy  # later runs use deep copies
    assert w1.metrics == w2.metrics
    pd.testing.assert_frame_equal(w1.trades, w2.trades)
    pd.testing.assert_frame_equal(w1.equity_curve, w2.equity_curve)
    assert w1.trades["ts_signal"].min() == day(9)  # counted from 0 again: 2nd decision of the run
    assert w1.equity_curve["equity"].iloc[0] == cfg.backtest.initial_cash
    assert w1.metrics["halts"] == []  # the drawdown of the full run is not remembered
    assert full.metrics["halts"] != []
    fresh = Backtester(cfg, Counting(), frames).run(day(8).to_pydatetime(), day(16).to_pydatetime())
    assert fresh.metrics == w1.metrics


class Unpicklable(Counting):
    """Holds a lock, so ``copy.deepcopy`` fails; windowed runs fall back to ``load_state``."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        super().__init__()


def test_strategy_that_cannot_be_copied_is_restored_from_its_state() -> None:
    with pytest.raises(TypeError):
        copy.deepcopy(Unpicklable())
    frames = {A: flat_frame(12)}
    bt = Backtester(bt_config(risk={"rebalance_band": 0.05}), Unpicklable(), frames)
    first = bt.run()
    with structlog.testing.capture_logs() as logs:
        again = bt.run()
    assert [e["event"] for e in logs].count("strategy_not_copyable") == 1
    assert next(e for e in logs if e["event"] == "strategy_not_copyable")["log_level"] == "warning"
    assert bt.strategy.n == 12 - 1  # type: ignore[attr-defined]
    assert first.metrics == again.metrics


# --------------------------------------------------------------------------- sizing inputs


def test_vol_target_sizing_reads_the_vol_feature() -> None:
    frames = synthetic_frames([A], n=60, start=datetime(2024, 1, 1, tzinfo=UTC))
    cfg = bt_config(risk={"sizing": "vol_target", "vol_lookback": 10, "target_vol": 0.15})
    strat = Scripted(hold_or({30: {A: 1.0}}))
    res = Backtester(cfg, strat, frames).run()
    assert "vol_10" in res.features[A].columns
    t = res.trades.iloc[0]
    # vol_target weight = target_vol / vol_10 at the decision bar (one symbol, capped at 1.0).
    vol = float(res.features[A]["vol_10"].loc[day(30)])
    close = float(frames[A]["close"].loc[day(30)])
    weight = min(0.15 / vol, 1.0)
    assert t["qty"] == pytest.approx(weight * 100_000 / close, rel=1e-6)


# --------------------------------------------------------------------------- regimes


def test_majority_label_smallest_on_a_tie_nan_when_none() -> None:
    majority = engine_module._majority
    assert majority([1.0, 1.0, 0.0]) == 1.0
    assert majority([1.0, 0.0]) == 0.0
    assert majority([2.0, float("nan"), 2.0, 1.0]) == 2.0
    assert np.isnan(majority([float("nan")]))
    assert np.isnan(majority([]))


def test_regimes_are_the_majority_label_of_the_tradable_symbols() -> None:
    frames = synthetic_frames([A, B, C], n=280, start=datetime(2023, 1, 1, tzinfo=UTC))
    cfg = bt_config(backtest={"start": "2023-01-01", "end": "2023-12-31"})
    res = Backtester(cfg, Scripted(nothing), frames).run()
    assert res.regimes is not None
    assert list(res.regimes.columns) == sorted(REGIME_FEATURES)
    labelled = res.regimes.dropna()
    assert len(labelled) > 10
    for ts, row in labelled.iterrows():
        for name in REGIME_FEATURES:
            values = [float(res.features[s][name].loc[ts]) for s in (A, B, C)]
            counts = Counter(v for v in values if v == v)
            best = max(counts.values())
            assert row[name] == min(v for v, c in counts.items() if c == best)
    assert res.metrics["by_regime"]  # performance by regime from the labelled bars


def test_frames_without_regime_columns_give_no_regimes(monkeypatch: pytest.MonkeyPatch) -> None:
    original = FeatureBuilder.build

    def without(self: FeatureBuilder, *args: Any, **kwargs: Any) -> Any:
        built = original(self, *args, **kwargs)
        return {s: f.drop(columns=[c for c in REGIME_FEATURES if c in f]) for s, f in built.items()}

    monkeypatch.setattr(FeatureBuilder, "build", without)
    res = Backtester(bt_config(), Scripted(nothing), {A: flat_frame(5)}).run()
    assert res.regimes is None
    assert res.metrics["by_regime"] == {}


def test_symbol_without_a_regime_column_is_left_out_of_the_vote(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original = FeatureBuilder.build

    def partial(self: FeatureBuilder, *args: Any, **kwargs: Any) -> Any:
        built = dict(original(self, *args, **kwargs))
        built[B] = built[B].drop(columns=["trend_regime_200"])
        return built

    monkeypatch.setattr(FeatureBuilder, "build", partial)
    frames = {A: flat_frame(5), B: flat_frame(5, symbol=B)}
    seen: list[dict[str, Any]] = []

    def look(ctx: BarContext) -> dict[str, float]:
        seen.append({s: dict(v) for s, v in ctx.regimes.items()})
        return {}

    Backtester(bt_config(), Scripted(look), frames).run()
    assert set(seen[0][A]) == set(REGIME_FEATURES)
    assert set(seen[0][B]) == {"vol_regime_20_250"}


# --------------------------------------------------------------------------- strict switch


def test_non_strict_run_gives_the_same_numbers_without_the_checks() -> None:
    frames = synthetic_frames([A, B], n=60, start=datetime(2024, 1, 1, tzinfo=UTC))
    plan = {3: {A: 0.5, B: 0.5}, 30: {A: 0.2}}
    cfg = bt_config(risk={"rebalance_band": 0.02})
    strict = Backtester(cfg, Scripted(hold_or(plan)), frames).run()
    loose = Backtester(cfg, Scripted(hold_or(plan)), frames, strict=False).run()
    assert Backtester(cfg, Scripted(nothing), frames).strict is True  # the default
    assert loose.metrics == strict.metrics
    pd.testing.assert_frame_equal(loose.trades, strict.trades)
    pd.testing.assert_frame_equal(loose.equity_curve, strict.equity_curve)
