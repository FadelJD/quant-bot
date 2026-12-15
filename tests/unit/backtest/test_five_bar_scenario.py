"""The 1-symbol 5-bar scenario with every number worked by hand (spec section 17, backtest row).

Setup: crypto daily, 10 000 cash, fee 10 bps, slippage ``5 bps + 0.1 * notional / dollar volume``
capped at 50 bps, participation 5% of the previous bar (``prev_bar``), no-trade band 0.05, all
other risk limits open. One symbol, ``AAA/USDT``, default crypto metadata (lot 1e-5, minimum
notional 10). The strategy needs no features, so a bar is tradable once one bar of its own
history precedes it (``bars_required == 1``).

========  =====  =====  =====  =====  ======  ==========================================
Bar       Open   High   Low    Close  Volume  Strategy at the close
========  =====  =====  =====  =====  ======  ==========================================
0 01-01   100    101    99     100    1 000   not tradable yet (no history)
1 01-02   100    101    99     100    2 000   target 0.5
2 01-03   102    105    101    104    3 000   target 0.5 (held by the band)
3 01-04   104    106    99     100    2 500   target 0 (exit)
4 01-05   99     102    98     101    1 000   target 0 (nothing held)
========  =====  =====  =====  =====  ======  ==========================================

Bar 1 close: equity 10 000, target ``0.5 * 10 000 / 100 = 50`` units, buy 50 queued for bar 2.

Bar 2 open (fill): reference 102 (the next open, not the decision close 100). Basis is bar 1:
volume 2 000 (cap ``0.05 * 2 000 = 100 >= 50``), dollar volume ``100 * 2 000 = 200 000``.
Notional ``50 * 102 = 5 100``; slippage ``0.0005 + 0.1 * 5 100 / 200 000 = 0.00305``; price
``102 * 1.00305 = 102.3111``; fee ``50 * 102.3111 * 0.001 = 5.115555``; slippage cost
``50 * 102 * 0.00305 = 15.555``; cash ``10 000 - 5 115.555 - 5.115555 = 4 879.329445``.
Bar 2 close: equity ``4 879.329445 + 50 * 104 = 10 079.329445`` (the new peak), exposure
``5 200 / 10 079.329445``. Current weight 0.5159 vs target 0.5: inside the 0.05 band, no order.

Bar 3 close: equity ``4 879.329445 + 50 * 100 = 9 879.329445``, drawdown
``9 879.329445 / 10 079.329445 - 1 = -0.0198425898``. Target 0: sell 50 queued.

Bar 4 open (fill): reference 99. Basis bar 3: volume 2 500 (cap 125), dollar volume
``100 * 2 500 = 250 000``. Notional ``50 * 99 = 4 950``; slippage ``0.0005 + 0.1 * 4 950 /
250 000 = 0.00248``; price ``99 * (1 - 0.00248) = 98.75448``; fee ``50 * 98.75448 * 0.001 =
4.937724``; slippage cost ``50 * 99 * 0.00248 = 12.276``; cash ``4 879.329445 + 4 937.724 -
4.937724 = 9 812.115721``. Bar 4 close: flat, equity ``9 812.115721``, drawdown
``9 812.115721 / 10 079.329445 - 1 = -0.0265110616``.

PnL check: price PnL ``50 * (99 - 102) = -150``; minus fees ``10.053279`` and slippage
``27.831``: ``-187.884279 = 9 812.115721 - 10 000``.
"""

from __future__ import annotations

import math

import pandas as pd
import pytest

from kestrel.backtest import Backtester, BacktestResult
from tests.helpers import ohlcv_frame
from tests.unit.backtest.support import (
    Scripted,
    assert_equity_identity,
    bt_config,
    day,
    schedule,
)

SYM = "AAA/USDT"
BARS = [
    (100.0, 101.0, 99.0, 100.0, 1_000.0),
    (100.0, 101.0, 99.0, 100.0, 2_000.0),
    (102.0, 105.0, 101.0, 104.0, 3_000.0),
    (104.0, 106.0, 99.0, 100.0, 2_500.0),
    (99.0, 102.0, 98.0, 101.0, 1_000.0),
]
CASH0 = 10_000.0

# Hand-worked numbers (module docstring).
BUY_PRICE = 102.3111
BUY_FEE = 5.115555
BUY_SLIP = 15.555
SELL_PRICE = 98.75448
SELL_FEE = 4.937724
SELL_SLIP = 12.276
CASH = [10_000.0, 10_000.0, 4_879.329445, 4_879.329445, 9_812.115721]
EQUITY = [10_000.0, 10_000.0, 10_079.329445, 9_879.329445, 9_812.115721]
PEAK = 10_079.329445
DRAWDOWN = [0.0, 0.0, 0.0, 9_879.329445 / PEAK - 1.0, 9_812.115721 / PEAK - 1.0]
EXPOSURE = [0.0, 0.0, 5_200.0 / 10_079.329445, 5_000.0 / 9_879.329445, 0.0]
N_POSITIONS = [0, 0, 1, 1, 0]
FINAL = 9_812.115721
ROUND_TRIP_PNL = 50 * (SELL_PRICE - BUY_PRICE) - BUY_FEE - SELL_FEE  # -187.884279

