"""Order execution inside the event loop (spec section 9, "Event loop" and "Fill, fee, and slippage
models"): next-open fills, the participation cap, lot and minimum-notional rounding, the short
clamp, sells before buys, the cash cap, halts, the ``this_close`` diagnostic, and an event for
every order that does not fill.
"""

from __future__ import annotations

import math
from datetime import datetime
from typing import Any

import pandas as pd
import pytest
import structlog.testing

from kestrel.backtest import Backtester
from kestrel.backtest.engine import THIS_CLOSE_BANNER
from kestrel.errors import ConfigError
from kestrel.risk.engine import RiskEngine
from kestrel.types import MarketMeta, OrderIntent
from tests.unit.backtest.support import (
    Scripted,
    assert_equity_identity,
    bt_config,
    day,
    events_of,
    flat_frame,
    hold_or,
    schedule,
    series_frame,
)

A, B, C = "AAA/USDT", "BBB/USDT", "CCC/USDT"
CASH0 = 100_000.0


class ScriptedRisk(RiskEngine):
    """A real risk engine whose orders are scripted per bar (by the ts of the latest mark)."""

    def __init__(self, cfg: Any, orders: dict[pd.Timestamp, list[OrderIntent]]) -> None:
        super().__init__(cfg.risk, initial_equity=cfg.backtest.initial_cash)
        self.orders = orders
        self._ts: datetime | None = None

    def on_equity(self, ts: datetime, equity: float) -> Any:
        self._ts = ts
        return super().on_equity(ts, equity)

    def targets_to_orders(self, targets: Any, **kwargs: Any) -> Any:
        _, report = super().targets_to_orders({}, **kwargs)
        return list(self.orders.get(pd.Timestamp(self._ts), [])), report


def buy(sym: str, qty: float, price: float = 100.0) -> OrderIntent:
    return OrderIntent(sym, "buy", qty, price)


def sell(sym: str, qty: float, price: float = 100.0) -> OrderIntent:
    return OrderIntent(sym, "sell", qty, price)


# --------------------------------------------------------------------------- next open


def test_fill_is_at_the_next_bars_open_not_this_close() -> None:
    # Bar k: open 100 + k, close 100.5 + k. Decide at bar 3 (close 103.5), fill at bar 4's open 104.
    n = 8
    frame = series_frame([100.5 + k for k in range(n)], opens=[100.0 + k for k in range(n)])
    strat = Scripted(hold_or({3: {A: 0.5}}))
    res = Backtester(bt_config(risk={"rebalance_band": 0.05}), strat, {A: frame}).run()
    t = res.trades.iloc[0]
    assert (t["ts_signal"], t["ts_fill"]) == (day(3), day(4))
    # Risk sizes at the decision close: 0.5 * 100 000 / 103.5, rounded down to the 1e-5 lot.
    assert t["qty"] == pytest.approx(math.floor(50_000 / 103.5 / 1e-5) * 1e-5, abs=1e-9)
    # Fill: 104 * (1 + 0.0005 + 0.1 * qty * 104 / (103.5 * 1e9)), the previous bar's dollar volume.
    s = 0.0005 + 0.1 * t["qty"] * 104 / (103.5 * 1e9)
    assert t["price"] == pytest.approx(104 * (1 + s), rel=1e-12)
    assert t["fee"] == pytest.approx(t["qty"] * t["price"] * 0.001, rel=1e-12)
    assert t["slippage_cost"] == pytest.approx(t["qty"] * 104 * s, rel=1e-12)
    assert len(res.trades) == 1
    assert assert_equity_identity(res.equity_curve, res.trades, {A: frame}, CASH0) == n


def test_equities_charge_the_2_bps_half_spread() -> None:
    frame = flat_frame(6, symbol="AAPL")
    cfg = bt_config(market="equities", universe="fixtures_equities_10")
    res = Backtester(cfg, Scripted(hold_or({1: {"AAPL": 0.5}})), {"AAPL": frame}).run()
    t = res.trades.iloc[0]
    assert cfg.backtest.fees.rate_bps == 2.0
    assert t["fee"] == pytest.approx(t["qty"] * t["price"] * 0.0002, rel=1e-12)


