"""The strategy contract (``docs/SPEC.md`` section 8, ``docs/CONTRACTS.md`` "Strategy").

"Return target weight per symbol in [0, 1]; omitted symbols mean 0. Sum may be below 1 (cash).
Sum above 1 is a ConfigError." Strategies register with a decorator, are selected by name, and
take pydantic params validated before a run starts.
"""

from __future__ import annotations

import dataclasses
import json
import math
from datetime import UTC, datetime
from typing import Any, ClassVar

import numpy as np
import pytest
from pydantic import BaseModel, Field

from kestrel.errors import ConfigError
from kestrel.strategies import STRATEGIES, BarContext, Fill, PositionView, Strategy
from kestrel.strategies.base import (
    StrategyParams,
    build_strategy,
    register_strategy,
    state_from_json,
    state_to_json,
    validate_targets,
)
from kestrel.strategies.sma_cross import SmaCrossParams
from tests.unit.strategies.support import bar_ts, row_ctx

UNIVERSE = ("A", "B", "C")


class Stateful(Strategy):
    """A test strategy whose state is whatever the test puts there."""

    name = "test_stateful"

    def __init__(self, held: Any = None) -> None:
        super().__init__(StrategyParams())
        self.held = held

    def state(self) -> dict[str, Any]:
        return {"held": self.held}

    def load_state(self, s: dict[str, Any]) -> None:
        self.held = s["held"]


# --------------------------------------------------------------------------- value types


def test_contract_dataclasses_keep_their_fields_and_are_frozen() -> None:
    fields = {
        BarContext: ["ts", "features", "positions", "cash", "equity", "regimes", "bar_index"],
        Fill: ["ts", "symbol", "side", "qty", "price", "fee", "reason"],
        PositionView: ["symbol", "qty", "avg_cost", "market_value"],
    }
    for cls, names in fields.items():
        assert [f.name for f in dataclasses.fields(cls)] == names
    view = PositionView("A", 1.0, 10.0, 12.0)
    with pytest.raises(dataclasses.FrozenInstanceError):
        view.qty = 2.0  # type: ignore[misc]


def test_bar_context_last_row_and_weights() -> None:
    positions = {"A": PositionView("A", 2.0, 10.0, 25.0)}
    ctx = row_ctx({"A": {"close": 12.5}, "B": {"close": 3.0}}, 4, positions=positions, equity=100.0)
    assert ctx.ts == bar_ts(4).to_pydatetime()
    assert ctx.last("A")["close"] == 12.5
    assert ctx.features["A"].index[-1] == ctx.ts  # nothing after ctx.ts
    assert ctx.weight("A") == 0.25
    assert ctx.weight("B") == 0.0  # no position
    assert ctx.regimes == {} and ctx.bar_index == 4
    broke = row_ctx({"A": {"close": 1.0}}, positions=positions, equity=0.0)
    assert broke.weight("A") == 0.0


# --------------------------------------------------------------------------- base class


def test_base_strategy_defaults() -> None:
    base = Strategy(StrategyParams())
    assert base.name == "base" and base.requires == [] and base.warmup_bars() == 0
    assert base.timeframe == "1d" and base.universe == ""
    assert base.state() == {}
    base.load_state({"anything": 1})
    assert base.state() == {}
    fill = Fill(datetime(2024, 1, 2, tzinfo=UTC), "A", "buy", 1.0, 10.0, 0.01, "rebalance")
    base.on_fill(fill)  # the optional hook is a no-op


def test_base_on_bar_must_be_overridden() -> None:
    """``strategies/base.py``: the base ``on_bar`` raises; a strategy must implement it."""
    with pytest.raises(NotImplementedError):
        Strategy(StrategyParams()).on_bar(row_ctx({"A": {"close": 1.0}}))


def test_on_bar_is_documented_as_deterministic() -> None:
    assert "deterministic" in (Strategy.__doc__ or "")
    assert "deterministic" in (Strategy.on_bar.__doc__ or "")


def test_params_forbid_unknown_keys_and_are_frozen() -> None:
    with pytest.raises(ValueError, match="extra"):
        StrategyParams.model_validate({"speed": 3})
    params = SmaCrossParams()
    with pytest.raises(ValueError, match="frozen"):
        params.fast = 5  # type: ignore[misc]


def test_requires_are_checked_at_construction() -> None:
    class Typo(Strategy):
        name = "test_typo"

        @property
        def requires(self) -> list[str]:
            return ["sma_20", "rsi_1O"]

    with pytest.raises(ConfigError, match="strategy 'test_typo'") as err:
        Typo(StrategyParams())
    assert "rsi_1O" in str(err.value)

    class MissingXs(Strategy):
        name = "test_missing_xs"
        cross_sectional = ("ret_60",)

        @property
        def requires(self) -> list[str]:
            return ["ret_20"]

    with pytest.raises(ConfigError, match=r"cross-sectional columns \['ret_60'\]"):
        MissingXs(StrategyParams())


# --------------------------------------------------------------------------- schema


class GappyParams(StrategyParams):
    window: int = Field(default=5, ge=1, description="window")
    k: float = Field(default=1.0, le=3)
    label: str = Field(default="x", description="text has no range")
    switch: bool = Field(default=True, description="flags have no range")


class Gappy(Strategy):
    name = "test_gappy"
    Params: ClassVar[type[StrategyParams]] = GappyParams


def test_schema_is_titled_and_lists_problems() -> None:
    schema = Gappy.schema()
    assert schema["title"] == "test_gappy" and schema["description"] == ""
    assert set(schema["properties"]) == {"window", "k", "label", "switch"}
    assert Gappy.schema_problems() == [
        "test_gappy.window: no upper bound",
        "test_gappy.k: no description",
        "test_gappy.k: no lower bound",
    ]


