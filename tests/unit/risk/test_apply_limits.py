"""The whole limits pipeline (``apply_limits``): its order, the hard limits and the report.

Spec section 11, hard limits: max weight per symbol 25% (clamp), max gross exposure 100% (scale
pro rata), max orders per bar 20 (drop the smallest), order notional below the exchange minimum
(drop and log). Every limit is enforced before an order exists.
"""

from __future__ import annotations

import json
import re

import pytest

import kestrel.risk
from kestrel.config import RiskConfig
from kestrel.risk import PIPELINE_STEPS, LimitReport, apply_limits
from kestrel.risk.limits import NO_PRICE, clamp_weights, weights_to_orders
from kestrel.types import MarketMeta
from tests.unit.risk.books import EQUITY, META, book, by_symbol, post_weights

NAN = float("nan")


def test_pipeline_order_is_documented_named_and_run_in_that_order() -> None:
    documented = re.findall(r"^\s*\d+\.\s+``(\w+)``", kestrel.risk.__doc__ or "", re.MULTILINE)
    assert tuple(documented) == PIPELINE_STEPS
    assert PIPELINE_STEPS == (
        "clamp_negatives",
        "size",
        "cap_per_symbol",
        "scale_gross",
        "no_trade_band",
        "delta_orders",
        "lot_rounding",
        "min_notional",
        "max_orders_per_bar",
    )
    positions, prices, meta = book({"A": 0.2, "B": 0.1, "C": 0.0})
    _, report = apply_limits(
        {"A": 0.3, "C": 0.2},
        equity=EQUITY,
        positions=positions,
        prices=prices,
        meta=meta,
        cfg=RiskConfig(),
    )
    assert tuple(report.steps) == PIPELINE_STEPS


def test_cap_and_gross_worked_example() -> None:
    # Targets 0.6, 0.3, 0.3 and a short. Clamp D; the gross 1.2 is scaled to 1.0 (0.5, 0.25,
    # 0.25); A is capped at 0.25. On an empty book at 100: 250 units each.
    positions, prices, meta = book(dict.fromkeys("ABCD", 0.0))
    orders, report = apply_limits(
        {"A": 0.6, "B": 0.3, "C": 0.3, "D": -0.2},
        equity=EQUITY,
        positions=positions,
        prices=prices,
        meta=meta,
        cfg=RiskConfig(),
    )
    assert by_symbol(orders) == {
        "A": ("buy", 250.0, "signal"),
        "B": ("buy", 250.0, "signal"),
        "C": ("buy", 250.0, "signal"),
    }
    assert (report.clamped_shorts, report.clamped_weights, report.scaled_gross) == (1, 1, True)
    rows = {r["symbol"]: r for r in report.rows}
    assert rows["A"] == {
        "symbol": "A",
        "raw": 0.6,
        "sized": 0.5,
        "current": 0.0,
        "final": 0.25,
        "rules": ["size", "cap_per_symbol"],
    }
    assert rows["D"]["rules"] == ["clamp_negatives"]
    assert (rows["D"]["raw"], rows["D"]["sized"], rows["D"]["final"]) == (-0.2, 0.0, 0.0)


def test_gross_is_scaled_pro_rata_to_the_limit() -> None:
    positions, prices, meta = book(dict.fromkeys("ABCDE", 0.0))
    orders, report = apply_limits(
        dict.fromkeys("ABCDE", 0.3),
        equity=EQUITY,
        positions=positions,
        prices=prices,
        meta=meta,
        cfg=RiskConfig(max_gross_exposure=0.8),
    )
    after = post_weights(orders, positions, prices, EQUITY)
    assert after == pytest.approx(dict.fromkeys("ABCDE", 0.16))
    assert report.scaled_gross


def test_max_orders_per_bar_drops_the_smallest() -> None:
    weights = {f"S{i:02d}": 0.01 + i * 0.001 for i in range(25)}  # 0.010 ... 0.034
    positions, prices, meta = book(dict.fromkeys(weights, 0.0))
    orders, report = apply_limits(
        weights, equity=EQUITY, positions=positions, prices=prices, meta=meta, cfg=RiskConfig()
    )
    assert len(orders) == 20
    assert report.dropped_excess == 5
    assert sorted(o.symbol for o in orders) == [f"S{i:02d}" for i in range(5, 25)]
    assert [o.notional for o in orders] == sorted((o.notional for o in orders), reverse=True)
    for s in ("S00", "S04"):
        assert report.row(s)["rules"] == ["max_orders_per_bar"]  # type: ignore[index]


