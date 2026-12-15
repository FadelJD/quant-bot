"""Shared rig for the live-loop tests: a ``LiveRunner`` on ``SimClock`` + ``MockAdapter``.

Every loop in ``tests/unit/live/`` and ``tests/integration/live/`` runs on this rig, never on a
real adapter (plan 05 lane E, plan 03b hard rule). Bars are seeded synthetic random walks from
``tests.helpers``; the runner reads them through ``DataService`` over an in-memory
``FrameSource`` (D21), and the mock broker prices fills with the market calendar's close times,
exactly as ``LiveRunner.rehearse`` wires it.

A restart is modelled as a new process would see it: the old store connection is closed, and a
new strategy, store connection, data service and runner are built on the same files, the same
broker and the same clock.
"""

from __future__ import annotations

import contextlib
import sqlite3
import threading
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from functools import cache
from pathlib import Path
from typing import Any

import pandas as pd

from kestrel.clock import SimClock
from kestrel.config import TIMEFRAME_SECONDS, RunConfig
from kestrel.data.cache import Manifest, ParquetCache
from kestrel.data.schema import attach_meta, strip_internal
from kestrel.data.service import DataService
from kestrel.execution.mock_adapter import MockAdapter, Scenario
from kestrel.execution.protocol import Order, OrderRequest
from kestrel.execution.safety import client_order_id_matches
from kestrel.live.feed import CalendarPriceFeed, FrameSource
from kestrel.live.runner import LiveRunner
from kestrel.live.state import StateStore
from kestrel.notify.base import Alert
from kestrel.strategies.base import Strategy, build_strategy
from kestrel.types import MarketMeta
from tests.helpers import SYNTHETIC_SYMBOLS, make_run_config, synthetic_frames

START = datetime(2024, 3, 4, tzinfo=UTC)
"""A Monday at 00:00 UTC; the synthetic history ends here and continues after it."""
SYMBOLS: tuple[str, ...] = SYNTHETIC_SYMBOLS
RUN_ID = "live-test"


# --------------------------------------------------------------------------- bars and config


@cache
def _frames(
    timeframe: str, history: int, days_after: int, seed: int, vol: float
) -> dict[str, pd.DataFrame]:
    bar = timedelta(seconds=TIMEFRAME_SECONDS[timeframe])
    n = history + int(timedelta(days=days_after) / bar)
    return synthetic_frames(
        SYMBOLS, seed=seed, n=n, vol=vol, timeframe=timeframe, start=START - bar * history
    )


def live_frames(
    timeframe: str = "1h",
    *,
    history: int = 520,
    days_after: int = 10,
    seed: int = 7,
    vol: float = 0.4,
) -> dict[str, pd.DataFrame]:
    """Seeded bars for :data:`SYMBOLS`: ``history`` bars before :data:`START`, then more.

    The frames extend past any run on purpose: the data layer must never serve a bar that has
    not closed at the simulated time.
    """
    return {s: f.copy() for s, f in _frames(timeframe, history, days_after, seed, vol).items()}


def live_config(
    root: Path,
    *,
    strategy: str = "sma_cross",
    timeframe: str = "1h",
    params: dict[str, Any] | None = None,
    **overrides: Any,
) -> RunConfig:
    """A validated run config whose state, reports and artifacts live under ``root``."""
    live = {"state_dir": (root / "state").as_posix(), **overrides.pop("live", {})}
    return make_run_config(
        "synthetic",
        timeframe=timeframe,
        strategy={"name": strategy, "params": params or {}},
        live=live,
        notify={"kind": "null"},
        reports_dir=(root / "reports").as_posix(),
        artifacts_dir=(root / "artifacts").as_posix(),
        **overrides,
    )


def frame_data(
    cfg: RunConfig,
    frames: dict[str, pd.DataFrame],
    cache_dir: Path,
    *,
    prefill: bool = True,
    source: FrameSource | None = None,
) -> DataService:
    """``DataService`` (purpose live) over an in-memory source and a cache in ``cache_dir``."""
    cache = ParquetCache(cache_dir, Manifest(cache_dir / "manifest.json"))
    if prefill:
        for sym, frame in sorted(frames.items()):
            canonical = attach_meta(strip_internal(frame), sym, cfg.market, cfg.timeframe)
            cache.write(canonical, source=FrameSource.name, now=START)
    return DataService(
        source or FrameSource(frames, cfg.market), cache, market=cfg.market, purpose="live"
    )


# --------------------------------------------------------------------------- recording fakes


class RecordingNotifier:
    """Keeps every alert (thread-safe: the bot and the dead-man thread send too)."""

    name = "recording"

    def __init__(self) -> None:
        self.alerts: list[Alert] = []
        self._lock = threading.Lock()
        self.closed = 0

    def send(self, alert: Alert) -> bool:
        with self._lock:
            self.alerts.append(alert)
        return True

    def close(self, timeout: float = 5.0) -> None:
        self.closed += 1

    def of(self, type_: str) -> list[Alert]:
        with self._lock:
            return [a for a in self.alerts if a.type == type_]

    def titled(self, title: str) -> list[Alert]:
        with self._lock:
            return [a for a in self.alerts if a.title == title]