# --------------------------------------------------------------------------- participation (D19)


def _thin_decision_bar(basis: str) -> tuple[pd.DataFrame, Any]:
    n = 30
    volumes = [1e6] * n
    volumes[20] = 100.0  # decision bar: thin, fully known at the next open
    volumes[21] = 1e9  # fill bar: huge, unknown at its own open
    frame = series_frame([100.0] * n, volumes=volumes)
    cfg = bt_config(backtest={"participation_basis": basis}, risk={"rebalance_band": 0.02})
    res = Backtester(cfg, Scripted(hold_or({20: {A: 0.5}})), {A: frame}).run()
    return frame, res


def test_partial_fill_caps_at_5_percent_of_the_previous_bar_and_cancels_the_rest() -> None:
    frame, res = _thin_decision_bar("prev_bar")
    buys = res.trades[res.trades["side"] == "buy"]
    assert len(buys) == 1  # the cancelled remainder is never carried to a later bar
    t = buys.iloc[0]
    assert t["ts_fill"] == day(21)
    # Wanted 0.5 * 100 000 / 100 = 500; cap 5% of 100 = 5. Slippage 0.0005 + 0.1 * 500 / 10 000
    # = 0.0055, capped at 0.005: price 100.5, fee 5 * 100.5 * 0.001 = 0.5025.
    assert t["qty"] == pytest.approx(5.0, abs=1e-9)
    assert t["price"] == pytest.approx(100.5, rel=1e-12)
    assert t["fee"] == pytest.approx(0.5025, rel=1e-12)
    (partial,) = events_of(res.events, "partial_fill")
    assert partial["ts"] == day(21).isoformat()
    assert (partial["symbol"], partial["side"], partial["reason"]) == (
        A,
        "buy",
        "participation_cap",
    )
    assert partial["requested_qty"] == pytest.approx(500.0, abs=1e-6)
    assert partial["filled_qty"] == pytest.approx(5.0, abs=1e-9)
    assert partial["cancelled_qty"] == pytest.approx(495.0, abs=1e-6)
    assert assert_equity_identity(res.equity_curve, res.trades, {A: frame}, CASH0) == 30


def test_d19_fill_uses_previous_bar_volume() -> None:
    # The fill bar's own volume (1e9) is unknown at its open; the previous bar's (100) is used.
    assert bt_config().backtest.participation_basis == "prev_bar"
    _, prev = _thin_decision_bar("prev_bar")
    _, same = _thin_decision_bar("fill_bar")
    assert prev.trades.iloc[0]["qty"] == pytest.approx(5.0, abs=1e-9)
    # fill_bar (the old, mildly look-ahead basis, kept for comparison): all 500 fill, impact from
    # the fill bar's dollar volume 100 * 1e9.
    t = same.trades.iloc[0]
    assert t["qty"] == pytest.approx(500.0, abs=1e-6)
    assert t["price"] == pytest.approx(100 * (1 + 0.0005 + 0.1 * t["qty"] * 100 / 1e11), rel=1e-12)
    assert prev.metrics["participation_basis"] == "prev_bar"
    assert same.metrics["participation_basis"] == "fill_bar"


# --------------------------------------------------------------------------- lots, minimum notional


def _capped_run(meta: MarketMeta, prev_volume: float) -> Any:
    n = 12
    volumes = [1e6] * n
    volumes[5] = prev_volume
    frame = series_frame([100.0] * n, volumes=volumes)
    strat = Scripted(hold_or({5: {A: 0.5}}))
    cfg = bt_config(risk={"rebalance_band": 0.02})
    return Backtester(cfg, strat, {A: frame}, meta={A: meta}).run()


def test_capped_quantity_rounds_down_to_the_lot() -> None:
    # Cap 5% of 1 010 = 50.5 units; lot 1 -> 50 (never up).
    res = _capped_run(MarketMeta(A, min_notional=10.0, lot_step=1.0), 1_010.0)
    assert list(res.trades["qty"]) == [50.0]
    (partial,) = events_of(res.events, "partial_fill")
    assert partial["cancelled_qty"] == pytest.approx(450.0, abs=1e-9)


