"""The ``FEATURES`` registry: names, parameters, lookbacks and dependency resolution.

Spec 7: "Every feature function is registered in a FEATURES registry with name, parameters, and
lookback, so a strategy can declare ``requires = ["sma_20", "sma_50"]`` and the engine resolves
them." Spec 17: "registry resolves dependencies".
"""

from __future__ import annotations

import json
import re
from typing import Any

import pandas as pd
import pytest

from kestrel.errors import ConfigError
from kestrel.features import (
    FEATURES,
    FeatureSpec,
    build_features,
    canonical_name,
    check_requires,
    feature_name,
    feature_table,
    lookback_of,
    outputs_of,
    parse_feature_name,
    register,
    resolve,
)
from kestrel.features.registry import Params, is_recursive
from tests.unit.features.test_indicators import random_ohlcv


def noop(frame: pd.DataFrame, params: Params, per_year: float) -> pd.DataFrame:
    return frame


def scratch_registry() -> dict[str, FeatureSpec]:
    """``base_n``; ``derived_n`` needs ``base_n``; ``loop_a`` and ``loop_b`` need each other."""
    reg: dict[str, FeatureSpec] = {}
    for family, depends, lookback in (
        ("base", (), lambda p: int(p[0])),
        ("derived", ("base_{0}",), lambda p: int(p[0]) + 1),
        ("top", ("derived_{0}", "base_{0}"), lambda p: 2),
        ("loop_a", ("loop_b_{0}",), lambda p: 1),
        ("loop_b", ("loop_a_{0}",), lambda p: 1),
    ):
        register(
            family,
            n_params=1,
            example=(5,),
            lookback=lookback,
            depends=depends,
            description=family,
            registry=reg,
        )(noop)
    return reg


# --------------------------------------------------------------------------- names


@pytest.mark.parametrize(
    ("name", "needle"),
    [
        ("sma", "takes 1 parameter(s) (n), got 0"),
        ("sma_20_30", "takes 1 parameter(s) (n), got 2"),
        ("boll_20", "takes 2 parameter(s) (n, k), got 1"),
        ("dollar_volume_5", "takes 0 parameter(s) (none), got 1"),
        ("sma_x", "non-numeric parameter"),
        ("sma_20.0", "not canonical; write 'sma_20'"),
        ("sma_020", "not canonical; write 'sma_20'"),
        ("sma_0", "n must be a whole number of at least 1, got 0"),
        ("sma_2.5", "whole number"),
        ("sma_nan", "n must be finite"),
        ("boll_20_inf", "k must be finite"),
        ("boll_20_0", "k must be positive"),
        ("smaa_20", "unknown feature"),
        ("", "unknown feature"),
    ],
)
def test_malformed_names_are_rejected_naming_the_feature(name: str, needle: str) -> None:
    with pytest.raises(ConfigError, match=re.escape(needle)) as err:
        parse_feature_name(name)
    assert repr(name) in str(err.value)


def test_unknown_feature_lists_the_known_families() -> None:
    with pytest.raises(ConfigError, match="known families") as err:
        parse_feature_name("momentum_5")
    assert "'sma'" in str(err.value)


@pytest.mark.parametrize(
    ("name", "canonical"),
    [
        ("macd", "macd_12_26_9"),
        ("boll", "boll_20_2"),
        ("rsi", "rsi_14"),
        ("adx", "adx_14"),
        ("vol_regime", "vol_regime_20_250"),
        ("trend_regime", "trend_regime_200"),
        ("boll_20_2.5", "boll_20_2.5"),
        ("dollar_volume", "dollar_volume"),
        ("ret_log_5", "ret_log_5"),
    ],
)
def test_canonical_names(name: str, canonical: str) -> None:
    assert canonical_name(name) == canonical


def test_longest_family_prefix_wins() -> None:
    assert parse_feature_name("ret_log_5")[0].family == "ret_log"
    assert parse_feature_name("vol_regime_5_20")[0].family == "vol_regime"
    assert parse_feature_name("vol_20")[0].family == "vol"


def test_feature_name_writes_whole_numbers_without_a_point() -> None:
    assert feature_name("boll", (20, 2.0)) == "boll_20_2"
    assert feature_name("boll", (20.0, 2.5)) == "boll_20_2.5"
    assert feature_name("dollar_volume", ()) == "dollar_volume"
    assert parse_feature_name("boll_20_2.5")[1] == (20.0, 2.5)


