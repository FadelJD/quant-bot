"""Feature registry: name, parameters, lookback, outputs, and the function that computes it.

A feature name is ``<family>`` or ``<family>_<param>[_<param>...]``, e.g. ``sma_20``,
``boll_20_2``. Each family declares how many parameters it takes, its lookback, the exact columns
it adds and a one-line description, so the engine can warm up correctly, a strategy's ``requires``
can be checked before a run, and ``kestrel features list`` can print a table.

Names are canonical: integer parameters are written without a decimal point (``sma_20``, never
``sma_20.0``), so the column a strategy reads is always the column the family writes. A bare family
name (``macd``) is allowed only for families with defaults and resolves to the canonical name
(``macd_12_26_9``).
"""

from __future__ import annotations

import functools
import math
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

import pandas as pd

from kestrel.errors import ConfigError

Params = tuple[float, ...]
FeatureFn = Callable[[pd.DataFrame, Params, float], pd.DataFrame]
"""``fn(frame, params, per_year) -> frame``: adds the family's columns to ``frame`` and returns it.

``per_year`` (bars per year) is passed explicitly by the builder; feature functions never read
``frame.attrs``, which pandas drops on some operations.
"""


@dataclass(frozen=True)
class FeatureSpec:
    """One registered feature family.

    Attributes:
        family: Family name, the prefix of every feature name in the family.
        fn: The function that computes the family's columns.
        n_params: Number of numeric parameters in the name.
        lookback: ``lookback(params)``: rows a frame must have before its last row is valid. For
            recursive smoothers (EMA, MACD, ADX, RSI) it also covers a settling allowance, so the
            value no longer depends materially on where the history starts.
        outputs: ``outputs(params)``: the exact column names the family adds, in order.
        description: One line for ``kestrel features list``.
        inputs: Input columns the family reads.
        param_names: One name per parameter, for tables and error messages.
        defaults: Parameters used when the bare family name is given; empty means the bare name
            is not allowed.
        example: Representative parameters for tables and the causality sweep.
        float_params: Indices of parameters that may be non-integer (e.g. Bollinger ``k``). All
            other parameters must be whole numbers of at least 1.
        recursive: True when a value depends on the whole history through a recursion (EMA-type
            smoothing). The builder never appends recursive families incrementally.
        depends: Feature-name templates computed first (``"sma_{0}"`` fills ``{0}`` with the first
            parameter).
        check: Optional extra validation; returns an error message or ``None``.
    """

    family: str
    fn: FeatureFn
    n_params: int
    lookback: Callable[[Params], int]
    outputs: Callable[[Params], tuple[str, ...]]
    description: str
    inputs: tuple[str, ...] = ("close",)
    param_names: tuple[str, ...] = ()
    defaults: Params = ()
    example: Params = ()
    float_params: frozenset[int] = field(default_factory=frozenset)
    recursive: bool = False
    depends: tuple[str, ...] = ()
    check: Callable[[Params], str | None] | None = None

    def lookback_for(self, params: Params) -> int:
        """Rows a frame must have before its last row is valid (see ``lookback``)."""
        return int(self.lookback(params))

    def outputs_for(self, params: Params) -> tuple[str, ...]:
        """Exact column names this family adds for ``params``."""
        return tuple(self.outputs(params))

    def name_for(self, params: Params) -> str:
        """Canonical feature name for ``params``."""
        return feature_name(self.family, params)


FEATURES: dict[str, FeatureSpec] = {}
_VERSION = [0]  # bumped on every registration into FEATURES; keys the parse and resolve caches


def feature_name(family: str, params: Iterable[float]) -> str:
    """Canonical feature name: ``feature_name("boll", (20, 2.0)) == "boll_20_2"``."""
    ps = tuple(params)
    return family if not ps else family + "_" + "_".join(_fmt(p) for p in ps)


