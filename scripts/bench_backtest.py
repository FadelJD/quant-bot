"""Wall time of the spec's backtest workload on synthetic data (spec section 9, plan 02c).

Workload: 3 strategies (``sma_cross``, ``boll_revert``, ``xs_rank``, each with its default
parameters), 20 symbols, 4 years of daily bars (2022-01-01 to 2025-12-31, 1 461 bars), synthetic
random walks with drift regimes. Each timing covers building the features and running the loop.
Target: under 60 s in total on a laptop.

Usage (identical in PowerShell and bash):

    uv run python scripts/bench_backtest.py               # time the workload
    uv run python scripts/bench_backtest.py --profile 25  # plus the cProfile top 25
    uv run python scripts/bench_backtest.py --budget 60   # exit 1 when the total is above 60 s
    uv run python scripts/bench_backtest.py --json        # one JSON summary on stdout

``xs_rank`` needs the ``ml`` extra (LightGBM). Without it the script times the other two and says
so. Model files from ``xs_rank`` go to a temporary folder. Wave 5 wraps this with
pytest-benchmark; this script is the number recorded in ``docs/handoff/02c.md``.
"""

from __future__ import annotations

import argparse
import cProfile
import io
import json
import pstats
import sys
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pandas as pd

from kestrel.backtest import Backtester
from kestrel.config import RunConfig, parse_run_config
from kestrel.data.synthetic import make_synthetic_ohlcv
from kestrel.errors import ConfigError
from kestrel.strategies.base import Strategy, build_strategy

STRATEGIES: tuple[str, ...] = ("sma_cross", "boll_revert", "xs_rank")
START = datetime(2022, 1, 1, tzinfo=UTC)


def make_frames(n_symbols: int = 20, n_bars: int = 1461) -> dict[str, pd.DataFrame]:
    """Deterministic synthetic daily bars: ``SYN00/USDT`` .. with varied drift and regimes."""
    frames: dict[str, pd.DataFrame] = {}
    for i in range(n_symbols):
        sym = f"SYN{i:02d}/USDT"
        frames[sym] = make_synthetic_ohlcv(
            seed=1000 + i,
            drift=0.05 + 0.05 * (i % 5),
            vol=0.5 + 0.05 * (i % 4),
            n=n_bars,
            start=START,
            symbol=sym,
            regime_length=90 + 10 * (i % 3),
        )
    return frames


def make_config(strategy: str) -> RunConfig:
    """Crypto daily run config over the benchmark window."""
    return parse_run_config(
        {
            "market": "crypto",
            "timeframe": "1d",
            "universe": "bench_20",
            "data": {"source": "synthetic"},
            "strategy": {"name": strategy},
            "backtest": {"start": "2022-01-01", "end": "2025-12-31"},
        },
        source="bench_backtest",
    )


def build(name: str, model_dir: Path) -> Strategy | None:
    """The strategy with default parameters, or None when its extra is missing."""
    params: dict[str, Any] = {"model_dir": str(model_dir)} if name == "xs_rank" else {}
    try:
        return build_strategy(name, params)
    except ConfigError as exc:
        print(f"skip  {name}: {exc}")
        return None


def run_workload(names: tuple[str, ...], frames: dict[str, pd.DataFrame]) -> dict[str, Any]:
    """Run each strategy once; return per-strategy and total wall times."""
    rows: list[dict[str, Any]] = []
    skipped: list[str] = []
    with tempfile.TemporaryDirectory(prefix="kestrel-bench-") as tmp:
        for name in names:
            strategy = build(name, Path(tmp) / "models")
            if strategy is None:
                skipped.append(name)
                continue
            t0 = time.perf_counter()
            result = Backtester(make_config(name), strategy, frames, run_id=f"bench-{name}").run()
            seconds = time.perf_counter() - t0
            rows.append(
                {
                    "strategy": name,
                    "seconds": round(seconds, 3),
                    "bars": int(result.metrics["n_bars"]),
                    "fills": int(result.metrics["n_trades"]),
                    "round_trips": int(result.metrics["n_round_trips"]),
                }
            )
            print(
                f"bench {name}: {seconds:.1f}s ({result.metrics['n_bars']} bars, "
                f"{result.metrics['n_trades']} fills)",
                flush=True,
            )
    total = sum(r["seconds"] for r in rows)
    return {"runs": rows, "skipped": skipped, "total_seconds": round(total, 3)}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="time the spec backtest workload")
    parser.add_argument("--symbols", type=int, default=20)
    parser.add_argument("--bars", type=int, default=1461, help="daily bars (1461 = 4 years)")
    parser.add_argument("--strategies", default=",".join(STRATEGIES))
    parser.add_argument("--profile", type=int, default=0, help="print the cProfile top N")
    parser.add_argument("--budget", type=float, default=0.0, help="fail above this many seconds")
    parser.add_argument("--json", action="store_true", help="print a JSON summary")
    args = parser.parse_args(argv)
    names = tuple(s.strip() for s in args.strategies.split(",") if s.strip())
    t0 = time.perf_counter()
    frames = make_frames(args.symbols, args.bars)
    print(
        f"workload: {len(names)} strategies x {args.symbols} symbols x {args.bars} daily bars "
        f"(data generated in {time.perf_counter() - t0:.1f}s)"
    )
    profiler = cProfile.Profile() if args.profile else None
    if profiler is not None:
        profiler.enable()
    summary = run_workload(names, frames)
    if profiler is not None:
        profiler.disable()
        for key in ("cumulative", "tottime"):
            buf = io.StringIO()
            pstats.Stats(profiler, stream=buf).sort_stats(key).print_stats(args.profile)
            print(f"--- cProfile top {args.profile} by {key} ---")
            print(buf.getvalue().strip())
    total = summary["total_seconds"]
    note = f" (skipped: {', '.join(summary['skipped'])})" if summary["skipped"] else ""
    ok = not args.budget or total <= args.budget
    budget = f" budget {args.budget:.0f}s {'ok' if ok else 'EXCEEDED'}" if args.budget else ""
    print(f"bench total: {total:.1f}s{budget}{note}")
    if args.json:
        print(json.dumps({**summary, "budget": args.budget or None, "ok": ok}, sort_keys=True))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