def test_spec_helpers() -> None:
    spec, params = parse_feature_name("macd_5_13_4")
    assert spec.name_for(params) == "macd_5_13_4"
    assert spec.lookback_for(params) == 3 * 13 + 3 * 4
    assert spec.outputs_for(params) == ("macd_5_13_4", "macd_5_13_4_signal", "macd_5_13_4_hist")
    assert spec.param_names == ("fast", "slow", "signal")


# --------------------------------------------------------------------------- resolution


def test_resolve_puts_dependencies_first_canonical_and_once() -> None:
    reg = scratch_registry()
    assert resolve(["top_7"], registry=reg) == ["base_7", "derived_7", "top_7"]
    assert resolve(["derived_3", "base_3", "derived_3"], registry=reg) == ["base_3", "derived_3"]
    assert resolve(["macd", "sma_5", "macd_12_26_9"]) == ["macd_12_26_9", "sma_5"]
    assert resolve([]) == []


def test_resolve_reports_a_cycle() -> None:
    with pytest.raises(ConfigError, match=re.escape("loop_a_3 -> loop_b_3 -> loop_a_3")):
        resolve(["loop_a_3"], registry=scratch_registry())


def test_lookback_of_is_the_largest_over_the_resolved_list() -> None:
    reg = scratch_registry()
    assert lookback_of(["derived_7"], registry=reg) == 8
    assert lookback_of(["top_4"], registry=reg) == 5
    assert lookback_of(["sma_20", "rsi_14", "ret_5"]) == 57
    assert lookback_of([]) == 0


def test_outputs_of_lists_each_column_once_in_order() -> None:
    assert outputs_of(["boll_10_2", "sma_10", "boll_10_2"]) == [
        "boll_10_2_mid",
        "boll_10_2_upper",
        "boll_10_2_lower",
        "sma_10",
    ]
    assert outputs_of(["top_2"], registry=scratch_registry()) == ["base_2", "derived_2", "top_2"]


def test_is_recursive_follows_dependencies() -> None:
    assert is_recursive(["macd"]) and not is_recursive(["trend_regime_50"])
    assert not is_recursive(["top_3"], registry=scratch_registry())


def test_check_requires_returns_the_resolved_list() -> None:
    assert check_requires(["sma_20", "macd"]) == ["sma_20", "macd_12_26_9"]
    assert check_requires(["ret_20"], cross_sectional=["ret_20"]) == ["ret_20"]


@pytest.mark.parametrize(
    ("requires", "cross", "needles"),
    [
        (["sma_20", "rsi_1O"], [], ["strategy 'typo'", "'rsi_1O'"]),
        (["ret_20"], ["ret_60"], ["strategy 'typo'", "['ret_60']", "not outputs"]),
        (["sma_20", 20], [], ["strategy 'typo'", "must be feature names"]),
    ],
)
def test_check_requires_errors_name_the_owner_and_the_feature(
    requires: list[Any], cross: list[str], needles: list[str]
) -> None:
    with pytest.raises(ConfigError) as err:
        check_requires(requires, cross_sectional=cross, owner="strategy 'typo'")
    for needle in needles:
        assert needle in str(err.value)


def test_feature_table_has_one_json_row_per_family() -> None:
    rows = feature_table()
    assert [r["family"] for r in rows] == sorted(FEATURES)
    json.dumps(rows)
    macd = next(r for r in rows if r["family"] == "macd")
    assert macd == {
        "family": "macd",
        "params": ["fast", "slow", "signal"],
        "defaults": [12, 26, 9],
        "example": "macd_12_26_9",
        "lookback": 105,
        "outputs": ["macd_12_26_9", "macd_12_26_9_signal", "macd_12_26_9_hist"],
        "inputs": ["close"],
        "recursive": True,
        "description": "MACD line, signal and histogram",
    }
    boll = next(r for r in rows if r["family"] == "boll")
    assert boll["defaults"] == [20, 2] and boll["example"] == "boll_20_2"
    assert next(r for r in rows if r["family"] == "adx")["inputs"] == ["high", "low", "close"]
    scratch = feature_table(scratch_registry())
    assert [r["family"] for r in scratch] == ["base", "derived", "loop_a", "loop_b", "top"]


# --------------------------------------------------------------------------- registration


