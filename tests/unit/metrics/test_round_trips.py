"""Round trips and trade statistics (spec section 9: hit rate, average win and loss, profit
factor; D03: they are per FIFO round trip, not per sell fill).

The 4-fill log used throughout: buy 10 @ 100 (fee 1), buy 10 @ 110 (fee 1.1), sell 15 @ 120
(fee 1.8), sell 5 @ 90 (fee 0.45), one fill a day from 2024-01-01. FIFO gives three round trips:

1. 10 units 100 -> 120: ``10 * 20 - 1 - 1.8 * 10/15 = 197.8``, held 2 bars;
2. 5 units 110 -> 120: ``5 * 10 - 1.1 * 5/10 - 1.8 * 5/15 = 48.85``, held 1 bar;
3. 5 units 110 -> 90: ``5 * -20 - 0.55 - 0.45 = -101.0``, held 2 bars.

Counting per sell fill would give 2 "trades" at average cost 105: ``15 * 15 - 1.8 = 223.2`` and
``5 * -15 - 0.45 = -75.45``, a hit rate of 1/2 instead of 2/3.
"""

from __future__ import annotations

import pandas as pd
import pytest

from kestrel.reporting import metrics as mx
from kestrel.reporting.metrics import ROUND_TRIP_COLUMNS, match_round_trips, trade_stats
from tests.unit.backtest.support import day

DAYS = pd.DatetimeIndex([day(k) for k in range(4)])


def log(rows: list[tuple[int, str, str, float, float, float]]) -> pd.DataFrame:
    """Trade log from ``(day, symbol, side, qty, price, fee)`` rows."""
    return pd.DataFrame(
        {
            "ts_fill": [day(r[0]) for r in rows],
            "symbol": [r[1] for r in rows],
            "side": [r[2] for r in rows],
            "qty": [r[3] for r in rows],
            "price": [r[4] for r in rows],
            "fee": [r[5] for r in rows],
        }
    )


FOUR = log(
    [
        (0, "X", "buy", 10.0, 100.0, 1.0),
        (1, "X", "buy", 10.0, 110.0, 1.1),
        (2, "X", "sell", 15.0, 120.0, 1.8),
        (3, "X", "sell", 5.0, 90.0, 0.45),
    ]
)


def test_fifo_matches_by_hand() -> None:
    rt = match_round_trips(FOUR, DAYS)
    assert tuple(rt.columns) == ROUND_TRIP_COLUMNS
    assert list(rt["qty"]) == [10.0, 5.0, 5.0]
    assert list(rt["entry_price"]) == [100.0, 110.0, 110.0]
    assert list(rt["exit_price"]) == [120.0, 120.0, 90.0]
    assert list(rt["entry_fee"]) == pytest.approx([1.0, 0.55, 0.55], abs=1e-12)
    assert list(rt["exit_fee"]) == pytest.approx([1.2, 0.6, 0.45], abs=1e-12)
    assert list(rt["pnl"]) == pytest.approx([197.8, 48.85, -101.0], abs=1e-9)
    # return = pnl / (qty * entry price + entry fee)
    assert list(rt["return"]) == pytest.approx(
        [197.8 / 1_001.0, 48.85 / 550.55, -101.0 / 550.55], rel=1e-12
    )
    assert list(rt["bars_held"]) == [2, 1, 2]
    assert list(rt["entry_ts"]) == [day(0), day(1), day(1)]
    assert list(rt["exit_ts"]) == [day(2), day(2), day(3)]


def test_docstring_example_leaves_the_open_lot_out() -> None:
    rt = match_round_trips(FOUR.iloc[:3])
    assert list(rt["pnl"]) == pytest.approx([197.8, 48.85], abs=1e-9)
    assert list(rt["bars_held"]) == [-1, -1]  # no calendar given


def test_d03_hit_rate_counts_fifo_round_trips_not_sell_fills() -> None:
    stats = trade_stats(FOUR, match_round_trips(FOUR, DAYS))
    assert stats["n_trades"] == 4  # fills
    assert stats["n_round_trips"] == 3  # FIFO matches, not the 2 sell fills
    assert stats["hit_rate"] == pytest.approx(2 / 3, rel=1e-12)  # per sell fill it would be 1/2
    assert stats["avg_win"] == pytest.approx((197.8 + 48.85) / 2, rel=1e-12)
    assert stats["avg_loss"] == pytest.approx(-101.0, rel=1e-12)
    assert stats["profit_factor"] == pytest.approx((197.8 + 48.85) / 101.0, rel=1e-12)
    assert stats["avg_bars_held"] == pytest.approx(5 / 3, rel=1e-12)


def test_trade_stats_match_the_round_trips_itself_when_not_given() -> None:
    stats = trade_stats(FOUR)
    assert stats["n_round_trips"] == 3
    assert stats["hit_rate"] == pytest.approx(2 / 3)
    assert stats["avg_bars_held"] == 0.0  # no calendar, so no bar counts


def test_profit_factor_is_none_with_wins_and_no_losses() -> None:
    stats = trade_stats(FOUR.iloc[:3])
    assert stats["profit_factor"] is None  # infinite: JSON null, never inf
    assert stats["hit_rate"] == 1.0
    assert stats["avg_loss"] == 0.0


