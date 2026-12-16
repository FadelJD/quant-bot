"""Walk-forward analysis (spec section 10, method 1): windows, tuning, the reported summary."""

from __future__ import annotations

import itertools
from typing import Any

import pandas as pd
import pytest

from kestrel.validation.walk_forward import (
    Window,
    WindowScore,
    walk_forward,
    walk_forward_windows,
)

INDEX = list(pd.date_range("2024-01-01", periods=70, freq="1D", tz="UTC"))
"""70 bars: 6 windows give 7 slices of 10 bars."""


def pos(ts: pd.Timestamp) -> int:
    return INDEX.index(ts)


@pytest.mark.parametrize("mode", ["rolling", "anchored"])
def test_out_of_sample_windows_tile_the_period_without_overlap(mode: str) -> None:
    windows = walk_forward_windows(INDEX, 6, mode)
    oos = [(pos(w.oos_start), pos(w.oos_end)) for w in windows]
    # Slices 1..6 of 10 bars each, back to back, ending on the last bar.
    assert oos == [(10, 19), (20, 29), (30, 39), (40, 49), (50, 59), (60, 69)]
    for (_, hi), (lo, _) in itertools.pairwise(oos):
        assert lo == hi + 1
    covered = [i for lo, hi in oos for i in range(lo, hi + 1)]
    assert covered == list(range(10, 70))  # every bar after slice 0 exactly once


@pytest.mark.parametrize(
    ("mode", "is_starts"),
    [("rolling", [0, 10, 20, 30, 40, 50]), ("anchored", [0, 0, 0, 0, 0, 0])],
)
def test_in_sample_window_precedes_its_out_of_sample_window(
    mode: str, is_starts: list[int]
) -> None:
    windows = walk_forward_windows(INDEX, 6, mode)
    assert [pos(w.is_start) for w in windows] == is_starts
    for w in windows:
        assert pos(w.is_end) == pos(w.oos_start) - 1  # adjacent, no gap, no overlap
        assert w.is_end < w.oos_start


def test_last_window_takes_the_remainder() -> None:
    index = list(pd.date_range("2024-01-01", periods=75, freq="1D", tz="UTC"))  # 5 left over
    windows = walk_forward_windows(index, 6)
    assert [index.index(w.oos_start) for w in windows] == [10, 20, 30, 40, 50, 60]
    assert index.index(windows[-1].oos_end) == 74
    assert windows[-1] == Window(index[50], index[59], index[60], index[74])


@pytest.mark.parametrize(
    ("n_bars", "n_windows", "count"),
    [(14, 6, 6), (13, 6, 0), (4, 1, 1), (3, 1, 0), (70, 0, 0), (70, -1, 0)],
)
def test_window_count_needs_two_bars_per_slice(n_bars: int, n_windows: int, count: int) -> None:
    assert len(walk_forward_windows(INDEX[:n_bars], n_windows)) == count


def test_unknown_mode_is_an_error() -> None:
    with pytest.raises(ValueError, match="rolling or anchored"):
        walk_forward_windows(INDEX, 3, "expanding")


SCRIPT = {1: (0.5, -0.02), 2: (0.4, -0.01), 3: (-0.2, 0.03)}
"""Slice -> (Sharpe, return); every other slice scores (1.0, 0.05)."""


