"""Portfolio accounting (spec section 9, "Portfolio accounting").

Cash, positions (quantity and average cost), realised PnL, equity, exposure and the equity curve,
plus the strict invariants of ``kestrel.backtest.portfolio``: the equity identity
``cash + sum(qty * close) == equity``, the cash reconciliation ``initial - buys + sells - fees``,
no negative quantity, no sell above the position, no negative cash.
"""

from __future__ import annotations

import math
from datetime import datetime

import numpy as np
import pandas as pd
import pytest

from kestrel.backtest import AccountingError, Portfolio, Trade
from kestrel.backtest.portfolio import (
    CURVE_COLUMNS,
    TRADE_COLUMNS,
    normalise_curve,
    normalise_trades,
)
from tests.unit.backtest.support import day

T0 = day(0).to_pydatetime()


def fill(
    p: Portfolio,
    side: str,
    qty: float,
    price: float,
    fee: float = 0.0,
    *,
    symbol: str = "X",
    ts: datetime = T0,
    slip: float = 0.0,
) -> Trade:
    return p.apply_fill(
        ts_signal=ts,
        ts_fill=ts,
        symbol=symbol,
        side=side,  # type: ignore[arg-type]
        qty=qty,
        price=price,
        fee=fee,
        slippage_cost=slip,
        reason="signal",
    )


def worked_book(strict: bool = True) -> Portfolio:
    """Buy 10 @ 100 (fee 1), buy 10 @ 110 (fee 1.1), sell 15 @ 120 (fee 1.8), sell 5 @ 90 (0.45)."""
    p = Portfolio(10_000.0, strict=strict)
    fill(p, "buy", 10, 100.0, 1.0, slip=0.5)
    fill(p, "buy", 10, 110.0, 1.1, slip=0.55)
    fill(p, "sell", 15, 120.0, 1.8, slip=0.9)
    fill(p, "sell", 5, 90.0, 0.45, slip=0.225)
    return p


def test_starts_with_all_cash() -> None:
    p = Portfolio(1_000.0)
    assert p.cash == 1_000.0
    assert p.positions == {}
    assert p.held() == []
    assert p.equity({}) == 1_000.0


def test_buys_average_the_cost_and_pay_notional_plus_fee() -> None:
    p = Portfolio(10_000.0, strict=True)
    fill(p, "buy", 10, 100.0, 1.0)
    fill(p, "buy", 10, 110.0, 1.1)
    pos = p.positions["X"]
    # (10 * 100 + 10 * 110) / 20 = 105; fees are not in the average cost.
    assert pos.qty == 20.0
    assert pos.avg_cost == pytest.approx(105.0, abs=1e-12)
    # 10 000 - 1 000 - 1 - 1 100 - 1.1 = 7 897.9
    assert p.cash == pytest.approx(7_897.9, abs=1e-9)
    assert p.gross_buys == pytest.approx(2_100.0, abs=1e-12)
    assert p.fees_paid == pytest.approx(2.1, abs=1e-12)


def test_sells_realise_pnl_against_average_cost() -> None:
    p = worked_book()
    # Sell 15 @ 120: 15 * (120 - 105) - 1.8 = 223.2; sell 5 @ 90: 5 * (90 - 105) - 0.45 = -75.45.
    assert [t.realised_pnl for t in p.trades] == pytest.approx([0.0, 0.0, 223.2, -75.45])
    assert p.realised_pnl == pytest.approx(147.75, abs=1e-9)
    # Flat: quantity and average cost back to zero.
    assert p.positions["X"].qty == 0.0
    assert p.positions["X"].avg_cost == 0.0
    assert p.held() == []
    # Cash: 7 897.9 + 1 800 - 1.8 + 450 - 0.45 = 10 145.65 = 10 000 + 150 (price PnL) - 4.35 fees
    assert p.cash == pytest.approx(10_145.65, abs=1e-9)
    assert p.gross_sells == pytest.approx(2_250.0, abs=1e-12)
    assert p.fees_paid == pytest.approx(4.35, abs=1e-12)
    assert p.slippage_paid == pytest.approx(2.175, abs=1e-12)
    p.verify()


