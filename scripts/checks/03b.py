"""Re-run every "Done when" check of plan 03b (live paper loop and state store).

Standard library plus kestrel only. No network, no keys: every loop here runs on ``SimClock`` and
``MockAdapter`` over synthetic bars (the plan's hard rule); the Telegram bot runs on a recording
transport and a fake update source. One line per check; exit 1 if any check fails. From the repo
root:

    uv run python scripts/checks/03b.py
    uv run python scripts/checks/03b.py --fast    # skip ruff, mypy and lint-imports
    uv run python scripts/checks/03b.py --only crash-restart,lock

Done-when lines and the checks that cover them:

- A 7-day rehearsal for ``sma_cross`` and ``boll_revert`` completes with zero unhandled
  exceptions and every local order matching the mock broker's record: ``rehearse-7d``
  (``rehearse-never-real`` proves a paper config with ``adapter.kind: ccxt`` still only touches
  the mock; ``rehearse-equities`` runs daily equities on the NYSE calendar).
- Killing the rehearsal mid-cycle (hook) and restarting gives consistent state and no replay:
  ``crash-restart`` (every crash point, including inside the persist transaction) and
  ``persist-atomic``.
- A second instance on the same config is refused by the lock: ``lock`` (in process, another
  process, stale and recycled pids, SIGTERM release, ``serve`` refusing a second runner).
- An externally set halt flattens on the next cycle: ``external-halt`` (D13), with ``resume`` and
  ``halt-between-bars``.
- D06 ``open-modes``; D12 ``telegram-wiring``; D13 ``external-halt``; D17 ``scheduling`` and
  ``reports``; D21 ``data-layer``; D22 ``decimal-boundary``.
- Additions: I4 ``parity``, I5 ``rehearse-7d``, I6 ``heartbeat``, I8 ``schema-migrations``.
- Requests from other lanes: ``log-context`` (02g), ``state-restore`` (02b, 02d, 03d),
  ``orphans`` and ``universe-only`` (02e), ``data-layer`` (02a), ``telegram-wiring`` (02f),
  ``usage-by-model`` (03e).
- Plan items 1 to 13 beyond the above: ``error-policy``, ``stale-data``, ``reconcile-drift``,
  ``risk-halts``.
- The handoff note names the check closing each defect: ``handoff``.
- Static checks: ``ruff-check``, ``ruff-format``, ``mypy`` (whole tree), ``lint-imports``.
"""

from __future__ import annotations

import argparse
import ast
import contextlib
import inspect
import json
import logging
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd

import kestrel.live.scheduler as scheduler_mod
from kestrel.clock import RealClock, SimClock
from kestrel.config import DataConfig, RunConfig, Secrets, load_run_config, template_dir
from kestrel.data.cache import Manifest, ParquetCache
from kestrel.data.schema import attach_meta, strip_internal
from kestrel.data.service import DataService
from kestrel.errors import AdapterError, ConfigError
from kestrel.execution.mock_adapter import BarPriceFeed, MockAdapter, Scenario
from kestrel.execution.protocol import Order, OrderRequest
from kestrel.execution.safety import client_order_id, venue_client_order_id
from kestrel.live import (
    SCHEMA_VERSION,
    DeadManSwitch,
    InjectedCrashError,
    InstanceLock,
    KillSwitch,
    LiveRunner,
    ReportScheduler,
    StateStore,
    request_halt,
    resume_halt,
)
from kestrel.live.feed import FrameSource
from kestrel.live.heartbeat import heartbeat_age, read_heartbeat
from kestrel.live.parity import compare_targets
from kestrel.live.runner import summary_line
from kestrel.live.state import MIGRATIONS, CycleRecord
from kestrel.logsetup import configure_logging
from kestrel.notify.base import Alert
from kestrel.notify.bot import FakeUpdateSource
from kestrel.notify.telegram import RecordingTransport, StateReader
from kestrel.strategies.base import build_strategy, state_to_json
from kestrel.strategies.sma_cross import SmaCross

ROOT = Path(__file__).resolve().parents[2]
LIVE_SRC = ROOT / "src" / "kestrel" / "live"
START = datetime(2025, 6, 2, tzinfo=UTC)
"""A Monday inside the synthetic history."""
SYMBOLS = ("SYN1/USDT", "SYN2/USDT", "SYN3/USDT", "SYN4/USDT", "SYN5/USDT")
ALLOWED_STATUSES = frozenset({"ok", "halted", "stale_skipped"})
SCRATCH: Path
_FRAMES: dict[tuple[str, str], dict[str, pd.DataFrame]] = {}


class CheckError(Exception):
    """A check failed; the message is the one-line reason."""


def expect(cond: object, msg: str) -> None:
    """Raise CheckError with ``msg`` unless ``cond``."""
    if not cond:
        raise CheckError(msg)


def quiet_logging() -> None:
    """Errors only, and nowhere: the checks report through their own lines."""
    configure_logging(None, level="ERROR", console=False)
    logging.getLogger().addHandler(logging.NullHandler())


def scratch(name: str) -> Path:
    """A fresh folder under the run's scratch directory."""
    path = SCRATCH / name
    if path.exists():
        shutil.rmtree(path)
    path.mkdir(parents=True)
    return path


# --------------------------------------------------------------------------- fixtures


class RecordingNotifier:
    """Keeps every alert."""

    name = "recording"

    def __init__(self) -> None:
        self.alerts: list[Alert] = []
        self._lock = threading.Lock()

    def send(self, alert: Alert) -> bool:
        with self._lock:
            self.alerts.append(alert)
        return True

    def of(self, type_: str) -> list[Alert]:
        with self._lock:
            return [a for a in self.alerts if a.type == type_]


class RecordingAdapter:
    """A ``MockAdapter`` that records every order request (delegates everything else)."""

    def __init__(self, inner: MockAdapter) -> None:
        self.inner = inner
        self.market = inner.market
        self.name = inner.name
        self.requests: list[tuple[datetime, OrderRequest]] = []

    def place_order(self, req: OrderRequest) -> Order:
        self.requests.append((self.inner.clock.now(), req))
        return self.inner.place_order(req)

    def __getattr__(self, item: str) -> Any:
        return getattr(self.inner, item)


def config(timeframe: str = "1h", strategy: str = "sma_cross") -> RunConfig:
    cfg = load_run_config(template_dir() / "quickstart_synthetic.yaml").with_strategy(strategy)
    cfg.timeframe = timeframe  # type: ignore[assignment]  # validated on assignment
    cfg.notify.kind = "null"
    return cfg


def frames_for(timeframe: str, days_after: int = 10) -> dict[str, pd.DataFrame]:
    """Synthetic bars for the universe, history before ``START`` and ``days_after`` days after."""
    key = (timeframe, str(days_after))
    if key not in _FRAMES:
        root = SCRATCH / "synthetic"
        svc = DataService.from_config(
            DataConfig(source="synthetic", cache_dir=root / "cache", manifest_path=root / "m.json"),
            "crypto",
            root=root,
        )
        bar = timedelta(seconds=config(timeframe).bar_seconds)
        _FRAMES[key] = svc.get_universe_bars(
            SYMBOLS,
            timeframe,
            START - bar * 520,
            START + timedelta(days=days_after),
            now=START + timedelta(days=days_after + 1),
        )
    return {s: f.copy() for s, f in _FRAMES[key].items()}


def frame_data(
    cfg: RunConfig, frames: dict[str, pd.DataFrame], root: Path, *, prefill: bool = True
) -> DataService:
    cache = ParquetCache(root / "cache", Manifest(root / "cache" / "manifest.json"))
    if prefill:
        for sym, f in frames.items():
            cache.write(
                attach_meta(strip_internal(f), sym, cfg.market, cfg.timeframe),
                source="frames",
                now=START,
            )
    return DataService(FrameSource(frames, cfg.market), cache, market=cfg.market, purpose="live")