class RecordingAdapter:
    """A ``MockAdapter`` that records every order request; everything else is delegated."""

    def __init__(self, inner: MockAdapter) -> None:
        self.inner = inner
        self.market = inner.market
        self.name = inner.name
        self.requests: list[tuple[datetime, OrderRequest]] = []
        self.before_place: Callable[[OrderRequest], None] | None = None

    def place_order(self, req: OrderRequest) -> Order:
        self.requests.append((self.inner.clock.now(), req))
        if self.before_place is not None:
            self.before_place(req)
        return self.inner.place_order(req)

    def __getattr__(self, item: str) -> Any:
        return getattr(self.inner, item)


# --------------------------------------------------------------------------- clocks


class HookClock(SimClock):
    """A ``SimClock`` that runs callbacks when simulated time first reaches given instants.

    The loop sleeps through the clock between bars, so a hook models something that happens
    while the loop waits: ``kestrel halt`` from another terminal, a Telegram message, an outage.
    """

    def __init__(self, start: datetime) -> None:
        super().__init__(start)
        self._hooks: list[tuple[datetime, Callable[[], object]]] = []
        self.sleeps: list[datetime] = []

    def at(self, when: datetime, fn: Callable[[], object]) -> None:
        self._hooks.append((when, fn))
        self._hooks.sort(key=lambda h: h[0])

    def sleep_until(self, when: datetime) -> None:
        self.sleeps.append(when)
        while self._hooks and self._hooks[0][0] <= when:
            at, fn = self._hooks.pop(0)
            super().sleep_until(at)
            fn()
        super().sleep_until(when)


class FastClock:
    """A wall-clock stand-in whose sleeps return at once.

    Not a ``SimClock``, so ``serve`` treats it as the wall clock: it starts APScheduler for the
    report jobs and the dead-man thread, and watches the halt flag while it waits.
    """

    def __init__(self, start: datetime) -> None:
        self._now = start

    def now(self) -> datetime:
        return self._now

    def sleep_until(self, when: datetime) -> None:
        self._now = max(self._now, when)

    def advance(self, delta: timedelta) -> None:
        self._now = self._now + delta


# --------------------------------------------------------------------------- the rig


class Rig:
    """A runner on ``SimClock`` + ``MockAdapter`` with a file state store under ``root``."""

    def __init__(
        self,
        root: Path,
        *,
        strategy: str = "sma_cross",
        timeframe: str = "1h",
        params: dict[str, Any] | None = None,
        scenario: Scenario | None = None,
        frames: dict[str, pd.DataFrame] | None = None,
        cfg: RunConfig | None = None,
        clock: Any = None,
        meta: dict[str, MarketMeta] | None = None,
        prefill: bool = True,
        parity: bool = True,
        start: datetime = START,
        **runner_kw: Any,
    ) -> None:
        self.root = root
        self.cfg = cfg or live_config(root, strategy=strategy, timeframe=timeframe, params=params)
        self.frames = frames if frames is not None else live_frames(self.cfg.timeframe)
        self.clock = clock or SimClock(start)
        self.mock = MockAdapter(
            market=self.cfg.market,
            clock=self.clock,  # the protocol is all the mock needs
            price_feed=CalendarPriceFeed(self.frames, self.cfg.market, self.cfg.timeframe),
            bars=self.frames,
            initial_cash=self.cfg.backtest.initial_cash,
            scenario=scenario,
            meta=meta,
        )
        self.adapter = RecordingAdapter(self.mock)
        self.notifier = RecordingNotifier()
        self.db = root / "state" / "kestrel.db"
        self.cache_dir = root / "cache"
        self.parity = parity
        self.runner_kw = runner_kw
        self.data = frame_data(self.cfg, self.frames, self.cache_dir, prefill=prefill)
        self.runner = self.new_runner()

    # ------------------------------------------------------------------ building

    def strategy(self) -> Strategy:
        return build_strategy(
            self.cfg.strategy.name,
            self.cfg.strategy.params,
            timeframe=self.cfg.timeframe,
            universe=self.cfg.universe,
        )

    def new_runner(self, **kw: Any) -> LiveRunner:
        """A runner on a new store connection (the loop's own)."""
        store = StateStore.open(self.db, config_key="test")
        return LiveRunner(
            self.cfg,
            strategy=self.strategy(),
            adapter=self.adapter,
            clock=self.clock,
            store=store,
            notifier=self.notifier,
            symbols=SYMBOLS,
            run_id=RUN_ID,
            data=self.data,
            parity=self.parity,
            **{**self.runner_kw, **kw},
        )

    def restart(self, **kw: Any) -> LiveRunner:
        """Stop the process (close the store) and start a new one on the same files and broker.

        The data service is rebuilt on the same cache folder, as a new process would.
        """
        with contextlib.suppress(Exception):
            self.runner.store.close()
        self.data = frame_data(self.cfg, self.frames, self.cache_dir, prefill=False)
        self.runner = self.new_runner(**kw)
        self.runner.start()
        return self.runner

    def side_store(self, *, readonly: bool = False) -> StateStore:
        """Another connection on the loop's database (another process, the CLI, the bot)."""
        if readonly:
            return StateStore.open_readonly(self.db)
        return StateStore.open_existing(self.db, config_key="other")

    def close(self) -> None:
        with contextlib.suppress(Exception):
            self.runner.store.close()

    # ------------------------------------------------------------------ driving

    def cycle(self, n: int = 1, **kw: Any) -> list[dict[str, Any]]:
        """Run ``n`` cycles, each at its scheduled time (bar close plus the offset)."""
        out = []
        for _ in range(n):
            self.clock.sleep_until(self.runner.next_cycle_time(self.clock.now()))
            out.append(self.runner.run_cycle(**kw))
        return out

    def until_positions(self, limit: int = 48) -> int:
        """Cycle until the runner holds something; returns the cycles run."""
        for i in range(limit):
            if self.runner.book:
                return i
            self.cycle()
        raise AssertionError(f"no position after {limit} cycles")

    # ------------------------------------------------------------------ reading

    def broker(self) -> dict[str, Decimal]:
        return {p.symbol: p.qty for p in self.mock.get_positions() if p.qty > 0}

    def problems(self) -> list[str]:
        """Broker, runner and store disagree (positions, stored orders vs the broker)."""
        return list(self.runner.rehearsal_summary(START, self.clock.now())["problems"])

    def raw(self, sql: str, params: tuple[Any, ...] = ()) -> list[tuple[Any, ...]]:
        return raw(self.db, sql, params)

    def event_types(self) -> list[str]:
        return [r[0] for r in self.raw("SELECT type FROM events ORDER BY id")]

    def events(self, type_: str) -> list[dict[str, Any]]:
        with self.side_store(readonly=True) as s:
            return s.events(RUN_ID, (type_,))