def test_profit_factor_is_zero_with_losses_and_no_wins() -> None:
    losing = log([(0, "X", "buy", 1.0, 100.0, 0.0), (1, "X", "sell", 1.0, 90.0, 0.0)])
    stats = trade_stats(losing)
    assert (stats["profit_factor"], stats["hit_rate"], stats["avg_win"]) == (0.0, 0.0, 0.0)
    assert stats["avg_loss"] == pytest.approx(-10.0)


def test_no_round_trips_give_zero_statistics() -> None:
    stats = trade_stats(log([(0, "X", "buy", 1.0, 100.0, 0.1)]))
    assert stats == {
        "n_trades": 1,
        "n_round_trips": 0,
        "hit_rate": 0.0,
        "avg_win": 0.0,
        "avg_loss": 0.0,
        "profit_factor": 0.0,
        "avg_bars_held": 0.0,
    }


def test_breakeven_round_trip_is_neither_win_nor_loss() -> None:
    flat = log([(0, "X", "buy", 1.0, 100.0, 0.0), (1, "X", "sell", 1.0, 100.0, 0.0)])
    stats = trade_stats(flat)
    assert (stats["n_round_trips"], stats["hit_rate"], stats["profit_factor"]) == (1, 0.0, 0.0)


def test_round_trip_tables_without_pnl_or_bars_held_columns() -> None:
    stats = trade_stats(FOUR, pd.DataFrame({"other": [1]}))
    assert (stats["n_round_trips"], stats["avg_bars_held"]) == (0, 0.0)
    stats = trade_stats(FOUR, pd.DataFrame({"pnl": [1.0, -1.0]}))
    assert (stats["n_round_trips"], stats["hit_rate"], stats["avg_bars_held"]) == (2, 0.5, 0.0)


def test_symbols_are_matched_separately() -> None:
    trades = log(
        [
            (0, "A", "buy", 1.0, 10.0, 0.0),
            (0, "B", "buy", 2.0, 20.0, 0.0),
            (1, "A", "sell", 1.0, 12.0, 0.0),
            (2, "B", "sell", 2.0, 19.0, 0.0),
        ]
    )
    rt = match_round_trips(trades, DAYS)
    assert list(zip(rt["symbol"], rt["pnl"], rt["bars_held"], strict=True)) == [
        ("A", 2.0, 1),
        ("B", -2.0, 2),
    ]


def test_sell_without_an_open_lot_and_oversized_sells_match_what_exists() -> None:
    trades = log(
        [
            (0, "X", "sell", 1.0, 100.0, 0.0),  # nothing to match
            (1, "X", "buy", 2.0, 100.0, 0.2),
            (2, "X", "sell", 3.0, 110.0, 0.3),  # only 2 units are open
        ]
    )
    rt = match_round_trips(trades, DAYS)
    assert len(rt) == 1
    # 2 units: 2 * 10 - 0.2 - 0.3 * 2/3 = 19.6
    assert rt["qty"].iloc[0] == 2.0
    assert rt["pnl"].iloc[0] == pytest.approx(19.6, abs=1e-12)


def test_one_lot_closed_by_several_sells() -> None:
    trades = log(
        [
            (0, "X", "buy", 3.0, 100.0, 0.3),
            (1, "X", "sell", 1.0, 101.0, 0.1),
            (2, "X", "sell", 2.0, 102.0, 0.2),
            (3, "X", "buy", 1.0, 103.0, 0.0),
        ]
    )
    rt = match_round_trips(trades, DAYS)
    assert list(rt["qty"]) == [1.0, 2.0]
    assert list(rt["entry_fee"]) == pytest.approx([0.1, 0.2], abs=1e-12)
    assert list(rt["pnl"]) == pytest.approx([1.0 - 0.2, 4.0 - 0.4], abs=1e-12)


def test_fills_off_the_calendar_have_no_bar_count() -> None:
    rt = match_round_trips(FOUR, DAYS[:3])  # day 3 is not on this calendar
    assert list(rt["bars_held"]) == [2, 1, -1]


def test_zero_and_negative_quantities_are_ignored() -> None:
    trades = log([(0, "X", "buy", 0.0, 100.0, 0.0), (1, "X", "sell", -1.0, 100.0, 0.0)])
    assert match_round_trips(trades).empty


def test_free_entry_has_a_zero_return() -> None:
    trades = log([(0, "X", "buy", 1.0, 0.0, 0.0), (1, "X", "sell", 1.0, 5.0, 0.0)])
    rt = match_round_trips(trades)
    assert (rt["pnl"].iloc[0], rt["return"].iloc[0]) == (5.0, 0.0)


@pytest.mark.parametrize(
    "trades", [pd.DataFrame(), FOUR.drop(columns=["fee"])], ids=["empty", "missing-fee"]
)
def test_unusable_trade_logs_give_an_empty_canonical_table(trades: pd.DataFrame) -> None:
    rt = match_round_trips(trades, DAYS)
    assert rt.empty
    assert tuple(rt.columns) == ROUND_TRIP_COLUMNS
    assert str(rt["entry_ts"].dt.tz) == "UTC"
    assert rt["bars_held"].dtype == "int64"


def test_normalise_round_trips_fills_missing_bar_counts() -> None:
    out = mx.normalise_round_trips(
        pd.DataFrame({"symbol": ["X"], "entry_ts": [day(0)], "exit_ts": [day(1)], "pnl": [1]})
    )
    assert tuple(out.columns) == ROUND_TRIP_COLUMNS
    assert out["bars_held"].tolist() == [-1]
    assert out["pnl"].dtype == "float64"
