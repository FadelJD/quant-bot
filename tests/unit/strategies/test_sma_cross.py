"""``sma_cross`` (spec 8: "Long when SMA(fast) > SMA(slow), flat otherwise; equal weight across
symbols in a long state"). Spec 17: expected weights on a crafted frame; weights in [0, 1]; sum at
most 1; state round-trips."""

from __future__ import annotations

import pandas as pd
import pytest

from kestrel.errors import ConfigError
from kestrel.features import FeatureBuilder, build_features
from kestrel.strategies.base import build_strategy, state_from_json, state_to_json
from tests.helpers import ohlcv_frame, synthetic_frames
from tests.unit.strategies.support import drive, row_ctx

NAN = float("nan")


def closes_frame(closes: list[float]) -> pd.DataFrame:
    return ohlcv_frame([(c, c, c, c, 1000.0) for c in closes])


def test_expected_weights_on_a_crafted_frame() -> None:
    """fast=2, slow=3. By hand (rows 2 to 7):

    A 10 11 12 11 10 9 10 11: sma_2 11.5 11.5 10.5 9.5 9.5 10.5, sma_3 11 11.33 11 10 9.67 10
      -> long on rows 2, 3, 7.
    B 20 19 18 19 20 21 21 20: sma_2 18.5 18.5 19.5 20.5 21 20.5, sma_3 19 18.67 19 20 20.67 20.67
      -> long on rows 4, 5, 6.
    C 5 6 7 ... 12 rises every bar -> long from row 2 on.
    D flat at 7: sma_2 == sma_3, a tie -> never long.
    Rows 0 and 1 have no sma_3 -> no position.
    """
    closes = {
        "A": [10, 11, 12, 11, 10, 9, 10, 11],
        "B": [20, 19, 18, 19, 20, 21, 21, 20],
        "C": [5, 6, 7, 8, 9, 10, 11, 12],
        "D": [7, 7, 7, 7, 7, 7, 7, 7],
    }
    strat = build_strategy("sma_cross", {"fast": 2, "slow": 3})
    feats = {
        s: build_features(closes_frame([float(x) for x in c]), strat.requires)
        for s, c in closes.items()
    }
    got = drive(strat, feats)
    want = pd.DataFrame(
        {
            "A": [0, 0, 0.5, 0.5, 0, 0, 0, 0.5],
            "B": [0, 0, 0, 0, 0.5, 0.5, 0.5, 0],
            "C": [0, 0, 0.5, 0.5, 0.5, 0.5, 0.5, 0.5],
            "D": [0.0] * 8,
        },
        index=got.index,
        dtype=float,
    )
    pd.testing.assert_frame_equal(got, want)


def test_long_only_strictly_above_with_ties_and_nans_flat() -> None:
    strat = build_strategy("sma_cross", {"fast": 2, "slow": 3})
    rows = {
        "A": {"sma_2": 10.5, "sma_3": 10.0},  # long
        "B": {"sma_2": 10.0, "sma_3": 10.0},  # tie: flat
        "C": {"sma_2": NAN, "sma_3": 10.0},  # NaN: flat
        "D": {"sma_2": 9.0, "sma_3": 10.0},  # below: flat
        "E": {"sma_2": 12.0, "sma_3": NAN},  # NaN: flat
    }
    assert strat.on_bar(row_ctx(rows)) == {"A": 1.0}
    assert strat.on_bar(row_ctx({s: rows[s] for s in "BCDE"})) == {}


def test_cap_keeps_the_widest_relative_spreads() -> None:
    strat = build_strategy("sma_cross", {"fast": 2, "slow": 3, "max_positions": 2})
    rows = {
        "A": {"sma_2": 10.5, "sma_3": 10.0},  # +5%
        "E": {"sma_2": 12.0, "sma_3": 10.0},  # +20%
        "F": {"sma_2": 10.1, "sma_3": 10.0},  # +1%: dropped by the cap
        "G": {"sma_2": 105.0, "sma_3": 100.0},  # +5%: same spread as A, loses the tie by name
    }
    assert strat.on_bar(row_ctx(rows)) == {"A": 0.5, "E": 0.5}


def test_a_zero_slow_average_ranks_first() -> None:
    strat = build_strategy("sma_cross", {"fast": 2, "slow": 3, "max_positions": 1})
    rows = {"A": {"sma_2": 50.0, "sma_3": 10.0}, "Z": {"sma_2": 0.5, "sma_3": 0.0}}
    assert strat.on_bar(row_ctx(rows)) == {"Z": 1.0}


def test_weights_are_in_bounds_and_follow_the_averages_on_random_data() -> None:
    strat = build_strategy("sma_cross", {"fast": 5, "slow": 20, "max_positions": 3})
    frames = synthetic_frames(n=120, seed=21)
    feats = FeatureBuilder().build(frames, strat.requires, timeframe="1d")
    targets = drive(strat, feats)
    assert ((targets >= 0) & (targets <= 1)).all().all()
    assert (targets.sum(axis=1) <= 1 + 1e-12).all()
    weights = targets.to_numpy()
    for k in range(len(targets)):
        held = weights[k][weights[k] > 0]
        assert len(held) <= 3
        if len(held):
            assert (held == 1.0 / len(held)).all()
    for j, sym in enumerate(targets.columns):
        aligned = feats[sym].reindex(targets.index)
        above = (aligned["sma_5"] > aligned["sma_20"]).to_numpy()
        assert not (weights[:, j] > 0)[~above].any(), f"{sym} long while fast <= slow"
    longs = sum(
        int((feats[s]["sma_5"] > feats[s]["sma_20"]).loc[targets.index].sum()) for s in feats
    )
    assert longs > 0 and (targets > 0).to_numpy().sum() <= longs


def test_requires_warmup_and_stateless_round_trip() -> None:
    strat = build_strategy("sma_cross")
    assert strat.requires == ["sma_20", "sma_50"]
    assert strat.warmup_bars() == 1
    assert strat.state() == {}
    clone = build_strategy("sma_cross")
    state_from_json(clone, state_to_json(strat))
    ctx = row_ctx({"A": {"sma_20": 2.0, "sma_50": 1.0}})
    assert clone.on_bar(ctx) == strat.on_bar(ctx) == {"A": 1.0}


@pytest.mark.parametrize(
    ("params", "needle"),
    [
        ({"fast": 50, "slow": 50}, "fast (50) must be less than slow (50)"),
        ({"fast": 1}, "fast"),
        ({"fast": 201, "slow": 300}, "fast"),
        ({"slow": 401}, "slow"),
        ({"max_positions": 0}, "max_positions"),
    ],
)
def test_params_are_validated(params: dict[str, int], needle: str) -> None:
    with pytest.raises(ConfigError) as err:
        build_strategy("sma_cross", params)
    assert needle in str(err.value)


def test_schema_ranges_and_defaults() -> None:
    props = build_strategy("sma_cross").schema()["properties"]
    got = {k: (props[k]["minimum"], props[k]["maximum"], props[k]["default"]) for k in props}
    assert got == {"fast": (2, 200, 20), "slow": (3, 400, 50), "max_positions": (1, 200, 20)}
