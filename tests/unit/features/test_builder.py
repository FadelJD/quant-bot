"""``build_features`` and the per-run ``FeatureBuilder`` cache.

Spec 7: "Features are computed once per run and cached in memory keyed by (symbol, timeframe,
feature spec hash)". Every cached or incrementally appended frame must equal a fresh build.
"""

from __future__ import annotations

from collections.abc import Callable

import numpy as np
import pandas as pd
import pytest

from kestrel.errors import ConfigError, DataError
from kestrel.features import FeatureBuilder, build_features, lookback_of, spec_hash
from tests.unit.features.test_indicators import random_ohlcv

WINDOW = ["sma_10", "vol_10", "zscore_10", "boll_10_2", "ret_5", "volz_10", "dollar_volume"]
"""Window features only, so the incremental path applies (lookback 11)."""


def priced(n: int = 120, seed: int = 11) -> pd.DataFrame:
    frame = random_ohlcv(n=n, seed=seed)
    frame["symbol"] = "X"  # a text column, as data-layer frames have
    return frame


def bump(frame: pd.DataFrame, row: int, col: str, factor: float) -> pd.DataFrame:
    """Scale one value in place (a revised bar) and return the frame."""
    values = frame[col].to_numpy(dtype=float, copy=True)
    values[row] *= factor
    frame[col] = values
    return frame


def assert_same(a: pd.DataFrame, b: pd.DataFrame) -> None:
    assert list(a.columns) == list(b.columns)
    assert a.index.equals(b.index)
    for col in a.columns:
        x, y = a[col].to_numpy(), b[col].to_numpy()
        if x.dtype.kind in "fiub":
            assert np.allclose(
                x.astype(float), y.astype(float), rtol=1e-9, atol=1e-12, equal_nan=True
            ), col
        else:
            assert (x == y).all(), col


# --------------------------------------------------------------------------- build_features


def test_build_features_adds_columns_to_a_copy() -> None:
    frame = priced(30)
    before = frame.copy()
    out = build_features(frame, ["sma_5", "macd_3_6_3"])
    assert frame.equals(before)
    assert list(out.columns) == [
        *frame.columns,
        "sma_5",
        "macd_3_6_3",
        "macd_3_6_3_signal",
        "macd_3_6_3_hist",
    ]


def test_build_features_drops_the_data_layers_filled_flag() -> None:
    frame = priced(20)
    frame["filled"] = False
    out = build_features(frame, ["sma_3"])
    assert "filled" not in out.columns and "sma_3" in out.columns


@pytest.mark.parametrize(
    "bad",
    [
        lambda f: f.iloc[::-1],
        lambda f: pd.concat([f.iloc[:5], f.iloc[4:10]]),
    ],
    ids=["descending", "duplicate"],
)
def test_build_features_needs_an_ascending_unique_index(
    bad: Callable[[pd.DataFrame], pd.DataFrame],
) -> None:
    with pytest.raises(DataError, match="ascending and unique"):
        build_features(bad(priced(10)), ["sma_3"])


def test_build_features_names_missing_input_columns() -> None:
    frame = priced(10).drop(columns=["high", "volume"])
    with pytest.raises(DataError, match=r"lacks columns \['high', 'volume'\]"):
        build_features(frame, ["adx_3", "volz_3"])


def test_build_features_rejects_an_unknown_feature() -> None:
    with pytest.raises(ConfigError, match="unknown feature 'momentum_3'"):
        build_features(priced(10), ["momentum_3"])


def test_spec_hash_is_stable_and_canonical() -> None:
    assert spec_hash(["macd"]) == spec_hash(["macd_12_26_9"])
    assert spec_hash(["sma_5", "sma_10"]) == spec_hash(["sma_5", "sma_10"])
    assert spec_hash(["sma_5", "sma_10"]) != spec_hash(["sma_5", "sma_20"])
    assert len(spec_hash(["sma_5"])) == 12


# --------------------------------------------------------------------------- cache


def test_a_repeat_build_is_a_cache_hit_returning_the_same_frame() -> None:
    fb = FeatureBuilder(per_year=365.0)
    frame = priced()
    first = fb.build({"X": frame}, WINDOW, timeframe="1d")
    again = fb.build({"X": frame.copy()}, WINDOW, timeframe="1d")
    assert again["X"] is first["X"]
    assert fb.stats == {"hits": 1, "misses": 1, "incremental": 0, "evictions": 0, "entries": 1}
    assert len(fb) == 1
    assert_same(first["X"], build_features(frame, WINDOW))


def test_the_key_includes_timeframe_and_feature_list() -> None:
    fb = FeatureBuilder()
    frame = priced(40)
    fb.build({"X": frame}, ["sma_5"], timeframe="1d")
    fb.build({"X": frame}, ["sma_5"], timeframe="1h")
    fb.build({"X": frame}, ["sma_6"], timeframe="1d")
    fb.build({"Y": frame}, ["sma_5"], timeframe="1d")
    assert fb.misses == 4 and fb.hits == 0 and len(fb) == 4