def test_fill_below_the_minimum_notional_is_cancelled_with_an_event() -> None:
    # Cap 5 units * 100 = 500 < minimum notional 1 000: nothing fills.
    res = _capped_run(MarketMeta(A, min_notional=1_000.0, lot_step=1.0), 100.0)
    assert res.trades.empty
    (cancel,) = events_of(res.events, "order_cancelled")
    assert cancel == {
        "ts": day(6).isoformat(),
        "type": "order_cancelled",
        "symbol": A,
        "side": "buy",
        "qty": 500.0,
        "reason": "below_min_notional",
    }


def test_fill_below_one_lot_is_cancelled_with_an_event() -> None:
    # Cap 5 units, lot 10 -> 0 lots.
    res = _capped_run(MarketMeta(A, min_notional=10.0, lot_step=10.0), 100.0)
    assert res.trades.empty
    (cancel,) = events_of(res.events, "order_cancelled")
    assert cancel["reason"] == "below_lot_step"


def test_previous_bar_without_volume_fills_nothing() -> None:
    res = _capped_run(MarketMeta(A, min_notional=10.0, lot_step=1.0), 0.0)
    assert res.trades.empty
    (cancel,) = events_of(res.events, "order_cancelled")
    assert cancel["reason"] == "no_volume"


# --------------------------------------------------------------------------- short clamp


def test_negative_targets_are_clamped_to_zero_and_counted() -> None:
    frames = {A: flat_frame(10), B: flat_frame(10, 50.0, symbol=B)}
    plan = {1: {A: -0.5, B: 0.3}, 2: {A: -0.2, B: 0.3}, 3: {B: 0.3}}
    res = Backtester(
        bt_config(risk={"rebalance_band": 0.05}), Scripted(hold_or(plan)), frames
    ).run()
    assert res.metrics["clamped_shorts"] == 2
    assert set(res.trades["symbol"]) == {B}  # nothing sold short, nothing bought for A
    assert assert_equity_identity(res.equity_curve, res.trades, frames, CASH0) == 10


def test_negative_target_on_a_held_symbol_sells_to_flat_never_short() -> None:
    frames = {A: flat_frame(10)}
    plan = {1: {A: 0.5}, 4: {A: -0.5}}
    res = Backtester(
        bt_config(risk={"rebalance_band": 0.05}), Scripted(hold_or(plan)), frames
    ).run()
    assert list(res.trades["side"]) == ["buy", "sell"]
    assert res.trades["qty"].iloc[1] == res.trades["qty"].iloc[0]
    assert res.metrics["clamped_shorts"] == 1
    assert res.equity_curve["n_positions"].iloc[-1] == 0
    assert assert_equity_identity(res.equity_curve, res.trades, frames, CASH0) == 10


# --------------------------------------------------------------------------- sells before buys


def test_sells_fill_before_buys_whatever_order_risk_sends() -> None:
    frames = {A: flat_frame(6), B: flat_frame(6, symbol=B)}
    cfg = bt_config(backtest={"initial_cash": 10_000.0})
    # Bar 1: buy 99 A. Bar 3: risk sends the buy of B first, the sale of A second.
    risk = ScriptedRisk(cfg, {day(1): [buy(A, 99)], day(3): [buy(B, 99), sell(A, 99)]})
    res = Backtester(cfg, Scripted(lambda ctx: {}), frames, risk=risk).run()
    switch = res.trades[res.trades["ts_fill"] == day(4)]
    assert list(zip(switch["side"], switch["symbol"], strict=True)) == [("sell", A), ("buy", B)]
    # Without the sale first, 99 units of B (about 9 905 with costs) could not be bought from the
    # ~95 of cash left after the first buy.
    assert switch["qty"].iloc[1] == 99.0
    assert not events_of(res.events, "cash_cap")
    assert assert_equity_identity(res.equity_curve, res.trades, frames, 10_000.0) == 6