def test_trade_log_has_the_spec_columns_in_order() -> None:
    log = worked_book().trade_log()
    assert tuple(log.columns) == TRADE_COLUMNS
    assert TRADE_COLUMNS[:9] == (
        "ts_signal",
        "ts_fill",
        "symbol",
        "side",
        "qty",
        "price",
        "fee",
        "slippage_cost",
        "reason",
    )
    assert list(log["side"]) == ["buy", "buy", "sell", "sell"]
    assert str(log["ts_fill"].dt.tz) == "UTC"
    assert log["qty"].dtype == np.float64


def test_round_trips_are_fifo_matches_of_the_trade_log() -> None:
    rt = worked_book().round_trips()
    # FIFO: 10 @ 100 -> 120, 5 @ 110 -> 120, 5 @ 110 -> 90 (three round trips from two sells).
    assert list(rt["qty"]) == [10.0, 5.0, 5.0]
    assert list(rt["entry_price"]) == [100.0, 110.0, 110.0]
    assert list(rt["exit_price"]) == [120.0, 120.0, 90.0]


def test_oversized_sell_is_clamped_to_the_position_when_not_strict() -> None:
    p = Portfolio(1_000.0)
    fill(p, "buy", 2, 100.0)
    t = fill(p, "sell", 5, 100.0)
    assert t.qty == 2.0
    assert p.positions["X"].qty == 0.0
    assert p.cash == pytest.approx(1_000.0, abs=1e-12)


def test_oversized_sell_raises_when_strict() -> None:
    p = Portfolio(1_000.0, strict=True)
    fill(p, "buy", 2, 100.0)
    with pytest.raises(AccountingError, match="exceeds the position"):
        fill(p, "sell", 2.5, 100.0)


@pytest.mark.parametrize(
    ("qty", "price", "fee"),
    [(0.0, 100.0, 0.0), (1.0, 0.0, 0.0), (1.0, 100.0, -0.1), (math.nan, 100.0, 0.0)],
)
def test_invalid_fill_raises_when_strict(qty: float, price: float, fee: float) -> None:
    with pytest.raises(AccountingError, match="invalid fill"):
        fill(Portfolio(1_000.0, strict=True), "buy", qty, price, fee)


def test_buy_beyond_the_cash_raises_when_strict() -> None:
    p = Portfolio(100.0, strict=True)
    with pytest.raises(AccountingError, match="below zero after buy"):
        fill(p, "buy", 2, 100.0)


def test_mark_values_the_book_at_the_close() -> None:
    p = Portfolio(10_000.0, strict=True)
    fill(p, "buy", 10, 100.0, 1.0)
    # cash 8 999; equity 8 999 + 10 * 105 = 10 049
    eq = p.mark(T0, {"X": 105.0})
    assert eq == pytest.approx(10_049.0, abs=1e-9)
    # A second mark lower: drawdown 10 049 -> 8 999 + 10 * 95 = 9 949, -0.995 %
    p.mark(day(1).to_pydatetime(), {"X": 95.0})
    curve = p.equity_curve()
    assert tuple(curve.columns) == CURVE_COLUMNS
    assert curve.index.name == "ts"
    assert str(curve.index.tz) == "UTC"
    assert list(curve["equity"]) == pytest.approx([10_049.0, 9_949.0])
    assert list(curve["cash"]) == pytest.approx([8_999.0, 8_999.0])
    assert list(curve["exposure"]) == pytest.approx([1_050.0 / 10_049.0, 950.0 / 9_949.0])
    assert list(curve["drawdown"]) == pytest.approx([0.0, 9_949.0 / 10_049.0 - 1.0])
    assert list(curve["n_positions"]) == [1, 1]
    assert curve["n_positions"].dtype == np.int64


def test_drawdown_peak_starts_at_initial_cash() -> None:
    p = Portfolio(10_000.0)
    fill(p, "buy", 10, 100.0, 100.0)  # a 100 fee: equity 9 900 at the buy price
    p.mark(T0, {"X": 100.0})
    assert p.equity_curve()["drawdown"].iloc[0] == pytest.approx(-0.01, abs=1e-12)


def test_views_and_quantities_of_open_positions() -> None:
    p = Portfolio(10_000.0)
    fill(p, "buy", 2, 100.0, symbol="B")
    fill(p, "buy", 3, 50.0, symbol="A")
    fill(p, "buy", 1, 10.0, symbol="C")
    fill(p, "sell", 1, 10.0, symbol="C")
    assert p.held() == ["A", "B"]
    assert p.qtys() == {"A": 3.0, "B": 2.0}
    views = p.views({"A": 60.0})
    assert list(views) == ["A", "B"]
    assert views["A"].market_value == 180.0
    assert views["B"].market_value == 200.0  # no price: valued at average cost
    assert views["B"].avg_cost == 100.0
    assert p.market_value({"A": 60.0}) == 380.0


