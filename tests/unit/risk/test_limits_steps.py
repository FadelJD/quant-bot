"""Each step of the limits pipeline on its own (``kestrel.risk.limits``), with hand numbers.

The order of the steps and the whole pipeline are in ``test_apply_limits.py``; the no-trade
band (step 5) is in ``test_no_trade_band.py``.
"""

from __future__ import annotations

import pytest

from kestrel.risk.limits import (
    cap_order_count,
    cap_per_symbol,
    clamp_negatives,
    current_weights,
    delta_orders,
    drop_below_min_notional,
    round_lots,
    scale_gross,
)
from kestrel.types import MarketMeta, OrderIntent
from tests.unit.risk.books import EQUITY, by_symbol

NAN, INF = float("nan"), float("inf")


# --------------------------------------------------------------------------- current weights


def test_current_weights_value_long_positions_at_their_price() -> None:
    weights = current_weights(
        {"A": 250.0, "B": 0.0, "C": -3.0, "D": 10.0, "E": 10.0, "F": 10.0},
        {"A": 100.0, "B": 100.0, "C": 100.0, "D": NAN, "E": 0.0},
        EQUITY,
    )
    # B is flat, C is not long, D has a NaN price, E a zero price and F none at all.
    assert weights == {"A": 0.25}


@pytest.mark.parametrize("equity", [0.0, -1.0, NAN])
def test_current_weights_are_empty_without_positive_equity(equity: float) -> None:
    assert current_weights({"A": 1.0}, {"A": 100.0}, equity) == {}


# --------------------------------------------------------------------------- step 1


def test_clamp_negatives_drops_shorts_and_counts_them() -> None:
    kept, clamped = clamp_negatives({"B": -0.2, "A": 0.3, "C": -INF, "D": 0.0})
    assert kept == {"A": 0.3}
    assert clamped == ["B", "C"]


def test_clamp_negatives_leaves_out_non_finite_and_zero_weights_without_counting() -> None:
    kept, clamped = clamp_negatives({"A": NAN, "B": INF, "C": 0.0, "D": -0.0, "E": 0.1})
    assert kept == {"E": 0.1}
    assert clamped == []


# --------------------------------------------------------------------------- steps 3 and 4


def test_cap_per_symbol_clamps_only_weights_above_the_cap() -> None:
    capped, changed = cap_per_symbol({"A": 0.4, "B": 0.25, "C": 0.1}, 0.25)
    assert capped == {"A": 0.25, "B": 0.25, "C": 0.1}
    assert changed == ["A"]


def test_scale_gross_scales_every_weight_or_none() -> None:
    scaled, changed = scale_gross({"A": 0.6, "B": 0.3, "C": 0.3}, 0.9)
    assert scaled == pytest.approx({"A": 0.45, "B": 0.225, "C": 0.225})
    assert changed == ["A", "B", "C"]
    assert scale_gross({"A": 0.5, "B": 0.4}, 0.9) == ({"A": 0.5, "B": 0.4}, [])


# --------------------------------------------------------------------------- step 6


def _delta(
    weights: dict[str, float],
    positions: dict[str, float],
    prices: dict[str, float],
    *,
    held: tuple[str, ...] = (),
    reason: str = "signal",
) -> tuple[list[OrderIntent], frozenset[str]]:
    return delta_orders(
        weights, held=held, equity=EQUITY, positions=positions, prices=prices, reason=reason
    )


def test_delta_orders_entries_exits_and_adjustments() -> None:
    prices = dict.fromkeys("ABCD", 100.0)
    orders, exits = _delta(
        {"A": 0.25, "B": 0.10, "C": 0.30},
        {"B": 200.0, "C": 100.0, "D": 50.0},
        prices,
    )
    assert by_symbol(orders) == {
        "A": ("buy", 250.0, "signal"),  # entry: 0.25 * 100 000 / 100
        "B": ("sell", 100.0, "rebalance"),  # 200 -> 100 units
        "C": ("buy", 200.0, "rebalance"),  # 100 -> 300 units
        "D": ("sell", 50.0, "signal"),  # no target: full exit
    }
    assert exits == frozenset({"D"})
    assert all(o.est_price == 100.0 for o in orders)


def test_delta_orders_zero_target_is_a_full_exit_and_never_oversells() -> None:
    orders, exits = _delta({"A": 0.0}, {"A": 12.345}, {"A": 100.0})
    assert by_symbol(orders) == {"A": ("sell", 12.345, "signal")}
    assert exits == frozenset({"A"})


def test_delta_orders_skips_held_unpriced_flat_and_on_target_symbols() -> None:
    orders, exits = _delta(
        {"A": 0.25, "B": 0.25, "C": 0.25, "D": 0.0},
        {"A": 100.0, "B": 250.0, "E": 10.0},
        {"A": 100.0, "B": 100.0, "D": 100.0},
        held=("A",),
    )
    # A is held by the band; B is exactly on target; C and E have no price; D has nothing to sell.
    assert orders == []
    assert exits == frozenset()


def test_delta_orders_keeps_a_label_other_than_signal() -> None:
    orders, _ = _delta({"A": 0.1}, {"A": 200.0}, {"A": 100.0}, reason="risk_exit")
    assert by_symbol(orders) == {"A": ("sell", 100.0, "risk_exit")}


def test_delta_orders_refuses_an_unknown_reason() -> None:
    with pytest.raises(ValueError, match="unknown order reason 'bogus'"):
        _delta({"A": 0.1}, {}, {"A": 100.0}, reason="bogus")


