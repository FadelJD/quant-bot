"""``boll_revert`` (spec 8: "Enter long when close < lower band and RSI < 30; exit at mid band or
after N bars"; "regime filter (disabled in high-vol regime)"). Spec 17: expected weights on a
crafted frame; weights in [0, 1]; sum at most 1; state round-trips."""

from __future__ import annotations

import math
from typing import Any

import pandas as pd
import pytest

from kestrel.errors import ConfigError
from kestrel.features import FeatureBuilder
from kestrel.strategies.base import build_strategy, state_from_json, state_to_json
from tests.helpers import synthetic_frames
from tests.unit.strategies.support import drive, row_ctx

NAN = float("nan")
P = {"max_hold_bars": 3, "max_positions": 2, "weight_per_position": 0.5}
"""Defaults otherwise: boll_20_2, rsi_14 below 30, vol_regime_20_250 filter on."""

ENTRY = {
    "close": 90.0,
    "boll_20_2_lower": 95.0,
    "boll_20_2_mid": 100.0,
    "rsi_14": 20.0,
    "vol_regime_20_250": 0.0,
}
"""Close below the lower band, RSI below 30, low-volatility regime: an entry signal."""
HOLD = {**ENTRY, "close": 96.0, "rsi_14": 40.0}
"""Between the lower and the mid band, no entry signal: a held position stays."""


def run(params: dict[str, Any], bars: list[dict[str, dict[str, float]]]) -> list[dict[str, float]]:
    strat = build_strategy("boll_revert", params)
    return [strat.on_bar(row_ctx(rows, i)) for i, rows in enumerate(bars)]


def test_time_exit_counts_bars_after_the_entry_bar() -> None:
    """N = 3: targets on the entry bar and the 2 bars after it; flat on the 3rd bar after."""
    strat = build_strategy("boll_revert", P)
    targets, counters = [], []
    for i, row in enumerate([ENTRY, HOLD, HOLD, HOLD, HOLD]):
        targets.append(strat.on_bar(row_ctx({"A": row}, i)))
        counters.append(strat.state()["held"].get("A"))
    assert targets == [{"A": 0.5}, {"A": 0.5}, {"A": 0.5}, {}, {}]
    assert counters == [0, 1, 2, None, None]


def test_exit_at_the_mid_band() -> None:
    at_mid = {**HOLD, "close": 100.0}
    above = {**HOLD, "close": 101.0}
    assert run(P, [{"A": ENTRY}, {"A": at_mid}]) == [{"A": 0.5}, {}]
    assert run(P, [{"A": ENTRY}, {"A": above}]) == [{"A": 0.5}, {}]
    # A NaN mid band cannot trigger the band exit; the time exit still does.
    no_mid = {**HOLD, "boll_20_2_mid": NAN}
    assert run(P, [{"A": ENTRY}, {"A": no_mid}, {"A": no_mid}, {"A": no_mid}])[1:] == [
        {"A": 0.5},
        {"A": 0.5},
        {},
    ]


def test_an_exit_and_an_entry_signal_on_one_bar_resolve_to_flat() -> None:
    got = run(P, [{"A": ENTRY}, {"A": HOLD}, {"A": HOLD}, {"A": ENTRY}, {"A": ENTRY}])
    assert got == [{"A": 0.5}, {"A": 0.5}, {"A": 0.5}, {}, {"A": 0.5}]


@pytest.mark.parametrize(
    ("regime", "allowed"),
    [(0.0, True), (1.0, True), (2.0, False), (NAN, False)],
)
def test_high_or_unknown_volatility_regime_blocks_entries(regime: float, allowed: bool) -> None:
    got = run(P, [{"A": {**ENTRY, "vol_regime_20_250": regime}}])[0]
    assert got == ({"A": 0.5} if allowed else {})


def test_regime_filter_off_ignores_the_regime() -> None:
    params = {**P, "disable_in_high_vol": False}
    assert run(params, [{"A": {**ENTRY, "vol_regime_20_250": 2.0}}]) == [{"A": 0.5}]
    no_column = {k: v for k, v in ENTRY.items() if k != "vol_regime_20_250"}
    assert run(params, [{"A": no_column}]) == [{"A": 0.5}]
    # With the filter on, a frame without the regime column counts as unknown: no entry.
    assert run(P, [{"A": no_column}]) == [{}]


def test_a_held_position_is_kept_in_the_high_volatility_regime() -> None:
    """The filter blocks entries only; it does not force an exit."""
    high = {**HOLD, "vol_regime_20_250": 2.0}
    assert run(P, [{"A": ENTRY}, {"A": high}]) == [{"A": 0.5}, {"A": 0.5}]


@pytest.mark.parametrize(
    "missing",
    [
        {"close": NAN},
        {"boll_20_2_lower": NAN},
        {"rsi_14": NAN},
        {"close": 95.0},  # not below the band
        {"rsi_14": 30.0},  # not below the threshold
    ],
)
def test_no_entry_without_a_complete_signal(missing: dict[str, float]) -> None:
    assert run(P, [{"A": {**ENTRY, **missing}}]) == [{}]


def test_free_slots_go_to_the_lowest_rsi_then_by_symbol() -> None:
    rows = {
        "A": {**ENTRY, "rsi_14": 25.0},
        "B": {**ENTRY, "rsi_14": 10.0},
        "C": {**ENTRY, "rsi_14": 15.0},
        "D": {**ENTRY, "rsi_14": 10.0},
    }
    assert run(P, [rows]) == [{"B": 0.5, "D": 0.5}]
    # Holding two (the cap): a third signal waits until a slot frees up.
    got = run(P, [{"B": rows["B"], "C": rows["C"]}, {"B": HOLD, "C": HOLD, "A": rows["A"]}])
    assert got[1] == {"B": 0.5, "C": 0.5}