def test_switch_between_symbols_through_the_real_risk_layer() -> None:
    n = 30
    frames = {A: flat_frame(n), B: flat_frame(n, 50.0, symbol=B)}
    plan = {1: {A: 1.0}, 20: {B: 1.0}}
    res = Backtester(
        bt_config(risk={"rebalance_band": 0.02}), Scripted(hold_or(plan)), frames
    ).run()
    switch = res.trades[res.trades["ts_fill"] == day(21)]
    assert list(zip(switch["side"], switch["symbol"], strict=True)) == [("sell", A), ("buy", B)]
    bought = float(switch["qty"].iloc[1] * switch["price"].iloc[1])
    assert bought > 0.99 * CASH0  # the sale funded the buy
    assert float(res.equity_curve["cash"].min()) >= 0.0
    assert assert_equity_identity(res.equity_curve, res.trades, frames, CASH0) == n


# --------------------------------------------------------------------------- cash cap


def test_buy_the_cash_cannot_cover_is_scaled_down_to_the_cash() -> None:
    frames = {A: flat_frame(5)}
    res = Backtester(bt_config(), Scripted(hold_or({1: {A: 1.0}})), frames).run()
    t = res.trades.iloc[0]
    # Wanted 1 000 units at 100 * (1 + 0.0005 + 0.1 * 100 000 / 1e11) = 100.05001: costs
    # 100 050.01 + fee 100.05001 > 100 000. Scaled to floor(100 000 / (100.05001 * 1.001)) lots
    # of 1e-5, priced again at that size.
    q = math.floor(100_000 / (100.05001 * 1.001) / 1e-5) * 1e-5
    assert t["qty"] == pytest.approx(q, abs=1e-9)
    assert t["price"] == pytest.approx(100 * (1 + 0.0005 + 0.1 * q * 100 / 1e11), rel=1e-12)
    cost = t["qty"] * t["price"] + t["fee"]
    assert 0.0 <= CASH0 - cost < 1e-5 * 101  # less than one more lot of cash left over
    (cap,) = events_of(res.events, "cash_cap")
    assert cap["ts"] == day(2).isoformat()
    assert (cap["symbol"], cap["requested_qty"], cap["cash"]) == (A, 1_000.0, CASH0)
    assert cap["filled_qty"] == pytest.approx(q, abs=1e-9)


def test_second_buy_that_cannot_afford_one_lot_fills_nothing() -> None:
    frames = {A: flat_frame(5), B: flat_frame(5, symbol=B)}
    lots = {s: MarketMeta(s, min_notional=10.0, lot_step=1.0) for s in (A, B)}
    cfg = bt_config(backtest={"initial_cash": 1_000.0})
    risk = ScriptedRisk(cfg, {day(1): [buy(A, 10), buy(B, 1)]})
    res = Backtester(cfg, Scripted(lambda ctx: {}), frames, meta=lots, risk=risk).run()
    # A: 10 lots cost ~1 001 > 1 000, scaled to 9 (~901.5); ~98.5 left cannot buy 1 lot of B.
    assert list(zip(res.trades["symbol"], res.trades["qty"], strict=True)) == [(A, 9.0)]
    caps = events_of(res.events, "cash_cap")
    assert [(e["symbol"], e["filled_qty"]) for e in caps] == [(A, 9.0), (B, 0.0)]
    assert res.equity_curve["cash"].min() >= 0.0


def test_cash_cap_steps_down_when_float_rounding_overshoots_the_cash() -> None:
    # No lot rounding (lot 0) and flat 5 bps slippage: the first fit, 100 000 / (p * 1.001),
    # costs 100 000 + 1.5e-11 after float rounding (100.37 is such a price); the cap steps down
    # by one part in 1e9 and fits.
    frames = {A: flat_frame(5, 100.37)}
    cfg = bt_config(backtest={"slippage": {"base_bps": 5, "impact_k": 0.1, "cap_bps": 5}})
    meta = {A: MarketMeta(A, min_notional=10.0, lot_step=0.0)}
    res = Backtester(cfg, Scripted(hold_or({1: {A: 1.0}})), frames, meta=meta).run()
    t = res.trades.iloc[0]
    q0 = CASH0 / (100.37 * 1.0005 * 1.001)
    assert t["qty"] == pytest.approx(q0 * (1 - 1e-9), rel=1e-12)
    assert t["qty"] < q0
    assert t["qty"] * t["price"] + t["fee"] <= CASH0
    assert res.equity_curve["cash"].min() >= 0.0