# --------------------------------------------------------------------------- step 7

LOT = MarketMeta("A", min_notional=0.0, lot_step=0.01)


def test_round_lots_buys_round_down() -> None:
    orders, dropped = round_lots(
        [OrderIntent("A", "buy", 1.239, 100.0)], meta={"A": LOT}, positions={}
    )
    assert [(o.qty, o.reason) for o in orders] == [(pytest.approx(1.23), "signal")]
    assert dropped == []


def test_round_lots_partial_sells_round_up_within_the_held_quantity() -> None:
    sell = OrderIntent("A", "sell", 1.231, 100.0, "rebalance")
    orders, _ = round_lots([sell], meta={"A": LOT}, positions={"A": 5.0})
    assert [(o.qty, o.reason) for o in orders] == [(pytest.approx(1.24), "rebalance")]


def test_round_lots_a_sell_that_rounds_up_to_the_whole_position_becomes_an_exit() -> None:
    sell = OrderIntent("A", "sell", 1.995, 100.0, "rebalance")
    orders, _ = round_lots([sell], meta={"A": LOT}, positions={"A": 1.999})
    assert [(o.qty, o.reason) for o in orders] == [(1.999, "signal")]


def test_round_lots_full_exits_keep_the_exact_quantity() -> None:
    exit_ = OrderIntent("A", "sell", 1.23456789, 100.0)
    orders, _ = round_lots(
        [exit_], meta={"A": LOT}, positions={"A": 1.23456789}, exits=frozenset({"A"})
    )
    assert orders == [exit_]


def test_round_lots_drops_a_buy_smaller_than_one_lot() -> None:
    orders, dropped = round_lots(
        [OrderIntent("A", "buy", 0.009, 100.0)], meta={"A": LOT}, positions={}
    )
    assert (orders, dropped) == ([], ["A"])


def test_round_lots_without_a_lot_step_keeps_quantities_and_defaults_missing_meta() -> None:
    no_lot = MarketMeta("A", lot_step=0.0)
    buy, sell = OrderIntent("A", "buy", 1.2345, 100.0), OrderIntent("B", "sell", 0.3, 100.0)
    orders, _ = round_lots([buy], meta={"A": no_lot}, positions={})
    assert orders == [buy]
    orders, _ = round_lots(
        [OrderIntent("A", "sell", 0.3, 100.0)], meta={"A": no_lot}, positions={"A": 1.0}
    )
    assert [o.qty for o in orders] == [0.3]
    # B has no meta: the default lot step 1e-6 applies (0.3 is on that grid).
    orders, _ = round_lots([sell], meta={}, positions={"B": 1.0})
    assert [o.qty for o in orders] == [pytest.approx(0.3)]


# --------------------------------------------------------------------------- step 8


def test_drop_below_min_notional_keeps_orders_at_or_above_the_minimum() -> None:
    meta = {"A": MarketMeta("A", min_notional=10.0), "B": MarketMeta("B", min_notional=10.0)}
    at_min = OrderIntent("A", "buy", 0.1, 100.0)  # exactly 10.0
    below = OrderIntent("B", "buy", 0.099, 100.0)  # 9.9
    kept, dropped = drop_below_min_notional([at_min, below], meta=meta)
    assert (kept, dropped) == ([at_min], ["B"])
    # Missing meta: the default minimum notional (10.0) applies.
    kept, dropped = drop_below_min_notional([OrderIntent("C", "sell", 0.05, 100.0)], meta={})
    assert (kept, dropped) == ([], ["C"])


# --------------------------------------------------------------------------- step 9


def test_cap_order_count_drops_the_smallest_buys_first() -> None:
    big_buy = OrderIntent("A", "buy", 10.0, 100.0)
    small_buy = OrderIntent("B", "buy", 1.0, 100.0)
    sell = OrderIntent("C", "sell", 2.0, 100.0)
    small_sell = OrderIntent("D", "sell", 1.0, 100.0)
    orders = [small_buy, big_buy, small_sell, sell]
    kept, dropped = cap_order_count(orders, 3)
    assert ([o.symbol for o in kept], dropped) == (["A", "C", "D"], ["B"])
    # Sells are kept before any buy: a dropped buy can only lower exposure.
    kept, dropped = cap_order_count(orders, 2)
    assert ([o.symbol for o in kept], dropped) == (["C", "D"], ["A", "B"])
    kept, dropped = cap_order_count(orders, 1)
    assert ([o.symbol for o in kept], dropped) == (["C"], ["A", "B", "D"])


@pytest.mark.parametrize("cap", [0, -1])
def test_cap_order_count_of_zero_or_less_keeps_nothing(cap: int) -> None:
    kept, dropped = cap_order_count([OrderIntent("A", "buy", 1.0, 100.0)], cap)
    assert (kept, dropped) == ([], ["A"])


def test_cap_order_count_returns_largest_notional_first_then_by_symbol() -> None:
    orders = [
        OrderIntent("B", "buy", 1.0, 100.0),
        OrderIntent("A", "buy", 1.0, 100.0),
        OrderIntent("C", "sell", 0.5, 100.0),
        OrderIntent("D", "buy", 3.0, 100.0),
    ]
    kept, dropped = cap_order_count(orders, 20)
    assert [o.symbol for o in kept] == ["D", "A", "B", "C"]
    assert dropped == []
