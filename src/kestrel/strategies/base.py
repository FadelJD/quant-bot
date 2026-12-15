"""The Strategy contract, BarContext, and the strategy registry.

A strategy never touches orders, balances, or the clock; the engine builds a :class:`BarContext`
at each bar close and asks for target weights in ``[0, 1]`` per symbol.
"""

from __future__ import annotations

import json
import math
import numbers
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, ClassVar

import pandas as pd
from pydantic import BaseModel, ConfigDict, ValidationError

from kestrel.errors import ConfigError
from kestrel.features import check_requires


@dataclass(frozen=True)
class PositionView:
    """Read-only view of one position."""

    symbol: str
    qty: float
    avg_cost: float
    market_value: float


@dataclass(frozen=True)
class Fill:
    """A completed (possibly partial) fill, passed to ``Strategy.on_fill``."""

    ts: datetime
    symbol: str
    side: str
    qty: float
    price: float
    fee: float
    reason: str


@dataclass(frozen=True)
class BarContext:
    """Everything a strategy may see at one bar close. Nothing from the future.

    ``features[symbol]`` is that symbol's feature frame up to and including ``ts``; a test
    asserts the last index equals ``ts``. Symbols without a bar at ``ts`` are absent.
    """

    ts: datetime
    features: Mapping[str, pd.DataFrame]
    positions: Mapping[str, PositionView]
    cash: float
    equity: float
    regimes: Mapping[str, Mapping[str, float]] = field(default_factory=dict)
    bar_index: int = 0

    def last(self, symbol: str) -> pd.Series:
        """Return the most recent feature row for ``symbol``."""
        return self.features[symbol].iloc[-1]

    def weight(self, symbol: str) -> float:
        """Current weight of ``symbol`` in equity."""
        if self.equity <= 0:
            return 0.0
        pos = self.positions.get(symbol)
        return pos.market_value / self.equity if pos else 0.0