class Rig:
    """A runner on SimClock + MockAdapter with a file state store, rebuilt for restarts."""

    def __init__(
        self,
        name: str,
        *,
        timeframe: str = "1h",
        strategy: str = "sma_cross",
        scenario: Scenario | None = None,
        frames: dict[str, pd.DataFrame] | None = None,
        cfg: RunConfig | None = None,
        prefill: bool = True,
        parity: bool = True,
    ) -> None:
        self.root = scratch(name)
        self.cfg = cfg or config(timeframe, strategy)
        self.cfg.live.state_dir = self.root / "state"
        self.cfg.reports_dir = self.root / "reports"
        self.frames = frames if frames is not None else frames_for(self.cfg.timeframe)
        self.clock = SimClock(START)
        self.mock = MockAdapter(
            market="crypto",
            clock=self.clock,
            price_feed=BarPriceFeed(self.frames, bar_seconds=self.cfg.bar_seconds),
            bars=self.frames,
            initial_cash=self.cfg.backtest.initial_cash,
            scenario=scenario,
        )
        self.adapter = RecordingAdapter(self.mock)
        self.notifier = RecordingNotifier()
        self.db = self.root / "state" / "kestrel.db"
        self.prefill = prefill
        self.parity = parity
        self.data = frame_data(self.cfg, self.frames, self.root, prefill=prefill)
        self.runner = self.new_runner()

    def new_runner(self, **kw: Any) -> LiveRunner:
        store = StateStore.open(self.db, config_key="check")
        strategy = build_strategy(
            self.cfg.strategy.name,
            self.cfg.strategy.params,
            timeframe=self.cfg.timeframe,
            universe=self.cfg.universe,
        )
        return LiveRunner(
            self.cfg,
            strategy=strategy,
            adapter=self.adapter,
            clock=self.clock,
            store=store,
            notifier=self.notifier,
            symbols=SYMBOLS,
            run_id=f"{self.cfg.strategy.name}-check",
            data=self.data,
            parity=self.parity,
            **kw,
        )

    def cycle(self, n: int = 1, **kw: Any) -> list[dict[str, Any]]:
        out = []
        for _ in range(n):
            self.clock.sleep_until(self.runner.next_cycle_time(self.clock.now()))
            out.append(self.runner.run_cycle(**kw))
        return out

    def until_positions(self, limit: int = 72) -> None:
        for _ in range(limit):
            if self.runner.book:
                return
            self.cycle()
        raise CheckError(f"no position after {limit} cycles")

    def broker(self) -> dict[str, Decimal]:
        return {p.symbol: p.qty for p in self.mock.get_positions() if p.qty > 0}

    def consistent(self) -> list[str]:
        """Broker, runner and store agree; every stored order matches the broker."""
        summary = self.runner.rehearsal_summary(START, self.clock.now())
        return list(summary["problems"])

    def close(self) -> None:
        with contextlib.suppress(Exception):
            self.runner.store.close()


def raw(db: Path, sql: str, params: tuple[Any, ...] = ()) -> list[tuple[Any, ...]]:
    conn = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True)
    try:
        return list(conn.execute(sql, params).fetchall())
    finally:
        conn.close()


# --------------------------------------------------------------------------- I5 rehearsal


def check_rehearse_7d() -> str:
    sig = inspect.signature(LiveRunner.rehearse)
    names = list(sig.parameters)
    expect(names[:6] == ["cfg", "start", "duration", "frames", "scenario", "notifier"], names)
    expect(
        all(sig.parameters[n].kind is inspect.Parameter.KEYWORD_ONLY for n in names[1:]),
        "rehearse arguments after cfg must be keyword-only (frozen contract)",
    )
    lines = []
    for strategy in ("sma_cross", "boll_revert"):
        cfg = config("1h", strategy)
        started = time.perf_counter()
        summary = LiveRunner.rehearse(
            cfg,
            start=START,
            duration=timedelta(days=7),
            frames=frames_for("1h"),
            notifier=RecordingNotifier(),
        )
        for key in ("cycles", "statuses", "fills", "halts", "drift_events", "final_equity"):
            expect(key in summary, f"rehearse summary lacks {key}")
        expect(summary["cycles"] >= 168, f"{strategy}: {summary['cycles']} cycles in 7 days")
        bad = set(summary["statuses"]) - ALLOWED_STATUSES
        expect(not bad, f"{strategy}: statuses {summary['statuses']}")
        expect(summary["positions_match"], f"{strategy}: positions {summary['problems']}")
        expect(summary["orders_match"], f"{strategy}: orders {summary['problems']}")
        expect(summary["parity_drifts"] == 0, f"{strategy}: parity drift in a clean rehearsal")
        lines.append(f"{summary_line(summary)} [{time.perf_counter() - started:.1f}s]")
    print("    " + "\n    ".join(lines))
    return "sma_cross and boll_revert: 7 simulated days each, no exception, books and orders match"


def check_rehearse_equities() -> str:
    """Daily equities on the NYSE calendar: sessions only, early close, holiday skipped."""
    root = SCRATCH / "synthetic-eq"
    svc = DataService.from_config(
        DataConfig(source="synthetic", cache_dir=root / "cache", manifest_path=root / "m.json"),
        "equities",
        root=root,
    )
    start = datetime(2025, 6, 30, tzinfo=UTC)
    frames = svc.get_universe_bars(
        ["AAA", "BBB", "CCC", "DDD"],
        "1d",
        start - timedelta(days=900),
        start + timedelta(days=20),
        now=start + timedelta(days=30),
    )
    cfg = config("1d")
    cfg.market = "equities"
    summary = LiveRunner.rehearse(
        cfg, start=start, duration=timedelta(days=14), frames=frames, notifier=RecordingNotifier()
    )
    expect(summary["cycles"] == 9, f"{summary['cycles']} cycles for 9 NYSE sessions")
    expect(set(summary["statuses"]) == {"ok"}, f"{summary['statuses']}")
    expect(summary["positions_match"] and summary["orders_match"], summary["problems"])
    return (
        f"2 weeks of daily equities: 9 sessions (4 July skipped), {summary['orders']} orders, match"
    )


def check_rehearse_never_real() -> str:
    """A paper config naming a real adapter and source still rehearses on the mock only."""
    import kestrel.execution.alpaca_adapter as alpaca_mod
    import kestrel.execution.ccxt_adapter as ccxt_mod
    import kestrel.execution.factory as factory_mod
    import kestrel.notify.telegram as telegram_mod

    cfg = load_run_config(template_dir() / "paper_crypto.yaml")
    expect(cfg.adapter.kind == "ccxt" and cfg.data.source == "ccxt", "paper_crypto changed")
    touched: list[str] = []

    def refuse(what: str) -> Callable[..., Any]:
        def boom(*_a: Any, **_k: Any) -> Any:
            touched.append(what)
            raise AssertionError(f"rehearsal reached {what}")

        return boom

    saved = [
        (ccxt_mod.CcxtAdapter, "__init__", ccxt_mod.CcxtAdapter.__init__),
        (alpaca_mod.AlpacaAdapter, "__init__", alpaca_mod.AlpacaAdapter.__init__),
        (factory_mod, "build_adapter", factory_mod.build_adapter),
        (telegram_mod.PtbTransport, "__init__", telegram_mod.PtbTransport.__init__),
    ]
    try:
        for owner, attr, _ in saved:
            setattr(owner, attr, refuse(f"{getattr(owner, '__name__', owner)}.{attr}"))
        frames = {s: f for s, f in frames_for("1h").items() if s in SYMBOLS[:3]}
        summary = LiveRunner.rehearse(
            cfg,
            start=START,
            duration=timedelta(days=2),
            frames=frames,
            notifier=RecordingNotifier(),
        )
    finally:
        for owner, attr, original in saved:
            setattr(owner, attr, original)
    expect(not touched, f"rehearsal touched {touched}")
    expect(summary["positions_match"] and summary["orders_match"], summary["problems"])
    return (
        f"paper_crypto.yaml (adapter ccxt, data ccxt): {summary['cycles']} cycles on the mock; "
        "no real adapter, factory or Telegram transport constructed"
    )


# --------------------------------------------------------------------------- crash and restart


