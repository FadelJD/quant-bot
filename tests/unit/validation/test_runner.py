"""The validation runner's pieces: quick and full plans, one backtester per parameter set (D05)."""

from __future__ import annotations

from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any, cast

import numpy as np
import pandas as pd
import pytest

from kestrel.backtest.engine import Backtester, BacktestResult
from kestrel.config import ValidationConfig
from kestrel.errors import ConfigError
from kestrel.reporting.metrics import sharpe
from kestrel.types import default_meta
from kestrel.validation.runner import (
    QUICK_AUDIT_BARS,
    QUICK_MEMORISATION,
    QUICK_RESAMPLES,
    QUICK_SENSITIVITY_AXES,
    QUICK_WINDOWS,
    SuitePlan,
    _finite,
    _first_tradable,
    _full_params,
    _params_key,
    _Runs,
    sharpe_of,
)
from kestrel.validation.walk_forward import WindowScore, walk_forward
from tests.unit.validation.support import (
    TINY_SYMBOLS,
    AlternatorParams,
    alternator,
    tiny_config,
    tiny_frames,
)


def test_full_plan_uses_the_configured_counts() -> None:
    v = ValidationConfig(
        n_windows=8,
        mc_resamples=700,
        bootstrap_resamples=900,
        memorisation_resamples=4,
        lookahead_audit_bars=15,
    )
    assert SuitePlan.from_config(v, False) == SuitePlan(
        quick=False,
        n_windows=8,
        mc_resamples=700,
        bootstrap_resamples=900,
        memorisation_resamples=4,
        sensitivity_design="grid",
        sensitivity_axes=3,
        audit_bars=15,
        audit_perturb=True,
    )


def test_quick_plan_caps_every_count() -> None:
    assert (QUICK_WINDOWS, QUICK_RESAMPLES, QUICK_MEMORISATION) == (3, 200, 2)
    assert (QUICK_AUDIT_BARS, QUICK_SENSITIVITY_AXES) == (10, 2)
    assert SuitePlan.from_config(ValidationConfig(), True) == SuitePlan(
        quick=True,
        n_windows=3,
        mc_resamples=200,
        bootstrap_resamples=200,
        memorisation_resamples=2,
        sensitivity_design="star",
        sensitivity_axes=2,
        audit_bars=10,
        audit_perturb=False,
    )
    small = ValidationConfig(
        n_windows=2,
        mc_resamples=50,
        bootstrap_resamples=60,
        memorisation_resamples=1,
        lookahead_audit_bars=4,
    )
    plan = SuitePlan.from_config(small, True)
    assert (plan.n_windows, plan.mc_resamples, plan.bootstrap_resamples) == (2, 50, 60)
    assert (plan.memorisation_resamples, plan.audit_bars) == (1, 4)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (1.5, 1.5),
        (2, 2.0),
        (np.float64(-0.25), -0.25),
        ("0.5", 0.5),
        (None, None),
        (True, None),
        (float("nan"), None),
        (float("inf"), None),
        ("abc", None),
        (object(), None),
        ([1.0], None),
    ],
)
def test_finite(value: object, expected: float | None) -> None:
    assert _finite(value) == expected


def test_params_key_ignores_key_order() -> None:
    assert _params_key({"b": 1, "a": 2}) == _params_key({"a": 2, "b": 1})
    assert _params_key({"a": 1}) != _params_key({"a": 2})
    assert _params_key({"p": pd.Timestamp("2024-01-01")}) == '{"p": "2024-01-01 00:00:00"}'


def test_full_params_completes_a_candidate_with_the_defaults() -> None:
    assert _full_params(alternator, {"hold_bars": 5}) == {"hold_bars": 5, "weight": 1.0}
    assert _full_params(alternator, {}) == {"hold_bars": 3, "weight": 1.0}
    # Invalid candidates are kept as given (the walk-forward skips them).
    assert _full_params(alternator, {"hold_bars": 0}) == {"hold_bars": 0}
    assert _full_params(alternator, {"nope": 1}) == {"nope": 1}


def test_first_tradable_bar_from_the_warmup_events() -> None:
    def result(events: list[dict[str, Any]]) -> BacktestResult:
        return cast(BacktestResult, SimpleNamespace(events=events))

    start = pd.Timestamp("2022-01-01", tz="UTC")
    events: list[dict[str, Any]] = [
        {"type": "warmup", "ts": "2022-01-05T00:00:00+00:00"},
        {"type": "warmup", "ts": "2022-01-03T00:00:00+00:00"},
        {"type": "warmup", "ts": None},  # a symbol that never became tradable
        {"type": "fill", "ts": "2021-12-01T00:00:00+00:00"},
    ]
    assert _first_tradable(result(events), start) == pd.Timestamp("2022-01-03", tz="UTC")
    late = pd.Timestamp("2022-02-01", tz="UTC")
    assert _first_tradable(result(events), late) == late  # never before the window start
    assert _first_tradable(result([]), start) == start
    assert _first_tradable(result([{"type": "warmup", "ts": None}]), start) == start


def test_sharpe_of_is_the_metrics_sharpe() -> None:
    r = np.random.default_rng(3).normal(0.001, 0.01, 200)
    assert sharpe_of(r, 365) == sharpe(r, 365)


# --------------------------------------------------------------------------- _Runs


@pytest.fixture
def runs() -> _Runs:
    frames = tiny_frames(n=120)
    meta = {s: default_meta(s, "crypto") for s in TINY_SYMBOLS}
    return _Runs(tiny_config(), frames, meta, alternator, "unit-run")