def test_an_order_below_the_minimum_notional_is_dropped_and_counted() -> None:
    meta = {"A": MarketMeta("A", min_notional=100.0, lot_step=1e-6)}
    orders, report = apply_limits(
        {"A": 0.0005},  # 50.0 of 100 000
        equity=EQUITY,
        positions={},
        prices={"A": 100.0},
        meta=meta,
        cfg=RiskConfig(),
    )
    assert orders == []
    assert (report.dropped_small, report.dust_left) == (1, 0)
    assert report.row("A")["rules"] == ["min_notional"]  # type: ignore[index]


def test_dust_below_the_minimum_notional_is_left_in_place_and_reported() -> None:
    # A position worth 5.0 cannot be sold where the minimum is 10.0: no venue takes the order.
    orders, report = apply_limits(
        {},
        equity=EQUITY,
        positions={"A": 0.05},
        prices={"A": 100.0},
        meta={"A": META},
        cfg=RiskConfig(),
    )
    assert orders == []
    assert (report.dust_left, report.dropped_small) == (1, 0)
    assert "dust below the minimum notional left in place: A" in report.notes


def test_unsellable_dust_never_lets_buys_breach_the_gross_limit() -> None:
    """A sell the venue will not take leaves its position in place; buys must still fit the gross.

    Found by ``tests/property/test_risk_properties.py::test_no_post_risk_order_breaches_any_limit``.
    D (0.6 of equity, worth 600) is dropped by the strategy but cannot be sold below the 1 000
    minimum; buying A and B to 0.5 each would leave a gross of 1.6 against a 1.0 limit, so the
    buys are scaled down pro rata to 0.2 each.
    """
    meta = {
        "A": MarketMeta("A", min_notional=1.0),
        "B": MarketMeta("B", min_notional=1.0),
        "D": MarketMeta("D", min_notional=1_000.0),
    }
    equity = 1_000.0
    positions = {"D": 6.0}
    prices = {"A": 10.0, "B": 10.0, "D": 100.0}
    orders, report = apply_limits(
        {"A": 0.5, "B": 0.5},
        equity=equity,
        positions=positions,
        prices=prices,
        meta=meta,
        cfg=RiskConfig(max_weight_per_symbol=1.0),
    )
    after = post_weights(orders, positions, prices, equity)
    assert sum(after.values()) <= 1.0 + 1e-9
    assert after == pytest.approx({"A": 0.2, "B": 0.2, "D": 0.6})
    assert report.dust_left == 1
    assert report.scaled_gross
    assert "buys scaled down to keep the gross within the limit: A, B" in report.notes
    assert report.row("A")["rules"] == ["min_notional"]  # type: ignore[index]


def test_a_dropped_partial_sell_never_lets_buys_breach_the_gross_limit() -> None:
    # Band off. A trims 0.6 -> 0.5995 (a 0.5 sell, below the 10.0 minimum, dropped); B enters
    # at 0.4005. Filled as asked that is a gross of 1.0005: B's buy is cut by the 0.0005.
    equity = 1_000.0
    positions, prices = {"A": 6.0}, {"A": 100.0, "B": 100.0}
    orders, _ = apply_limits(
        {"A": 0.5995, "B": 0.4005},
        equity=equity,
        positions=positions,
        prices=prices,
        meta={"A": META, "B": META},
        cfg=RiskConfig(max_weight_per_symbol=1.0, rebalance_band=0.0),
    )
    after = post_weights(orders, positions, prices, equity)
    assert [(o.symbol, o.side) for o in orders] == [("B", "buy")]
    assert sum(after.values()) == pytest.approx(1.0)
    assert sum(after.values()) <= 1.0 + 1e-9


def test_buys_too_small_after_the_gross_cut_are_dropped() -> None:
    # Dust D is worth 0.995 of equity: only 0.005 (5.0) is left for A, below the 10.0 minimum
    # notional, so nothing is bought at all.
    equity = 1_000.0
    orders, report = apply_limits(
        {"A": 0.25},
        equity=equity,
        positions={"D": 9.95},
        prices={"A": 100.0, "D": 100.0},
        meta={"A": META, "D": MarketMeta("D", min_notional=1_000.0)},
        cfg=RiskConfig(),
    )
    assert orders == []
    assert report.dust_left == 1
    assert "buys scaled down to keep the gross within the limit: A" in report.notes


def test_a_symbol_without_a_usable_price_is_not_traded_and_is_reported() -> None:
    orders, report = apply_limits(
        {"A": 0.2, "B": 0.2},
        equity=EQUITY,
        positions={"C": 5.0, "D": 0.0},
        prices={"A": 100.0, "B": NAN, "C": 0.0},
        meta={},
        cfg=RiskConfig(),
    )
    assert [o.symbol for o in orders] == ["A"]
    assert report.row("B")["rules"] == [NO_PRICE]  # type: ignore[index]
    assert report.row("C")["rules"] == [NO_PRICE]  # type: ignore[index]
    assert report.row("D") is None
    assert "no usable price, not traded: B, C" in report.notes