def raw(db: Path, sql: str, params: tuple[Any, ...] = ()) -> list[tuple[Any, ...]]:
    """Run one read-only SQL statement on ``db`` with a fresh connection."""
    conn = sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro", uri=True)
    try:
        return list(conn.execute(sql, params).fetchall())
    finally:
        conn.close()


def store_vs_broker(store: StateStore, run_id: str, mock: MockAdapter) -> list[str]:
    """Every stored order against the broker's record, and every broker order against the store.

    Compares client id, status, filled quantity, average fill price and fee (exact ``Decimal``),
    and the sum of stored fills per order with the broker's filled quantity.
    """
    problems: list[str] = []
    stored = {str(r["client_order_id"]): r for r in store.orders(run_id)}
    fills: dict[str, Decimal] = {}
    for f in store.fills(run_id):
        cid = str(f["client_order_id"])
        fills[cid] = fills.get(cid, Decimal(0)) + f["qty"]
    broker = list(mock._orders.values())
    for cid, row in stored.items():
        match = [o for o in broker if client_order_id_matches(cid, o.client_order_id)]
        if len(match) != 1:
            problems.append(f"{cid}: {len(match)} broker orders")
            continue
        o = match[0]
        if row["order_id"] != o.order_id:
            problems.append(f"{cid}: order id {row['order_id']} != {o.order_id}")
        if row["status"] != o.status:
            problems.append(f"{cid}: status {row['status']} != {o.status}")
        if row["filled_qty"] != o.filled_qty:
            problems.append(f"{cid}: filled {row['filled_qty']} != {o.filled_qty}")
        if row["avg_fill_price"] != o.avg_fill_price:
            problems.append(f"{cid}: price {row['avg_fill_price']} != {o.avg_fill_price}")
        if row["fee"] != o.fee:
            problems.append(f"{cid}: fee {row['fee']} != {o.fee}")
        if fills.get(cid, Decimal(0)) != o.filled_qty:
            problems.append(f"{cid}: stored fills {fills.get(cid)} != broker {o.filled_qty}")
    for o in broker:
        if not any(client_order_id_matches(cid, o.client_order_id) for cid in stored):
            problems.append(f"broker order {o.client_order_id} is not in the store")
    return problems


@contextlib.contextmanager
def patched(obj: Any, name: str, value: Any) -> Iterator[None]:
    """Set ``obj.name`` for the block, then put the original back."""
    original = getattr(obj, name)
    setattr(obj, name, value)
    try:
        yield
    finally:
        setattr(obj, name, original)