def _crash_once(point: int | str) -> str:
    rig = Rig(f"crash-{point}")
    try:
        rig.cycle(3)
        rig.until_positions()
        rid = rig.runner.run_id
        # Fresh cash at the broker: the crashed cycle rebalances, so it sends orders.
        rig.mock.cash += Decimal(30_000)
        before_cycles = {
            r[0] for r in raw(rig.db, "SELECT bar_ts FROM cycles WHERE run_id=?", (rid,))
        }
        n_requests = len(rig.adapter.requests)
        rig.clock.sleep_until(rig.runner.next_cycle_time(rig.clock.now()))
        crashed_bar = rig.runner._bar_ts_for(rig.clock.now()).isoformat()
        try:
            rig.runner.run_cycle(fail_after_step=point)  # type: ignore[arg-type]
        except InjectedCrashError:
            pass
        else:
            raise CheckError(f"fail_after_step={point} did not raise")
        expect(rig.notifier.of("info")[-1].title == "kestrel cycle crashed", "crash not notified")
        placed_in_crash = rig.adapter.requests[n_requests:]
        persisted = point in (6, 7)
        rows = raw(rig.db, "SELECT bar_ts FROM cycles WHERE run_id=?", (rid,))
        has_row = any(r[0] == crashed_bar for r in rows)
        expect(has_row == persisted, f"point {point}: cycle row present={has_row}")
        if not persisted:
            orphans = raw(
                rig.db, "SELECT client_order_id FROM orders WHERE bar_ts=?", (crashed_bar,)
            )
            events = raw(rig.db, "SELECT type FROM events WHERE bar_ts=?", (crashed_bar,))
            expect(not orphans and not events, f"point {point}: partial rows {orphans} {events}")
        # Every snapshot row has its equity row: no half-written cycle anywhere.
        half = raw(
            rig.db,
            "SELECT c.bar_ts FROM cycles c LEFT JOIN equity e ON e.run_id=c.run_id AND "
            "e.bar_ts=c.bar_ts WHERE c.snapshot=1 AND e.bar_ts IS NULL",
        )
        expect(not half, f"point {point}: snapshot without equity {half}")
        # Restart: a new process would open a new connection and build everything again.
        rig.runner.store.close()
        rig.clock.advance(timedelta(seconds=20))
        rig.runner = rig.new_runner()
        rig.runner.start()
        missed = raw(rig.db, "SELECT payload_json FROM events WHERE type='missed_bars'")
        if not persisted:
            expect(missed and json.loads(missed[-1][0])["n"] == 1, f"point {point}: {missed}")
        else:
            expect(not missed, f"point {point}: missed bars logged after a complete cycle")
        n_after = len(rig.adapter.requests)
        rig.cycle(3)
        replayed = [
            r.client_order_id
            for _, r in rig.adapter.requests[n_after:]
            if crashed_bar[:19].replace("-", "").replace(":", "") in r.client_order_id
        ]
        expect(not replayed, f"point {point}: replayed {replayed}")
        after_rows = {r[0] for r in raw(rig.db, "SELECT bar_ts FROM cycles WHERE run_id=?", (rid,))}
        expect(
            (crashed_bar in after_rows) == persisted,
            f"point {point}: crashed bar cycle row after restart",
        )
        expect(before_cycles < after_rows, "no new cycles after the restart")
        problems = rig.consistent()
        expect(not problems, f"point {point}: {problems}")
        if placed_in_crash and not persisted:
            drift = raw(rig.db, "SELECT COUNT(*) FROM events WHERE type='reconcile_drift'")[0][0]
            expect(drift >= 1, f"point {point}: unpersisted fills were not reconciled as drift")
        return f"{point}:{len(placed_in_crash)}"
    finally:
        rig.close()


def check_crash_restart() -> str:
    done = [_crash_once(p) for p in (1, 2, 3, 4, 5, "persist", 6, 7)]
    sent = dict(d.split(":") for d in done)
    expect(
        all(int(sent[k]) > 0 for k in ("5", "persist", "6", "7")),
        f"the crashed cycles sent no orders, so the hook proved little: {sent}",
    )
    return (
        "crash after each step and inside the persist transaction, restart: previous or new "
        "state only, missed bar logged, no replay, broker/runner/store agree "
        f"(point:orders sent before the crash {', '.join(done)})"
    )


def check_persist_atomic() -> str:
    root = scratch("atomic")
    store = StateStore.open(root / "s.db")
    store.start_run("r", "x", "crypto", {}, START)
    good = CycleRecord(
        run_id="r",
        bar_ts=START,
        cycle_ts=START,
        status="ok",
        positions=[{"symbol": "A", "qty": Decimal("1.5"), "avg_cost": 2, "market_value": 3}],
        equity=Decimal(100),
        cash=Decimal(97),
        orders=[
            {"client_order_id": "c1", "symbol": "A", "side": "buy", "qty": 1, "status": "filled"}
        ],
        events=[{"type": "x", "ts": START.isoformat()}],
    )
    store.persist(good)
    bad = CycleRecord(
        run_id="r",
        bar_ts=START + timedelta(hours=1),
        cycle_ts=START + timedelta(hours=1),
        status="ok",
        positions=[{"symbol": "A", "qty": 2, "avg_cost": 2, "market_value": 4}],
        equity=Decimal(101),
        cash=Decimal(97),
        orders=[{"client_order_id": "c2", "symbol": "A", "side": "buy", "qty": 1, "status": "new"}],
        fills=[{"symbol": "A", "side": "buy", "qty": 1}],  # no price: fails mid-transaction
    )
    try:
        store.persist(bad)
    except KeyError:
        pass
    else:
        raise CheckError("a malformed fill did not fail")
    counts = {
        t: raw(root / "s.db", f"SELECT COUNT(*) FROM {t}")[0][0]
        for t in ("cycles", "orders", "fills", "equity", "positions_snapshot", "events")
    }
    expect(
        counts
        == {
            "cycles": 1,
            "orders": 1,
            "fills": 0,
            "equity": 1,
            "positions_snapshot": 1,
            "events": 1,
        },
        f"partial write: {counts}",
    )
    store.close()
    return "a cycle failing inside its transaction leaves the previous cycle intact: " + str(counts)


# --------------------------------------------------------------------------- lock

_HOLDER = """
import sys, time
from pathlib import Path
from contextlib import ExitStack
from kestrel.live.lock import InstanceLock
from kestrel.live.runner import LiveRunner
lock = InstanceLock(Path(sys.argv[1]))
with ExitStack() as stack:
    lock.acquire()
    stack.callback(lock.release)
    LiveRunner._install_sigterm(stack)
    print("held", flush=True)
    time.sleep(60)
"""


def check_lock() -> str:
    root = scratch("lock")
    path = root / "kestrel.lock"
    a, b = InstanceLock(path), InstanceLock(path)
    a.acquire()
    try:
        b.acquire()
        raise CheckError("a second lock in the same process was granted")
    except ConfigError:
        pass
    a.release()
    expect(not path.exists(), "release left the lock file")
    # Another process holds it: refused while alive; SIGTERM releases it.
    proc = subprocess.Popen(
        [sys.executable, "-c", _HOLDER, str(path)], stdout=subprocess.PIPE, text=True
    )
    try:
        expect(proc.stdout is not None and proc.stdout.readline().strip() == "held", "holder")
        try:
            InstanceLock(path).acquire()
            raise CheckError("a lock held by a live process was granted")
        except ConfigError as exc:
            expect(str(proc.pid) in str(exc), f"refusal does not name the pid: {exc}")
        if hasattr(signal, "SIGTERM") and os.name != "nt":
            proc.send_signal(signal.SIGTERM)
            proc.wait(10)
            expect(not path.exists(), "SIGTERM did not release the lock")
        else:  # pragma: no cover - Windows: terminate is a hard kill
            proc.kill()
            proc.wait(10)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(10)
    # A killed holder leaves a stale lock: reclaimed.
    dead = subprocess.Popen([sys.executable, "-c", "pass"])
    dead.wait(10)
    path.write_text(json.dumps({"pid": dead.pid, "started": 1.0}), encoding="utf-8")
    c = InstanceLock(path)
    c.acquire()
    c.release()
    # A live pid with another start time is a recycled pid: reclaimed. Our own pid from a
    # previous incarnation (a container restart): reclaimed.
    for doc in (
        {"pid": os.getppid() or 1, "started": 12345.0},
        {"pid": os.getpid(), "started": 1.0},
        os.getpid(),
    ):
        path.write_text(json.dumps(doc), encoding="utf-8")
        d = InstanceLock(path)
        d.acquire()
        d.release()
    # A second runner on the same state database is refused by serve().
    rig = Rig("lock-serve")
    try:
        holder = InstanceLock(rig.runner.store.lock_path)
        holder.acquire()
        second = rig.new_runner()
        try:
            second.serve(max_cycles=1)
            raise CheckError("serve() ran a second instance")
        except ConfigError:
            pass
        finally:
            second.store.close()
        holder.release()
        n = rig.runner.serve(max_cycles=2)
        expect(n == 2 and not rig.runner.store.lock_path.exists(), "serve did not release")
    finally:
        rig.close()
    return (
        "second lock refused in process and across processes (pid named); SIGTERM releases; "
        "dead, recycled and own-pid locks reclaimed; serve() refuses a second runner"
    )


# --------------------------------------------------------------------------- halts


def check_external_halt() -> str:
    rig = Rig("external-halt")
    try:
        rig.until_positions()
        held = rig.broker()
        other = StateStore.open_existing(rig.db, config_key="default")  # another process
        expect(request_halt(other, "manual stop", rig.clock.now()), "flag not set")
        expect(not request_halt(other, "second", rig.clock.now()), "second halt overwrote")
        n_req = len(rig.adapter.requests)
        summary = rig.cycle()[0]
        expect(summary["status"] == "halted", f"status {summary['status']}")
        expect(not rig.broker(), f"not flattened: {rig.broker()}")
        sells = rig.adapter.requests[n_req:]
        expect(
            {r.symbol for _, r in sells} == set(held)
            and all(r.side == "sell" and r.client_order_id.endswith("-9000") for _, r in sells),
            f"flatten orders {sells}",
        )
        expect(all(r.qty == held[r.symbol] for _, r in sells), "flatten quantity is not exact")
        stored = raw(
            rig.db, "SELECT reason, status FROM orders WHERE client_order_id LIKE '%-9000'"
        )
        expect(stored and all(r == ("risk_exit", "filled") for r in stored), f"stored {stored}")
        # Idle while halted: no further orders.
        n_req = len(rig.adapter.requests)
        statuses = [s["status"] for s in rig.cycle(3)]
        expect(statuses == ["halted"] * 3 and len(rig.adapter.requests) == n_req, statuses)
        # The same flatten id again (another process, a restart) is de-duplicated by the broker.
        sym, req = sells[0][1].symbol, sells[0][1]
        n_orders = len(rig.mock._orders)
        again = rig.mock.place_order(req)
        expect(len(rig.mock._orders) == n_orders, "a repeated flatten id created an order")
        expect(not rig.broker() and again.status == "filled", "a repeated flatten id sold twice")
        # The kill switch halt is idempotent: a second halt sends nothing.
        ks = KillSwitch(
            rig.adapter, other, rig.notifier, rig.clock, strategy="sma_cross", universe=SYMBOLS
        )
        expect(not ks.halt("again"), "halt while halted returned True")
        expect(ks.flatten_count == 0, "a second halt submitted orders")
        other.close()
        return (
            f"flag set by another connection; next cycle halted and sold {sorted(held)} with "
            f"deterministic -9000 ids (exact quantities); idle afterwards; repeat of {sym}'s id "
            "de-duplicated; second halt a no-op"
        )
    finally:
        rig.close()