def test_cash_cap_gives_up_rather_than_overspend_when_lots_are_below_float_resolution() -> None:
    # A token at 1.0137e-6 with a 1e-6 lot: ~9.9e10 units, whose float spacing (1.5e-5) is wider
    # than a lot, so stepping down one lot changes nothing; after three tries nothing fills.
    price = 1.0137e-06
    frames = {A: flat_frame(5, price, volume=1e15)}
    cfg = bt_config(backtest={"slippage": {"base_bps": 5, "impact_k": 0.1, "cap_bps": 5}})
    meta = {A: MarketMeta(A, min_notional=0.0, lot_step=1e-6)}
    res = Backtester(cfg, Scripted(hold_or({1: {A: 1.0}})), frames, meta=meta).run()
    assert res.trades.empty
    (cap,) = events_of(res.events, "cash_cap")
    assert cap["filled_qty"] == 0.0
    assert list(res.equity_curve["cash"]) == [CASH0] * 5


# --------------------------------------------------------------------------- unfilled orders


def test_order_for_a_symbol_without_a_bar_at_the_fill_is_dropped_with_an_event() -> None:
    # AAA has no bar on day 10; BBB keeps the calendar going.
    a = flat_frame(20).drop(index=day(10))
    frames = {A: a, B: flat_frame(20, symbol=B)}
    res = Backtester(bt_config(), Scripted(schedule({9: {A: 0.5}})), frames).run()
    assert res.trades.empty
    (gap,) = events_of(res.events, "no_bar")
    assert gap["ts"] == day(10).isoformat()
    assert (gap["symbol"], gap["side"]) == (A, "buy")
    assert gap["qty"] == pytest.approx(500.0, abs=1e-6)


def test_held_symbol_without_a_bar_is_marked_at_its_last_close_and_not_traded() -> None:
    closes = [100.0 + k for k in range(20)]
    a = series_frame(closes).drop(index=day(10))
    frames = {A: a, B: flat_frame(20, symbol=B)}
    strat = Scripted(hold_or({2: {A: 0.5}}))
    res = Backtester(bt_config(risk={"rebalance_band": 0.5}), strat, frames).run()
    assert len(res.trades) == 1
    qty = res.trades["qty"].iloc[0]
    curve = res.equity_curve
    cash = curve["cash"].loc[day(10)]
    assert curve["equity"].loc[day(10)] == pytest.approx(cash + qty * 109.0, rel=1e-12)  # day 9
    (off,) = events_of(res.events, "untradable_target")
    assert off == {"ts": day(10).isoformat(), "type": "untradable_target", "symbols": [A]}
    at10 = next(c for c in strat.seen if c.ts == day(10))
    assert A not in at10.features
    assert assert_equity_identity(curve, res.trades, frames, CASH0) == 20


def test_orders_left_after_the_last_bar_never_fill() -> None:
    frames = {A: flat_frame(6)}
    res = Backtester(bt_config(), Scripted(schedule({5: {A: 0.5}})), frames).run()
    assert res.trades.empty
    assert events_of(res.events, "unfilled_at_end") == [
        {"ts": day(5).isoformat(), "type": "unfilled_at_end", "n_orders": 1}
    ]


def test_sell_of_a_symbol_not_held_is_dropped_with_an_event() -> None:
    frames = {A: flat_frame(5)}
    cfg = bt_config()
    risk = ScriptedRisk(cfg, {day(1): [sell(A, 3)]})
    res = Backtester(cfg, Scripted(lambda ctx: {}), frames, risk=risk).run()
    assert res.trades.empty
    assert events_of(res.events, "nothing_to_sell") == [
        {"ts": day(2).isoformat(), "type": "nothing_to_sell", "symbol": A}
    ]


