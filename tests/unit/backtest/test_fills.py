"""Fill, fee and slippage model (spec section 9, "Fill, fee, and slippage models").

Every expected number is worked by hand in the comment next to it. The model under test uses the
spec's defaults: fee 10 bps, slippage ``5 bps + 0.1 * notional / dollar volume`` capped at
50 bps, at most 5% of the basis bar's volume.
"""

from __future__ import annotations

import math

import pytest

from kestrel.backtest.fills import (
    CANCEL_BELOW_LOT,
    CANCEL_BELOW_MIN_NOTIONAL,
    CANCEL_NO_VOLUME,
    PARTIAL_PARTICIPATION,
    FillModel,
    FillResult,
)
from kestrel.config import FeeConfig, SlippageConfig
from kestrel.types import MarketMeta, OrderIntent

META = MarketMeta("X", min_notional=10.0, lot_step=0.001)


@pytest.fixture
def model() -> FillModel:
    return FillModel(FeeConfig(rate_bps=10), SlippageConfig(base_bps=5, impact_k=0.1, cap_bps=50))


def order(side: str, qty: float, price: float = 100.0) -> OrderIntent:
    return OrderIntent("X", side, qty, price)  # type: ignore[arg-type]


def test_spec_defaults_are_the_model_defaults() -> None:
    # Spec: fees 0.10% crypto taker, slippage 5 bps + 0.1 * participation capped at 50 bps, 5%.
    m = FillModel(FeeConfig(), SlippageConfig())
    assert m.fee_rate == pytest.approx(0.001, abs=1e-15)
    assert (m.slippage.base_bps, m.slippage.impact_k, m.slippage.cap_bps) == (5.0, 0.1, 50.0)
    assert m.max_participation == 0.05


def test_slippage_fraction_is_base_plus_impact(model: FillModel) -> None:
    # 5 bps + 0.1 * 1 000 / 100 000 = 0.0005 + 0.001 = 0.0015 (15 bps)
    assert model.slippage_fraction(1_000.0, 100_000.0) == pytest.approx(0.0015, abs=1e-15)


def test_slippage_fraction_is_capped_at_50_bps(model: FillModel) -> None:
    # 0.0005 + 0.1 * 100 000 / 100 000 = 0.1005, capped at 0.0050
    assert model.slippage_fraction(100_000.0, 100_000.0) == pytest.approx(0.005, abs=1e-15)


@pytest.mark.parametrize("dollar_volume", [0.0, -5.0, math.nan, math.inf])
def test_slippage_fraction_without_usable_dollar_volume_is_the_cap(
    model: FillModel, dollar_volume: float
) -> None:
    assert model.slippage_fraction(1_000.0, dollar_volume) == pytest.approx(0.005, abs=1e-15)


def test_buy_fill_price_fee_and_slippage_cost(model: FillModel) -> None:
    # Dollar volume defaults to ref * volume = 100 * 1 000 = 100 000; notional 10 * 100 = 1 000.
    # s = 0.0015; price = 100 * 1.0015 = 100.15; fee = 10 * 100.15 * 0.001 = 1.0015;
    # slippage cost = 10 * 100 * 0.0015 = 1.5.
    r = model.fill(order("buy", 10), ref_price=100.0, bar_volume=1_000.0, meta=META)
    assert isinstance(r, FillResult)
    assert r.filled
    assert r.qty == 10.0
    assert r.price == pytest.approx(100.15, rel=1e-12)
    assert r.fee == pytest.approx(1.0015, rel=1e-12)
    assert r.slippage_cost == pytest.approx(1.5, rel=1e-12)
    assert (r.cancelled_qty, r.reason) == (0.0, "")


def test_sell_fill_price_is_below_the_reference(model: FillModel) -> None:
    # price = 100 * (1 - 0.0015) = 99.85; fee = 10 * 99.85 * 0.001 = 0.9985; cost 1.5
    r = model.fill(order("sell", 10), ref_price=100.0, bar_volume=1_000.0, meta=META)
    assert r.qty == 10.0
    assert r.price == pytest.approx(99.85, rel=1e-12)
    assert r.fee == pytest.approx(0.9985, rel=1e-12)
    assert r.slippage_cost == pytest.approx(1.5, rel=1e-12)


def test_explicit_dollar_volume_is_used_for_impact(model: FillModel) -> None:
    # Previous bar: 1 000 units at a close of 50 -> dollar volume 50 000 (not ref * volume).
    # s = 0.0005 + 0.1 * 1 000 / 50 000 = 0.0025; price = 100.25
    r = model.fill(
        order("buy", 10), ref_price=100.0, bar_volume=1_000.0, bar_dollar_volume=50_000.0, meta=META
    )
    assert r.price == pytest.approx(100.25, rel=1e-12)
    assert r.slippage_cost == pytest.approx(10 * 100 * 0.0025, rel=1e-12)


def test_partial_fill_caps_at_max_participation_and_cancels_the_rest(model: FillModel) -> None:
    # 5% of 1 000 = 50 units fill of 80; 30 are cancelled, never carried.
    # s = min(0.005, 0.0005 + 0.1 * 5 000 / 100 000 = 0.0055) = 0.005; price 100.5;
    # fee = 50 * 100.5 * 0.001 = 5.025
    r = model.fill(order("buy", 80), ref_price=100.0, bar_volume=1_000.0, meta=META)
    assert r.qty == 50.0
    assert r.cancelled_qty == pytest.approx(30.0, abs=1e-12)
    assert r.reason == PARTIAL_PARTICIPATION
    assert r.price == pytest.approx(100.5, rel=1e-12)
    assert r.fee == pytest.approx(5.025, rel=1e-12)