TIGHT = {"rel": 1e-12, "abs": 1e-9}


@pytest.fixture(scope="module")
def run() -> tuple[BacktestResult, Scripted]:
    frames = {SYM: ohlcv_frame(BARS, symbol=SYM)}
    cfg = bt_config(
        backtest={"start": "2024-01-01", "end": "2024-01-05", "initial_cash": CASH0},
        risk={"rebalance_band": 0.05},
    )
    strategy = Scripted(schedule({1: {SYM: 0.5}, 2: {SYM: 0.5}, 3: {SYM: 0.0}}))
    bt = Backtester(cfg, strategy, frames, run_id="five-bar")
    result = bt.run()
    assert bt.bars_required() == 1
    return result, strategy


def test_hand_numbers_are_consistent() -> None:
    # The literals above follow from the bars, before the engine is asked anything.
    assert pytest.approx(BUY_PRICE, **TIGHT) == 102 * (1 + 0.0005 + 0.1 * 50 * 102 / (100 * 2_000))
    assert pytest.approx(SELL_PRICE, **TIGHT) == 99 * (1 - 0.0005 - 0.1 * 50 * 99 / (100 * 2_500))
    assert pytest.approx(CASH[2], **TIGHT) == CASH0 - 50 * BUY_PRICE - BUY_FEE
    assert CASH[2] + 50 * SELL_PRICE - SELL_FEE == pytest.approx(FINAL, **TIGHT)
    assert pytest.approx(-150.0 - BUY_FEE - SELL_FEE - BUY_SLIP - SELL_SLIP) == FINAL - CASH0
    assert pytest.approx(-187.884279, **TIGHT) == ROUND_TRIP_PNL


def test_orders_fill_at_the_next_open_with_slippage_and_fees(
    run: tuple[BacktestResult, Scripted],
) -> None:
    trades = run[0].trades
    assert len(trades) == 2
    buy, sell = trades.iloc[0], trades.iloc[1]
    # Decided at bar 1's close, filled at bar 2's open; decided at bar 3, filled at bar 4.
    assert (buy["ts_signal"], buy["ts_fill"]) == (day(1), day(2))
    assert (sell["ts_signal"], sell["ts_fill"]) == (day(3), day(4))
    assert (buy["side"], buy["qty"], buy["reason"]) == ("buy", 50.0, "signal")
    assert (sell["side"], sell["qty"], sell["reason"]) == ("sell", 50.0, "signal")
    assert buy["price"] == pytest.approx(BUY_PRICE, **TIGHT)
    assert buy["fee"] == pytest.approx(BUY_FEE, **TIGHT)
    assert buy["slippage_cost"] == pytest.approx(BUY_SLIP, **TIGHT)
    assert sell["price"] == pytest.approx(SELL_PRICE, **TIGHT)
    assert sell["fee"] == pytest.approx(SELL_FEE, **TIGHT)
    assert sell["slippage_cost"] == pytest.approx(SELL_SLIP, **TIGHT)
    # Average-cost realised PnL of the sell: 50 * (98.75448 - 102.3111) - 4.937724
    assert buy["realised_pnl"] == 0.0
    assert sell["realised_pnl"] == pytest.approx(-182.768724, **TIGHT)


def test_cash_equity_drawdown_exposure_on_every_bar(run: tuple[BacktestResult, Scripted]) -> None:
    curve = run[0].equity_curve
    assert list(curve.index) == [day(k) for k in range(5)]
    assert list(curve["cash"]) == pytest.approx(CASH, **TIGHT)
    assert list(curve["equity"]) == pytest.approx(EQUITY, **TIGHT)
    assert list(curve["drawdown"]) == pytest.approx(DRAWDOWN, **TIGHT)
    assert list(curve["exposure"]) == pytest.approx(EXPOSURE, **TIGHT)
    assert list(curve["n_positions"]) == N_POSITIONS


def test_equity_identity_holds_on_every_bar(run: tuple[BacktestResult, Scripted]) -> None:
    result = run[0]
    frames = {SYM: ohlcv_frame(BARS, symbol=SYM)}
    assert assert_equity_identity(result.equity_curve, result.trades, frames, CASH0) == 5
    # Bar by bar, by hand: cash + qty * close.
    qty = [0, 0, 50, 50, 0]
    closes = [row[3] for row in BARS]
    for k in range(5):
        assert EQUITY[k] == pytest.approx(CASH[k] + qty[k] * closes[k], **TIGHT)