def register(
    family: str,
    *,
    n_params: int,
    lookback: Callable[[Params], int],
    description: str,
    outputs: Callable[[Params], tuple[str, ...]] | None = None,
    inputs: tuple[str, ...] = ("close",),
    param_names: tuple[str, ...] | None = None,
    defaults: Params = (),
    example: Params | None = None,
    float_params: Iterable[int] = (),
    recursive: bool = False,
    depends: tuple[str, ...] = (),
    check: Callable[[Params], str | None] | None = None,
    registry: dict[str, FeatureSpec] | None = None,
) -> Callable[[FeatureFn], FeatureFn]:
    """Decorator registering a feature family under ``family``.

    Args:
        family: Family name: underscore-separated words, each starting with a letter.
        n_params: Number of numeric parameters.
        lookback: ``lookback(params)``, see :class:`FeatureSpec`.
        description: One line for tables; required.
        outputs: ``outputs(params)``; defaults to a single column named after the feature.
        inputs: Input columns the family reads (default ``("close",)``).
        param_names: One name per parameter; defaults to ``p0, p1, ...``.
        defaults: Parameters for the bare family name.
        example: Representative parameters; defaults to ``defaults``. Required when the family
            takes parameters and has no defaults.
        float_params: Indices of parameters allowed to be non-integer.
        recursive: Whether the family is a recursive smoother.
        depends: Dependency templates, see :class:`FeatureSpec`.
        check: Extra parameter validation.
        registry: Registry to add to (default :data:`FEATURES`); scratch registries are for tests.

    Raises:
        ConfigError: Duplicate family, or declarations that do not agree with ``n_params``
            (the message names the family).
    """
    reg = FEATURES if registry is None else registry
    names = (
        tuple(param_names) if param_names is not None else tuple(f"p{i}" for i in range(n_params))
    )
    ex = tuple(example) if example is not None else tuple(defaults)
    floats = frozenset(float_params)

    def deco(fn: FeatureFn) -> FeatureFn:
        problems: list[str] = []
        if family in reg:
            problems.append("registered twice")
        if (
            not family
            or not family.replace("_", "").isalnum()
            or not family[0].isalpha()
            or any(not seg or seg[0].isdigit() for seg in family.split("_"))
        ):
            problems.append(
                "name must be underscore-separated words that start with a letter "
                "(a segment starting with a digit would read as a parameter)"
            )
        if n_params < 0:
            problems.append(f"n_params is {n_params}")
        if not description.strip():
            problems.append("description is empty")
        if len(names) != n_params:
            problems.append(f"{len(names)} param_names for n_params={n_params}")
        if defaults and len(defaults) != n_params:
            problems.append(f"{len(defaults)} defaults for n_params={n_params}")
        if len(ex) != n_params:
            problems.append(f"example has {len(ex)} parameter(s) for n_params={n_params}")
        if any(i < 0 or i >= n_params for i in floats):
            problems.append(f"float_params {sorted(floats)} out of range")
        if problems:
            raise ConfigError(f"feature family {family!r}: " + "; ".join(problems))

        def default_outputs(p: Params) -> tuple[str, ...]:
            return (feature_name(family, p),)

        spec = FeatureSpec(
            family=family,
            fn=fn,
            n_params=n_params,
            lookback=lookback,
            outputs=outputs or default_outputs,
            description=description.strip(),
            inputs=tuple(inputs),
            param_names=names,
            defaults=tuple(float(p) for p in defaults),
            example=tuple(float(p) for p in ex),
            float_params=floats,
            recursive=recursive,
            depends=depends,
            check=check,
        )
        for label, params in (("defaults", spec.defaults), ("example", spec.example)):
            if params or n_params == 0:
                err = _param_problem(spec, params)
                if err:
                    raise ConfigError(f"feature family {family!r}: {label} invalid: {err}")
        reg[family] = spec
        if reg is FEATURES:
            _VERSION[0] += 1
        return fn

    return deco