def check_resume() -> str:
    rig = Rig("resume")
    try:
        rig.until_positions()
        other = StateStore.open_existing(rig.db)
        request_halt(other, "Owner Stop", rig.clock.now())
        rig.cycle()
        expect(not resume_halt(other, "wrong reason"), "resume with the wrong reason accepted")
        expect(other.get_halt()["halted"], "flag cleared by a wrong reason")
        expect(resume_halt(other, "  owner   stop "), "resume with the reason refused")
        summary = rig.cycle()[0]
        expect(summary["status"] == "ok", f"after resume: {summary['status']}")
        expect(not rig.runner.risk.halt.halted, "risk engine still halted")
        expect(
            raw(rig.db, "SELECT COUNT(*) FROM events WHERE type='resumed'")[0][0] == 1, "no event"
        )
        rig.cycle(24)
        expect(rig.runner.book, "trading did not resume")
        other.close()
        return "wrong reason refused; reason typed back (any case and spacing) resumes trading"
    finally:
        rig.close()


def check_halt_between_bars() -> str:
    rig = Rig("between")
    try:
        expect(rig.runner.halt_watch_s is None, "SimClock runner watches the wall clock")
        rig.until_positions()
        other = StateStore.open_existing(rig.db)
        request_halt(other, "urgent", rig.clock.now())
        # The loop's wait for the next bar, sliced every 10 minutes, sees the flag.
        rig.runner.halt_watch_s = 600.0
        nxt = rig.runner.next_cycle_time(rig.clock.now())
        n_req = len(rig.adapter.requests)
        rig.runner._wait_until(nxt)
        sold_at = [t for t, _ in rig.adapter.requests[n_req:]]
        expect(sold_at and max(sold_at) <= rig.clock.now() - timedelta(minutes=30), f"{sold_at}")
        expect(not rig.broker() and not rig.runner.book, "positions left")
        expect(not rig.runner.check_halt_now(), "flattened twice for one halt")
        events = raw(rig.db, "SELECT COUNT(*) FROM events WHERE type='halt_between_bars'")[0][0]
        expect(events == 1, f"{events} halt_between_bars events")
        summary = rig.cycle()[0]
        expect(summary["status"] == "halted" and not rig.consistent(), rig.consistent())
        real = LiveRunner(
            rig.cfg,
            strategy=rig.runner.strategy,
            adapter=rig.adapter,
            clock=RealClock(),
            store=rig.runner.store,
            notifier=rig.notifier,
            symbols=SYMBOLS,
            run_id="x",
        )
        expect(real.halt_watch_s == 30.0, "wall-clock runner does not watch the halt flag")
        other.close()
        return "a halt set between bars flattens within halt_watch_s (30 s on the wall clock), once"
    finally:
        rig.close()


def check_risk_halts() -> str:
    rig = Rig("risk-halts")
    try:
        rig.until_positions()
        rig.cycle(2)
        # A daily-loss breach: remove part of a position at the broker (equity falls ~5%).
        eq = rig.mock.get_balance().equity
        sym, qty = max(rig.broker().items(), key=lambda kv: kv[1] * rig.mock._price(kv[0]))
        value = qty * rig.mock._price(sym)
        cut = qty * min(Decimal("0.99"), (eq * Decimal("0.05")) / value)
        rig.mock.drift(sym, -cut)
        summary = rig.cycle()[0]
        flag = rig.runner.store.get_halt()
        expect(summary["status"] == "halted" and flag["kind"] == "daily_loss", f"{flag}")
        expect(flag["until_next_day"] and not rig.broker(), "daily loss did not flatten")
        expect(rig.notifier.of("halt"), "no halt alert")
        day = rig.clock.now().date()
        while rig.clock.now().date() == day:
            rig.cycle()
        lifted = raw(rig.db, "SELECT COUNT(*) FROM events WHERE type='halt_lifted'")[0][0]
        expect(lifted == 1 and not rig.runner.store.get_halt()["halted"], "not lifted next day")
        return f"daily-loss breach flattened at once and lifted at the next UTC day ({sym})"
    finally:
        rig.close()


# --------------------------------------------------------------------------- errors


def check_error_policy() -> str:
    rig = Rig("errors", scenario=Scenario(fail_calls=["get_positions"] * 5))
    with contextlib.suppress(AdapterError):
        rig.runner.start()
    rig.mock.scenario.fail_calls = []
    rig.runner = rig.new_runner()
    rig.until_positions()
    held = rig.broker()
    rig.mock.scenario.fail_calls = ["get_positions"] * 5
    statuses = [s["status"] for s in rig.cycle(5)]
    expect(statuses == ["adapter_error"] * 5, f"statuses {statuses}")
    flag = rig.runner.store.get_halt()
    expect(flag["halted"] and flag["kind"] == "adapter_errors", f"no streak halt: {flag}")
    expect(rig.notifier.of("adapter_error_streak"), "no adapter_error_streak alert")
    expect(rig.broker() == held, "an adapter-error halt sold positions")
    zero = raw(rig.db, "SELECT COUNT(*) FROM equity WHERE CAST(equity AS REAL) = 0")[0][0]
    expect(zero == 0, "an adapter-error cycle wrote a zero equity")
    expect(rig.runner.store.positions(), "the previous snapshot was lost")
    status = rig.cycle()[0]["status"]
    expect(status == "halted" and rig.broker() == held, f"halted cycle sold: {status}")
    resume_halt(rig.runner.store, flag["reason"])
    expect(rig.cycle()[0]["status"] == "ok", "no recovery after resume")
    # DataError skips the bar: a source that has nothing.
    empty = Rig("errors-data", frames=frames_for("1h"))
    empty.runner.data = DataService(
        FrameSource({}, "crypto"),
        ParquetCache(empty.root / "c2", Manifest(empty.root / "c2" / "m.json")),
        market="crypto",
        purpose="live",
    )
    s = empty.cycle()[0]
    expect(s["status"] == "data_error", f"data error status {s['status']}")
    empty.close()
    # Anything else: logged, notified, re-raised.
    boom = Rig("errors-boom")

    def explode(_ctx: Any) -> dict[str, float]:
        raise ZeroDivisionError("strategy bug")

    boom.runner.strategy.on_bar = explode  # type: ignore[method-assign]
    try:
        boom.cycle()
        raise CheckError("an unexpected exception was swallowed")
    except ZeroDivisionError:
        pass
    expect(boom.notifier.of("info")[-1].title == "kestrel cycle crashed", "crash not notified")
    boom.close()
    rig.close()
    return (
        "5 adapter errors: adapter_error cycles, streak halt without selling, alert, snapshot "
        "kept; DataError skips; any other exception is notified and re-raised"
    )


class FilledLast:
    """A data layer whose SYN1 bars always end in a forward-filled (made-up) bar."""

    def __init__(self, inner: DataService | None) -> None:
        assert inner is not None
        self.inner = inner
        self.source = inner.source

    def get_bars(self, symbol: str, *args: Any, **kwargs: Any) -> pd.DataFrame:
        out = self.inner.get_bars(symbol, *args, **kwargs).copy()
        out["filled"] = False
        if symbol == "SYN1/USDT":
            out.iloc[-1, out.columns.get_loc("filled")] = True
        return out


