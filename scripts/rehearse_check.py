"""Seven simulated days of the paper loop, per strategy, with no network and no keys.

Runs ``LiveRunner`` on ``SimClock`` + ``MockAdapter`` over synthetic bars, with a temporary state
store and the null notifier, for ``sma_cross`` and ``boll_revert`` (the packaged quickstart config
with each strategy's own parameters), on daily bars (8 cycles) and hourly bars (169 cycles: the
window includes both boundary bars). Bars come through the data layer with ``purpose="live"``,
from the script's own temporary cache, so nothing is written into the checkout. Plan 03b's
``LiveRunner.rehearse`` exists; plan 04a's ``kestrel run --rehearse 7d`` wraps it.

Exits non-zero when:

- any cycle raises an unhandled exception;
- any cycle ends in a status other than ``ok``, ``halted`` or ``stale_skipped``;
- at the end, the broker's positions differ from the runner's local positions or from the state
  store's last snapshot, or a stored order disagrees with the broker's record of it;
- no cycle ran at all.

Usage (identical in PowerShell and bash):

    uv run python scripts/rehearse_check.py
    uv run python scripts/rehearse_check.py --days 3 --strategy sma_cross --timeframe 1d --verbose

Standard library plus kestrel only. Never touches a real adapter, paper included.
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
import tempfile
import time
import traceback
from bisect import bisect_right
from collections import Counter
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from kestrel.clock import SimClock
from kestrel.config import DataConfig, RunConfig, load_run_config, template_dir
from kestrel.data.service import DataService
from kestrel.data.universe import load_universe
from kestrel.execution.mock_adapter import MockAdapter
from kestrel.live.runner import LiveRunner
from kestrel.live.state import StateStore
from kestrel.logsetup import configure_logging
from kestrel.notify.base import NullNotifier
from kestrel.strategies.base import build_strategy

STRATEGIES = ("sma_cross", "boll_revert")
ALLOWED_STATUSES = frozenset({"ok", "halted", "stale_skipped"})
START = datetime(2025, 6, 2, tzinfo=UTC)
"""Rehearsal start: inside the synthetic history, on a Monday, far from any real date."""
QTY_TOLERANCE = 1e-9


class PriceFeed:
    """``(symbol, ts) -> close`` of the newest bar that has closed by ``ts`` (no lookahead)."""

    def __init__(self, frames: dict[str, Any], bar_seconds: int) -> None:
        self._bar = timedelta(seconds=bar_seconds)
        self._index = {s: [t.to_pydatetime() for t in f.index] for s, f in frames.items()}
        self._close = {s: [float(c) for c in f["close"].to_numpy()] for s, f in frames.items()}

    def __call__(self, symbol: str, ts: datetime) -> float:
        idx = self._index[symbol]
        i = bisect_right(idx, ts - self._bar) - 1
        if i < 0:
            raise ValueError(f"no closed bar for {symbol} at {ts.isoformat()}")
        return self._close[symbol][i]


def _config(strategy: str, state_dir: Path, timeframe: str) -> RunConfig:
    cfg = load_run_config(template_dir() / "quickstart_synthetic.yaml").with_strategy(strategy)
    cfg.timeframe = timeframe  # type: ignore[assignment]  # validated on assignment
    cfg.live.state_dir = state_dir
    cfg.notify.kind = "null"
    return cfg


def _positions_match(
    broker: dict[str, float], other: dict[str, float], label: str, problems: list[str]
) -> None:
    for symbol in sorted(set(broker) | set(other)):
        b, o = broker.get(symbol, 0.0), other.get(symbol, 0.0)
        if abs(b - o) > QTY_TOLERANCE:
            problems.append(f"{symbol}: broker {b} != {label} {o}")


def _orders_match(db: Path, run_id: str, adapter: MockAdapter, problems: list[str]) -> int:
    conn = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True)
    try:
        rows = conn.execute(
            "SELECT client_order_id, order_id, status FROM orders WHERE run_id=?", (run_id,)
        ).fetchall()
    finally:
        conn.close()
    for cid, oid, status in rows:
        if not oid:
            problems.append(f"order {cid}: stored without a broker order id (status {status})")
            continue
        broker = adapter.get_order(oid)
        if broker.client_order_id != cid:
            problems.append(
                f"order {cid}: broker order {oid} has client id {broker.client_order_id}"
            )
        if broker.status != status:
            problems.append(f"order {cid}: stored status {status} != broker {broker.status}")
    return len(rows)


def rehearse(strategy: str, days: int, timeframe: str, workdir: Path) -> tuple[bool, str]:
    """Run one rehearsal. Returns ``(ok, one-line summary)``."""
    state_dir = workdir / f"{strategy}-{timeframe}"
    cfg = _config(strategy, state_dir, timeframe)
    universe = load_universe(cfg.universe, template_dir() / "universes")
    bar = timedelta(seconds=cfg.bar_seconds)
    history_bars = 400
    data_cfg = DataConfig(
        source="synthetic",
        cache_dir=workdir / "cache",
        manifest_path=workdir / "manifest.json",
    )
    service = DataService.from_config(data_cfg, cfg.market, root=workdir, purpose="live")
    frames = service.get_universe_bars(
        universe.symbols,
        cfg.timeframe,
        START - bar * (history_bars + 50),
        START + timedelta(days=days + 2),
    )
    clock = SimClock(START)
    adapter = MockAdapter(
        market=cfg.market,
        clock=clock,
        price_feed=PriceFeed(frames, cfg.bar_seconds),
        bars=frames,
        initial_cash=cfg.backtest.initial_cash,
    )
    store = StateStore(state_dir / "kestrel.db", config_key=f"rehearse-{strategy}")
    run_id = f"{strategy}-{cfg.market}-rehearse-mock"
    runner = LiveRunner(
        cfg,
        strategy=build_strategy(
            strategy, cfg.strategy.params, timeframe=cfg.timeframe, universe=cfg.universe
        ),
        adapter=adapter,
        clock=clock,
        store=store,
        notifier=NullNotifier(),
        symbols=universe.symbols,
        run_id=run_id,
        history_bars=history_bars,
        reports_dir=workdir / "reports",
        data=service,
    )
    statuses: Counter[str] = Counter()
    problems: list[str] = []
    fills = 0
    # The last cycle runs just after the bar that closes at START + days.
    end = START + timedelta(days=days, seconds=cfg.live.cycle_offset_s)
    try:
        runner.start()
        while True:
            nxt = runner.next_cycle_time(clock.now())
            if nxt > end:
                break
            clock.sleep_until(nxt)
            summary = runner.run_cycle()
            status = str(summary.get("status"))
            statuses[status] += 1
            fills += int(summary.get("n_fills", 0) or 0)
            if status not in ALLOWED_STATUSES:
                problems.append(f"cycle {summary.get('bar_ts')}: status {status}")
        broker = {p.symbol: float(p.qty) for p in adapter.get_positions() if p.qty > 0}
        local = {s: q for s, q in runner.local_positions.items() if q > 0}
        stored = {str(p["symbol"]): float(p["qty"]) for p in store.positions()}
        _positions_match(broker, local, "local", problems)
        _positions_match(broker, stored, "stored", problems)
        n_orders = _orders_match(store.path, run_id, adapter, problems)
        equity = float(adapter.get_balance().equity)
    except Exception:  # noqa: BLE001 - the check reports any crash as a failure
        traceback.print_exc()
        return False, f"rehearse {strategy} {timeframe}: FAIL unhandled exception (see above)"
    finally:
        store.close()
    n_cycles = sum(statuses.values())
    if n_cycles == 0:
        problems.append("no cycle ran")
    counts = ", ".join(f"{k} {v}" for k, v in sorted(statuses.items())) or "none"
    line = (
        f"rehearse {strategy} {cfg.timeframe}: {n_cycles} cycles ({counts}), "
        f"{n_orders} orders, {fills} fills, {len(broker)} positions, final equity {equity:,.2f}"
    )
    if problems:
        return False, line + "; FAIL: " + "; ".join(problems)
    return True, line + "; broker, local and stored state match"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--days", type=int, default=7, help="simulated days (default 7)")
    parser.add_argument(
        "--strategy", action="append", choices=STRATEGIES, help="repeatable; default: both"
    )
    parser.add_argument(
        "--timeframe",
        action="append",
        choices=("1h", "4h", "1d"),
        help="repeatable; default: 1d and 1h",
    )
    parser.add_argument("--verbose", action="store_true", help="show the runner's log lines")
    args = parser.parse_args(argv)
    configure_logging(None, level="INFO" if args.verbose else "ERROR", console=args.verbose)
    ok = True
    with tempfile.TemporaryDirectory(prefix="kestrel-rehearse-", ignore_cleanup_errors=True) as tmp:
        for timeframe in args.timeframe or ("1d", "1h"):
            for strategy in args.strategy or STRATEGIES:
                started = time.perf_counter()
                passed, line = rehearse(strategy, args.days, timeframe, Path(tmp))
                print(f"{line} [{time.perf_counter() - started:.1f}s]")
                ok = ok and passed
    print("rehearse_check: ok" if ok else "rehearse_check: FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    # A Windows console or CI pipe may not be UTF-8; never crash on printing a message.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    sys.exit(main())