def parse_feature_name(
    name: str, *, registry: Mapping[str, FeatureSpec] | None = None
) -> tuple[FeatureSpec, Params]:
    """Split ``sma_20`` into its spec and parameter tuple.

    Families may contain underscores (``ret_log``), so the longest registered prefix wins.

    Args:
        name: Feature name.
        registry: Registry to read (default :data:`FEATURES`).

    Returns:
        The family spec and the parameters (the defaults for a bare family name).

    Raises:
        ConfigError: Unknown family, wrong parameter count, non-numeric, out-of-range or
            non-canonical parameters. The message names the feature.
    """
    if registry is None:
        return _parse_default(name, _VERSION[0])
    return _parse(name, registry)


@functools.lru_cache(maxsize=4096)
def _parse_default(name: str, version: int) -> tuple[FeatureSpec, Params]:
    """Memoised parse against :data:`FEATURES`; ``version`` changes on every registration."""
    return _parse(name, FEATURES)


def _parse(name: str, reg: Mapping[str, FeatureSpec]) -> tuple[FeatureSpec, Params]:
    for family in sorted(reg, key=len, reverse=True):
        if name != family and not name.startswith(family + "_"):
            continue
        spec = reg[family]
        rest = name[len(family) + 1 :] if name != family else ""
        raw = rest.split("_") if rest else []
        if not raw and spec.n_params and spec.defaults:
            return spec, spec.defaults
        if len(raw) != spec.n_params:
            listed = ", ".join(spec.param_names) or "none"
            raise ConfigError(
                f"feature {name!r}: family {family!r} takes {spec.n_params} parameter(s) "
                f"({listed}), got {len(raw)}"
            )
        try:
            params = tuple(float(p) for p in raw)
        except ValueError as exc:
            raise ConfigError(f"feature {name!r}: non-numeric parameter in {rest!r}") from exc
        err = _param_problem(spec, params)
        if err:
            raise ConfigError(f"feature {name!r}: {err}")
        canonical = feature_name(family, params)
        if canonical != name:
            raise ConfigError(f"feature {name!r} is not canonical; write {canonical!r}")
        return spec, params
    raise ConfigError(f"unknown feature {name!r}; known families: {sorted(reg)}")


def canonical_name(name: str, *, registry: Mapping[str, FeatureSpec] | None = None) -> str:
    """Canonical form of ``name`` (``macd`` becomes ``macd_12_26_9``); raises like the parser."""
    spec, params = parse_feature_name(name, registry=registry)
    return spec.name_for(params)


def outputs_of(
    names: Iterable[str], *, registry: Mapping[str, FeatureSpec] | None = None
) -> list[str]:
    """Every column the resolved feature list adds, in computation order."""
    out: list[str] = []
    for n in resolve(list(names), registry=registry):
        spec, params = parse_feature_name(n, registry=registry)
        out.extend(c for c in spec.outputs_for(params) if c not in out)
    return out


def resolve(
    names: list[str] | tuple[str, ...], *, registry: Mapping[str, FeatureSpec] | None = None
) -> list[str]:
    """Return ``names`` plus their dependencies in computation order, canonical and de-duplicated.

    Raises:
        ConfigError: An unknown or malformed name, or a dependency cycle (the message lists it).
    """
    if registry is None:
        return list(_resolve_default(tuple(names), _VERSION[0]))
    return _resolve(names, registry)


@functools.lru_cache(maxsize=1024)
def _resolve_default(names: tuple[str, ...], version: int) -> tuple[str, ...]:
    return tuple(_resolve(names, None))


def _resolve(
    names: list[str] | tuple[str, ...], registry: Mapping[str, FeatureSpec] | None
) -> list[str]:
    out: list[str] = []
    done: set[str] = set()
    path: list[str] = []

    def visit(n: str) -> None:
        spec, params = parse_feature_name(n, registry=registry)
        canon = spec.name_for(params)
        if canon in done:
            return
        if canon in path:
            cycle = [*path[path.index(canon) :], canon]
            raise ConfigError("feature dependency cycle: " + " -> ".join(cycle))
        path.append(canon)
        for dep in spec.depends:
            visit(_format(dep, params))
        path.pop()
        done.add(canon)
        out.append(canon)

    for n in names:
        visit(n)
    return out


