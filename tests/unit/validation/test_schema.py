"""The frozen ``validation.json`` shape (schema version 2) and its structural check."""

from __future__ import annotations

import copy
from typing import Any

import pytest

from kestrel.validation.schema import VALIDATION_SCHEMA_VERSION, check_validation_result
from tests.unit.validation.support import example_doc


def changed(path: str, value: Any) -> dict[str, Any]:
    """The example with one value replaced; ``path`` is dotted, list items by number."""
    doc = example_doc()
    *parents, last = path.split(".")
    node: Any = doc
    for key in parents:
        node = node[int(key)] if isinstance(node, list) else node[key]
    if isinstance(node, list):
        node[int(last)] = value
    else:
        node[last] = value
    return doc


def without(path: str) -> dict[str, Any]:
    doc = example_doc()
    *parents, last = path.split(".")
    node: Any = doc
    for key in parents:
        node = node[key]
    del node[last]
    return doc


def test_the_packaged_example_matches() -> None:
    assert VALIDATION_SCHEMA_VERSION == 2
    assert check_validation_result(example_doc()) == []


def test_nulls_where_the_schema_allows_them() -> None:
    doc = example_doc()
    for section, key in [
        ("walk_forward", "oos_is_ratio"),
        ("monte_carlo", "p05_max_drawdown"),
        ("bootstrap", "ci_low"),
        ("deflated_sharpe", "dsr"),
        ("trials", "sharpe_variance"),
        ("cost_stress", "sharpe_stressed"),
        ("checks", "sharpe"),
    ]:
        doc[section][key] = None
    doc["memorisation"]["resampled_sharpes"] = [None, 1.0]
    doc["sensitivity"]["points"][0]["sharpe"] = None
    assert check_validation_result(doc) == []


def test_an_integer_is_accepted_where_a_number_is_declared() -> None:
    assert check_validation_result(changed("checks.sharpe", 2)) == []


def test_params_hold_any_json_value() -> None:
    doc = changed("params", {"a": [1, "x", None], "b": {"c": True}, "d": 1.5})
    assert check_validation_result(doc) == []


@pytest.mark.parametrize(
    ("doc", "problem"),
    [
        (changed("schema_version", 1), "$.schema_version: expected 2, got 1"),
        (changed("verdict", "maybe"), "$.verdict: 'maybe' not one of ['pass', 'caution', 'fail']"),
        (changed("market", "forex"), "$.market: 'forex' not one of ['crypto', 'equities']"),
        (changed("checks.n_trades", True), "$.checks.n_trades: expected integer, got bool"),
        (changed("checks.n_trades", 1.5), "$.checks.n_trades: expected integer, got float"),
        (changed("quick", 1), "$.quick: expected boolean, got int"),
        (changed("run_id", 7), "$.run_id: expected string, got int"),
        (changed("reasons", "one"), "$.reasons: expected array, got str"),
        (changed("reasons.0", 3), "$.reasons[0]: expected string, got int"),
        (changed("params", []), "$.params: expected object, got list"),
        (changed("checks", None), "$.checks: expected object, got NoneType"),
        (without("checks.dsr"), "$.checks.dsr: missing"),
        (changed("trials.extra", 1), "$.trials.extra: unknown key"),
        (changed("bootstrap.n_obs", None), "$.bootstrap.n_obs: expected integer, got NoneType"),
    ],
)
def test_one_problem_per_mismatch(doc: dict[str, Any], problem: str) -> None:
    assert check_validation_result(doc) == [problem]


@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
def test_non_finite_numbers_must_be_null(value: float) -> None:
    problems = check_validation_result(changed("bootstrap.ci_low", value))
    assert len(problems) == 1
    assert problems[0].startswith("$.bootstrap.ci_low: ")
    assert "matches none of" in problems[0]
    # Where only a number is allowed, the check says what to write instead.
    strict = check_validation_result(changed("cost_stress.multiplier", value))
    assert strict == ["$.cost_stress.multiplier: non-finite number; write null instead"]


@pytest.mark.parametrize(
    ("value", "problem"),
    [
        (True, "$.cost_stress.multiplier: expected number, got bool"),
        ("2", "$.cost_stress.multiplier: expected number, got str"),
    ],
)
def test_a_number_is_never_a_boolean_or_a_string(value: object, problem: str) -> None:
    assert check_validation_result(changed("cost_stress.multiplier", value)) == [problem]


def test_a_value_matching_no_union_option() -> None:
    problems = check_validation_result(changed("checks.dsr", "high"))
    assert problems == [
        "$.checks.dsr: 'high' matches none of (<class 'float'>, <class 'NoneType'>)"
    ]
    problems = check_validation_result(changed("lookahead_audit.first_mismatch_ts", 5))
    assert problems[0].startswith("$.lookahead_audit.first_mismatch_ts: 5 matches none of")


def test_non_string_keys_in_params_are_reported() -> None:
    doc = changed("params", {1: "x"})
    assert check_validation_result(doc) == ["$.params: non-string key 1"]


def test_not_an_object_at_all() -> None:
    assert check_validation_result([]) == ["$: expected object, got list"]
    assert check_validation_result(None) == ["$: expected object, got NoneType"]


def test_every_problem_is_listed_and_the_version_only_when_the_shape_is_right() -> None:
    doc = example_doc()
    doc["schema_version"] = 1
    del doc["trials"]
    doc["cost_stress"]["flag"] = "bad"
    problems = check_validation_result(doc)
    assert problems == [
        "$.trials: missing",
        "$.cost_stress.flag: 'bad' not one of ['ok', 'caution', 'fail']",
    ]
    schema_1 = {"schema_version": 1, "verdict": "pass"}
    problems = check_validation_result(schema_1)
    assert "$.checks: missing" in problems
    assert not any("schema_version" in p for p in problems)


def test_the_check_does_not_change_the_document() -> None:
    doc = example_doc()
    before = copy.deepcopy(doc)
    check_validation_result(doc)
    assert doc == before