def test_order_for_a_symbol_with_no_data_is_dropped_with_an_event() -> None:
    frames = {A: flat_frame(5), C: flat_frame(5, symbol=C).iloc[0:0]}
    cfg = bt_config()
    risk = ScriptedRisk(cfg, {day(1): [buy(C, 3)]})
    res = Backtester(cfg, Scripted(lambda ctx: {}), frames, risk=risk).run()
    assert res.trades.empty
    assert events_of(res.events, "no_bar") == [
        {"ts": day(2).isoformat(), "type": "no_bar", "symbol": C, "side": "buy", "qty": 3.0}
    ]


def test_order_filling_on_a_symbols_first_bar_has_no_previous_volume() -> None:
    frames = {A: flat_frame(8), B: flat_frame(4, symbol=B, start="2024-01-05")}
    cfg = bt_config()
    risk = ScriptedRisk(cfg, {day(3): [buy(B, 3)]})
    res = Backtester(cfg, Scripted(lambda ctx: {}), frames, risk=risk).run()
    assert res.trades.empty
    (cancel,) = events_of(res.events, "order_cancelled")
    assert (cancel["ts"], cancel["symbol"], cancel["reason"]) == (
        day(4).isoformat(),
        B,
        "no_volume",
    )


# --------------------------------------------------------------------------- round trips (D03)


def test_d03_backtest_hit_rate_is_per_fifo_round_trip() -> None:
    # Prices: 100 (bars 0-5), 110 (6-10), 120 (11-15), 90 (16-). Buy 0.5 at 100, top up to 0.8
    # at 110, cut to 0.2 at 120 (sells all of the first lot and part of the second), exit at 90.
    closes = [100.0] * 6 + [110.0] * 5 + [120.0] * 5 + [90.0] * 4
    frames = {A: series_frame(closes)}
    plan = {1: {A: 0.5}, 5: {A: 0.8}, 10: {A: 0.2}, 15: {}}
    res = Backtester(
        bt_config(risk={"rebalance_band": 0.02}), Scripted(hold_or(plan)), frames
    ).run()
    t, rt, m = res.trades, res.round_trips, res.metrics
    assert list(t["side"]) == ["buy", "buy", "sell", "sell"]
    lot1, lot2, cut = t["qty"].iloc[0], t["qty"].iloc[1], t["qty"].iloc[2]
    assert lot1 < cut < lot1 + lot2
    # FIFO: lot 1 at 100 -> 120 (win), part of lot 2 at 110 -> 120 (win), the rest -> 90 (loss).
    assert list(rt["qty"]) == pytest.approx([lot1, cut - lot1, lot1 + lot2 - cut], rel=1e-12)
    assert [p > 0 for p in rt["pnl"]] == [True, True, False]
    assert (m["n_trades"], m["n_round_trips"]) == (4, 3)
    assert m["hit_rate"] == pytest.approx(2 / 3, rel=1e-12)
    wins, loss = rt["pnl"].iloc[0] + rt["pnl"].iloc[1], rt["pnl"].iloc[2]
    assert m["profit_factor"] == pytest.approx(wins / -loss, rel=1e-12)
    assert m["avg_loss"] == pytest.approx(loss, rel=1e-12)
    # Per sell fill (the defect) the same run scores 1 win in 2.
    sells = t[t["side"] == "sell"]["realised_pnl"]
    assert [p > 0 for p in sells] == [True, False]


# --------------------------------------------------------------------------- reasons, limits


def test_trade_reasons_signal_rebalance_rebalance_signal() -> None:
    frames = {A: flat_frame(30)}
    plan = {1: {A: 0.5}, 5: {A: 0.8}, 10: {A: 0.3}, 15: {}}
    res = Backtester(
        bt_config(risk={"rebalance_band": 0.02}), Scripted(hold_or(plan)), frames
    ).run()
    got = list(zip(res.trades["side"], res.trades["reason"], strict=True))
    assert got == [
        ("buy", "signal"),
        ("buy", "rebalance"),
        ("sell", "rebalance"),
        ("sell", "signal"),
    ]


