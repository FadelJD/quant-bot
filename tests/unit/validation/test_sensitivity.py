"""Parameter sensitivity (spec section 10, method 4): +-20% grid and the sharp-peak flag."""

from __future__ import annotations

from typing import Any

import pytest

from kestrel.validation.sensitivity import (
    axis_values,
    neighbour_grid,
    parameter_sensitivity,
    sensitivity_axes,
)

CENTRE: dict[str, Any] = {
    "fast": 10,
    "slow": 30,
    "max_positions": 20,
    "k": 2.0,
    "flag": True,
    "seed": 4,
}


def test_planted_peak_is_flagged() -> None:
    # The chosen point earns 1.0; every neighbour keeps 30% of it (a fall of 70% > 50%).
    peak = parameter_sensitivity(
        lambda p: 1.0 if (p["fast"], p["slow"]) == (10, 30) else 0.3,
        CENTRE,
        explicit=["fast", "slow"],
    )
    assert peak["sharp_peak"] is True
    assert peak["centre"] == 1.0
    assert peak["min_neighbour"] == 0.3


def test_a_plateau_is_not_flagged() -> None:
    def evaluate(p: dict[str, Any]) -> float | None:
        if (p["fast"], p["slow"]) == (12, 24):
            return None  # an invalid combination: kept, skipped, not failed
        return float(1.0 - abs(p["fast"] - 10) * 0.2 - abs(p["slow"] - 30) * 0.01)

    s = parameter_sensitivity(evaluate, CENTRE, explicit=["fast", "slow"])
    assert s["axes"] == ["fast", "slow"]
    assert s["centre"] == 1.0
    assert s["min_neighbour"] == pytest.approx(0.54)  # fast 8, slow 24: a 46% fall
    assert s["sharp_peak"] is False
    assert {"params": {**CENTRE, "fast": 12, "slow": 24}, "sharpe": None} in s["points"]


@pytest.mark.parametrize(
    ("neighbour", "flagged"),
    [(0.5, False), (0.4999, True), (-0.2, True), (1.5, False)],
)
def test_peak_threshold_is_a_fall_of_more_than_half(neighbour: float, flagged: bool) -> None:
    s = parameter_sensitivity(
        lambda p: 1.0 if p == CENTRE else neighbour, CENTRE, explicit=["fast"], max_axes=1
    )
    assert s["sharp_peak"] is flagged


def test_drop_threshold_is_configurable() -> None:
    s = parameter_sensitivity(
        lambda p: 1.0 if p == CENTRE else 0.6,
        CENTRE,
        drop_threshold=0.3,
        explicit=["fast"],
        max_axes=1,
    )
    assert s["sharp_peak"] is True


@pytest.mark.parametrize("centre", [0.0, -1.0, None])
def test_no_peak_without_a_positive_centre(centre: float | None) -> None:
    s = parameter_sensitivity(
        lambda p: centre if p == CENTRE else -5.0, CENTRE, explicit=["fast"], max_axes=1
    )
    assert s["centre"] == centre
    assert s["sharp_peak"] is False


def test_no_peak_when_every_neighbour_is_invalid() -> None:
    s = parameter_sensitivity(lambda p: 2.0 if p == CENTRE else None, CENTRE, max_axes=1)
    assert s["min_neighbour"] is None
    assert s["sharp_peak"] is False
    assert len(s["points"]) == 3


def test_full_grid_is_the_heatmap_then_the_third_axis_alone() -> None:
    grid = neighbour_grid(CENTRE, 0.2, axes=["fast", "slow", "max_positions"])
    assert len(grid) == 11
    assert grid.count(CENTRE) == 1
    heatmap = [(p["fast"], p["slow"]) for p in grid[:9]]
    assert heatmap == [(f, s) for f in (8, 10, 12) for s in (24, 30, 36)]
    assert all(p["max_positions"] == 20 for p in grid[:9])
    assert [(p["fast"], p["slow"], p["max_positions"]) for p in grid[9:]] == [
        (10, 30, 16),
        (10, 30, 24),
    ]
    assert all(isinstance(p["fast"], int) and not isinstance(p["fast"], bool) for p in grid)
    assert all(p["k"] == 2.0 and p["flag"] is True and p["seed"] == 4 for p in grid)


def test_grid_sizes_for_one_and_two_axes() -> None:
    assert [p["fast"] for p in neighbour_grid(CENTRE, axes=["fast"])] == [8, 10, 12]
    assert len(neighbour_grid(CENTRE, axes=["fast", "slow"])) == 9


def test_star_design_moves_each_axis_alone() -> None:
    star = neighbour_grid(CENTRE, 0.2, axes=["fast", "slow"], design="star")
    assert star == [
        CENTRE,
        {**CENTRE, "fast": 8},
        {**CENTRE, "fast": 12},
        {**CENTRE, "slow": 24},
        {**CENTRE, "slow": 36},
    ]
    s = parameter_sensitivity(lambda p: 1.0, CENTRE, design="star", max_axes=2)
    assert len(s["points"]) == 5


def test_default_axes_and_no_axes() -> None:
    grid = neighbour_grid(CENTRE)  # up to three axes in declaration order
    assert len(grid) == 11
    assert neighbour_grid({"flag": True, "name": "x"}) == [{"flag": True, "name": "x"}]
    s = parameter_sensitivity(lambda p: 0.7, {"flag": True})
    assert dict(s) == {
        "centre": 0.7,
        "min_neighbour": None,
        "sharp_peak": False,
        "axes": [],
        "points": [{"params": {"flag": True}, "sharpe": 0.7}],
    }


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (10, [8, 10, 12]),
        (1, [0, 1, 2]),  # small integers stay distinct
        (2, [1, 2, 3]),
        (0, [-1, 0, 1]),
        (-10, [-12, -10, -8]),
        (2.0, [1.6, 2.0, 2.4]),
        (0.3, [0.24, 0.3, 0.36]),
        (-1.5, [-1.2, -1.5, -1.8]),
    ],
)
def test_axis_values(value: float, expected: list[float]) -> None:
    got = axis_values(value, 0.2)
    assert got == expected
    assert [type(v) for v in got] == [type(value)] * 3


def test_axes_order_explicit_first_then_declaration_order() -> None:
    params: dict[str, Any] = {
        "seed": 1,
        "coin_seed": 2,
        "flag": False,
        "name": "x",
        "zero": 0.0,
        "a": 1,
        "b": 0.5,
        "c": 3,
        "d": 4,
    }
    assert sensitivity_axes(params) == ["a", "b", "c"]
    assert sensitivity_axes(params, explicit=["d", "missing", "seed", "d"]) == ["d", "a", "b"]
    assert sensitivity_axes(params, max_axes=1) == ["a"]
    # Seeds, booleans, strings and zero floats are never varied.
    assert sensitivity_axes({"seed": 1, "x_seed": 2, "on": True, "s": "a", "z": 0.0}) == []
    assert sensitivity_axes({"seedling": 5}) == ["seedling"]


def test_heatmap_axes_are_the_first_two() -> None:
    s = parameter_sensitivity(lambda p: 1.0, CENTRE, explicit=["max_positions"])
    assert s["axes"] == ["max_positions", "fast"]
    assert len(s["points"]) == 11
    assert [pt["params"] for pt in s["points"]] == neighbour_grid(
        CENTRE, axes=["max_positions", "fast", "slow"]
    )
