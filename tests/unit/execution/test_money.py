"""The Decimal boundary (D22, adapter half): money and quantities are ``Decimal`` in execution.

Numbers cross the boundary exactly twice: in through ``to_decimal`` (once) and out through
``to_float`` (the package's only ``float()`` call). Every value an adapter returns carries
``Decimal`` money, never a float.
"""

from __future__ import annotations

import ast
import dataclasses
import typing
from decimal import ROUND_HALF_UP, ROUND_UP, Decimal
from pathlib import Path
from typing import Any

import pytest

from kestrel.clock import SimClock
from kestrel.errors import AdapterError
from kestrel.execution import protocol
from kestrel.execution.alpaca_adapter import AlpacaAdapter
from kestrel.execution.ccxt_adapter import CcxtAdapter
from kestrel.execution.mock_adapter import MockAdapter
from kestrel.execution.money import to_decimal, to_float
from kestrel.execution.protocol import OrderRequest
from tests.helpers import REPO_ROOT
from tests.unit.execution._doubles import (
    MONDAY_OPEN,
    PLACEHOLDER,
    FakeDataClient,
    FakeExchange,
    FakeTradingClient,
    nyse_calendar,
)

EXECUTION = REPO_ROOT / "src" / "kestrel" / "execution"

MONEY_FIELDS: dict[str, tuple[str, ...]] = {
    "Quote": ("bid", "ask"),
    "Position": ("qty", "avg_cost", "market_value"),
    "Balance": ("cash", "equity"),
    "OrderRequest": ("qty", "limit_price"),
    "Order": ("qty", "filled_qty", "avg_fill_price", "fee"),
}


@pytest.mark.parametrize(
    ("args", "want"),
    [
        ((0.1,), Decimal("0.1")),
        ((0.123456789, 1e-6), Decimal("0.123456")),
        ((0.9999999, 1e-6), Decimal("0.999999")),
        ((1.23, 0.5), Decimal("1.0")),
        ((5, 1), Decimal("5")),
        (("2.5",), Decimal("2.5")),
        ((" 2.5 ",), Decimal("2.5")),
        ((Decimal("0.30000000000000004"), Decimal("0.00001")), Decimal("0.3")),
        ((-0.0000001, 1e-6), Decimal(0)),
        ((-1.25, 0.5), Decimal("-1.0")),
        ((7.0, 0), Decimal("7.0")),
        ((7.0, None), Decimal("7.0")),
        ((500.0, 0.1), Decimal("500.0")),
    ],
)
def test_to_decimal_is_exact_and_quantises_toward_zero(
    args: tuple[Any, ...], want: Decimal
) -> None:
    got = to_decimal(*args)
    assert isinstance(got, Decimal)
    assert got == want


def test_to_decimal_takes_the_float_repr_not_its_binary_expansion() -> None:
    binary = Decimal.from_float(0.1)
    assert to_decimal(0.1) == Decimal("0.1") != binary


def test_to_decimal_never_rounds_an_order_up_by_default() -> None:
    for value in (0.123456789, 1.99999999, 0.000019):
        assert to_decimal(value, 1e-5) <= Decimal(str(value))


def test_to_decimal_honours_another_rounding_mode() -> None:
    assert to_decimal(0.1234561, 1e-6, rounding=ROUND_UP) == Decimal("0.123457")
    assert to_decimal(1.25, 0.5, rounding=ROUND_HALF_UP) == Decimal("1.5")


@pytest.mark.parametrize(
    "bad", [float("nan"), float("inf"), float("-inf"), None, True, False, "abc", "", [1], b"1"]
)
def test_to_decimal_refuses_what_is_not_a_finite_number(bad: object) -> None:
    with pytest.raises(AdapterError):
        to_decimal(bad)  # type: ignore[arg-type]


@pytest.mark.parametrize("step", [-1, -0.01, float("nan"), "x", True])
def test_to_decimal_refuses_a_bad_step(step: object) -> None:
    with pytest.raises(AdapterError):
        to_decimal(1, step)  # type: ignore[arg-type]


def test_to_float_round_trips_and_refuses_non_finite() -> None:
    assert to_float(Decimal("0.1")) == 0.1
    assert isinstance(to_float(Decimal(3)), float)
    for bad in (Decimal("NaN"), Decimal("Infinity"), Decimal("-Infinity")):
        with pytest.raises(AdapterError, match="non-finite"):
            to_float(bad)