@pytest.mark.parametrize("name", ["sma_cross", "boll_revert", "xs_rank"])
def test_shipped_strategies_have_complete_schemas(name: str) -> None:
    cls = STRATEGIES[name]
    schema = cls.schema()
    json.dumps(schema)
    assert schema["title"] == name and schema["description"] == cls.description
    assert cls.schema_problems() == []
    assert all("default" in p for p in schema["properties"].values())


# --------------------------------------------------------------------------- registry


def test_reference_strategies_are_registered() -> None:
    assert {"sma_cross", "boll_revert", "xs_rank"} <= set(STRATEGIES)


def test_register_strategy_adds_and_build_selects_by_name() -> None:
    @register_strategy
    class Hello(Strategy):
        name = "test_hello"

        def on_bar(self, ctx: BarContext) -> dict[str, float]:
            return {}

    assert STRATEGIES["test_hello"] is Hello
    built = build_strategy("test_hello", timeframe="1h", universe="u")
    assert isinstance(built, Hello) and (built.timeframe, built.universe) == ("1h", "u")


def test_register_strategy_rejections() -> None:
    class Unnamed(Strategy):
        name = ""

    class BaseNamed(Strategy):
        pass

    class Duplicate(Strategy):
        name = "sma_cross"

    class NotParams(Strategy):
        name = "test_not_params"
        Params = BaseModel  # type: ignore[assignment]

    with pytest.raises(ConfigError, match="Unnamed must set a unique name"):
        register_strategy(Unnamed)
    with pytest.raises(ConfigError, match="BaseNamed must set a unique name"):
        register_strategy(BaseNamed)
    with pytest.raises(ConfigError, match="'sma_cross' registered twice"):
        register_strategy(Duplicate)
    with pytest.raises(ConfigError, match="Params must subclass StrategyParams"):
        register_strategy(NotParams)
    assert "test_not_params" not in STRATEGIES


def test_build_strategy_unknown_name_lists_the_available_ones() -> None:
    with pytest.raises(ConfigError, match="unknown strategy 'nope'; available: ") as err:
        build_strategy("nope")
    assert "'sma_cross'" in str(err.value)


@pytest.mark.parametrize(
    ("params", "field"),
    [
        ({"fast": 1}, "fast:"),
        ({"slow": 401}, "slow:"),
        ({"speed": 3}, "speed:"),
        ({"fast": "x"}, "fast:"),
        ({"fast": 30, "slow": 20}, "<root>:"),
    ],
)
def test_invalid_params_are_a_config_error_naming_the_field(
    params: dict[str, Any], field: str
) -> None:
    with pytest.raises(ConfigError, match="invalid params for strategy 'sma_cross'") as err:
        build_strategy("sma_cross", params)
    assert f"  {field}" in str(err.value)


# --------------------------------------------------------------------------- targets


@pytest.mark.parametrize(
    ("targets", "needle"),
    [
        ({"Z": 0.1}, "outside the universe: 'Z'"),
        ({"A": math.nan}, "non-finite or non-numeric weight for 'A'"),
        ({"A": math.inf}, "non-finite"),
        ({"A": -math.inf}, "non-finite"),
        ({"A": "0.5"}, "non-numeric"),
        ({"A": True}, "non-numeric"),
        ({"A": None}, "non-numeric"),
        ({"A": 0.7, "B": 0.5}, "sum to 1.2000 > 1"),
        ({"A": 0.7, "B": 0.5, "C": -0.4}, "sum to 1.2000 > 1"),
    ],
)
def test_validate_targets_rejects(targets: dict[str, Any], needle: str) -> None:
    with pytest.raises(ConfigError, match="strategy") as err:
        validate_targets(targets, UNIVERSE)
    assert needle in str(err.value)


def test_validate_targets_accepts_cash_and_passes_negatives_through_as_floats() -> None:
    raw: dict[str, Any] = {"A": 0.6, "B": -0.5, "C": np.float32(0.25)}
    out = validate_targets(raw, UNIVERSE)
    assert out == {"A": 0.6, "B": -0.5, "C": 0.25}
    assert all(type(v) is float for v in out.values())
    assert validate_targets({}, UNIVERSE) == {}
    assert validate_targets({"A": 1, "B": 0}, list(UNIVERSE)) == {"A": 1.0, "B": 0.0}
    assert validate_targets({"A": 0.5, "B": 0.5 + 1e-12}, UNIVERSE)["B"] > 0.5  # rounding slack


# --------------------------------------------------------------------------- state


def test_state_round_trips_through_json() -> None:
    s = Stateful({"A": [1, 2.5, None, True, "x"]})
    text = state_to_json(s)
    assert json.loads(text) == {"held": {"A": [1, 2.5, None, True, "x"]}}
    clone = Stateful()
    state_from_json(clone, text)
    assert clone.state() == s.state()


@pytest.mark.parametrize(
    ("held", "needle"),
    [
        ({1, 2}, "state is not JSON"),
        (math.nan, "state is not JSON"),
        ((1, 2), "state changes through JSON"),
        ({1: "a"}, "state changes through JSON"),
    ],
)
def test_state_that_does_not_survive_json_is_a_config_error(held: Any, needle: str) -> None:
    with pytest.raises(ConfigError, match=f"strategy 'test_stateful': {needle}"):
        state_to_json(Stateful(held))


def test_saved_state_must_be_an_object() -> None:
    with pytest.raises(ConfigError, match="saved state is not an object"):
        state_from_json(Stateful(), "[1, 2]")