def test_mark_without_a_price_uses_average_cost_when_not_strict() -> None:
    p = Portfolio(1_000.0)
    fill(p, "buy", 2, 100.0)
    assert p.mark(T0, {}) == pytest.approx(1_000.0, abs=1e-12)


def test_mark_without_a_price_raises_when_strict() -> None:
    p = Portfolio(1_000.0, strict=True)
    fill(p, "buy", 2, 100.0)
    with pytest.raises(AccountingError, match="no price to mark"):
        p.mark(T0, {})


def test_negative_quantity_is_caught_at_the_mark() -> None:
    p = Portfolio(1_000.0, strict=True)
    fill(p, "buy", 2, 100.0)
    p.positions["X"].qty = -1.0
    with pytest.raises(AccountingError, match="negative quantity"):
        p.mark(T0, {"X": 100.0})


def test_negative_cash_is_caught_at_the_mark() -> None:
    p = Portfolio(1_000.0, strict=True)
    p.cash = -1.0
    with pytest.raises(AccountingError, match="below zero at"):
        p.mark(T0, {})


def test_tampered_cash_breaks_the_cash_reconciliation() -> None:
    p = Portfolio(1_000.0, strict=True)
    fill(p, "buy", 1, 100.0, 0.1)
    p.mark(T0, {"X": 101.0})
    p.cash += 5.0
    with pytest.raises(AccountingError, match=r"initial - buys \+ sells - fees"):
        p.mark(T0, {"X": 101.0})


@pytest.mark.parametrize("close", [math.nan, math.inf])
def test_non_finite_close_is_reported_as_a_non_finite_position_value(close: float) -> None:
    p = Portfolio(1_000.0, strict=True)
    fill(p, "buy", 1, 100.0)
    with pytest.raises(AccountingError, match="non-finite position value"):
        p.mark(T0, {"X": close})


def test_corrupted_cash_breaks_the_equity_identity() -> None:
    p = Portfolio(1_000.0, strict=True)
    fill(p, "buy", 1, 100.0)
    p.cash = math.inf
    with pytest.raises(AccountingError, match="equity identity broken"):
        p.mark(T0, {"X": 100.0})


def test_verify_compares_totals_with_the_trade_log() -> None:
    p = worked_book()
    p.verify()
    p.fees_paid += 1.0
    with pytest.raises(AccountingError, match="fees_paid"):
        p.verify()
    p.fees_paid -= 1.0
    p.slippage_paid += 1.0
    with pytest.raises(AccountingError, match="slippage_paid"):
        p.verify()


def test_zero_equity_book_has_no_drawdown_or_exposure() -> None:
    p = Portfolio(0.0)
    p.mark(T0, {})
    row = p.equity_curve().iloc[0]
    assert (row["equity"], row["drawdown"], row["exposure"]) == (0.0, 0.0, 0.0)


def test_empty_frames_keep_canonical_columns_and_dtypes() -> None:
    p = Portfolio(1.0)
    curve, log = p.equity_curve(), p.trade_log()
    assert curve.empty and tuple(curve.columns) == CURVE_COLUMNS
    assert str(curve.index.tz) == "UTC"
    assert log.empty and tuple(log.columns) == TRADE_COLUMNS
    assert p.round_trips().empty


def test_normalisers_fill_missing_columns_and_coerce_dtypes() -> None:
    curve = normalise_curve(
        pd.DataFrame({"equity": [1, 2]}, index=pd.to_datetime(["2024-01-01", "2024-01-02"]))
    )
    assert tuple(curve.columns) == CURVE_COLUMNS
    assert curve["equity"].dtype == np.float64
    assert list(curve["n_positions"]) == [0, 0]
    assert str(curve.index.tz) == "UTC"
    trades = normalise_trades(
        pd.DataFrame({"ts_fill": ["2024-01-01T00:00:00+00:00"], "qty": [1], "side": ["buy"]})
    )
    assert tuple(trades.columns) == TRADE_COLUMNS
    assert trades["qty"].dtype == np.float64
    assert str(trades["ts_fill"].dt.tz) == "UTC"