def test_builder_passes_its_bars_per_year() -> None:
    frame = priced(40)
    got = FeatureBuilder(per_year=252.0).build({"X": frame}, ["vol_10"], timeframe="1d")["X"]
    assert_same(got, build_features(frame, ["vol_10"], per_year=252.0))


def test_a_revised_bar_is_rebuilt_never_served_stale() -> None:
    fb = FeatureBuilder()
    frame = priced()
    fb.build({"X": frame}, WINDOW, timeframe="1d")
    revised = bump(frame.copy(), -1, "close", 1.05)  # same length and last ts
    out = fb.build({"X": revised}, WINDOW, timeframe="1d")["X"]
    assert fb.hits == 0 and fb.misses == 2
    assert_same(out, build_features(revised, WINDOW))


@pytest.mark.parametrize("new_rows", [1, 3])
def test_new_bars_are_appended_incrementally_and_equal_a_fresh_build(new_rows: int) -> None:
    full = priced()
    fb = FeatureBuilder()
    fb.build({"X": full.iloc[: len(full) - new_rows]}, WINDOW, timeframe="1d")
    out = fb.build({"X": full}, WINDOW, timeframe="1d")["X"]
    assert fb.incremental == 1 and fb.misses == 1 and len(fb) == 1
    assert_same(out, build_features(full, WINDOW))


def test_d32_gap_filled_frames_are_appended_incrementally() -> None:
    # A data-layer frame with ``allow_gaps`` carries the internal ``filled`` column. The cached
    # features never have it (build_features strips it), so the append must compare the stripped
    # input, not decline because ``filled`` is missing from the cached frame.
    full = priced()
    full["filled"] = False
    full.loc[full.index[50], "filled"] = True
    fb = FeatureBuilder()
    fb.build({"X": full.iloc[:-1]}, WINDOW, timeframe="1d")
    out = fb.build({"X": full}, WINDOW, timeframe="1d")["X"]
    assert fb.incremental == 1 and fb.misses == 1
    assert "filled" not in out.columns
    assert_same(out, build_features(full, WINDOW))


def test_a_sliding_window_appends_and_blanks_the_new_lookback_rows() -> None:
    full = priced()
    fb = FeatureBuilder()
    fb.build({"X": full.iloc[:100]}, WINDOW, timeframe="1d")
    slid = full.iloc[2:102]
    out = fb.build({"X": slid}, WINDOW, timeframe="1d")["X"]
    assert fb.incremental == 1
    fresh = build_features(slid, WINDOW)
    assert_same(out, fresh)
    assert out["sma_10"].iloc[:9].isna().all() and out["sma_10"].iloc[9:].notna().all()


def test_recursive_features_are_always_rebuilt_in_full() -> None:
    full = priced()
    fb = FeatureBuilder()
    fb.build({"X": full.iloc[:-1]}, ["rsi_5", "sma_5"], timeframe="1d")
    out = fb.build({"X": full}, ["rsi_5", "sma_5"], timeframe="1d")["X"]
    assert fb.incremental == 0 and fb.misses == 2
    assert_same(out, build_features(full, ["rsi_5", "sma_5"]))


@pytest.mark.parametrize(
    "case",
    [
        "tail longer than half the frame",
        "previous last bar not in the frame",
        "more history than the cached frame",
        "different timestamps before the cut",
        "extra numeric column",
        "an older bar revised",
        "no new bar",
    ],
)
def test_the_incremental_path_declines_and_a_full_build_is_correct(case: str) -> None:
    full = priced()
    first: pd.DataFrame = full.iloc[:100]
    second: pd.DataFrame
    if case == "tail longer than half the frame":
        first, second = full.iloc[:12], full.iloc[:20]  # lookback 11 + 8 new > 20 / 2
    elif case == "previous last bar not in the frame":
        second = full.drop(full.index[99])
    elif case == "more history than the cached frame":
        first, second = full.iloc[10:100], full.iloc[:101]
    elif case == "different timestamps before the cut":
        second = full.drop(full.index[50]).iloc[:101]
    elif case == "extra numeric column":
        second = full.iloc[:101].assign(vwap=1.0)
    elif case == "an older bar revised":
        second = bump(full.iloc[:101].copy(), 40, "close", 1.01)
    else:
        second = bump(full.iloc[:100].copy(), 40, "open", 1.01)
    fb = FeatureBuilder()
    fb.build({"X": first}, WINDOW, timeframe="1d")
    out = fb.build({"X": second}, WINDOW, timeframe="1d")["X"]
    assert fb.incremental == 0 and fb.misses == 2
    assert_same(out, build_features(second, WINDOW))