def check_stale_data() -> str:
    frames = {s: f[f.index < pd.Timestamp(START)] for s, f in frames_for("1h").items()}
    rig = Rig("stale", frames=frames)
    try:
        statuses = [s["status"] for s in rig.cycle(4)]
        expect(statuses[0] == "ok", f"first cycle {statuses}")
        expect(statuses[1:] == ["stale_skipped"] * 3, f"statuses {statuses}")
        alerts = rig.notifier.of("stale_data")
        expect(len(alerts) == 1, f"{len(alerts)} stale alerts after 3 skips")
        # A filled (made-up) last bar is stale data too: the symbol sits the bar out.
        rig2 = Rig("stale-filled")
        rig2.runner.data = FilledLast(rig2.runner.data)
        rig2.cycle(3)
        events = [
            json.loads(p[0])
            for p in raw(rig2.db, "SELECT payload_json FROM events WHERE type='stale_data'")
        ]
        expect(
            any(e.get("symbols") == ["SYN1/USDT"] for e in events),
            f"filled bar not flagged {events}",
        )
        expect("SYN1/USDT" not in rig2.runner.store.last_signals(), "a filled bar was traded on")
        rig2.close()
        return "no new bar: skipped and counted, one alert after 3 skips; a filled last bar flagged"
    finally:
        rig.close()


def check_reconcile_drift() -> str:
    rig = Rig("drift")
    try:
        rig.until_positions()
        sym = sorted(rig.broker())[0]
        rig.mock.drift(sym, rig.broker()[sym] * Decimal("0.5"))
        rig.cycle()
        events = raw(rig.db, "SELECT payload_json FROM events WHERE type='reconcile_drift'")
        expect(events, "no reconcile_drift event")
        frac = json.loads(events[-1][0])["drift_fraction"]
        expect(frac > 0.01 and rig.notifier.of("reconcile_drift"), f"no alert at {frac:.2%}")
        expect(rig.runner.book == rig.broker(), "the broker's book was not adopted")
        # Below 1% of equity: an event, no alert.
        n = len(rig.notifier.of("reconcile_drift"))
        rig.mock.drift(sym, Decimal("0.0001"))
        rig.cycle()
        expect(len(rig.notifier.of("reconcile_drift")) == n, "alert below the 1% threshold")
        return f"drift of {frac:.1%} logged, alerted and adopted; small drift logged only"
    finally:
        rig.close()


def check_universe_only() -> str:
    rig = Rig("universe")
    try:
        rig.mock.set_position("JUNK/USDT", 3, 1)
        rig.mock.price_feed = _with_junk(rig.mock.price_feed)
        rig.until_positions()
        expect("JUNK/USDT" not in rig.runner.book, "a non-universe asset was adopted")
        other = StateStore.open_existing(rig.db)
        request_halt(other, "stop", rig.clock.now())
        rig.cycle()
        expect(rig.broker() == {"JUNK/USDT": Decimal(3)}, f"after halt: {rig.broker()}")
        skipped = raw(rig.db, "SELECT COUNT(*) FROM events WHERE type='flatten_skipped'")[0][0]
        expect(skipped >= 1, "no flatten_skipped event")
        other.close()
        return "only universe symbols are reconciled and flattened; others are left and logged"
    finally:
        rig.close()


def _with_junk(feed: Callable[[str, datetime], float]) -> Callable[[str, datetime], float]:
    def wrapped(symbol: str, ts: datetime) -> float:
        return 1.0 if symbol == "JUNK/USDT" else feed(symbol, ts)

    return wrapped


def check_orphans() -> str:
    rig = Rig("orphans", scenario=Scenario(timeout_symbols=list(SYMBOLS)))
    try:
        rig.cfg.live.order_timeout_s = 4
        rig.runner.store.close()
        rig.runner = rig.new_runner()
        rig.cycle(6)
        timed_out = raw(rig.db, "SELECT COUNT(*) FROM events WHERE type='order_timeout'")[0][0]
        expect(timed_out >= 1, "no order timed out under the timeout scenario")
        cancelled = raw(rig.db, "SELECT status FROM orders")
        expect(cancelled and all(r[0] == "cancelled" for r in cancelled), f"{cancelled}")
        # A stored order left open (cancel failed) is resolved by client id on restart, even
        # when the venue reports its shortened form.
        rig.mock.scenario.timeout_symbols = []
        rid = rig.runner.run_id
        cid = client_order_id("sma_cross", "SYN2/USDT", START, 77)
        short = venue_client_order_id(cid, "binance")
        expect(short != cid, "id not shortened")
        rig.mock.scenario.timeout_symbols = ["SYN2/USDT", "SYN3/USDT"]
        open_order = rig.mock.place_order(OrderRequest("SYN2/USDT", "buy", Decimal(1), short))
        rig.runner.store.record_execution(
            rid,
            orders=[
                {
                    "client_order_id": cid,
                    "order_id": open_order.order_id,
                    "symbol": "SYN2/USDT",
                    "side": "buy",
                    "qty": 1,
                    "status": "open",
                    "reason": "signal",
                    "bar_ts": START.isoformat(),
                }
            ],
        )
        # A kestrel order the store never saw (submitted just before a crash).
        unknown = rig.mock.place_order(
            OrderRequest(
                "SYN3/USDT", "buy", Decimal(1), client_order_id("sma_cross", "SYN3/USDT", START, 88)
            )
        )
        rig.mock.scenario.timeout_symbols = []
        rig.runner.store.close()
        rig.runner = rig.new_runner()
        rig.runner.start()
        expect(rig.mock.get_order(open_order.order_id).status == "cancelled", "stale not cancelled")
        expect(rig.mock.get_order(unknown.order_id).status == "cancelled", "unknown not cancelled")
        stored = rig.runner.store.order(cid)
        expect(stored is not None and stored["status"] == "cancelled", f"{stored}")
        events = {r[0] for r in raw(rig.db, "SELECT type FROM events")}
        expect("orphan_order_cancelled" in events, events)
        rig.cycle(2)
        expect(not rig.consistent(), rig.consistent())
        return (
            "timed-out orders cancelled and logged; on restart a stored open order (venue id "
            "form) and an unknown kestrel order are cancelled and recorded"
        )
    finally:
        rig.close()


# --------------------------------------------------------------------------- D06, D21, D22, I8


def check_open_modes() -> str:
    root = scratch("modes")
    missing = root / "nested" / "kestrel.db"
    for opener in (StateStore.open_readonly, StateStore.open_existing):
        try:
            opener(missing)
            raise CheckError(f"{opener.__name__} opened a missing file")
        except ConfigError as exc:
            expect("nothing was created" in str(exc), f"unclear error: {exc}")
    expect(not missing.parent.exists(), "a read opened a folder or file")
    store = StateStore.open(missing)
    store.set_halt(True, "x", START)
    store.close()
    ro = StateStore.open_readonly(missing)
    expect(ro.get_halt()["halted"] and ro.status()["halt"]["reason"] == "x", "read-only read")
    try:
        ro.set_halt(False, "", None)
        raise CheckError("a read-only store wrote")
    except ConfigError:
        pass
    ro.close()
    return "read-only and existing modes refuse a missing file and create nothing; open creates"


def check_schema_migrations() -> str:
    root = scratch("schema")
    fresh = StateStore.open(root / "fresh.db")
    expect(fresh.schema_version == SCHEMA_VERSION == MIGRATIONS[-1].version, "version")
    fresh.close()
    legacy = root / "legacy.db"
    conn = sqlite3.connect(legacy)
    for statement in MIGRATIONS[0].statements:
        conn.execute(statement)
    conn.execute("INSERT INTO runs VALUES('r','s','crypto','{}','t','t')")
    conn.execute("INSERT INTO cycles VALUES('r','2025-01-01T00:00:00+00:00','t','ok','{}','{}')")
    conn.execute("INSERT INTO equity VALUES('r','2025-01-01T00:00:00+00:00',1000.5,250.25)")
    conn.execute(
        "INSERT INTO positions_snapshot VALUES('r','2025-01-01T00:00:00+00:00','A',0.5,1500,750.25)"
    )
    conn.execute(
        "INSERT INTO fills(run_id,bar_ts,client_order_id,symbol,side,qty,price,fee,ts,reason) "
        "VALUES('r','b','c','A','buy',0.5,1500,0.75,'t','signal')"
    )
    conn.execute("INSERT INTO halt VALUES('k',0,'',NULL)")
    conn.commit()
    conn.close()
    try:
        StateStore.open_readonly(legacy)
        raise CheckError("read-only opened a legacy file")
    except ConfigError as exc:
        expect("upgrade" in str(exc), str(exc))
    store = StateStore.open(legacy)
    expect(store.schema_version == SCHEMA_VERSION, "legacy not migrated")
    types = {
        (t, r[1]): r[2]
        for t in ("orders", "fills", "positions_snapshot", "equity")
        for r in raw(legacy, f"PRAGMA table_info({t})")
    }
    money = [
        k
        for k, v in types.items()
        if k[1] in ("qty", "price", "fee", "equity", "cash", "avg_cost", "market_value")
        and v != "TEXT"
    ]
    expect(not money, f"money columns not TEXT: {money}")
    snap = store.last_snapshot("r")
    expect(snap is not None and snap.positions == {"A": Decimal("0.5")}, f"{snap}")
    expect(snap.equity == Decimal("1000.5") and snap.cash == Decimal("250.25"), "values lost")
    expect(store.fills("r")[0]["fee"] == Decimal("0.75"), "fill fee lost")
    # Export: a consistent single-file copy, taken while another connection writes.
    writer = StateStore.open_existing(legacy)
    writer.start_run("r2", "s", "crypto", {}, START)
    out = store.export(root / "backup" / "copy.db")
    writer.close()
    expect(raw(out, "PRAGMA integrity_check")[0][0] == "ok", "export is corrupt")
    expect(raw(out, "PRAGMA journal_mode")[0][0] == "delete", "export is not a single file")
    expect(raw(out, "SELECT COUNT(*) FROM runs")[0][0] == 2, "export missed committed rows")
    try:
        store.export(out)
        raise CheckError("export overwrote a file")
    except ConfigError:
        pass
    store.close()
    newer = root / "newer.db"
    conn = sqlite3.connect(newer)
    conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    conn.execute("INSERT INTO meta VALUES('schema_version','99')")
    conn.commit()
    conn.close()
    try:
        StateStore.open(newer)
        raise CheckError("a newer schema was opened")
    except ConfigError:
        pass
    return (
        f"meta.schema_version {SCHEMA_VERSION}; skeleton file migrated with values kept and money "
        "as TEXT; export is a consistent single file; newer schema refused"
    )


