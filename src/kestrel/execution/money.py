"""The Decimal boundary for money and quantities (D22).

Every price, quantity, fee, cash and equity figure inside :mod:`kestrel.execution` is a
:class:`~decimal.Decimal`. Numbers cross the boundary exactly twice:

- **in**, once, through :func:`to_decimal` (an SDK float, a YAML number, a ``MarketMeta`` step);
- **out**, once, through :func:`to_float` (an SDK argument typed ``float``, a ``MarketMeta``
  field, which the frozen contract types as ``float``).

:func:`to_float` is the only place in the package that calls ``float()``; ``scripts/checks/02e.py``
fails if another module does, or if a float literal takes part in arithmetic.
"""

from __future__ import annotations

from decimal import ROUND_DOWN, Decimal, InvalidOperation

from kestrel.errors import AdapterError

Number = Decimal | float | int | str
"""What may cross the boundary on the way in."""


def to_decimal(value: Number, step: Number | None = None, *, rounding: str = ROUND_DOWN) -> Decimal:
    """Convert ``value`` to :class:`Decimal` exactly, optionally quantised to ``step``.

    Floats go through ``repr`` (``str``) so ``0.1`` becomes ``Decimal("0.1")``, not the binary
    expansion. With ``step``, the result is a whole number of steps, rounded toward zero by
    default, so an order never asks for more than the lot step allows.

    Args:
        value: The number to convert.
        step: Lot step or tick size to quantise to; ``None`` or zero keeps the exact value.
        rounding: A :mod:`decimal` rounding mode (default ``ROUND_DOWN``, toward zero).

    Returns:
        The exact (or quantised) decimal.

    Raises:
        AdapterError: If ``value`` or ``step`` is ``None``, a boolean, not a number, infinite,
            or ``step`` is negative.

    Example:
        >>> to_decimal(0.123456789, 1e-6)
        Decimal('0.123456')
    """
    d = _exact(value, "value")
    if step is None:
        return d
    s = _exact(step, "step")
    if s < 0:
        raise AdapterError(f"step must not be negative, got {step!r}")
    if s == 0:
        return d
    steps = (d / s).to_integral_value(rounding=rounding)
    return steps * s if steps else Decimal(0)


def to_float(value: Decimal) -> float:
    """Convert a decimal to ``float`` on the way out (the package's only ``float()`` call).

    Args:
        value: A finite decimal.

    Returns:
        The nearest float.

    Raises:
        AdapterError: If ``value`` is not finite.
    """
    if not value.is_finite():
        raise AdapterError(f"refusing to pass a non-finite amount {value!r} across the boundary")
    return float(value)


def _exact(value: object, label: str) -> Decimal:
    if value is None or isinstance(value, bool):
        raise AdapterError(f"{label} must be a number, got {value!r}")
    if isinstance(value, Decimal):
        d = value
    elif isinstance(value, int | float | str):
        try:
            d = Decimal(str(value).strip())
        except InvalidOperation as exc:
            raise AdapterError(f"{label} {value!r} is not a number") from exc
    else:
        raise AdapterError(f"{label} must be a number, got {type(value).__name__}")
    if not d.is_finite():
        raise AdapterError(f"{label} must be finite, got {value!r}")
    return d
