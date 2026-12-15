"""The backtester on the committed fixtures, through ``run_backtest`` from a config alone (bars
through the data service, lot and minimum-notional rules from ``tests/fixtures/market_meta.json``),
with strict accounting on.

Every run is checked fill by fill against the spec's fill model (next open, slippage between the
5 bps base and the 50 bps cap, the configured fee, lot rounding, minimum notional, at most 5% of
the previous bar's volume) and bar by bar against the equity identity, replayed from the trade
log. Determinism: two runs saved to disk are byte-identical.
"""

from __future__ import annotations

import math
from datetime import date
from pathlib import Path

import pandas as pd
import pytest

from kestrel.backtest import Backtester, BacktestResult
from kestrel.backtest.runner import load_frames, run_backtest
from kestrel.config import RunConfig
from kestrel.strategies.base import build_strategy
from tests.helpers import fixture_market_meta, make_run_config
from tests.unit.backtest.support import assert_equity_identity

CASES = [
    ("fixtures_crypto", "sma_cross"),
    ("fixtures_crypto", "boll_revert"),
    ("fixtures_equities", "sma_cross"),
    ("fixtures_equities", "boll_revert"),
]


def config(preset: str, strategy: str) -> RunConfig:
    return make_run_config(preset, strategy={"name": strategy})


@pytest.fixture(scope="module")
def runs() -> dict[tuple[str, str], tuple[RunConfig, dict[str, pd.DataFrame], BacktestResult]]:
    out = {}
    for preset, strategy in CASES:
        cfg = config(preset, strategy)
        out[(preset, strategy)] = (cfg, load_frames(cfg), run_backtest(cfg, strict=True))
    return out


def check_fills(cfg: RunConfig, frames: dict[str, pd.DataFrame], res: BacktestResult) -> int:
    """Check every fill against the fill model; return the number of fills checked."""
    meta = fixture_market_meta(frames, cfg.market)
    calendar = pd.DatetimeIndex(res.equity_curve.index)
    fee_rate = cfg.backtest.fees.rate_bps / 1e4
    base = cfg.backtest.slippage.base_bps / 1e4
    cap = cfg.backtest.slippage.cap_bps / 1e4
    held: dict[str, float] = {}
    for t in res.trades.itertuples():
        bars = frames[t.symbol]
        row = bars.index.get_loc(t.ts_fill)
        # Next-open fill: the fill bar is the calendar bar after the decision bar.
        assert calendar.get_loc(t.ts_fill) == calendar.get_loc(t.ts_signal) + 1
        ref = float(bars["open"].iloc[row])
        slip = t.price / ref - 1 if t.side == "buy" else 1 - t.price / ref
        assert base - 1e-12 <= slip <= cap + 1e-12, (t.symbol, t.ts_fill, slip)
        assert t.fee == pytest.approx(t.qty * t.price * fee_rate, rel=1e-12)
        assert t.slippage_cost == pytest.approx(t.qty * ref * slip, rel=1e-9, abs=1e-9)
        # At most max_participation of the previous bar's volume.
        prev_volume = float(bars["volume"].iloc[row - 1])
        assert t.qty <= cfg.backtest.max_participation * prev_volume * (1 + 1e-9)
        m = meta[t.symbol]
        full_exit = t.side == "sell" and t.qty == pytest.approx(held.get(t.symbol, 0.0), rel=1e-9)
        if not full_exit:
            lots = t.qty / m.lot_step
            assert abs(lots - round(lots)) < 1e-6, (t.symbol, t.qty, m.lot_step)
            assert t.qty * ref >= m.min_notional - 1e-9
        held[t.symbol] = held.get(t.symbol, 0.0) + (t.qty if t.side == "buy" else -t.qty)
        assert held[t.symbol] >= -1e-9
    return len(res.trades)


@pytest.mark.parametrize(("preset", "strategy"), CASES)
def test_every_fill_follows_the_fill_model(
    runs: dict[tuple[str, str], tuple[RunConfig, dict[str, pd.DataFrame], BacktestResult]],
    preset: str,
    strategy: str,
) -> None:
    cfg, frames, res = runs[(preset, strategy)]
    assert check_fills(cfg, frames, res) > 10