def test_d22_money_fields_of_the_protocol_are_decimal() -> None:
    for cls_name, names in MONEY_FIELDS.items():
        hints = typing.get_type_hints(getattr(protocol, cls_name))
        for name in names:
            args = set(typing.get_args(hints[name])) or {hints[name]}
            assert Decimal in args, f"{cls_name}.{name} is {hints[name]}"
            assert float not in args, f"{cls_name}.{name} admits float"


def _float_problems(path: Path) -> list[str]:
    problems: list[str] = []
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        line = getattr(node, "lineno", 0)
        is_float_call = (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "float"
        )
        if is_float_call and path.name != "money.py":
            problems.append(f"{path.name}:{line} float() outside money.py")
        operands: list[ast.expr] = []
        if isinstance(node, ast.BinOp):
            operands = [node.left, node.right]
        elif isinstance(node, ast.AugAssign):
            operands = [node.value]
        for op in operands:
            if isinstance(op, ast.Constant) and isinstance(op.value, float):
                problems.append(f"{path.name}:{line} float literal in arithmetic")
        if isinstance(node, ast.Import | ast.ImportFrom):
            mods = [a.name for a in node.names] + [getattr(node, "module", "") or ""]
            if "math" in mods:
                problems.append(f"{path.name}:{line} imports math")
    return problems


def test_d22_no_float_arithmetic_in_execution() -> None:
    files = sorted(EXECUTION.glob("*.py"))
    assert len(files) >= 8
    problems = [p for f in files for p in _float_problems(f)]
    assert problems == []


def _no_floats(obj: Any) -> None:
    for f in dataclasses.fields(obj):
        value = getattr(obj, f.name)
        assert not isinstance(value, float), f"{type(obj).__name__}.{f.name} is a float"
        if f.name in {n for names in MONEY_FIELDS.values() for n in names} and value is not None:
            assert isinstance(value, Decimal), f"{type(obj).__name__}.{f.name} = {value!r}"


def test_d22_execution_values_are_decimal_at_the_boundary() -> None:
    """Every value the three adapters return carries Decimal money, never a float."""
    mock = MockAdapter(clock=SimClock(MONDAY_OPEN), price_feed=lambda s, t: 101.37)
    values: list[Any] = [
        mock.place_order(OrderRequest("BTC/USDT", "buy", Decimal("0.3"), "kst-a")),
        mock.get_quote("BTC/USDT"),
        mock.get_balance(),
        *mock.get_positions(),
    ]
    ccxt = CcxtAdapter(
        "binance", PLACEHOLDER, PLACEHOLDER, exchange=FakeExchange(), clock=SimClock(MONDAY_OPEN)
    )
    values += [
        ccxt.get_quote("BTC/USDT"),
        ccxt.get_balance(),
        *ccxt.get_positions(),
        ccxt.place_order(OrderRequest("BTC/USDT", "buy", Decimal("0.01"), "kst-b")),
    ]
    alpaca = AlpacaAdapter(
        PLACEHOLDER,
        PLACEHOLDER,
        trading_client=FakeTradingClient(),
        data_client=FakeDataClient(),
        clock=SimClock(MONDAY_OPEN),
        calendar=nyse_calendar(),
    )
    values += [
        alpaca.place_order(OrderRequest("AAPL", "buy", Decimal("0.5"), "kst-c")),
        alpaca.get_quote("AAPL"),
        alpaca.get_balance(),
        *alpaca.get_positions(),
    ]
    for value in values:
        _no_floats(value)
    assert len(values) >= 12


def test_d22_sdk_arguments_leave_as_floats_once() -> None:
    """The SDK float arguments are converted exactly once, on the way out."""
    fake = FakeExchange()
    ccxt = CcxtAdapter("binance", PLACEHOLDER, PLACEHOLDER, exchange=fake)
    ccxt.place_order(
        OrderRequest(
            "BTC/USDT",
            "buy",
            Decimal("0.0123"),
            "kst-lim",
            order_type="limit",
            limit_price=Decimal("50.25"),
        )
    )
    sent = fake.created[0]
    assert sent["amount"] == 0.0123 and isinstance(sent["amount"], float)
    assert sent["price"] == 50.25 and isinstance(sent["price"], float)