def test_target_for_a_symbol_still_warming_up_is_dropped_with_an_event() -> None:
    frames = {A: flat_frame(14), B: flat_frame(4, symbol=B, start="2024-01-11")}
    strat = Scripted(lambda ctx: {A: 0.3, B: 0.3})
    res = Backtester(bt_config(risk={"rebalance_band": 0.05}), strat, frames).run()
    off = events_of(res.events, "untradable_target")
    # B's first bar is day 10; with one bar of history required it is tradable from day 11.
    assert [e["ts"] for e in off] == [day(k).isoformat() for k in range(1, 11)]
    assert all(e["symbols"] == [B] for e in off)
    assert set(res.trades["symbol"]) == {A, B}
    assert res.trades[res.trades["symbol"] == B]["ts_signal"].min() == day(11)


def test_limits_that_change_the_orders_leave_an_event() -> None:
    frames = {A: flat_frame(5), B: flat_frame(5, symbol=B)}
    cfg = bt_config(risk={"max_gross_exposure": 0.5, "rebalance_band": 0.05})
    res = Backtester(cfg, Scripted(lambda ctx: {A: 0.4, B: 0.4}), frames).run()
    limits = events_of(res.events, "limits")
    assert limits and limits[0]["ts"] == day(1).isoformat()
    assert limits[0]["scaled_gross"] is True
    assert "rows" not in limits[0]  # only scalar fields and lists of scalars go into an event
    assert limits[0]["steps"][0] == "clamp_negatives"
    # 0.4 + 0.4 scaled pro rata to the 0.5 gross cap: 0.25 each, 0.25 * 100 000 / 100 = 250 units.
    first = res.trades[res.trades["ts_signal"] == day(1)]
    assert list(zip(first["symbol"], first["qty"], strict=True)) == [(A, 250.0), (B, 250.0)]


def test_invalid_strategy_targets_stop_the_run() -> None:
    frames = {A: flat_frame(5)}
    with pytest.raises(ConfigError, match="outside the universe"):
        Backtester(bt_config(), Scripted(lambda ctx: {"ZZZ/USDT": 0.1}), frames).run()
    with pytest.raises(ConfigError, match="sum to"):
        Backtester(bt_config(), Scripted(lambda ctx: {A: 1.5}), frames).run()


class _PlainReport:
    """A limits report that is not a dataclass (a third-party risk engine's)."""

    def __init__(self) -> None:
        self.dropped_small = 2
        self.notes = ["two orders too small"]
        self.detail = {"nested": 1}


class _MinimalRisk:
    """Duck-typed risk: no ``record_equity``, a plain-object report."""

    class _Halt:
        halted = False

    halt = _Halt()

    def __init__(self) -> None:
        self.marks: list[float] = []

    def on_equity(self, ts: datetime, equity: float) -> None:
        self.marks.append(equity)

    def clear_halt(self) -> None:
        raise AssertionError("never breached")

    def flatten_orders(self, *args: Any) -> list[OrderIntent]:
        raise AssertionError("never halted")

    def targets_to_orders(self, targets: Any, **kwargs: Any) -> Any:
        return [], _PlainReport()


def test_risk_engine_without_record_equity_and_a_plain_report() -> None:
    frames = {A: flat_frame(4)}
    risk = _MinimalRisk()
    res = Backtester(bt_config(), Scripted(lambda ctx: {}), frames, risk=risk).run()  # type: ignore[arg-type]
    assert risk.marks == [CASH0] * 4
    limits = events_of(res.events, "limits")
    assert limits[0] == {
        "ts": day(1).isoformat(),
        "type": "limits",
        "dropped_small": 2,
        "notes": ["two orders too small"],
    }


# --------------------------------------------------------------------------- halts


def _crash() -> dict[str, pd.DataFrame]:
    return {A: series_frame([100.0] * 10 + [60.0] * 10)}