def lookback_of(
    names: list[str] | tuple[str, ...], *, registry: Mapping[str, FeatureSpec] | None = None
) -> int:
    """Largest lookback across the resolved feature list (0 for an empty list)."""
    worst = 0
    for n in resolve(names, registry=registry):
        spec, params = parse_feature_name(n, registry=registry)
        worst = max(worst, spec.lookback_for(params))
    return worst


def is_recursive(
    names: list[str] | tuple[str, ...], *, registry: Mapping[str, FeatureSpec] | None = None
) -> bool:
    """True when any resolved feature is a recursive smoother."""
    return any(
        parse_feature_name(n, registry=registry)[0].recursive
        for n in resolve(names, registry=registry)
    )


def check_requires(
    requires: Iterable[str],
    *,
    cross_sectional: Iterable[str] = (),
    owner: str = "strategy",
    registry: Mapping[str, FeatureSpec] | None = None,
) -> list[str]:
    """Verify a strategy's ``requires`` (and cross-sectional columns) against the registry.

    Args:
        requires: Feature names the strategy declares.
        cross_sectional: Columns the strategy asks the builder to rank across symbols; each must
            be an output of ``requires``.
        owner: Name used in error messages (the strategy name).
        registry: Registry to read (default :data:`FEATURES`).

    Returns:
        The resolved, canonical feature list.

    Raises:
        ConfigError: Naming the owner and the offending feature or column.
    """
    names = list(requires)
    bad = [n for n in names if not isinstance(n, str)]
    if bad:
        raise ConfigError(f"{owner}: requires must be feature names (strings), got {bad!r}")
    try:
        resolved = resolve(names, registry=registry)
    except ConfigError as exc:
        raise ConfigError(f"{owner}: {exc}") from exc
    produced = outputs_of(resolved, registry=registry)
    missing = [c for c in cross_sectional if c not in produced]
    if missing:
        raise ConfigError(
            f"{owner}: cross-sectional columns {missing} are not outputs of requires {names}"
        )
    return resolved


def feature_table(registry: Mapping[str, FeatureSpec] | None = None) -> list[dict[str, Any]]:
    """One row per family for ``kestrel features list``, sorted by family.

    Each row has ``family``, ``params`` (names), ``defaults``, ``example`` (canonical feature name),
    ``lookback`` and ``outputs`` (for the example), ``recursive`` and ``description``.
    """
    reg = FEATURES if registry is None else registry
    rows: list[dict[str, Any]] = []
    for family in sorted(reg):
        spec = reg[family]
        rows.append(
            {
                "family": family,
                "params": list(spec.param_names),
                "defaults": [_num(p) for p in spec.defaults],
                "example": spec.name_for(spec.example),
                "lookback": spec.lookback_for(spec.example),
                "outputs": list(spec.outputs_for(spec.example)),
                "inputs": list(spec.inputs),
                "recursive": spec.recursive,
                "description": spec.description,
            }
        )
    return rows


def _param_problem(spec: FeatureSpec, params: Params) -> str | None:
    """Return why ``params`` are invalid for ``spec``, or ``None``."""
    for i, p in enumerate(params):
        label = spec.param_names[i] if i < len(spec.param_names) else f"p{i}"
        if not math.isfinite(p):
            return f"{label} must be finite, got {p}"
        if i in spec.float_params:
            if p <= 0:
                return f"{label} must be positive, got {_fmt(p)}"
        elif not float(p).is_integer() or p < 1:
            return f"{label} must be a whole number of at least 1, got {_fmt(p)}"
    if spec.check is not None:
        return spec.check(params)
    return None


def _format(template: str, params: Params) -> str:
    """Fill ``{0}``-style placeholders in a dependency template with canonical params."""
    return template.format(*[_fmt(p) for p in params])


def _fmt(p: float) -> str:
    """Canonical text of one parameter: ``20`` for 20.0, ``2.5`` for 2.5."""
    return str(int(p)) if float(p).is_integer() else repr(float(p))


def _num(p: float) -> int | float:
    return int(p) if float(p).is_integer() else float(p)