def scripted(start: pd.Timestamp, end: pd.Timestamp, params: dict[str, Any]) -> WindowScore:
    sharpe, ret = SCRIPT.get(pos(start) // 10, (1.0, 0.05))
    return WindowScore(sharpe + params.get("bump", 0.0), ret)


def test_reports_each_window_and_the_summary() -> None:
    wf = walk_forward(scripted, INDEX, n_windows=6, params={"bump": 0.0})
    assert wf["mode"] == "rolling"
    rows = wf["windows"]
    assert len(rows) == 6
    # Window k trains on slice k and tests on slice k + 1.
    assert [r["is_sharpe"] for r in rows] == [1.0, 0.5, 0.4, -0.2, 1.0, 1.0]
    assert [r["oos_sharpe"] for r in rows] == [0.5, 0.4, -0.2, 1.0, 1.0, 1.0]
    assert [r["oos_return"] for r in rows] == [-0.02, -0.01, 0.03, 0.05, 0.05, 0.05]
    assert rows[0]["is_start"] == INDEX[0].isoformat()
    assert rows[0]["oos_end"] == INDEX[19].isoformat()
    assert all(r["params"] == {"bump": 0.0} for r in rows)
    assert wf["is_sharpe_mean"] == pytest.approx(3.7 / 6)
    assert wf["oos_sharpe_mean"] == pytest.approx(3.7 / 6)
    assert wf["oos_is_ratio"] == pytest.approx(1.0)


def test_fraction_positive_counts_positive_out_of_sample_returns() -> None:
    # Spec: "the fraction of windows with positive OOS return". Windows 0 and 1 have a positive
    # Sharpe but a negative return; window 2 the opposite.
    wf = walk_forward(scripted, INDEX, n_windows=6)
    assert wf["fraction_positive_oos"] == pytest.approx(4 / 6)
    assert wf["fraction_positive"] == pytest.approx(5 / 6)  # legacy: share of positive Sharpes


def test_ratio_is_the_ratio_of_the_mean_sharpes() -> None:
    def run(start: pd.Timestamp, end: pd.Timestamp, params: dict[str, Any]) -> float:
        return 2.0 if pos(start) < 30 else 0.5  # a bare float is read as the Sharpe

    wf = walk_forward(run, INDEX, n_windows=6)
    is_mean = (2.0 * 3 + 0.5 * 3) / 6
    oos_mean = (2.0 * 2 + 0.5 * 4) / 6
    assert wf["oos_is_ratio"] == pytest.approx(oos_mean / is_mean)
    assert wf["windows"][0]["oos_return"] is None  # a bare float carries no return
    assert wf["fraction_positive_oos"] is None


def test_ratio_is_null_when_the_in_sample_mean_is_not_positive() -> None:
    wf = walk_forward(lambda s, e, p: WindowScore(-0.5, -0.01), INDEX, n_windows=3)
    assert wf["is_sharpe_mean"] == pytest.approx(-0.5)
    assert wf["oos_is_ratio"] is None
    zero = walk_forward(lambda s, e, p: WindowScore(0.0, 0.0), INDEX, n_windows=3)
    assert zero["oos_is_ratio"] is None
    assert zero["fraction_positive_oos"] == 0.0


def test_grid_tunes_in_sample_and_evaluates_only_the_winner_out_of_sample() -> None:
    calls: list[tuple[int, dict[str, Any]]] = []

    def run(start: pd.Timestamp, end: pd.Timestamp, params: dict[str, Any]) -> WindowScore:
        calls.append((pos(start), dict(params)))
        return scripted(start, end, params)

    grid = [{"bump": 0.0}, {"bump": 0.3}, {"bump": -1.0}]
    wf = walk_forward(run, INDEX, n_windows=6, params={"bump": 0.0}, grid=grid)
    assert all(r["params"] == {"bump": 0.3} for r in wf["windows"])
    assert wf["windows"][0]["is_sharpe"] == pytest.approx(1.3)
    assert wf["windows"][0]["oos_sharpe"] == pytest.approx(0.8)
    # Per window: three in-sample runs, then one out-of-sample run with the winner.
    first = calls[:4]
    assert [c[0] for c in first] == [0, 0, 0, 10]
    assert first[3][1] == {"bump": 0.3}
    assert len(calls) == 6 * 4


def test_grid_tie_keeps_the_first_candidate_and_skips_invalid_ones() -> None:
    def run(start: pd.Timestamp, end: pd.Timestamp, params: dict[str, Any]) -> WindowScore | None:
        if params["k"] == "bad":
            return None  # invalid parameters
        if params["k"] == "nan":
            return WindowScore(None, None)  # a window without a Sharpe
        return WindowScore(1.0, 0.01)

    grid = [{"k": "bad"}, {"k": "nan"}, {"k": "a"}, {"k": "b"}]
    wf = walk_forward(run, INDEX, n_windows=2, params={"k": "base"}, grid=grid)
    assert [r["params"] for r in wf["windows"]] == [{"k": "a"}, {"k": "a"}]


def test_no_valid_candidate_falls_back_to_the_fixed_params() -> None:
    seen: list[dict[str, Any]] = []

    def run(start: pd.Timestamp, end: pd.Timestamp, params: dict[str, Any]) -> WindowScore | None:
        seen.append(dict(params))
        return None if params != {"k": 0} else WindowScore(0.7, 0.02)

    wf = walk_forward(run, INDEX, n_windows=2, params={"k": 0}, grid=[{"k": 1}, {"k": 2}])
    rows = wf["windows"]
    assert [r["params"] for r in rows] == [{"k": 0}, {"k": 0}]
    assert [r["is_sharpe"] for r in rows] == [None, None]
    assert [r["oos_sharpe"] for r in rows] == [0.7, 0.7]
    assert wf["is_sharpe_mean"] is None
    assert wf["oos_is_ratio"] is None


def test_a_window_without_a_result_is_reported_as_null() -> None:
    wf = walk_forward(lambda s, e, p: None, INDEX, n_windows=2)
    assert [r["oos_sharpe"] for r in wf["windows"]] == [None, None]
    assert [r["oos_return"] for r in wf["windows"]] == [None, None]
    assert wf["oos_sharpe_mean"] is None
    assert wf["fraction_positive_oos"] is None
    assert wf["fraction_positive"] is None


def test_anchored_mode_is_reported_and_too_few_bars_give_no_windows() -> None:
    wf = walk_forward(scripted, INDEX, n_windows=6, mode="anchored")
    assert wf["mode"] == "anchored"
    assert wf["windows"][5]["is_start"] == INDEX[0].isoformat()
    empty = walk_forward(scripted, INDEX[:5], n_windows=6)
    assert empty["windows"] == []
    assert empty["is_sharpe_mean"] is None
    assert empty["oos_is_ratio"] is None