class StrategyParams(BaseModel):
    """Base for strategy parameter models; unknown keys are errors.

    Give every field a ``description`` and a range (``ge``/``gt`` and ``le``/``lt`` for numbers):
    :meth:`Strategy.schema` publishes them and :meth:`Strategy.schema_problems` checks them.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)


class Strategy:
    """Base class for strategies.

    Subclasses set ``name``, ``Params``, ``description``, ``requires`` and ``on_bar``.

    Contract:

    - ``on_bar`` returns target weights in ``[0, 1]`` per symbol; omitted symbols mean 0; the
      positive weights sum to at most 1 (the rest is cash). :func:`validate_targets` enforces it.
    - ``on_bar`` must be deterministic given ``ctx`` and the strategy's own state: no clock, no
      randomness without a seed taken from ``params``, no I/O that changes the decision. The same
      inputs must give the same targets in a backtest, in paper trading and after a restart.
    - ``requires`` names registry features (``kestrel features list``). It must depend only on
      ``params`` and class attributes: it is checked against the registry at construction, so a
      typo fails before a run starts.
    - Columns listed in ``cross_sectional`` must be outputs of ``requires``; the builder adds
      ``xs_rank_<col>`` and ``xs_z_<col>`` for each.
    - ``state()`` returns plain JSON types (``dict``, ``list``, ``str``, ``int``, ``float``,
      ``bool``, ``None``) and ``load_state(json.loads(json.dumps(state())))`` restores the strategy
      exactly; :func:`state_to_json` and :func:`state_from_json` check that.
    """

    name: ClassVar[str] = "base"
    Params: ClassVar[type[StrategyParams]] = StrategyParams
    description: ClassVar[str] = ""
    cross_sectional: ClassVar[tuple[str, ...]] = ()

    def __init__(
        self, params: StrategyParams, *, timeframe: str = "1d", universe: str = ""
    ) -> None:
        """Create a strategy with validated params.

        Raises:
            ConfigError: ``requires`` or ``cross_sectional`` do not match the feature registry.
        """
        self.params = params
        self.timeframe = timeframe
        self.universe = universe
        check_requires(
            self.requires, cross_sectional=self.cross_sectional, owner=f"strategy {self.name!r}"
        )

    @property
    def requires(self) -> list[str]:
        """Feature names from the registry the strategy needs."""
        return []

    def warmup_bars(self) -> int:
        """Bars of history needed before the first decision (engine adds feature lookback)."""
        return 0

    def on_bar(self, ctx: BarContext) -> dict[str, float]:
        """Return target weight per symbol in ``[0, 1]``; omitted symbols mean 0.

        Must be deterministic given ``ctx`` and the strategy's own state.
        """
        raise NotImplementedError

    def on_fill(self, fill: Fill) -> None:
        """Optional hook; default no-op."""
        return None

    def state(self) -> dict[str, Any]:
        """Serialisable state for restart (plain JSON types only)."""
        return {}

    def load_state(self, s: dict[str, Any]) -> None:
        """Restore state from :meth:`state`."""
        return None

    @classmethod
    def schema(cls) -> dict[str, Any]:
        """JSON schema of the parameter model, titled with the strategy's name and description.

        Every property carries its ``description``, ``default`` and range (``minimum``/
        ``exclusiveMinimum``, ``maximum``/``exclusiveMaximum``). Used by
        ``kestrel strategies schema`` and ``docs/strategies.md``.
        """
        schema = cls.Params.model_json_schema()
        schema["title"] = cls.name
        schema["description"] = cls.description or schema.get("description", "")
        return schema

    @classmethod
    def schema_problems(cls) -> list[str]:
        """Params that lack a description, or numeric params that lack a lower or upper bound."""
        problems: list[str] = []
        props: dict[str, Any] = cls.schema().get("properties", {})
        for pname, prop in props.items():
            if not str(prop.get("description", "")).strip():
                problems.append(f"{cls.name}.{pname}: no description")
            if prop.get("type") in ("integer", "number"):
                if "minimum" not in prop and "exclusiveMinimum" not in prop:
                    problems.append(f"{cls.name}.{pname}: no lower bound")
                if "maximum" not in prop and "exclusiveMaximum" not in prop:
                    problems.append(f"{cls.name}.{pname}: no upper bound")
        return problems


STRATEGIES: dict[str, type[Strategy]] = {}


def register_strategy(cls: type[Strategy]) -> type[Strategy]:
    """Class decorator registering a strategy under ``cls.name``.

    Raises:
        ConfigError: Duplicate or missing name, or ``Params`` not a :class:`StrategyParams`.
    """
    if not cls.name or cls.name == Strategy.name:
        raise ConfigError(f"strategy class {cls.__name__} must set a unique name")
    if cls.name in STRATEGIES:
        raise ConfigError(f"strategy {cls.name!r} registered twice")
    if not (isinstance(cls.Params, type) and issubclass(cls.Params, StrategyParams)):
        raise ConfigError(f"strategy {cls.name!r}: Params must subclass StrategyParams")
    STRATEGIES[cls.name] = cls
    return cls


def build_strategy(
    name: str, params: Mapping[str, Any] | None = None, *, timeframe: str = "1d", universe: str = ""
) -> Strategy:
    """Instantiate a registered strategy with validated params.

    Raises:
        ConfigError: Unknown name, invalid params (message names the field), or ``requires`` that
            do not match the feature registry.
    """
    if name not in STRATEGIES:
        raise ConfigError(f"unknown strategy {name!r}; available: {sorted(STRATEGIES)}")
    cls = STRATEGIES[name]
    try:
        p = cls.Params.model_validate(dict(params or {}))
    except ValidationError as exc:
        lines = [
            f"  {'.'.join(str(x) for x in e['loc']) or '<root>'}: {e['msg']}" for e in exc.errors()
        ]
        raise ConfigError(f"invalid params for strategy {name!r}:\n" + "\n".join(lines)) from exc
    return cls(p, timeframe=timeframe, universe=universe)


def validate_targets(
    targets: Mapping[str, float], universe: tuple[str, ...] | list[str]
) -> dict[str, float]:
    """Check strategy output: known symbols, finite numbers, positive sum at most 1.

    Negative weights pass through so the engine can clamp and count them.

    Args:
        targets: Strategy output, symbol to weight.
        universe: Symbols the run trades.

    Returns:
        The targets as plain floats.

    Raises:
        ConfigError: A symbol outside the universe, a weight that is not a finite real number
            (NaN, infinity, bool, text), or positive weights summing to more than 1 (+1e-9).
    """
    known = set(universe)
    out: dict[str, float] = {}
    for sym, raw in targets.items():
        if sym not in known:
            raise ConfigError(f"strategy returned weight for symbol outside the universe: {sym!r}")
        w: object = raw  # strategies are user code: check the runtime type, not the annotation
        if isinstance(w, bool) or not isinstance(w, numbers.Real) or not math.isfinite(float(w)):
            raise ConfigError(
                f"strategy returned a non-finite or non-numeric weight for {sym!r}: {w!r}"
            )
        out[sym] = float(w)
    total = math.fsum(w for w in out.values() if w > 0)
    if total > 1.0 + 1e-9:
        raise ConfigError(f"strategy target weights sum to {total:.4f} > 1")
    return out


def state_to_json(strategy: Strategy) -> str:
    """Serialise ``strategy.state()`` to JSON, checking that it round-trips exactly.

    Raises:
        ConfigError: The state holds non-JSON types, or decoding it gives a different value
            (tuples, non-string keys, NaN).
    """
    state = strategy.state()
    try:
        text = json.dumps(state, sort_keys=True, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"strategy {strategy.name!r}: state is not JSON: {exc}") from exc
    if json.loads(text) != state:
        raise ConfigError(
            f"strategy {strategy.name!r}: state changes through JSON (use lists and string keys)"
        )
    return text


def state_from_json(strategy: Strategy, text: str) -> None:
    """Load JSON produced by :func:`state_to_json` into ``strategy``."""
    data = json.loads(text)
    if not isinstance(data, dict):
        raise ConfigError(f"strategy {strategy.name!r}: saved state is not an object")
    strategy.load_state(data)