def test_order_at_exactly_the_cap_is_not_partial(model: FillModel) -> None:
    r = model.fill(order("buy", 50), ref_price=100.0, bar_volume=1_000.0, meta=META)
    assert (r.qty, r.cancelled_qty, r.reason) == (50.0, 0.0, "")


def test_quantity_rounds_down_to_the_lot(model: FillModel) -> None:
    # lot 0.001: 1.23456789 -> 1.234 (down, never up); the rounding remainder is cancelled.
    r = model.fill(order("buy", 1.23456789), ref_price=100.0, bar_volume=1e6, meta=META)
    assert r.qty == pytest.approx(1.234, abs=1e-12)
    assert r.qty <= 1.23456789
    assert r.cancelled_qty == pytest.approx(0.00056789, abs=1e-12)
    assert r.reason == ""


def test_capped_quantity_rounds_down_to_the_lot(model: FillModel) -> None:
    # 5% of 1 010 = 50.5 units; lot 1 -> 50.
    coarse = MarketMeta("X", min_notional=10.0, lot_step=1.0)
    r = model.fill(order("buy", 500), ref_price=100.0, bar_volume=1_010.0, meta=coarse)
    assert r.qty == 50.0
    assert r.cancelled_qty == pytest.approx(450.0, abs=1e-12)
    assert r.reason == PARTIAL_PARTICIPATION


def test_below_one_lot_fills_nothing(model: FillModel) -> None:
    r = model.fill(order("buy", 0.0004), ref_price=100.0, bar_volume=1e6, meta=META)
    assert not r.filled
    assert (r.qty, r.fee, r.slippage_cost) == (0.0, 0.0, 0.0)
    assert r.cancelled_qty == 0.0004
    assert r.reason == CANCEL_BELOW_LOT


def test_below_minimum_notional_fills_nothing(model: FillModel) -> None:
    # 0.05 * 100 = 5 < 10
    r = model.fill(order("buy", 0.05), ref_price=100.0, bar_volume=1e6, meta=META)
    assert not r.filled
    assert r.cancelled_qty == 0.05
    assert r.reason == CANCEL_BELOW_MIN_NOTIONAL


def test_minimum_notional_is_checked_after_the_participation_cap(model: FillModel) -> None:
    # 1 unit wanted, 5% of 1 unit of volume = 0.05 units = 5 notional < 10: nothing fills.
    r = model.fill(order("buy", 1.0), ref_price=100.0, bar_volume=1.0, meta=META)
    assert not r.filled
    assert r.reason == CANCEL_BELOW_MIN_NOTIONAL
    assert r.cancelled_qty == 1.0


@pytest.mark.parametrize(
    ("volume", "ref"),
    [(0.0, 100.0), (-1.0, 100.0), (math.nan, 100.0), (math.inf, 100.0), (1e6, 0.0), (1e6, -1.0)],
)
def test_no_usable_volume_or_price_fills_nothing(
    model: FillModel, volume: float, ref: float
) -> None:
    r = model.fill(order("buy", 1.0), ref_price=ref, bar_volume=volume, meta=META)
    assert not r.filled
    assert r.reason == CANCEL_NO_VOLUME
    assert r.cancelled_qty == 1.0
    assert r.price == ref


def test_full_exit_sells_the_exact_position_without_lot_rounding(model: FillModel) -> None:
    r = model.fill(
        order("sell", 1.2345678), ref_price=100.0, bar_volume=1e6, meta=META, full_exit=True
    )
    assert r.qty == 1.2345678
    assert r.cancelled_qty == 0.0


def test_full_exit_that_hits_the_cap_is_capped_and_lot_rounded(model: FillModel) -> None:
    # 5% of 20.01 = 1.0005 -> lot 0.001 -> 1.0 (the cap binds, so the exit is not exact).
    r = model.fill(
        order("sell", 1.2345678), ref_price=100.0, bar_volume=20.01, meta=META, full_exit=True
    )
    assert r.qty == pytest.approx(1.0, abs=1e-12)
    assert r.reason == PARTIAL_PARTICIPATION


def test_full_exit_flag_on_a_buy_still_rounds_to_the_lot(model: FillModel) -> None:
    r = model.fill(
        order("buy", 1.2345678), ref_price=100.0, bar_volume=1e6, meta=META, full_exit=True
    )
    assert r.qty == pytest.approx(1.234, abs=1e-12)


def test_fee_follows_the_configured_rate() -> None:
    # Equities: 2 bps half-spread. 10 @ 100.15 -> fee 10 * 100.15 * 0.0002 = 0.2003
    m = FillModel(FeeConfig(rate_bps=2), SlippageConfig())
    r = m.fill(order("buy", 10), ref_price=100.0, bar_volume=1_000.0, meta=META)
    assert m.fee_rate == pytest.approx(0.0002, abs=1e-15)
    assert r.fee == pytest.approx(0.2003, rel=1e-12)
