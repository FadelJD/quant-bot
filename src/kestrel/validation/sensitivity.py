"""Parameter sensitivity: a real edge is a plateau, an overfit one is a spike.

Up to three numeric parameters are moved by plus and minus ``step`` (20% by default):

- An integer ``v`` moves by ``max(1, round(|v| * step))``, so it stays an integer and its
  neighbours are always distinct from it.
- A float ``v`` becomes ``v * (1 - step)`` and ``v * (1 + step)``. A float equal to 0 has no
  relative neighbourhood and is not varied.
- Booleans, strings and seeds (a parameter named ``seed`` or ending in ``_seed``) are never
  varied: a seed is not a tunable parameter.

Axes are chosen in this order: the parameters set explicitly in the config, then the rest in the
strategy's declaration order. Grid design:

- ``grid`` (full validation): the full 3 x 3 grid over the first two axes (the heatmap) with the
  third axis at its centre, then the third axis moved alone at the centre of the first two.
  Three axes give 11 points, two give 9, one gives 3.
- ``star`` (quick validation): the centre plus each axis moved alone, ``1 + 2k`` points.

A parameter combination the strategy rejects is kept as a point with Sharpe ``None`` (skipped,
not failed). The centre is a sharp peak when it is positive and any valid neighbour keeps less
than ``1 - drop`` of its Sharpe.
"""

from __future__ import annotations

import itertools
from collections.abc import Callable, Iterable, Mapping
from typing import Any, Literal

from kestrel.validation.schema import Sensitivity, SensitivityPoint

Design = Literal["grid", "star"]

MAX_AXES = 3
"""At most this many parameters are varied (plan 03a item 5)."""
HEATMAP_AXES = 2
"""The first two axes span the heatmap; ``sensitivity.axes`` lists them."""


def _is_seed(name: str) -> bool:
    return name == "seed" or name.endswith("_seed")


def _variable(name: str, value: object) -> bool:
    if isinstance(value, bool) or not isinstance(value, int | float) or _is_seed(name):
        return False
    return not (isinstance(value, float) and value == 0.0)


def sensitivity_axes(
    params: Mapping[str, Any], *, explicit: Iterable[str] = (), max_axes: int = MAX_AXES
) -> list[str]:
    """The parameters to vary, in axis order.

    Args:
        params: The centre parameters (all of the strategy's parameters, in declaration order).
        explicit: Names set explicitly in the config; they come first, in this order.
        max_axes: At most this many axes.

    Returns:
        Up to ``max_axes`` parameter names whose values can be moved.
    """
    first = [k for k in dict.fromkeys(explicit) if k in params]
    order = first + [k for k in params if k not in first]
    return [k for k in order if _variable(k, params[k])][:max_axes]


def axis_values(value: int | float, step: float) -> list[int | float]:
    """``[low, centre, high]`` for one parameter (see the module docstring)."""
    if isinstance(value, int):
        delta = max(1, round(abs(value) * step))
        return [value - delta, value, value + delta]
    lo, hi = value * (1 - step), value * (1 + step)
    return [float(f"{lo:.12g}"), value, float(f"{hi:.12g}")]


def neighbour_grid(
    params: Mapping[str, Any],
    step: float = 0.2,
    max_params: int = MAX_AXES,
    *,
    axes: list[str] | None = None,
    design: Design = "grid",
) -> list[dict[str, Any]]:
    """Parameter sets to evaluate, the centre included exactly once.

    Args:
        params: The centre parameters.
        step: Relative move.
        max_params: Most axes when ``axes`` is not given.
        axes: Parameters to vary (default: :func:`sensitivity_axes` of ``params``).
        design: ``grid`` or ``star`` (see the module docstring).

    Returns:
        The points, heatmap grid first, centre values for every parameter not on an axis.
    """
    centre = dict(params)
    names = axes if axes is not None else sensitivity_axes(centre, max_axes=max_params)
    if not names:
        return [centre]
    values = {k: axis_values(centre[k], step) for k in names}
    points: list[dict[str, Any]] = []

    def add(changes: Mapping[str, Any]) -> None:
        p = {**centre, **changes}
        if p not in points:
            points.append(p)

    if design == "grid":
        head = names[:HEATMAP_AXES]
        for combo in itertools.product(*(values[k] for k in head)):
            add(dict(zip(head, combo, strict=True)))
        for k in names[HEATMAP_AXES:]:
            for v in values[k]:
                add({k: v})
    else:
        add({})
        for k in names:
            add({k: values[k][0]})
            add({k: values[k][2]})
    return points


def parameter_sensitivity(
    evaluate: Callable[[dict[str, Any]], float | None],
    params: Mapping[str, Any],
    *,
    step: float = 0.2,
    drop_threshold: float = 0.5,
    explicit: Iterable[str] = (),
    max_axes: int = MAX_AXES,
    design: Design = "grid",
) -> Sensitivity:
    """Evaluate the neighbourhood of ``params`` and flag a sharp peak.

    Args:
        evaluate: ``params -> annualised Sharpe``, or ``None`` for an invalid combination.
        params: The chosen parameters (the centre).
        step: Relative move (``validation.sensitivity_step``).
        drop_threshold: Flag when a valid neighbour's Sharpe is below
            ``(1 - drop_threshold) * centre`` (``validation.sensitivity_drop``).
        explicit: Parameter names set explicitly in the config (varied first).
        max_axes: At most this many parameters are varied.
        design: ``grid`` (full validation) or ``star`` (quick).

    Returns:
        The ``sensitivity`` section: ``centre``, ``min_neighbour``, ``sharp_peak``, ``axes`` (up
        to two names, the heatmap axes) and ``points``.
    """
    centre_params = dict(params)
    names = sensitivity_axes(centre_params, explicit=explicit, max_axes=max_axes)
    grid = neighbour_grid(centre_params, step, axes=names, design=design)
    points: list[SensitivityPoint] = []
    centre: float | None = None
    neighbours: list[float] = []
    for p in grid:
        s = evaluate(p)
        points.append({"params": p, "sharpe": s})
        if p == centre_params:
            centre = s
        elif s is not None:
            neighbours.append(s)
    min_nb = min(neighbours) if neighbours else None
    sharp = bool(
        centre is not None
        and centre > 0
        and min_nb is not None
        and min_nb < (1 - drop_threshold) * centre
    )
    return {
        "centre": centre,
        "min_neighbour": min_nb,
        "sharp_peak": sharp,
        "axes": names[:HEATMAP_AXES],
        "points": points,
    }