def test_without_positive_equity_nothing_is_bought_and_every_position_exits() -> None:
    for equity in (0.0, -500.0):
        orders, report = apply_limits(
            {"A": 0.25, "B": 0.25},
            equity=equity,
            positions={"B": 3.0},
            prices={"A": 100.0, "B": 100.0},
            meta={"A": META, "B": META},
            cfg=RiskConfig(),
        )
        assert by_symbol(orders) == {"B": ("sell", 3.0, "signal")}
        assert report.row("B")["final"] == 0.0  # type: ignore[index]


def test_report_rows_explain_and_json() -> None:
    positions, prices, meta = book({"A": 0.0, "C": 0.11, "D": 0.05})
    prices["B"] = 100.0
    orders, report = apply_limits(
        {"A": 0.6, "B": -0.2, "C": 0.1},
        equity=EQUITY,
        positions=positions,
        prices=prices,
        meta=meta,
        cfg=RiskConfig(),
    )
    rows = {r["symbol"]: r for r in report.rows}
    assert list(rows) == ["A", "B", "C", "D"]
    assert rows["A"]["final"] == pytest.approx(0.25)
    assert rows["C"]["rules"] == ["no_trade_band"]
    assert rows["C"]["final"] == rows["C"]["current"] == pytest.approx(0.11)
    assert (rows["D"]["raw"], rows["D"]["current"], rows["D"]["final"]) == (0.0, 0.05, 0.0)
    assert rows["D"]["rules"] == []
    assert {o.symbol for o in orders} == {"A", "D"}
    assert report.row("Z") is None
    lines = report.explain().splitlines()
    assert lines[0] == ("A: raw 0.6000 sized 0.6000 current 0.0000 final 0.2500 (cap_per_symbol)")
    assert lines[3] == "D: raw 0.0000 sized 0.0000 current 0.0500 final 0.0000"
    json.dumps(report.__dict__, allow_nan=False)  # every field is a plain JSON type


def test_the_halted_report_explains_itself() -> None:
    report = LimitReport()
    report.notes.append("halted: manual")
    assert report.explain() == "halted: manual"
    assert (report.steps, report.rows) == ([], [])


def test_apply_limits_is_pure() -> None:
    positions, prices, meta = book({"A": 0.3, "B": 0.1, "C": 0.0})
    args = {"equity": EQUITY, "positions": positions, "prices": prices, "meta": meta}
    first = apply_limits({"A": 0.2, "C": 0.4}, cfg=RiskConfig(), **args)  # type: ignore[arg-type]
    second = apply_limits({"A": 0.2, "C": 0.4}, cfg=RiskConfig(), **args)  # type: ignore[arg-type]
    assert first == second
    assert positions == book({"A": 0.3, "B": 0.1, "C": 0.0})[0]  # inputs untouched


# --------------------------------------------------------------------------- older entry points


def test_clamp_weights_runs_steps_1_3_and_4_and_accumulates_the_report() -> None:
    report = LimitReport(clamped_shorts=1)
    weights = clamp_weights({"A": 0.6, "B": 0.6, "C": -0.1}, RiskConfig(), report)
    assert weights == {"A": 0.25, "B": 0.25}
    assert (report.clamped_shorts, report.clamped_weights, report.scaled_gross) == (2, 2, False)
    weights = clamp_weights({"A": 0.4, "B": 0.4}, RiskConfig(max_gross_exposure=0.4), report)
    assert weights == {"A": 0.2, "B": 0.2}
    assert report.scaled_gross


def test_weights_to_orders_runs_steps_6_to_9_without_the_band() -> None:
    positions, prices, meta = book({"A": 0.24, "B": 0.0, "C": 0.1, "D": 0.0})
    meta["D"] = MarketMeta("D", min_notional=1e9)
    report = LimitReport()
    orders = weights_to_orders(
        {"A": 0.25, "B": 0.005, "D": 0.1},
        equity=EQUITY,
        positions=positions,
        prices=prices,
        meta=meta,
        cfg=RiskConfig(max_orders_per_bar=2),
        report=report,
    )
    # A's 0.01 top-up (1 000) trades: no band here. C exits. B's entry (500) is the smallest
    # buy and is dropped by the order cap; D's is below its minimum notional.
    assert by_symbol(orders) == {
        "A": ("buy", pytest.approx(10.0), "rebalance"),
        "C": ("sell", pytest.approx(100.0), "signal"),
    }
    assert (report.dropped_small, report.dropped_excess) == (1, 1)