def test_an_empty_cached_frame_and_a_one_row_frame_are_built_in_full() -> None:
    full = priced(30)
    fb = FeatureBuilder()
    fb.build({"X": full.iloc[:0]}, ["sma_3"], timeframe="1d")
    out = fb.build({"X": full}, ["sma_3"], timeframe="1d")["X"]  # nothing to append to
    one = fb.build({"X": full.iloc[:1]}, ["sma_3"], timeframe="1d")["X"]
    assert fb.incremental == 0 and fb.misses == 3
    assert_same(out, build_features(full, ["sma_3"]))
    assert_same(one, build_features(full.iloc[:1], ["sma_3"]))


def test_the_cache_is_capped_least_recently_used_first() -> None:
    fb = FeatureBuilder(max_entries=3)
    frames = {f"S{i}": priced(30, seed=i) for i in range(4)}
    fb.build({s: frames[s] for s in ("S0", "S1", "S2")}, ["sma_5"], timeframe="1d")
    fb.build({"S0": frames["S0"]}, ["sma_5"], timeframe="1d")  # S0 is now the most recent
    fb.build({"S3": frames["S3"]}, ["sma_5"], timeframe="1d")  # evicts S1
    assert len(fb) == 3 and fb.evictions == 1
    hits = fb.hits
    fb.build({"S0": frames["S0"], "S2": frames["S2"]}, ["sma_5"], timeframe="1d")
    assert fb.hits == hits + 2
    fb.build({"S1": frames["S1"]}, ["sma_5"], timeframe="1d")
    assert fb.misses == 5


def test_evicting_an_older_entry_keeps_the_symbols_latest_for_appends() -> None:
    full = priced()
    fb = FeatureBuilder(max_entries=1)
    fb.build({"X": full.iloc[:99]}, WINDOW, timeframe="1d")
    revised = bump(full.iloc[:99].copy(), 10, "close", 1.01)
    fb.build({"X": revised}, WINDOW, timeframe="1d")  # a second entry for X evicts the first
    grown = pd.concat([revised, full.iloc[99:100]])
    out = fb.build({"X": grown}, WINDOW, timeframe="1d")["X"]
    assert fb.evictions == 1 and fb.incremental == 1
    assert_same(out, build_features(grown, WINDOW))


def test_clear_empties_the_cache_and_keeps_the_counters() -> None:
    fb = FeatureBuilder()
    frame = priced(30)
    first = fb.build({"X": frame}, ["sma_5"], timeframe="1d", cross_sectional=["sma_5"])
    fb.clear()
    assert len(fb) == 0 and fb.misses == 1
    again = fb.build({"X": frame}, ["sma_5"], timeframe="1d", cross_sectional=["sma_5"])
    assert fb.hits == 0 and fb.misses == 2 and fb.incremental == 0
    assert again["X"] is not first["X"]
    assert_same(again["X"], first["X"])


def test_max_entries_must_be_positive() -> None:
    with pytest.raises(ValueError, match="at least 1, got 0"):
        FeatureBuilder(max_entries=0)


def test_warmup_is_the_largest_lookback() -> None:
    assert FeatureBuilder.warmup(["sma_20", "rsi_14"]) == lookback_of(["rsi_14"]) == 57


def test_an_integer_index_is_keyed_by_its_values() -> None:
    frame = priced(30).reset_index(drop=True)
    fb = FeatureBuilder()
    a = fb.build({"X": frame}, ["sma_3"], timeframe="1d")["X"]
    b = fb.build({"X": frame.copy()}, ["sma_3"], timeframe="1d")["X"]
    assert b is a and fb.hits == 1


# --------------------------------------------------------------------------- cross-sectional


def test_cross_sectional_build_is_cached_per_universe() -> None:
    frames = {s: priced(40, seed=i) for i, s in enumerate("ABC")}
    fb = FeatureBuilder()
    first = fb.build(frames, ["ret_5"], timeframe="1d", cross_sectional=["ret_5"])
    again = fb.build(frames, ["ret_5"], timeframe="1d", cross_sectional=["ret_5"])
    assert again is not first and all(again[s] is first[s] for s in frames)
    plain = fb.build(frames, ["ret_5"], timeframe="1d")
    assert all("xs_rank_ret_5" not in f.columns for f in plain.values())
    for s in frames:
        assert {"xs_rank_ret_5", "xs_z_ret_5"} <= set(first[s].columns)
    smaller = fb.build(
        {"A": frames["A"], "B": frames["B"]}, ["ret_5"], timeframe="1d", cross_sectional=["ret_5"]
    )
    # Two symbols rank differently from three: a new universe is a new cache entry.
    assert not smaller["A"]["xs_rank_ret_5"].equals(first["A"]["xs_rank_ret_5"])


def test_cross_sectional_cache_is_capped() -> None:
    fb = FeatureBuilder(max_entries=1)
    frames = {s: priced(20, seed=i) for i, s in enumerate("AB")}
    fb.build(frames, ["ret_3"], timeframe="1d", cross_sectional=["ret_3"])
    fb.build(frames, ["ret_3"], timeframe="1h", cross_sectional=["ret_3"])
    # Per-symbol frames: A, then B, then A and B again for 1h (3 evictions); one universe (1).
    assert fb.evictions == 4 and len(fb) == 1
