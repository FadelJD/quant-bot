"""Shared value types (``kestrel.types``): lot rounding, default metadata, ``market_meta.json``."""

from __future__ import annotations

import math

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from kestrel.types import (
    MARKET_META_SCHEMA_VERSION,
    MarketMeta,
    MarketMetaEntry,
    OrderIntent,
    default_meta,
    market_meta_from_entry,
)

LOT_STEPS = (1e-8, 1e-6, 1e-5, 1e-4, 1e-3, 0.01, 0.1, 1.0)


def test_round_qty_keeps_every_lot_at_500_and_never_rounds_up() -> None:
    # The wave 2 fix (02c, 02d requests): an absolute 1e-9 nudge lost one lot at large
    # quantities, so round_qty(500.0) with a 1e-5 lot gave 499.99999.
    meta = MarketMeta("BTC/USDT", lot_step=1e-5)
    assert meta.round_qty(500.0) == 500.0
    assert meta.round_qty(1_000_000.0) == 1_000_000.0
    # One float step below the grid point still keeps the lot, never more than the input.
    below = math.nextafter(500.0, 0.0)
    assert meta.round_qty(below) <= below
    assert meta.round_qty(below) == pytest.approx(500.0, abs=1e-9)
    # Never up: a quantity just under one lot rounds to zero lots, not one.
    assert meta.round_qty(0.99e-5) == 0.0
    assert meta.round_qty(1.5e-5) == pytest.approx(1e-5)
    for qty in (0.1234567, 3.3, 499.999995, 12_345.678901):
        assert meta.round_qty(qty) <= qty


def test_round_qty_exact_multiples_keep_every_lot() -> None:
    for lot in LOT_STEPS:
        meta = MarketMeta("X", lot_step=lot)
        for lots in (1, 3, 7, 10, 123, 50_000, 999_999, 12_345_678):
            qty = lots * lot
            got = meta.round_qty(qty)
            assert got <= qty, (lot, lots)
            assert got == pytest.approx(qty, rel=1e-12, abs=0.0), (lot, lots)


@settings(max_examples=300)
@given(
    qty=st.floats(min_value=0.0, max_value=1e7, allow_nan=False, allow_infinity=False),
    lot=st.sampled_from(LOT_STEPS),
)
def test_round_qty_rounds_down_by_less_than_one_lot(qty: float, lot: float) -> None:
    got = MarketMeta("X", lot_step=lot).round_qty(qty)
    assert 0.0 <= got <= qty
    assert qty - got < lot * (1 + 1e-9) + 1e-12
    lots = got / lot
    assert abs(lots - round(lots)) <= 1e-6 * max(1.0, lots)


def test_round_qty_negative_is_zero_and_zero_lot_passes_through() -> None:
    assert MarketMeta("X", lot_step=0.01).round_qty(-3.0) == 0.0
    assert MarketMeta("X", lot_step=0.0).round_qty(1.23456) == 1.23456
    assert MarketMeta("X", lot_step=-1.0).round_qty(-2.0) == 0.0


def test_order_intent_notional_and_defaults() -> None:
    intent = OrderIntent("ETH/USDT", "buy", 2.5, 1_000.0)
    assert intent.notional == 2_500.0
    assert intent.reason == "signal"
    with pytest.raises(AttributeError):
        intent.qty = 3.0  # type: ignore[misc]  # frozen


def test_default_meta_per_market() -> None:
    eq = default_meta("AAPL", "equities")
    assert (eq.symbol, eq.min_notional, eq.lot_step, eq.tick_size, eq.taker_fee) == (
        "AAPL",
        1.0,
        1e-6,
        0.01,
        0.0,
    )
    crypto = default_meta("BTC/USDT", "crypto")
    assert (crypto.min_notional, crypto.lot_step, crypto.taker_fee) == (10.0, 1e-5, 0.001)


def test_market_meta_from_entry_converts_to_float() -> None:
    entry: MarketMetaEntry = {
        "market": "crypto",
        "min_notional": 5,
        "lot_step": 0.001,
        "tick_size": 0.01,
        "taker_fee": 0.001,
    }
    meta = market_meta_from_entry("SOL/USDT", entry)
    assert meta == MarketMeta("SOL/USDT", 5.0, 0.001, 0.01, 0.001)
    assert isinstance(meta.min_notional, float)
    assert MARKET_META_SCHEMA_VERSION == 1