def check_decimal_boundary() -> str:
    root = scratch("decimal")
    store = StateStore.open(root / "d.db")
    store.start_run("r", "s", "crypto", {}, START)
    tricky = Decimal("123456789.123456789123")
    store.persist(
        CycleRecord(
            run_id="r",
            bar_ts=START,
            cycle_ts=START,
            status="ok",
            positions=[
                {"symbol": "A", "qty": Decimal("0.1"), "avg_cost": tricky, "market_value": 0.3}
            ],
            equity=tricky,
            cash=Decimal("0.1"),
        )
    )
    snap = store.last_snapshot("r")
    expect(
        snap is not None and snap.equity == tricky and snap.positions["A"] == Decimal("0.1"),
        f"decimal round trip {snap}",
    )
    expect(snap.market_values["A"] == Decimal("0.3"), "a float did not cross through its repr")
    store.close()
    # Source: no Decimal(str(...)) and every OrderRequest quantity comes from to_decimal.
    for path in sorted(LIVE_SRC.glob("*.py")):
        text = path.read_text(encoding="utf-8")
        expect("Decimal(str(" not in text, f"{path.name}: Decimal(str(...)) at the boundary")
        tree = ast.parse(text)
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "OrderRequest":
                qty = node.args[2] if len(node.args) > 2 else None
                ok = isinstance(qty, ast.Name) or (
                    isinstance(qty, ast.Call) and getattr(qty.func, "id", "") == "to_decimal"
                )
                expect(ok, f"{path.name}:{node.lineno}: order quantity not via to_decimal")
    # Behaviour: every order the loop sends is Decimal, on the lot grid or an exact exit.
    rig = Rig("decimal-rig")
    try:
        rig.cycle(48)
        expect(rig.adapter.requests, "no orders sent")
        for _, req in rig.adapter.requests:
            step = Decimal(str(rig.mock.market_meta(req.symbol).lot_step))
            on_grid = (req.qty / step) == (req.qty / step).to_integral_value()
            expect(isinstance(req.qty, Decimal), f"{req.client_order_id}: qty {type(req.qty)}")
            expect(on_grid or req.side == "sell", f"{req.client_order_id}: off-grid buy {req.qty}")
    finally:
        rig.close()
    return (
        "money stored as decimal text and read back exactly; order quantities are Decimal via "
        f"to_decimal (lot grid, exact exits); {len(rig.adapter.requests)} orders inspected"
    )


def check_data_layer() -> str:
    rig = Rig("d21", prefill=False)
    try:
        rig.cycle(6)
        expect("get_bars" not in rig.mock.calls, "the runner read bars from the adapter")
        log = rig.runner.data.fetch_log if rig.runner.data else []
        expect(
            sum(1 for case, _, _ in log if case == "tail") >= 5 * 5, f"no tail fetches: {log[:6]}"
        )
        expect(rig.runner.data is not None and rig.runner.data.purpose == "live", "purpose")
    finally:
        rig.close()

    class ResearchOnly(FrameSource):
        research_only = True

    rig2 = Rig("d21-yf")
    try:
        rig2.runner.data = DataService(
            ResearchOnly({}, "crypto"),
            ParquetCache(rig2.root / "c", Manifest(rig2.root / "c" / "m.json")),
            market="crypto",
        )
        try:
            rig2.runner.start()
            raise CheckError("a research-only source served a live run")
        except ConfigError:
            pass
    finally:
        rig2.close()
    cfg = config()
    cfg.data.source = "yfinance"
    try:
        DataService.from_config(cfg.data, "equities", root=SCRATCH, purpose="live")
        raise CheckError("yfinance accepted for a live run")
    except ConfigError:
        pass
    # Default: the configured data layer, purpose live.
    default = Rig("d21-default")
    try:
        default.runner.data = None
        default.cfg.data.cache_dir = default.root / "cache-default"
        default.cfg.data.manifest_path = default.root / "cache-default" / "m.json"
        default.runner.start()
        expect(default.runner.data is not None and default.runner.data.purpose == "live", "default")
    finally:
        default.close()
    return (
        "bars come through DataService (purpose live, incremental tail fetches), never the "
        "adapter; research-only sources refused"
    )


# --------------------------------------------------------------------------- D12, D17, reports


class GatedClock(SimClock):
    """SimClock whose ``sleep_until`` waits for the check thread to open the gate once."""

    def __init__(self, start: datetime) -> None:
        super().__init__(start)
        self.gate = threading.Semaphore(0)
        self.waiting = threading.Event()

    def sleep_until(self, when: datetime) -> None:
        self.waiting.set()
        if not self.gate.acquire(timeout=30):
            raise TimeoutError("gate never opened")
        self.waiting.clear()
        super().sleep_until(when)


def _wait(cond: Callable[[], bool], what: str, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if cond():
            return
        time.sleep(0.02)
    raise CheckError(f"timed out waiting for {what}")


def check_telegram_wiring() -> str:
    rig = Rig("telegram")
    clock = GatedClock(START)
    rig.clock = clock
    rig.mock.clock = clock
    rig.runner = rig.new_runner()
    transport = RecordingTransport()
    updates = FakeUpdateSource()
    secrets = Secrets(KESTREL_TELEGRAM_CHAT_ID="4242")
    result: dict[str, Any] = {}

    def serve() -> None:
        try:
            result["n"] = rig.runner.serve(
                secrets=secrets,
                telegram_transport=transport,
                telegram_updates=updates,
                max_cycles=40,
            )
        except BaseException as exc:  # noqa: BLE001 - reported by the check thread
            result["error"] = exc

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    try:
        _wait(lambda: rig.runner.bot is not None and rig.runner.bot.running, "bot start")
        updates.push("4242", "/status")
        updates.push("999", "/halt intruder")
        _wait(lambda: any(t.startswith("status") for _, t in transport.messages), "/status reply")
        side = StateStore.open_readonly(rig.db)
        cycles = 0
        while not rig.runner.book and cycles < 30:
            clock.gate.release()
            cycles += 1
            _wait(lambda c=cycles: rig.runner.cycles_run >= c, "a cycle")
        expect(rig.runner.book, "no position before the halt")
        expect(not side.get_halt()["halted"], "an unknown chat halted the bot")
        updates.push("4242", "/halt phone stop")
        _wait(lambda: side.get_halt()["halted"], "/halt to set the flag")
        expect(rig.runner.book, "the /halt callback traded on the bot thread")
        clock.gate.release()
        cycles += 1
        _wait(lambda: rig.runner.cycles_run >= cycles, "the halted cycle")
        expect(rig.runner.last_summary["status"] == "halted" and not rig.broker(), "no flatten")
        updates.push("4242", "/resume phone stop")
        _wait(lambda: not side.get_halt()["halted"], "/resume to clear the flag")
        side.close()
        for _ in range(40):
            clock.gate.release()
        thread.join(30)
        expect(not thread.is_alive(), "serve did not return")
        expect("error" not in result, f"serve raised {result.get('error')!r}")
        bot = rig.runner.bot
        expect(bot is not None and not bot.running, "bot still running after serve")
        expect(not rig.runner.store.lock_path.exists(), "lock not released")
        texts = [t for _, t in transport.messages]
        expect(all(chat == "4242" for chat, _ in transport.messages), "replied to another chat")
        expect(any(t.startswith("halt set") for t in texts), f"no /halt reply in {texts}")
        expect(any(t.startswith("resumed") for t in texts), f"no /resume reply in {texts}")
        return (
            "serve() starts the bot (own store connection), /halt only sets the flag and the next "
            "cycle flattens, /resume clears it, other chats ignored, bot stopped and lock released"
        )
    finally:
        for _ in range(50):
            clock.gate.release()
        thread.join(5)
        rig.close()


def check_scheduling() -> str:
    tree = ast.parse(Path(scheduler_mod.__file__).read_text(encoding="utf-8"))
    names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)} | {
        n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)
    }
    text = Path(scheduler_mod.__file__).read_text(encoding="utf-8")
    expect("DateTrigger" not in text and "run_cycle" not in names, "scheduler schedules cycles")
    src = inspect.getsource(LiveRunner)
    expect("self._loop(" in inspect.getsource(LiveRunner.serve), "serve does not use _loop")
    expect("self.serve(" in inspect.getsource(LiveRunner.run_forever), "run_forever")
    expect("self._loop(" in inspect.getsource(LiveRunner.run_until), "run_until")
    expect(src.count("sleep_until(") >= 1 and "apscheduler" not in src.lower(), "runner")
    # Cycle times come from the market calendar (+ cycle_offset_s).
    eq = config("1d")
    eq.market = "equities"
    rig = Rig("sched", cfg=eq)
    times = []
    t = datetime(2025, 7, 1, 22, 0, tzinfo=UTC)
    for _ in range(3):
        t = rig.runner.next_cycle_time(t)
        times.append(t.isoformat())
    rig.close()
    expect(
        times
        == [
            "2025-07-02T20:00:05+00:00",
            "2025-07-03T17:00:05+00:00",
            "2025-07-07T20:00:05+00:00",
        ],
        f"NYSE cycle times {times}",
    )
    crypto = Rig("sched-crypto")
    c = crypto.runner.next_cycle_time(START + timedelta(seconds=2))
    expect(c == START + timedelta(seconds=5), f"a bar closed 2 s ago must still get its cycle: {c}")
    crypto.close()
    # APScheduler: only the two report jobs, in display_tz; skipped under SimClock.
    sim = ReportScheduler(SimClock(START), daily=lambda _n: None, weekly=lambda _n: None)
    sim.start()
    expect(sim.simulated and sim.job_ids() == [], "APScheduler started under SimClock")
    real = ReportScheduler(
        RealClock(),
        daily=lambda _n: None,
        weekly=lambda _n: None,
        daily_time="08:00",
        weekly_day="mon",
        display_tz="Asia/Bangkok",
    )
    real.start()
    try:
        expect(real.job_ids() == ["daily_report", "weekly_report"], f"jobs {real.job_ids()}")
        nxt = real.next_run_times()
        daily = nxt["daily_report"]
        weekly = nxt["weekly_report"]
        expect(daily is not None and (daily.hour, daily.minute) == (1, 0), f"daily at {daily}")
        bangkok = weekly.astimezone(ZoneInfo("Asia/Bangkok")) if weekly else None
        expect(bangkok is not None and bangkok.weekday() == 0 and bangkok.hour == 8, f"{weekly}")
    finally:
        real.shutdown()
    return (
        "one cycle loop on the clock (NYSE early close and holidays respected, offset kept); "
        "APScheduler holds only the daily (01:00 UTC = 08:00 Bangkok) and Monday weekly jobs"
    )


