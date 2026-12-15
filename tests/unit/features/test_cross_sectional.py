"""Cross-sectional rank and z-score across the universe (spec 7: "per-timestamp rank and z-score of
momentum and volatility across the universe", for the ranker)."""

from __future__ import annotations

import math

import numpy as np
import pandas as pd
import pytest

from kestrel.features import add_cross_sectional, cross_sectional_outputs
from kestrel.features.cross_sectional import MIN_SYMBOLS

NAN = float("nan")


def days(n: int) -> pd.DatetimeIndex:
    return pd.date_range("2024-01-01", periods=n, freq="D", tz="UTC", name="ts")


def column(frames: dict[str, pd.DataFrame], sym: str, col: str) -> list[float]:
    return [float(v) for v in frames[sym][col]]


def assert_list(got: list[float], want: list[float]) -> None:
    assert len(got) == len(want)
    for a, b in zip(got, want, strict=True):
        assert (math.isnan(a) and math.isnan(b)) or a == pytest.approx(b, abs=1e-6), (got, want)


def test_docstring_worked_example() -> None:
    """``C`` is missing at ``t1`` and NaN at ``t2``; ties average; NaN is excluded, not last.

    t0: A=1, B=3, C=2 -> ranks 1/3, 1, 2/3; mean 2, pstdev sqrt(2/3) -> z -1.224745, 1.224745, 0.
    t1: A=5, B=4 -> ranks 1, 1/2; z 1, -1.
    t2: A=2, B=2, C=NaN -> both (0 + (2 + 1) / 2) / 2 = 0.75; std 0 -> z NaN.
    """
    idx = days(3)
    frames = {
        "A": pd.DataFrame({"m": [1.0, 5.0, 2.0]}, index=idx),
        "B": pd.DataFrame({"m": [3.0, 4.0, 2.0]}, index=idx),
        "C": pd.DataFrame({"m": [2.0, NAN]}, index=idx[[0, 2]]),
    }
    out = add_cross_sectional(frames, ["m"])
    assert out is frames
    assert_list(column(frames, "A", "xs_rank_m"), [1 / 3, 1.0, 0.75])
    assert_list(column(frames, "B", "xs_rank_m"), [1.0, 0.5, 0.75])
    assert_list(column(frames, "C", "xs_rank_m"), [2 / 3, NAN])
    assert_list(column(frames, "A", "xs_z_m"), [-1.224745, 1.0, NAN])
    assert_list(column(frames, "B", "xs_z_m"), [1.224745, -1.0, NAN])
    assert_list(column(frames, "C", "xs_z_m"), [0.0, NAN])


def test_nan_is_excluded_not_ranked_last() -> None:
    idx = days(1)
    frames = {
        "A": pd.DataFrame({"m": [1.0]}, index=idx),
        "B": pd.DataFrame({"m": [NAN]}, index=idx),
        "C": pd.DataFrame({"m": [2.0]}, index=idx),
    }
    add_cross_sectional(frames, ["m"])
    assert column(frames, "A", "xs_rank_m") == [0.5]
    assert column(frames, "C", "xs_rank_m") == [1.0]
    assert math.isnan(column(frames, "B", "xs_rank_m")[0])


def test_fewer_than_two_valid_symbols_give_no_rank() -> None:
    assert MIN_SYMBOLS == 2
    idx = days(1)
    frames = {
        "A": pd.DataFrame({"m": [1.0]}, index=idx),
        "B": pd.DataFrame({"m": [NAN]}, index=idx),
    }
    add_cross_sectional(frames, ["m"])
    assert math.isnan(column(frames, "A", "xs_rank_m")[0])
    assert math.isnan(column(frames, "A", "xs_z_m")[0])


def test_ranks_are_in_zero_one_and_z_scores_centre_on_zero() -> None:
    rng = np.random.default_rng(5)
    idx = days(30)
    frames = {s: pd.DataFrame({"m": rng.normal(size=30)}, index=idx) for s in "ABCDE"}
    add_cross_sectional(frames, ["m"])
    ranks = pd.DataFrame({s: f["xs_rank_m"] for s, f in frames.items()})
    z = pd.DataFrame({s: f["xs_z_m"] for s, f in frames.items()})
    assert ((ranks > 0) & (ranks <= 1)).all().all()
    assert np.allclose(z.mean(axis=1), 0.0, atol=1e-12)
    assert np.allclose(z.std(axis=1, ddof=0), 1.0)


def test_a_symbol_without_the_column_gets_empty_outputs() -> None:
    idx = days(2)
    frames = {
        "A": pd.DataFrame({"m": [1.0, 2.0]}, index=idx),
        "B": pd.DataFrame({"m": [2.0, 1.0]}, index=idx),
        "C": pd.DataFrame({"other": [5.0, 5.0]}, index=idx),
    }
    add_cross_sectional(frames, ["m"])
    assert column(frames, "A", "xs_rank_m") == [0.5, 1.0]
    assert frames["C"]["xs_rank_m"].isna().all() and frames["C"]["xs_z_m"].isna().all()


def test_a_column_no_frame_has_adds_nothing_and_empty_input_is_returned() -> None:
    frames = {"A": pd.DataFrame({"m": [1.0]}, index=days(1))}
    add_cross_sectional(frames, ["absent"])
    assert list(frames["A"].columns) == ["m"]
    empty: dict[str, pd.DataFrame] = {}
    assert add_cross_sectional(empty, ["m"]) is empty


def test_outputs_are_listed_in_order() -> None:
    assert cross_sectional_outputs(["ret_5", "vol_20"]) == [
        "xs_rank_ret_5",
        "xs_z_ret_5",
        "xs_rank_vol_20",
        "xs_z_vol_20",
    ]
    assert cross_sectional_outputs([]) == []