def test_a_held_symbol_without_a_bar_exits() -> None:
    strat = build_strategy("boll_revert", P)
    strat.on_bar(row_ctx({"A": ENTRY, "B": ENTRY}, 0))
    assert strat.on_bar(row_ctx({"B": HOLD}, 1)) == {"B": 0.5}
    assert strat.state() == {"held": {"B": 1}}
    # A again: a fresh entry on its next bar.
    assert strat.on_bar(row_ctx({"A": ENTRY, "B": HOLD}, 2)) == {"A": 0.5, "B": 0.5}


def test_weight_per_position_times_max_positions_must_fit_in_equity() -> None:
    with pytest.raises(ConfigError, match=r"0\.5\) \* max_positions \(5\) = 2\.5 exceeds 1"):
        build_strategy("boll_revert", {"weight_per_position": 0.5})
    build_strategy("boll_revert", {"weight_per_position": 0.25, "max_positions": 4})


def test_requires_follow_the_params() -> None:
    assert build_strategy("boll_revert").requires == ["boll_20_2", "rsi_14", "vol_regime_20_250"]
    assert build_strategy("boll_revert", {"k": 2.5, "rsi_window": 7}).requires == [
        "boll_20_2.5",
        "rsi_7",
        "vol_regime_20_250",
    ]
    assert build_strategy("boll_revert", {"disable_in_high_vol": False}).requires == [
        "boll_20_2",
        "rsi_14",
    ]


def test_state_round_trips_and_the_restored_strategy_continues_identically() -> None:
    a = build_strategy("boll_revert", P)
    a.on_bar(row_ctx({"A": ENTRY, "B": HOLD}, 0))
    text = state_to_json(a)
    assert text == '{"held": {"A": 0}}'
    b = build_strategy("boll_revert", P)
    state_from_json(b, text)
    for i, row in enumerate([HOLD, ENTRY, HOLD, HOLD], start=1):
        assert a.on_bar(row_ctx({"A": row, "B": ENTRY}, i)) == b.on_bar(
            row_ctx({"A": row, "B": ENTRY}, i)
        )
    assert a.state() == b.state()


@pytest.mark.parametrize(
    ("state", "needle"),
    [
        ({"held": [1]}, "'held' must be an object"),
        ({"held": None}, "'held' must be an object"),
        ({"held": {"A": -1}}, "bad counter for 'A': -1"),
        ({"held": {"A": 1.0}}, "bad counter for 'A': 1.0"),
        ({"held": {"A": True}}, "bad counter for 'A': True"),
        ({"held": {"A": "1"}}, "bad counter"),
    ],
)
def test_malformed_state_is_a_config_error(state: dict[str, Any], needle: str) -> None:
    with pytest.raises(ConfigError, match="boll_revert state") as err:
        build_strategy("boll_revert", P).load_state(state)
    assert needle in str(err.value)


def test_empty_state_means_nothing_held() -> None:
    strat = build_strategy("boll_revert", P)
    strat.on_bar(row_ctx({"A": ENTRY}))
    strat.load_state({})
    assert strat.state() == {"held": {}}


def test_spec_invariants_on_random_data() -> None:
    """Every target is ``weight_per_position``, at most ``max_positions`` are held (sum <= 1);
    a new position has close < lower band, RSI < threshold and a regime below 2; a continuing one
    is still below the mid band; no position lasts more than ``max_hold_bars`` bars."""
    params = {
        "window": 10,
        "k": 1.0,
        "rsi_window": 5,
        "rsi_entry": 45.0,
        "max_hold_bars": 4,
        "max_positions": 2,
        "weight_per_position": 0.5,
        "vol_regime_window": 5,
        "vol_regime_lookback": 20,
    }
    strat = build_strategy("boll_revert", params)
    frames = synthetic_frames(n=150, seed=4, vol=0.9)
    feats = FeatureBuilder().build(frames, strat.requires, timeframe="1d")
    targets = drive(strat, feats)
    assert set(targets.to_numpy().ravel()) <= {0.0, 0.5}
    assert (targets.sum(axis=1) <= 1.0).all()
    entries = 0
    for sym, frame in feats.items():
        held = targets[sym] > 0
        run_length = 0
        for k, ts in enumerate(targets.index):
            row = frame.loc[ts]
            if not held.iloc[k]:
                run_length = 0
                continue
            run_length += 1
            assert run_length <= params["max_hold_bars"]
            if run_length == 1:
                entries += 1
                assert row["close"] < row["boll_10_1_lower"] and row["rsi_5"] < 45.0
                assert row["vol_regime_5_20"] < 2.0
            elif not math.isnan(row["boll_10_1_mid"]):
                assert row["close"] < row["boll_10_1_mid"]
    assert entries >= 20, f"the random data should trigger a few entries, got {entries}"


def test_the_strategy_reads_the_last_row_of_a_longer_frame() -> None:
    strat = build_strategy("boll_revert", P)
    index = pd.date_range("2024-01-01", periods=3, tz="UTC")
    feats = {"A": pd.DataFrame([HOLD, ENTRY, HOLD], index=index)}
    assert drive(strat, feats)["A"].tolist() == [0.0, 0.5, 0.5]