def test_invalid_parameters_give_no_strategy_and_no_backtester(runs: _Runs) -> None:
    assert runs.strategy({"hold_bars": 0}) is None
    assert runs.strategy({"unknown": 1}) is None
    assert runs.backtester({"hold_bars": 0}) is None
    assert runs.run(None) is None
    assert runs.full_sharpe({"hold_bars": 0}) is None
    idx = tiny_frames(n=120)["SYN1/USDT"].index
    assert runs.window(idx[10], idx[20], {"hold_bars": 0}) is None
    assert runs.built == 0


def test_backtesters_are_cached_per_parameter_set(runs: _Runs) -> None:
    a = runs.backtester({"hold_bars": 3, "weight": 1.0})
    assert a is not None
    assert runs.backtester({"weight": 1.0, "hold_bars": 3}) is a  # same set, any key order
    assert runs.built == 1
    b = runs.backtester({"hold_bars": 4, "weight": 1.0})
    assert b is not None and b is not a
    assert runs.built == 2
    # Other inputs (cost stress, memorisation) or cache=False are never kept.
    other = runs.backtester({"hold_bars": 5, "weight": 1.0}, cache=False)
    assert runs.backtester({"hold_bars": 5, "weight": 1.0}) is not other
    stressed = runs.backtester({"hold_bars": 3, "weight": 1.0}, cfg=tiny_config())
    assert stressed is not None and stressed is not a
    moved = runs.backtester({"hold_bars": 3, "weight": 1.0}, frames=tiny_frames(n=120, seed=9))
    assert moved is not None and moved is not a
    assert runs.backtester({"hold_bars": 3, "weight": 1.0}) is a
    assert runs.built == 6
    assert a.run_id == "unit-run"


def test_a_window_without_bars_gives_no_result(runs: _Runs) -> None:
    bt = runs.backtester({"hold_bars": 3})
    later = pd.Timestamp("2030-01-01", tz="UTC")
    assert runs.run(bt, later, later + pd.Timedelta(days=5)) is None  # ConfigError -> None
    with pytest.raises(ConfigError):
        assert bt is not None
        bt.run(start=later.to_pydatetime(), end=later.to_pydatetime())


def test_windows_and_full_sharpes_are_memoised(runs: _Runs) -> None:
    params = {"hold_bars": 3, "weight": 1.0}
    idx = tiny_frames(n=120)["SYN1/USDT"].index
    score = runs.window(idx[40], idx[79], params)
    assert isinstance(score, WindowScore)
    assert score.sharpe is not None and score.total_return is not None
    calls: list[int] = []
    original = Backtester.run

    def counting(self: Backtester, *a: Any, **k: Any) -> BacktestResult:
        calls.append(1)
        return original(self, *a, **k)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(Backtester, "run", counting)
        assert runs.window(idx[40], idx[79], dict(params)) == score
        assert calls == []
        full = runs.full_sharpe(params)
        assert runs.full_sharpe(params) == full
        assert len(calls) == 1
    runs.remember({"hold_bars": 9}, 1.25)
    assert runs.full_sharpe({"hold_bars": 9}) == 1.25


def test_full_sharpe_matches_a_plain_backtest(runs: _Runs) -> None:
    params = {"hold_bars": 4, "weight": 1.0}
    bt = Backtester(tiny_config(), alternator(params), tiny_frames(n=120), meta=runs.meta)
    expected = bt.run().metrics["sharpe"]
    assert runs.full_sharpe(params, cache=True) == pytest.approx(expected)
    assert runs.built == 1
    assert runs.backtester(params) is not None
    assert runs.built == 1  # cache=True kept it for the walk-forward


# --------------------------------------------------------------------------- D05


@pytest.fixture
def feature_builds() -> Iterator[list[int]]:
    """Counts ``Backtester._build`` calls (one per feature and array build)."""
    builds: list[int] = []
    original = Backtester._build

    def counting(self: Backtester) -> Any:
        builds.append(1)
        return original(self)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(Backtester, "_build", counting)
        yield builds


@pytest.mark.parametrize("n_windows", [3, 8])
def test_d05_walk_forward_builds_one_backtester_per_parameter_set(
    n_windows: int, feature_builds: list[int]
) -> None:
    frames = tiny_frames(n=120)
    meta = {s: default_meta(s, "crypto") for s in TINY_SYMBOLS}
    runs = _Runs(tiny_config(), frames, meta, alternator, "d05")
    params = AlternatorParams().model_dump()
    index = list(frames["SYN1/USDT"].index[5:])
    wf = walk_forward(runs.window, index, n_windows=n_windows, params=params)
    assert len(wf["windows"]) == n_windows
    assert all(w["oos_sharpe"] is not None for w in wf["windows"])
    # Every window is a windowed run on the same backtester; features are built once.
    assert runs.built == 1
    assert len(feature_builds) == 1


def test_d05_a_tuned_grid_builds_one_backtester_per_candidate(feature_builds: list[int]) -> None:
    frames = tiny_frames(n=120)
    meta = {s: default_meta(s, "crypto") for s in TINY_SYMBOLS}
    runs = _Runs(tiny_config(), frames, meta, alternator, "d05")
    grid = [{"hold_bars": h, "weight": 1.0} for h in (2, 3, 4)]
    index = list(frames["SYN1/USDT"].index[5:])
    wf = walk_forward(runs.window, index, n_windows=6, params=grid[1], grid=grid)
    assert len(wf["windows"]) == 6
    assert runs.built == 3
    assert len(feature_builds) == 3