def check_reports() -> str:
    rig = Rig("reports", timeframe="4h")
    calls: list[tuple[Any, ...]] = []

    def renderer(*args: Any) -> Path:
        calls.append(args)
        out = Path(args[2])
        out.write_text("<html>report</html>", encoding="utf-8")
        return out

    rig.runner = rig.new_runner(report_renderer=renderer)
    try:
        n = rig.runner.serve(until=START + timedelta(days=7))
        daily = rig.notifier.of("daily_report")
        weekly = rig.notifier.of("weekly_report")
        expect(len(daily) == 7, f"{len(daily)} daily reports in 7 days")
        body = daily[-1].body
        for word in (
            "equity",
            "day pnl",
            "week pnl",
            "drawdown",
            "open positions",
            "trades in the last 24 h",
            "warnings",
        ):
            expect(word in body, f"daily report lacks {word!r}")
        expect(len(weekly) == 1 and weekly[0].attachment is not None, "weekly report")
        expect(len(calls) == 1 and len(calls[0]) == 4, f"renderer called with {calls}")
        store_arg, run_id, out_path, tz = calls[0]
        reads = [m for m in vars(StateReader) if not m.startswith("_")]
        expect(all(hasattr(store_arg, m) for m in reads) and run_id == rig.runner.run_id, "args")
        expect(isinstance(out_path, Path) and tz == rig.cfg.display_tz, "args")
        expect(rig.runner.store.latest_report() == out_path, "report not recorded for /report")
        fired_local = [a.title for a in daily]
        # A failing report never stops the loop.
        rig2 = Rig("reports-fail", timeframe="4h")

        def broken(*_a: Any) -> Path:
            raise RuntimeError("renderer broke")

        rig2.runner = rig2.new_runner(report_renderer=broken)
        n2 = rig2.runner.serve(until=START + timedelta(days=7))
        expect(n2 == n, "a failing weekly report stopped the loop")
        rig2.close()
        return (
            f"{n} cycles: daily reports {fired_local[0][-10:]}..{fired_local[-1][-10:]}, one "
            "weekly via render_live_report(store, run_id, out_path, display_tz); a failing "
            "report is logged only"
        )
    finally:
        rig.close()


# --------------------------------------------------------------------------- I4, I6


_GLOBAL_CALLS = [0]


class LeakyState(SmaCross):
    """sma_cross with state outside ``state()``: a module-level counter flips its targets."""

    name = "leaky_state"

    def on_bar(self, ctx: Any) -> dict[str, float]:
        _GLOBAL_CALLS[0] += 1
        targets = super().on_bar(ctx)
        return targets if _GLOBAL_CALLS[0] % 2 else {}


def check_parity() -> str:
    expect(not compare_targets({"A": 0.5}, {"A": 0.5}), "equal targets differ")
    expect(compare_targets({"A": 0.5}, {"A": 0.5 + 1e-6}), "a 1e-6 difference passed")
    expect(compare_targets({"A": 0.5}, {}), "a missing symbol passed")
    rig = Rig("parity")
    try:
        rig.cycle(24)
        expect(
            raw(rig.db, "SELECT COUNT(*) FROM events WHERE type='parity_drift'")[0][0] == 0, "drift"
        )
        checks = rig.runner.parity.checks if rig.runner.parity else 0
        expect(checks >= 24, f"{checks} parity checks in 24 cycles")
        leaky = LeakyState(SmaCross.Params(fast=10, slow=30), timeframe="1h")
        rig.runner.strategy = leaky
        rig.cycle(4)
        n = raw(rig.db, "SELECT COUNT(*) FROM events WHERE type='parity_drift'")[0][0]
        expect(n >= 2 and rig.notifier.of("parity_drift"), f"{n} drifts, no alert")
        return (
            f"{checks} clean shadow steps; a strategy with state outside state() drifts "
            f"({n} events, alerted)"
        )
    finally:
        rig.close()


def check_heartbeat() -> str:
    rig = Rig("heartbeat")
    try:
        rig.cycle(3)
        doc = read_heartbeat(rig.cfg.live.heartbeat_file)
        expect(doc is not None, "no heartbeat file")
        expect(doc["last_bar_ts"] == rig.runner.last_summary["bar_ts"], f"{doc}")
        expect(heartbeat_age(rig.cfg.live.heartbeat_file, rig.clock.now()) == timedelta(0), "age")
        notifier = RecordingNotifier()
        clock = SimClock(START)
        dm = DeadManSwitch(
            notifier, clock, bar_seconds=3600, bars=3, run_id="x", check_every_s=0.02
        )
        clock.advance(timedelta(hours=3))
        expect(not dm.check(), "alert before 3 bars")
        clock.advance(timedelta(minutes=1))
        expect(dm.check() and not dm.check(), "one alert per silence")
        dm.beat()
        clock.advance(timedelta(hours=4))
        dm.start()
        _wait(lambda: len(notifier.of("dead_man")) == 2, "timer thread alert", 5)
        dm.stop()
        alert = notifier.of("dead_man")[0]
        expect(alert.level == "critical", "dead_man not critical")
        return (
            "heartbeat rewritten each cycle with the last bar; dead_man once per silence, "
            "re-armed, timer thread"
        )
    finally:
        rig.close()


# --------------------------------------------------------------------------- lane requests