def test_registration_adds_a_family_to_the_given_registry() -> None:
    reg: dict[str, FeatureSpec] = {}
    fn = register(
        "wide_one",
        n_params=2,
        param_names=("n", "k"),
        defaults=(5, 1.5),
        float_params=(1,),
        lookback=lambda p: int(p[0]),
        outputs=lambda p: ("a", "b"),
        inputs=("high",),
        description="  scratch family  ",
        registry=reg,
    )(noop)
    assert fn is noop
    spec = reg["wide_one"]
    assert spec.description == "scratch family"
    assert spec.example == spec.defaults == (5.0, 1.5)
    assert parse_feature_name("wide_one", registry=reg) == (spec, (5.0, 1.5))
    assert parse_feature_name("wide_one_3_0.5", registry=reg)[1] == (3.0, 0.5)
    assert "wide_one" not in FEATURES


def test_registering_into_features_is_seen_by_the_cached_parser() -> None:
    """The parse cache is keyed by a registry version, so a new family resolves at once."""
    with pytest.raises(ConfigError):
        parse_feature_name("scratch_double_3")

    @register(
        "scratch_double",
        n_params=1,
        example=(3,),
        lookback=lambda p: int(p[0]),
        description="2 * close",
    )
    def scratch_double(frame: pd.DataFrame, p: Params, per_year: float) -> pd.DataFrame:
        frame[feature_name("scratch_double", p)] = 2.0 * frame["close"]
        return frame

    assert parse_feature_name("scratch_double_3")[0].fn is scratch_double
    out = build_features(random_ohlcv(n=5), ["scratch_double_3"])
    assert out["scratch_double_3"].tolist() == (2.0 * out["close"]).tolist()


def test_a_registered_check_runs_on_every_name() -> None:
    reg: dict[str, FeatureSpec] = {}
    register(
        "even",
        n_params=1,
        example=(2,),
        lookback=lambda p: 1,
        check=lambda p: None if int(p[0]) % 2 == 0 else f"n must be even, got {int(p[0])}",
        description="even only",
        registry=reg,
    )(noop)
    assert parse_feature_name("even_4", registry=reg)[1] == (4.0,)
    with pytest.raises(ConfigError, match="'even_3': n must be even, got 3"):
        parse_feature_name("even_3", registry=reg)


def test_a_duplicate_family_is_rejected_and_leaves_the_registry_unchanged() -> None:
    before = dict(FEATURES)
    with pytest.raises(ConfigError, match="'sma': registered twice"):
        register("sma", n_params=1, example=(5,), lookback=lambda p: 5, description="x")(noop)
    assert before == FEATURES


@pytest.mark.parametrize(
    ("family", "kwargs", "needle"),
    [
        ("fam_x", {"n_params": 2, "param_names": ("n",), "example": (5, 6)}, "1 param_names"),
        ("fam_x", {"n_params": 1, "defaults": (5, 6), "example": (5,)}, "2 defaults"),
        ("fam_x", {"n_params": 1}, "example has 0 parameter(s)"),
        ("fam_x", {"n_params": 1, "example": (5,), "description": " "}, "description is empty"),
        ("fam_x", {"n_params": -1, "param_names": (), "example": ()}, "n_params is -1"),
        ("fam_x", {"n_params": 1, "example": (5,), "float_params": (1,)}, "out of range"),
        ("fam_x", {"n_params": 1, "example": (0,)}, "example invalid: p0 must be a whole"),
        ("fam_x", {"n_params": 1, "defaults": (2.5,)}, "defaults invalid"),
        ("1fam", {"n_params": 0}, "underscore-separated words"),
        ("fam_1x", {"n_params": 0}, "underscore-separated words"),
        ("fam__x", {"n_params": 0}, "underscore-separated words"),
        ("fam-x", {"n_params": 0}, "underscore-separated words"),
        ("", {"n_params": 0}, "underscore-separated words"),
    ],
)
def test_inconsistent_declarations_are_rejected_naming_the_family(
    family: str, kwargs: dict[str, Any], needle: str
) -> None:
    reg: dict[str, FeatureSpec] = {}
    args: dict[str, Any] = {"lookback": lambda p: 1, "description": "d", **kwargs}
    with pytest.raises(ConfigError, match=re.escape(needle)) as err:
        register(family, registry=reg, **args)(noop)
    assert str(err.value).startswith(f"feature family {family!r}: ")
    assert reg == {}
