"""Spec 9 "Performance target": 3 strategies, 20 symbols, 4 years of daily bars, under 60 seconds
in total. Synthetic bars (the same workload as ``scripts/bench_backtest.py``); each timing covers
building the features and running the event loop.

Run with ``uv run pytest -m benchmark --benchmark-only`` (the definition of done; CI's benchmark
job on Ubuntu). ``xs_rank`` needs the ``[ml]`` extra, which the locked environment installs.
"""

from __future__ import annotations

import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pandas as pd
import pytest

from kestrel.backtest import Backtester
from kestrel.config import RunConfig, parse_run_config
from kestrel.data.synthetic import make_synthetic_ohlcv
from kestrel.strategies.base import build_strategy

pytestmark = [pytest.mark.benchmark, pytest.mark.slow]

STRATEGIES = ("sma_cross", "boll_revert", "xs_rank")
N_SYMBOLS = 20
N_BARS = 1_461
"""Four years of daily bars, 2022-01-01 to 2025-12-31."""
BUDGET_S = 60.0
START = datetime(2022, 1, 1, tzinfo=UTC)


def spec_frames() -> dict[str, pd.DataFrame]:
    """20 seeded random walks with varied drift, volatility and regime length."""
    frames: dict[str, pd.DataFrame] = {}
    for i in range(N_SYMBOLS):
        symbol = f"SYN{i:02d}/USDT"
        frames[symbol] = make_synthetic_ohlcv(
            seed=1000 + i,
            drift=0.05 + 0.05 * (i % 5),
            vol=0.5 + 0.05 * (i % 4),
            n=N_BARS,
            start=START,
            symbol=symbol,
            regime_length=90 + 10 * (i % 3),
        )
    return frames


def spec_config(strategy: str) -> RunConfig:
    return parse_run_config(
        {
            "market": "crypto",
            "timeframe": "1d",
            "universe": "bench_20",
            "data": {"source": "synthetic"},
            "strategy": {"name": strategy},
            "backtest": {"start": "2022-01-01", "end": "2025-12-31"},
        },
        source="benchmark",
    )


def run_workload(frames: dict[str, pd.DataFrame], model_dir: Path) -> dict[str, dict[str, Any]]:
    """One backtest per strategy with default parameters; seconds and counts per strategy."""
    out: dict[str, dict[str, Any]] = {}
    for name in STRATEGIES:
        params: dict[str, Any] = {"model_dir": str(model_dir)} if name == "xs_rank" else {}
        strategy = build_strategy(name, params)
        t0 = time.perf_counter()
        result = Backtester(spec_config(name), strategy, frames, run_id=f"bench-{name}").run()
        out[name] = {
            "seconds": time.perf_counter() - t0,
            "bars": int(result.metrics["n_bars"]),
            "fills": int(result.metrics["n_trades"]),
        }
    return out


def test_spec_workload_runs_under_60_seconds(benchmark: Any, tmp_path: Path) -> None:
    frames = spec_frames()
    assert len(frames) == N_SYMBOLS and all(len(f) == N_BARS for f in frames.values())
    runs = benchmark.pedantic(
        run_workload, args=(frames, tmp_path / "models"), rounds=1, iterations=1
    )
    assert set(runs) == set(STRATEGIES)
    assert all(r["bars"] == N_BARS and r["fills"] > 0 for r in runs.values()), runs
    total = benchmark.stats.stats.max
    benchmark.extra_info.update(
        {name: round(r["seconds"], 2) for name, r in runs.items()} | {"budget_s": BUDGET_S}
    )
    assert total < BUDGET_S, f"spec workload took {total:.1f} s (budget {BUDGET_S:.0f} s)"