@pytest.mark.parametrize(("preset", "strategy"), CASES)
def test_equity_identity_on_every_bar(
    runs: dict[tuple[str, str], tuple[RunConfig, dict[str, pd.DataFrame], BacktestResult]],
    preset: str,
    strategy: str,
) -> None:
    cfg, frames, res = runs[(preset, strategy)]
    n = assert_equity_identity(res.equity_curve, res.trades, frames, cfg.backtest.initial_cash)
    assert n == res.metrics["n_bars"] > 400


@pytest.mark.parametrize(("preset", "strategy"), CASES)
def test_totals_and_counts_agree_with_the_logs(
    runs: dict[tuple[str, str], tuple[RunConfig, dict[str, pd.DataFrame], BacktestResult]],
    preset: str,
    strategy: str,
) -> None:
    res = runs[(preset, strategy)][2]
    m, trades, rt = res.metrics, res.trades, res.round_trips
    assert m["n_trades"] == len(trades)
    assert m["n_round_trips"] == len(rt)
    assert m["fees_paid"] == pytest.approx(math.fsum(trades["fee"]), rel=1e-9)
    assert m["slippage_paid"] == pytest.approx(math.fsum(trades["slippage_cost"]), rel=1e-9)
    assert m["final_equity"] == pytest.approx(res.equity_curve["equity"].iloc[-1], rel=1e-12)
    if len(rt):
        assert m["hit_rate"] == pytest.approx(float((rt["pnl"] > 0).mean()), rel=1e-12)
    # Every unit sold was bought first, FIFO: matched quantity equals sold quantity.
    sold = trades.loc[trades["side"] == "sell", "qty"].sum()
    assert float(rt["qty"].sum()) == pytest.approx(float(sold), rel=1e-9)
    assert m["clamped_shorts"] == 0  # the shipped strategies are long-only
    assert set(trades["reason"]) <= {"signal", "rebalance"}


def test_determinism_two_runs_save_byte_identical_results(tmp_path: Path) -> None:
    cfg = config("fixtures_crypto", "sma_cross")
    saved = [run_backtest(cfg).save(tmp_path / f"run{k}") for k in range(2)]
    names = sorted(p.name for p in saved[0].iterdir())
    assert "result.json" in names and "events.jsonl" in names
    assert names == sorted(p.name for p in saved[1].iterdir())
    for name in names:
        assert (saved[0] / name).read_bytes() == (saved[1] / name).read_bytes(), name


def test_saved_result_loads_back_equal(
    runs: dict[tuple[str, str], tuple[RunConfig, dict[str, pd.DataFrame], BacktestResult]],
    tmp_path: Path,
) -> None:
    res = runs[("fixtures_equities", "sma_cross")][2]
    back = BacktestResult.load(res.save(tmp_path / "saved"))
    assert back.to_json() == res.to_json()
    assert back.events == res.events
    pd.testing.assert_frame_equal(back.equity_curve, res.equity_curve)
    pd.testing.assert_frame_equal(back.trades, res.trades)
    pd.testing.assert_frame_equal(back.round_trips, res.round_trips)


def test_windowed_runs_match_a_fresh_backtester(
    runs: dict[tuple[str, str], tuple[RunConfig, dict[str, pd.DataFrame], BacktestResult]],
) -> None:
    cfg, frames, full = runs[("fixtures_crypto", "boll_revert")]
    bt = Backtester(cfg, build_strategy("boll_revert"), frames)
    bt.run()
    windows = [(date(2024, 4, 1), date(2024, 9, 30)), (date(2025, 1, 1), date(2025, 6, 30))]
    for start, end in windows:
        again = bt.run(start, end)
        fresh = Backtester(cfg, build_strategy("boll_revert"), frames).run(start, end)
        assert again.metrics == fresh.metrics
        pd.testing.assert_frame_equal(again.trades, fresh.trades)
        assert again.equity_curve.index[0] == pd.Timestamp(start, tz="UTC")
        assert again.metrics["n_bars"] < full.metrics["n_bars"]


def test_xs_rank_runs_with_strict_accounting(tmp_path: Path) -> None:
    # The test job installs every extra (ci.yml), so xs_rank's LightGBM is there.
    cfg = make_run_config(
        "fixtures_crypto",
        strategy={"name": "xs_rank", "params": {"model_dir": (tmp_path / "models").as_posix()}},
    )
    frames = load_frames(cfg)
    res = run_backtest(cfg, frames=frames, strict=True)
    assert check_fills(cfg, frames, res) > 0
    assert assert_equity_identity(res.equity_curve, res.trades, frames, cfg.backtest.initial_cash)