def test_round_trip_and_trade_metrics(run: tuple[BacktestResult, Scripted]) -> None:
    result = run[0]
    rt = result.round_trips
    assert len(rt) == 1
    row = rt.iloc[0]
    assert (row["symbol"], row["entry_ts"], row["exit_ts"]) == (SYM, day(2), day(4))
    assert row["qty"] == 50.0
    assert row["pnl"] == pytest.approx(-187.884279, **TIGHT)
    assert row["return"] == pytest.approx(-187.884279 / (50 * BUY_PRICE + BUY_FEE), **TIGHT)
    assert row["bars_held"] == 2
    m = result.metrics
    assert (m["n_trades"], m["n_round_trips"]) == (2, 1)
    assert (m["hit_rate"], m["avg_win"], m["profit_factor"]) == (0.0, 0.0, 0.0)
    assert m["avg_loss"] == pytest.approx(-187.884279, **TIGHT)
    assert m["avg_bars_held"] == 2.0


def test_return_and_cost_metrics(run: tuple[BacktestResult, Scripted]) -> None:
    m = run[0].metrics
    assert m["n_bars"] == 5
    assert (m["start"], m["end"]) == (day(0).isoformat(), day(4).isoformat())
    assert m["initial_equity"] == CASH0
    assert m["final_equity"] == pytest.approx(FINAL, **TIGHT)
    assert m["total_return"] == pytest.approx(-0.0187884279, **TIGHT)
    assert m["fees_paid"] == pytest.approx(BUY_FEE + SELL_FEE, **TIGHT)  # 10.053279
    assert m["slippage_paid"] == pytest.approx(BUY_SLIP + SELL_SLIP, **TIGHT)  # 27.831
    # Gross PnL before costs is the price PnL, -150: 10.053279 / 150
    assert m["fees_pct_of_gross_pnl"] == pytest.approx(10.053279 / 150.0, **TIGHT)
    assert m["max_drawdown"] == pytest.approx(DRAWDOWN[4], **TIGHT)
    assert m["max_drawdown_duration_bars"] == 2
    assert m["exposure"] == pytest.approx(sum(EXPOSURE) / 5, **TIGHT)
    # Turnover: (5 115.555 + 4 937.724) / 2 / mean(E) / (4 / 365)
    gross = 50 * BUY_PRICE + 50 * SELL_PRICE
    assert m["turnover_annual"] == pytest.approx(gross / 2 / (sum(EQUITY) / 5) / (4 / 365), **TIGHT)
    assert m["clamped_shorts"] == 0
    assert m["halts"] == []
    assert (m["fill_at"], m["participation_basis"]) == ("next_open", "prev_bar")


def test_return_statistics_from_the_curve(run: tuple[BacktestResult, Scripted]) -> None:
    m = run[0].metrics
    r = [EQUITY[k] / EQUITY[k - 1] - 1 for k in range(1, 5)]
    mean = sum(r) / 4
    sd = math.sqrt(sum((x - mean) ** 2 for x in r) / 3)
    downside = math.sqrt(sum(min(x, 0.0) ** 2 for x in r) / 4)
    a = 365.0
    cagr = (FINAL / CASH0) ** (a / 4) - 1
    assert m["volatility"] == pytest.approx(sd * math.sqrt(a), rel=1e-9)
    assert m["sharpe"] == pytest.approx(mean / sd * math.sqrt(a), rel=1e-9)
    assert m["sortino"] == pytest.approx(mean / downside * math.sqrt(a), rel=1e-9)
    assert m["cagr"] == pytest.approx(cagr, rel=1e-9)
    assert m["calmar"] == pytest.approx(cagr / abs(DRAWDOWN[4]), rel=1e-9)


def test_strategy_saw_the_book_as_it_was(run: tuple[BacktestResult, Scripted]) -> None:
    strategy = run[1]
    assert [c.ts for c in strategy.seen] == [day(k).to_pydatetime() for k in range(1, 5)]
    assert [c.bar_index for c in strategy.seen] == [1, 2, 3, 4]
    for ctx in strategy.seen:
        assert pd.Timestamp(ctx.features[SYM].index[-1]) == pd.Timestamp(ctx.ts)
    at2 = strategy.seen[1]
    assert at2.cash == pytest.approx(CASH[2], **TIGHT)
    assert at2.equity == pytest.approx(EQUITY[2], **TIGHT)
    pos = at2.positions[SYM]
    assert (pos.qty, pos.market_value) == (50.0, pytest.approx(5_200.0, **TIGHT))
    assert pos.avg_cost == pytest.approx(BUY_PRICE, **TIGHT)
    assert [(f.side, f.qty) for f in strategy.fills] == [("buy", 50.0), ("sell", 50.0)]
    assert strategy.fills[0].price == pytest.approx(BUY_PRICE, **TIGHT)
    assert strategy.fills[1].fee == pytest.approx(SELL_FEE, **TIGHT)


def test_only_the_warmup_event(run: tuple[BacktestResult, Scripted]) -> None:
    assert run[0].events == [
        {"ts": day(1).isoformat(), "type": "warmup", "symbol": SYM, "bars_required": 1}
    ]