def test_record_mode_records_the_breach_and_keeps_trading() -> None:
    cfg = bt_config(risk={"max_drawdown": 0.15})
    res = Backtester(cfg, Scripted(lambda ctx: {A: 1.0}), _crash()).run()
    assert res.metrics["halts"][0]["ts"] == day(10).isoformat()
    assert "drawdown" in res.metrics["halts"][0]["reason"]
    breach = events_of(res.events, "risk_breach")
    assert breach[0] == {
        "ts": day(10).isoformat(),
        "type": "risk_breach",
        "reason": res.metrics["halts"][0]["reason"],
    }
    assert "risk_exit" not in set(res.trades["reason"])


def test_enforce_mode_flattens_at_the_next_open_and_stops_buying() -> None:
    frames = _crash()
    cfg = bt_config(risk={"max_drawdown": 0.15, "backtest_halts": "enforce"})
    with structlog.testing.capture_logs() as logs:
        res = Backtester(cfg, Scripted(lambda ctx: {A: 1.0}), frames).run()
    exits = res.trades[res.trades["reason"] == "risk_exit"]
    assert len(exits) == 1
    assert (exits["ts_signal"].iloc[0], exits["ts_fill"].iloc[0]) == (day(10), day(11))
    after = res.trades[res.trades["ts_fill"] > day(11)]
    assert after.empty
    assert len(res.metrics["halts"]) == 1
    assert res.equity_curve["n_positions"].iloc[-1] == 0
    assert any(e["event"] == "risk_halt" and e["log_level"] == "warning" for e in logs)
    assert assert_equity_identity(res.equity_curve, res.trades, frames, CASH0) == 20


def test_enforce_halts_argument_matches_the_config_switch() -> None:
    frames = _crash()
    cfg = bt_config(risk={"max_drawdown": 0.15})
    res = Backtester(cfg, Scripted(lambda ctx: {A: 1.0}), frames, enforce_halts=True).run()
    assert list(res.trades["reason"]).count("risk_exit") == 1


def test_enforce_mode_under_this_close_flattens_on_the_breach_bar() -> None:
    cfg = bt_config(
        backtest={"fill_at": "this_close"}, risk={"max_drawdown": 0.15, "backtest_halts": "enforce"}
    )
    res = Backtester(cfg, Scripted(lambda ctx: {A: 1.0}), _crash()).run()
    exits = res.trades[res.trades["reason"] == "risk_exit"]
    assert len(exits) == 1
    assert exits["ts_signal"].iloc[0] == exits["ts_fill"].iloc[0] == day(10)
    assert res.equity_curve["n_positions"].iloc[-1] == 0


# --------------------------------------------------------------------------- this_close


def test_this_close_warns_and_fills_on_the_decision_bars_close() -> None:
    n = 12
    frame = series_frame([100.5 + k for k in range(n)], opens=[100.0 + k for k in range(n)])
    cfg = bt_config(backtest={"fill_at": "this_close"}, risk={"rebalance_band": 0.05})
    with structlog.testing.capture_logs() as logs:
        res = Backtester(cfg, Scripted(hold_or({3: {A: 0.5}, 9: {}})), {A: frame}).run()
    warned = [e for e in logs if e["event"] == "fill_at_this_close"]
    assert len(warned) == 1 and warned[0]["log_level"] == "warning"
    assert res.banners == [THIS_CLOSE_BANNER]
    assert res.metrics["fill_at"] == "this_close"
    assert list(res.trades["ts_fill"]) == list(res.trades["ts_signal"]) == [day(3), day(9)]
    t = res.trades.iloc[0]
    s = 0.0005 + 0.1 * t["qty"] * 103.5 / (102.5 * 1e9)  # close 103.5, previous bar's dollar vol
    assert t["price"] == pytest.approx(103.5 * (1 + s), rel=1e-12)


def test_next_open_has_no_banner_and_no_warning() -> None:
    with structlog.testing.capture_logs() as logs:
        res = Backtester(bt_config(), Scripted(lambda ctx: {}), {A: flat_frame(4)}).run()
    assert res.banners == []
    assert not [e for e in logs if e["event"] == "fill_at_this_close"]