def check_log_context() -> str:
    logs = scratch("logs")
    configure_logging(logs, level="INFO", console=False)
    rig = Rig("log-context")
    try:
        rig.cycle(2)
        rig.runner._report_scheduler()._run("daily_report", rig.clock.now())
        t = threading.Thread(target=rig.runner._report_scheduler()._run, args=("daily_report",))
        t.start()
        t.join()
        boom = rig.runner.strategy

        def explode(_ctx: Any) -> dict[str, float]:
            raise ValueError("boom")

        boom.on_bar = explode  # type: ignore[method-assign]
        with contextlib.suppress(ValueError):
            rig.cycle()
    finally:
        rig.close()
        quiet_logging()
    lines = [
        json.loads(ln) for f in sorted(logs.glob("*.jsonl")) for ln in f.read_text().splitlines()
    ]
    timed = [e for e in lines if e.get("event") == "cycle" and "duration_ms" in e]
    expect(len(timed) >= 2, "no timed('cycle') events")
    expect(all(e.get("run_id") == "sma_cross-check" and e.get("cycle_id") for e in timed), timed[0])
    daily = [e for e in lines if e.get("event") == "daily_report_sent"]
    expect(
        len(daily) == 2 and all(e.get("run_id") == "sma_cross-check" for e in daily),
        f"report job context {daily}",
    )
    crash = [e for e in lines if e.get("event") == "unhandled_exception"]
    expect(crash and crash[0].get("cycle_id") and crash[0].get("exc_type") == "ValueError", crash)
    run = StateStore.open_readonly(rig.db).run_info("sma_cross-check")
    expect(
        run
        and run["provenance"]
        and run["provenance"]["config_fingerprint"] == rig.cfg.fingerprint(),
        "provenance_json not filled",
    )
    return (
        "bind_run/bind_cycle on cycle and report-thread events, timed('cycle'), "
        "log_unhandled, provenance_json"
    )


def check_state_restore() -> str:
    cfg = config("1h", "boll_revert")
    rig = Rig("restore", cfg=cfg)
    try:
        rig.cycle(60)
        rid = rig.runner.run_id
        row = rig.runner.store.last_cycle(rid)
        expect(
            row is not None and row["strategy_state_json"] == state_to_json(rig.runner.strategy),
            "strategy state not persisted with state_to_json",
        )
        risk = json.loads(row["risk_state_json"])
        expect(risk == json.loads(json.dumps(rig.runner.risk.state())), "risk state not persisted")
        strategy_state = rig.runner.strategy.state()
        rig.runner.store.close()
        rig.runner = rig.new_runner()

        bound: list[str] = []
        rig.runner.strategy.bind_run = bound.append  # type: ignore[attr-defined]
        rig.runner.start()
        expect(bound == [rid], f"bind_run not called before restore: {bound}")
        expect(rig.runner.strategy.state() == strategy_state, "strategy state not restored")
        expect(rig.runner.risk.state()["peak_equity"] == risk["peak_equity"], "risk not restored")
        expect(rig.runner.history_bars >= rig.runner.bars_required + 100, "history too short")
        expect(rig.runner.risk.session_tz is None, "crypto rolls over at UTC")
        rig.cycle(2)
        expect(not rig.consistent(), rig.consistent())
        return (
            "strategy state via state_to_json, risk state, bind_run(run_id) before restore; "
            f"history {rig.runner.history_bars} bars >= warm-up + warmup_bars + 100"
        )
    finally:
        rig.close()


def check_usage_by_model() -> str:
    root = scratch("usage")
    store = StateStore.open(root / "u.db")
    store.add_llm_usage(START, "anthropic", "claude-opus-5-5", 100, 20, "narrative")
    store.add_llm_usage(START + timedelta(days=2), "anthropic", "claude-opus-5-5", 10, 2, "n")
    store.add_llm_usage(START + timedelta(days=2), "openai", "m2", 5, 1, "n")
    got = store.llm_usage_by_model_since(START + timedelta(days=1))
    expect(got == {"claude-opus-5-5": (10, 2), "m2": (5, 1)}, f"{got}")
    expect(store.llm_tokens_since(START) == 138, "llm_tokens_since")
    store.close()
    return "llm_usage_by_model_since: model -> (input, output) tokens since a time"


def check_handoff() -> str:
    text = (ROOT / "docs" / "handoff" / "03b.md").read_text(encoding="utf-8")
    headings = (
        "Summary line (goes to BUILD_LOG):",
        "Done",
        "Not done and why",
        "Defects closed",
        "Contract changes",
        "Dependency requests",
        "Owner decisions",
        "Smoke gate",
        "Requests for other owners",
        "Decisions",
    )
    missing = [h for h in headings if h not in text]
    expect(not missing, f"docs/handoff/03b.md lacks {missing}")
    for defect, check in (
        ("D06", "open-modes"),
        ("D12", "telegram-wiring"),
        ("D13", "external-halt"),
        ("D17", "scheduling"),
        ("D21", "data-layer"),
        ("D22", "decimal-boundary"),
    ):
        expect(defect in text and check in text, f"handoff does not tie {defect} to {check}")
    return "docs/handoff/03b.md has the template headings and names the check for each defect"


# --------------------------------------------------------------------------- static


def uv() -> str:
    path = shutil.which("uv")
    if path is None:
        raise CheckError("uv not on PATH")
    return path


def run(cmd: list[str]) -> str:
    env = {**os.environ, "NO_COLOR": "1", "PYTHONIOENCODING": "utf-8"}
    env.pop("VIRTUAL_ENV", None)
    proc = subprocess.run(
        cmd,
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=900,
        check=False,
    )
    if proc.returncode != 0:
        tail = " | ".join((proc.stdout + proc.stderr).strip().splitlines()[-4:])
        raise CheckError(f"`{' '.join(cmd[2:5])}` exited {proc.returncode}: {tail}")
    return proc.stdout


def check_ruff() -> str:
    run([uv(), "run", "--frozen", "ruff", "check", "."])
    return "ruff check . clean"


def check_format() -> str:
    run([uv(), "run", "--frozen", "ruff", "format", "--check", "."])
    return "ruff format --check . clean"


def check_mypy() -> str:
    run([uv(), "run", "--frozen", "mypy", "--strict"])
    return "mypy --strict clean on the whole tree"


def check_lint_imports() -> str:
    out = run([uv(), "run", "--frozen", "lint-imports"])
    expect(" 0 broken" in out, f"lint-imports: {out.strip()[-80:]}")
    return "lint-imports: contracts kept"


CHECKS: tuple[tuple[str, Callable[[], str], bool], ...] = (
    ("rehearse-7d", check_rehearse_7d, False),
    ("rehearse-equities", check_rehearse_equities, False),
    ("rehearse-never-real", check_rehearse_never_real, False),
    ("crash-restart", check_crash_restart, False),
    ("persist-atomic", check_persist_atomic, False),
    ("lock", check_lock, False),
    ("external-halt", check_external_halt, False),
    ("resume", check_resume, False),
    ("halt-between-bars", check_halt_between_bars, False),
    ("risk-halts", check_risk_halts, False),
    ("error-policy", check_error_policy, False),
    ("stale-data", check_stale_data, False),
    ("reconcile-drift", check_reconcile_drift, False),
    ("universe-only", check_universe_only, False),
    ("orphans", check_orphans, False),
    ("open-modes", check_open_modes, False),
    ("schema-migrations", check_schema_migrations, False),
    ("decimal-boundary", check_decimal_boundary, False),
    ("data-layer", check_data_layer, False),
    ("telegram-wiring", check_telegram_wiring, False),
    ("scheduling", check_scheduling, False),
    ("reports", check_reports, False),
    ("parity", check_parity, False),
    ("heartbeat", check_heartbeat, False),
    ("log-context", check_log_context, False),
    ("state-restore", check_state_restore, False),
    ("usage-by-model", check_usage_by_model, False),
    ("handoff", check_handoff, False),
    ("ruff-check", check_ruff, True),
    ("ruff-format", check_format, True),
    ("mypy", check_mypy, True),
    ("lint-imports", check_lint_imports, True),
)


@contextlib.contextmanager
def _scratch_dir() -> Iterator[Path]:
    with tempfile.TemporaryDirectory(prefix="kestrel-03b-", ignore_cleanup_errors=True) as tmp:
        yield Path(tmp)


def main(argv: list[str] | None = None) -> int:
    global SCRATCH
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--fast", action="store_true", help="skip ruff, mypy and lint-imports")
    parser.add_argument("--only", default="", help="comma-separated check names")
    parser.add_argument("--verbose", action="store_true", help="print tracebacks")
    args = parser.parse_args(argv)
    only = {n.strip() for n in args.only.split(",") if n.strip()}
    quiet_logging()
    failed = 0
    started_all = time.perf_counter()
    with _scratch_dir() as tmp:
        SCRATCH = tmp
        for name, fn, static in CHECKS:
            if (only and name not in only) or (args.fast and static and not only):
                continue
            started = time.perf_counter()
            try:
                detail = fn()
                print(f"PASS  {name}: {detail} [{time.perf_counter() - started:.1f}s]", flush=True)
            except Exception as exc:  # noqa: BLE001 - every failure is reported, not raised
                failed += 1
                print(f"FAIL  {name}: {type(exc).__name__}: {exc}", flush=True)
                if args.verbose:
                    traceback.print_exc()
    total = time.perf_counter() - started_all
    print(f"checks/03b: {'ok' if not failed else f'{failed} FAILED'} in {total:.1f}s")
    return 1 if failed else 0


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    sys.exit(main())
