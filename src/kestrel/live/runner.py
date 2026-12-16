"""LiveRunner: one cycle per bar close, reconcile first, never act on unreconciled state.

**Cycle** (spec section 13; the step numbers are what ``fail_after_step`` counts):

1. *Reconcile*: positions, balance and open orders from the adapter, diffed with the local book
   (universe symbols only). The broker wins; a ``reconcile_drift`` event records the diff and an
   alert goes out above ``live.drift_notify_fraction`` (1%) of equity. Stored orders that are
   still open are resolved by client id; kestrel orders the store does not know are cancelled.
   The reconciled equity is marked in the risk engine; a breach sets the halt flag.
2. *Halt flag*: the store's flag is the guard, whoever set it (a breach, ``kestrel halt``,
   ``/halt``). If set and positions exist, flatten now (D13; an adapter error streak halts
   without selling), then idle until the next cycle. A cleared flag re-arms the risk limits.
3. *Bars* through :class:`~kestrel.data.service.DataService` with ``purpose="live"`` (D21),
   incrementally: the runner keeps a window per symbol and asks for the tail. The newest bar
   must be newer than the last one acted on and not stale (``risk.stale_data_bars``); a filled
   (made-up) last bar is stale too. Skips are counted; an alert goes out every
   ``risk.stale_notify_after`` skips.
4. *Decide*: features, ``strategy.on_bar`` on the symbols the backtester would trade (a bar at
   ``ts`` and enough history, D18), the parity shadow step (I4), then risk sizing and limits.
5. *Execute*: sells before buys, idempotent client ids
   (``kst-<strategy>-<symbol>-<bar>-<n>``), poll until terminal or ``live.order_timeout_s``,
   then cancel and log. Buys are trimmed to the cash the broker reports after the sells.
6. *Persist* everything in one transaction keyed by ``(run_id, bar_ts)``.
7. *Summary* to the log, to Telegram only when something changed; heartbeat file (I6).

**Error policy**: an ``AdapterError`` counts toward the adapter error streak (which halts at
``risk.max_consecutive_adapter_errors``); a ``DataError`` skips the bar; anything else is caught
once, at the top of the cycle, logged with ``log_unhandled``, notified and re-raised so the
supervisor restarts the process. Whatever the cycle already knows is persisted on the first two.

**Restart safety**: :meth:`LiveRunner.start` restores the risk and strategy state and the book
from the last cycle row, resolves the previous run's open orders by client id, reconciles, and
logs ``missed_bars`` when bars closed while it was down. It never replays them.

**Scheduling** (D17): :meth:`run_forever` is the only cycle scheduler. It computes the next bar
close from the market calendar and sleeps through the clock, so rehearsals run the same loop on
``SimClock``. APScheduler runs the daily and weekly reports only (:mod:`kestrel.live.scheduler`).

**Hard rule**: kestrel's own checks only ever run this loop on ``SimClock`` and ``MockAdapter``
(:meth:`rehearse`). The owner starts it against a paper or sandbox adapter.
"""

from __future__ import annotations

import json
import signal
import tempfile
import threading
from collections import Counter
from collections.abc import Callable, Mapping
from contextlib import ExitStack
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import FrameType
from typing import Any, Literal

import pandas as pd

from kestrel.clock import Clock, SimClock, ensure_utc
from kestrel.config import RunConfig, Secrets
from kestrel.data.cache import Manifest, ParquetCache
from kestrel.data.calendar import MarketCalendar, calendar_for, expected_bars, last_closed_bar
from kestrel.data.schema import FILLED_COLUMN, attach_meta, strip_internal
from kestrel.data.service import DataService
from kestrel.errors import AdapterError, ConfigError, DataError, KestrelError
from kestrel.execution.mock_adapter import MockAdapter, Scenario
from kestrel.execution.money import to_decimal, to_float
from kestrel.execution.protocol import MarketAdapter, Order, OrderRequest
from kestrel.execution.safety import client_order_id, client_order_id_matches
from kestrel.features.builder import FeatureBuilder
from kestrel.ledger import provenance
from kestrel.live.feed import CalendarPriceFeed, FrameSource
from kestrel.live.heartbeat import DeadManSwitch, write_heartbeat
from kestrel.live.kill_switch import KillSwitch, request_halt, resume_halt
from kestrel.live.lock import InstanceLock
from kestrel.live.orders import fill_row, order_row, poll_orders
from kestrel.live.parity import (
    ParityMonitor,
    engine_requires,
    regime_labels,
    strategy_snapshot,
    tradable_symbols,
)
from kestrel.live.reconciler import Reconciler, ReconcileResult
from kestrel.live.rehearsal import orders_problems, positions_problems
from kestrel.live.reports import LiveReportRenderer, send_daily_report, send_weekly_report
from kestrel.live.scheduler import ReportScheduler
from kestrel.live.state import CycleRecord, StateStore
from kestrel.logsetup import bind_cycle, bind_run, get_logger, log_unhandled, timed, unbind_cycle
from kestrel.notify.base import Alert, ConsoleNotifier, Notifier, close_notifier
from kestrel.risk.breach import BREACH_KINDS, BreachKind
from kestrel.risk.engine import RiskEngine, session_tz_for
from kestrel.strategies.base import (
    STRATEGIES,
    BarContext,
    Fill,
    PositionView,
    Strategy,
    build_strategy,
    state_from_json,
    state_to_json,
    validate_targets,
)
from kestrel.types import MarketMeta, OrderIntent, default_meta

log = get_logger(__name__)

STEPS: tuple[str, ...] = ("reconcile", "halt", "bars", "decide", "execute", "persist", "summary")
"""Cycle steps in order; ``fail_after_step=k`` raises after step ``k`` (1-based)."""

CYCLE_STATUSES: tuple[str, ...] = ("ok", "halted", "stale_skipped", "data_error", "adapter_error")
"""Every status a cycle row can have."""

CrashPoint = int | Literal["persist"]
"""``1`` to ``7``: raise after that step; ``"persist"``: raise inside the step-6 transaction,
after every row is written and before the commit (proves the rollback)."""

HALT_WATCH_S = 30.0
"""On the wall clock, how often the loop checks the halt flag while it waits for the next bar."""

_FULL_EXIT = Decimal("0.999999999")
_FEE_BUFFER = Decimal("0.002")


class InjectedCrashError(RuntimeError):
    """Raised by the test-only ``fail_after_step`` hook (plan 03b item 13)."""


@dataclass
class _Cycle:
    """What one cycle has learned so far; persisted whatever happens next."""

    now: datetime
    bar_ts: datetime
    status: str = "ok"
    step: int = 0
    events: list[dict[str, Any]] = field(default_factory=list)
    orders: list[dict[str, Any]] = field(default_factory=list)
    fills: list[dict[str, Any]] = field(default_factory=list)
    signals: dict[str, float] = field(default_factory=dict)
    summary: dict[str, Any] = field(default_factory=dict)
    rec: ReconcileResult | None = None
    snapshot: list[dict[str, Any]] | None = None
    equity: Decimal | None = None
    cash: Decimal | None = None
    acted_bar: datetime | None = None
    adapter_errors: int = 0
    flattened: bool = False

    def event(self, type_: str, **payload: Any) -> dict[str, Any]:
        e = {"ts": self.now.isoformat(), "type": type_, **payload}
        self.events.append(e)
        return e


class LiveRunner:
    """Drive a strategy against an adapter, bar by bar, through risk and the state store."""

    def __init__(
        self,
        cfg: RunConfig,
        *,
        strategy: Strategy,
        adapter: MarketAdapter,
        clock: Clock,
        store: StateStore,
        notifier: Notifier,
        symbols: tuple[str, ...],
        run_id: str,
        calendar: MarketCalendar | None = None,
        history_bars: int = 400,
        reports_dir: Path | None = None,
        data: DataService | None = None,
        parity: bool = True,
        fail_after_step: CrashPoint | None = None,
        report_renderer: LiveReportRenderer | None = None,
        halt_watch_s: float | None = None,
    ) -> None:
        """Wire the runner. Nothing touches the broker or the data source until :meth:`start`.

        Args:
            cfg: Run config.
            strategy: The strategy instance (its state is restored on start).
            adapter: The broker (``MockAdapter`` in every kestrel check).
            clock: Time source (``SimClock`` in every kestrel check).
            store: The state store (one connection, used by the loop thread only).
            notifier: Alerts.
            symbols: The universe.
            run_id: Stable id of this paper run (a restart continues it).
            calendar: Market calendar; defaults by market.
            history_bars: Bars of history per symbol (raised to cover feature warm-up + 100).
            reports_dir: Where weekly reports go (``cfg.reports_dir`` by default).
            data: Bars source; by default ``DataService.from_config(cfg.data, cfg.market,
                purpose="live")`` built on :meth:`start` (D21).
            parity: Run the backtest/paper parity shadow step every cycle (I4).
            fail_after_step: Test-only crash injection, see :data:`CrashPoint`.
            report_renderer: Replaces 03c's ``render_live_report`` for the weekly report.
            halt_watch_s: Seconds between halt-flag checks while waiting for the next bar;
                default :data:`HALT_WATCH_S` on the wall clock and off on ``SimClock``.
        """
        self.cfg = cfg
        self.strategy = strategy
        self.adapter = adapter
        self.clock = clock
        self.store = store
        self.notifier = notifier
        self.symbols = tuple(sorted(symbols))
        self.run_id = run_id
        self.calendar = calendar or calendar_for(cfg.market)
        self.reports_dir = Path(reports_dir or cfg.reports_dir)
        self.data = data
        self.fail_after_step = fail_after_step
        self.report_renderer = report_renderer
        self.halt_watch_s = (
            halt_watch_s
            if halt_watch_s is not None
            else (None if isinstance(clock, SimClock) else HALT_WATCH_S)
        )
        self.bar_seconds = cfg.bar_seconds
        self.bar = timedelta(seconds=self.bar_seconds)
        self.requires = engine_requires(cfg, strategy)
        self.bars_required = max(FeatureBuilder.warmup(strategy.requires), 1) + max(
            int(strategy.warmup_bars()), 0
        )
        self.history_bars = max(
            int(history_bars), FeatureBuilder.warmup(self.requires) + 100, self.bars_required + 100
        )
        self.risk = RiskEngine(
            cfg.risk,
            initial_equity=cfg.backtest.initial_cash,
            session_tz=session_tz_for(cfg.market),
        )
        self.kill = KillSwitch(
            adapter,
            store,
            notifier,
            clock,
            strategy=strategy.name,
            universe=self.symbols,
            run_id=run_id,
            order_timeout_s=cfg.live.order_timeout_s,
            poll_interval_s=cfg.live.poll_interval_s,
        )
        self.features = FeatureBuilder(per_year=cfg.annualisation)
        self.parity = ParityMonitor(cfg) if parity else None
        self.deadman = DeadManSwitch(
            notifier,
            clock,
            bar_seconds=self.bar_seconds,
            bars=cfg.live.dead_man_bars,
            run_id=run_id,
            context=self._bind_run,
        )
        self.heartbeat_path = cfg.live.heartbeat_file
        self.meta: dict[str, MarketMeta] = {}
        self._book: dict[str, Decimal] = {}
        # Weighted-average entry price per held symbol from kestrel's own fills, used when the
        # venue reports no cost basis (spot venues through CCXT report 0; D11), and the quantity
        # it covers.
        self._costs: dict[str, Decimal] = {}
        self._cost_qty: dict[str, Decimal] = {}
        self._cash: Decimal | None = None
        self._marks: dict[str, Decimal] = {}
        self._windows: dict[str, pd.DataFrame] = {}
        self._last_acted_bar: datetime | None = None
        self._bar_index = 0
        self._stale_streak = 0
        self._last_status: str | None = None
        self._between_bars_flattened: str | None = None
        self.cycles_run = 0
        self.missed_bars = 0
        self.statuses: Counter[str] = Counter()
        self.orders_sent = 0
        self.fills_seen = 0
        self.last_summary: dict[str, Any] = {}
        self.bot: Any | None = None
        """The Telegram bot while :meth:`serve` runs it."""
        self._started = False

    # ------------------------------------------------------------------ views

    @property
    def local_positions(self) -> dict[str, float]:
        """The runner's book (universe symbols with a position) as floats."""
        return {s: to_float(q) for s, q in sorted(self._book.items()) if q > 0}

    @property
    def local_cash(self) -> float | None:
        """Cash as last reconciled, or None before the first reconcile."""
        return to_float(self._cash) if self._cash is not None else None

    @property
    def book(self) -> dict[str, Decimal]:
        """The runner's book with exact quantities."""
        return {s: q for s, q in sorted(self._book.items()) if q > 0}

    def _bind_run(self) -> None:
        bind_run(self.run_id, strategy=self.strategy.name, market=self.cfg.market)

    def _ours(self, cid: str) -> bool:
        """Whether a broker-reported client id belongs to this strategy (any venue form)."""
        name = self.strategy.name
        prefix = f"kst-{name}-" if len(name) < 15 else f"kst-{name[:15]}"
        return cid.startswith(prefix)

    # ------------------------------------------------------------------ scheduling

    def _bar_ts_for(self, now: datetime) -> datetime:
        """Open time of the newest bar that has closed at ``now``."""
        stamp: datetime = last_closed_bar(self.cfg.market, self.cfg.timeframe, now).to_pydatetime()
        return stamp

    def next_cycle_time(self, after: datetime) -> datetime:
        """The first cycle time after ``after``: a bar close plus ``live.cycle_offset_s``.

        A bar that closed less than the offset ago still gets its cycle.
        """
        offset = timedelta(seconds=self.cfg.live.cycle_offset_s)
        close = self.calendar.next_bar_close(ensure_utc(after) - offset, self.cfg.timeframe)
        return close + offset

    def _missed_between(self, last_bar: datetime, now: datetime) -> int:
        """Bars that closed after ``last_bar`` but before the bar the next cycle will act on."""
        upcoming = self._bar_ts_for(self.next_cycle_time(now))
        lo, hi = last_bar + timedelta(seconds=1), upcoming - timedelta(seconds=1)
        if hi < lo:
            return 0
        grid = expected_bars(self.cfg.market, self.cfg.timeframe, lo, hi)
        if grid is None:
            return max(int((upcoming - last_bar).total_seconds() // self.bar_seconds) - 1, 0)
        return len(grid)

    # ------------------------------------------------------------------ lifecycle

    def start(self) -> None:
        """Register the run, restore state, resolve the previous run's orders, reconcile.

        Raises:
            ConfigError: The data source cannot serve a live run (yfinance), or the config is
                unusable.
            AdapterError: The broker cannot be reached for the first reconcile.
        """
        if self._started:
            return
        now = self.clock.now()
        self._bind_run()
        # A strategy that keeps files per run (xs_rank's models) learns the run id before its
        # state is restored, so a restart reloads its own files (03d request).
        bind = getattr(self.strategy, "bind_run", None)
        if callable(bind):
            bind(self.run_id)
        if self.data is None:
            self.data = DataService.from_config(self.cfg.data, self.cfg.market, purpose="live")
        if getattr(self.data.source, "research_only", False):
            raise ConfigError(
                f"data source {self.data.source.name} is research-only; it never serves a live run"
            )
        fingerprint = self.cfg.fingerprint()
        self.store.start_run(
            self.run_id,
            self.strategy.name,
            self.cfg.market,
            self.cfg.portable_dump(),
            now,
            provenance=provenance(fingerprint, None),
            config_fingerprint=fingerprint,
        )
        for s in self.symbols:
            try:
                self.meta[s] = self.adapter.market_meta(s)
            except KestrelError as exc:
                log.warning("market_meta_unavailable", symbol=s, error=str(exc))
                self.meta[s] = default_meta(s, self.cfg.market)
        events: list[dict[str, Any]] = []
        last = self.store.last_cycle(self.run_id)
        restored_risk = False
        if last:
            restored_risk = self._restore(last, now, events)
        if not restored_risk:
            balance = self.adapter.get_balance()
            self.risk = RiskEngine(
                self.cfg.risk,
                initial_equity=to_float(balance.equity),
                session_tz=session_tz_for(self.cfg.market),
            )
        cycle = _Cycle(now=now, bar_ts=self._bar_ts_for(now))
        self._reconcile(cycle)
        events.extend(cycle.events)
        self.store.record_execution(
            self.run_id, orders=cycle.orders, fills=cycle.fills, events=events
        )
        self.deadman.beat(now)
        self._started = True
        log.info(
            "runner_started",
            symbols=list(self.symbols),
            history_bars=self.history_bars,
            missed_bars=self.missed_bars,
        )

    def _restore(self, last: dict[str, Any], now: datetime, events: list[dict[str, Any]]) -> bool:
        """Restore strategy, risk and book from the last cycle row; log missed bars."""
        restored_risk = False
        try:
            state_from_json(self.strategy, last.get("strategy_state_json") or "{}")
        except (ConfigError, ValueError, TypeError) as exc:
            log.warning("strategy_state_unreadable", error=str(exc))
            events.append({"ts": now.isoformat(), "type": "state_unreadable", "what": "strategy"})
        raw_risk = last.get("risk_state_json")
        if raw_risk:
            try:
                self.risk.load_state(json.loads(raw_risk))
                restored_risk = True
            except (ValueError, TypeError, KeyError) as exc:
                log.warning("risk_state_unreadable", error=str(exc))
                events.append({"ts": now.isoformat(), "type": "state_unreadable", "what": "risk"})
        try:
            summary = json.loads(last.get("summary_json") or "{}")
        except ValueError:
            summary = {}
        acted = summary.get("acted_bar_ts")
        if acted:
            self._last_acted_bar = datetime.fromisoformat(str(acted))
        self._bar_index = int(summary.get("bar_index", -1)) + 1
        self._stale_streak = int(summary.get("stale_streak", 0))
        snap = self.store.last_snapshot(self.run_id)
        if snap is not None:
            self._book = {s: q for s, q in snap.positions.items() if q > 0}
            self._cost_qty = dict(self._book)
            self._costs = {s: c for s, c in snap.avg_costs.items() if c > 0 and s in self._book}
            self._cash = snap.cash
            for s in snap.positions:
                price = snap.price(s)
                if price is not None:
                    self._marks[s] = price
        last_bar = datetime.fromisoformat(str(last["bar_ts"]))
        missed = self._missed_between(last_bar, now)
        if missed > 0:
            self.missed_bars = missed
            log.warning("missed_bars", n=missed, last_bar=last_bar.isoformat())
            events.append(
                {
                    "ts": now.isoformat(),
                    "type": "missed_bars",
                    "n": missed,
                    "last_bar": last_bar.isoformat(),
                    "note": "reconciled first; missed cycles are not replayed",
                }
            )
        return restored_risk

    # ------------------------------------------------------------------ the loop

    def _wait_until(self, when: datetime) -> None:
        """Sleep through the clock; on the wall clock, watch the halt flag meanwhile."""
        watch = self.halt_watch_s
        if not watch:
            self.clock.sleep_until(when)
            return
        while self.clock.now() < when:
            self.clock.sleep_until(min(when, self.clock.now() + timedelta(seconds=watch)))
            if self.clock.now() < when:
                self.check_halt_now()

    def _loop(
        self,
        *,
        until: datetime | None,
        max_cycles: int | None,
        on_cycle: Callable[[datetime], object] | None = None,
    ) -> int:
        n = 0
        end = ensure_utc(until) if until is not None else None
        while max_cycles is None or n < max_cycles:
            nxt = self.next_cycle_time(self.clock.now())
            if end is not None and nxt > end:
                break
            self._wait_until(nxt)
            self.run_cycle()
            n += 1
            if on_cycle is not None:
                on_cycle(self.clock.now())
        return n

    def run_until(
        self,
        end: datetime,
        *,
        max_cycles: int | None = None,
        on_cycle: Callable[[datetime], object] | None = None,
    ) -> int:
        """Run cycles until the next one would start after ``end``. Returns the number run."""
        if not self._started:
            self.start()
        return self._loop(until=end, max_cycles=max_cycles, on_cycle=on_cycle)

    def run_forever(
        self,
        *,
        secrets: Secrets | None = None,
        telegram_transport: Any | None = None,
        telegram_updates: Any | None = None,
        lock_path: Path | None = None,
    ) -> None:
        """The paper run: :meth:`serve` until interrupted.

        The owner starts it; supervision is external (see ``docs/runbook.md``).
        """
        self.serve(
            secrets=secrets,
            telegram_transport=telegram_transport,
            telegram_updates=telegram_updates,
            lock_path=lock_path,
        )

    def serve(
        self,
        *,
        secrets: Secrets | None = None,
        telegram_transport: Any | None = None,
        telegram_updates: Any | None = None,
        until: datetime | None = None,
        max_cycles: int | None = None,
        lock_path: Path | None = None,
    ) -> int:
        """Lock, start, run the Telegram bot and the report jobs, loop, then clean up.

        Args:
            secrets: Telegram token and chat id; the bot starts only when they are set (or a
                transport and update source are injected) and is stopped on exit (D12).
            telegram_transport: Injected Telegram transport (checks use a recording fake).
            telegram_updates: Injected update source (checks use ``FakeUpdateSource``).
            until: Stop before the first cycle after this time (None: run forever).
            max_cycles: Stop after this many cycles.
            lock_path: Instance lock; ``<state db>.lock`` beside the database by default.

        Returns:
            Cycles run.

        Raises:
            ConfigError: Another instance holds the lock.
        """
        lock = InstanceLock(lock_path or self._default_lock_path())
        lock.acquire()
        with ExitStack() as stack:
            stack.callback(lock.release)
            stack.callback(close_notifier, self.notifier)
            self._install_sigterm(stack)
            if not self._started:
                self.start()
            self._start_bot(stack, secrets, telegram_transport, telegram_updates)
            reports = self._report_scheduler()
            reports.start()
            stack.callback(reports.shutdown)
            if not reports.simulated:
                self.deadman.start()
                stack.callback(self.deadman.stop)
            on_cycle = reports.run_due if reports.simulated else None
            return self._loop(until=until, max_cycles=max_cycles, on_cycle=on_cycle)

    def _default_lock_path(self) -> Path:
        if str(self.store.path) == ":memory:":
            return Path(self.cfg.live.state_dir) / "kestrel.lock"
        return self.store.lock_path

    @staticmethod
    def _install_sigterm(stack: ExitStack) -> None:
        """Turn SIGTERM into ``SystemExit`` so the lock is released (main thread only)."""
        if threading.current_thread() is not threading.main_thread():
            return

        def handler(signum: int, frame: FrameType | None) -> None:
            raise SystemExit(128 + signum)

        previous = signal.signal(signal.SIGTERM, handler)
        stack.callback(
            signal.signal, signal.SIGTERM, previous if previous is not None else signal.SIG_DFL
        )

    def _side_store(self) -> StateStore:
        """A second connection on the same database for another thread (bot, report jobs)."""
        if str(self.store.path) == ":memory:":
            return self.store
        return StateStore.open_existing(self.store.path, config_key=self.store.config_key)

    def _start_bot(
        self,
        stack: ExitStack,
        secrets: Secrets | None,
        transport: Any | None,
        updates: Any | None,
    ) -> None:
        """Start the Telegram bot when configured; its halt only sets the flag (D12, D13)."""
        if secrets is None:
            return
        from kestrel.notify.bot import build_bot

        bot_store = self._side_store()
        if bot_store is not self.store:
            stack.callback(bot_store.close)

        def halt(reason: str) -> None:
            request_halt(bot_store, reason, self.clock.now())

        def resume(confirmation: str) -> bool:
            return resume_halt(bot_store, confirmation)

        bot = build_bot(
            secrets,
            bot_store,
            halt=halt,
            resume=resume,
            display_tz=self.cfg.display_tz,
            transport=transport,
            update_source=updates,
        )
        if bot is None:
            return
        bot.start()
        stack.callback(bot.stop)
        self.bot = bot

    def _report_scheduler(self) -> ReportScheduler:
        def daily(now: datetime) -> object:
            with ExitStack() as s:
                store = self._side_store()
                if store is not self.store:
                    s.callback(store.close)
                return send_daily_report(
                    store, self.notifier, self.run_id, now, self.cfg.display_tz
                )

        def weekly(now: datetime) -> object:
            with ExitStack() as s:
                store = self._side_store()
                if store is not self.store:
                    s.callback(store.close)
                return send_weekly_report(
                    store,
                    self.notifier,
                    self.run_id,
                    now,
                    out_dir=self.reports_dir / "live",
                    display_tz=self.cfg.display_tz,
                    renderer=self.report_renderer,
                )

        return ReportScheduler(
            self.clock,
            daily_time=self.cfg.live.daily_report_time,
            weekly_day=self.cfg.live.weekly_report_day,
            display_tz=self.cfg.display_tz,
            daily=daily,
            weekly=weekly,
            context=self._bind_run,
        )

    # ------------------------------------------------------------------ halt between bars

    def check_halt_now(self) -> bool:
        """Between bars: if a flattening halt is active and was not handled yet, flatten now.

        ``kestrel halt`` and ``/halt`` only set the flag; on the wall clock the loop looks at it
        every ``halt_watch_s`` while it waits, so an emergency stop does not wait a whole bar.
        The next cycle reconciles and records the snapshot as usual.

        Returns:
            True when a flatten ran.
        """
        flag = self.store.get_halt()
        if not flag["halted"] or flag.get("kind") == "adapter_errors":
            return False
        episode = str(flag.get("since"))
        if self._between_bars_flattened == episode:
            return False
        self._between_bars_flattened = episode
        try:
            result = self.kill.flatten(None)
            positions = self.adapter.get_positions()
            balance = self.adapter.get_balance()
        except AdapterError as exc:  # flatten collects its own errors; these are the re-reads
            log.error("halt_between_bars_failed", error=str(exc))
            return False
        rec = Reconciler.reconcile(
            positions, balance, self._book, self._cash, self._marks, universe=self.symbols
        )
        self._adopt(rec)
        result.events.append(
            {
                "ts": self.clock.now().isoformat(),
                "type": "halt_between_bars",
                "reason": flag["reason"],
            }
        )
        self.store.record_execution(
            self.run_id, orders=result.orders, fills=result.fills, events=result.events
        )
        log.critical("halt_flattened_between_bars", reason=flag["reason"])
        return True

    # ------------------------------------------------------------------ one cycle

    def _crash(self, step: int, at: CrashPoint | None) -> None:
        if at == step:
            raise InjectedCrashError(f"fail_after_step={step} ({STEPS[step - 1]})")

    def run_cycle(self, *, fail_after_step: CrashPoint | None = None) -> dict[str, Any]:
        """Execute one cycle and persist it (the cycle job; the single top-level ``except``).

        Args:
            fail_after_step: Test-only crash injection for this cycle (see :data:`CrashPoint`);
                the constructor's value applies when None.

        Returns:
            The cycle summary (``status``, ``bar_ts``, ``n_orders``, ``n_fills``, ``equity`` ...).

        Raises:
            Exception: Anything other than ``AdapterError`` and ``DataError``, after logging it
                with ``log_unhandled`` and notifying; the supervisor restarts the process.
        """
        if not self._started:
            self.start()
        now = self.clock.now()
        cyc = _Cycle(now=now, bar_ts=self._bar_ts_for(now))
        crash_at = fail_after_step if fail_after_step is not None else self.fail_after_step
        bind_cycle(f"{cyc.bar_ts:%Y%m%dT%H%M%S}", cyc.bar_ts)
        try:
            with timed(
                "cycle", slow_s=max(self.bar_seconds / 10, 1.0), bar_ts=cyc.bar_ts.isoformat()
            ) as extra:
                try:
                    self._cycle(cyc, crash_at)
                except AdapterError as exc:
                    self._on_adapter_error(cyc, exc)
                    if cyc.step >= 5 or cyc.orders or cyc.fills:
                        # Orders may have filled (step 5, or step 2's halt flatten).
                        self._reread_after_error(cyc)
                    self._persist(cyc, None)
                    self._summarise(cyc)
                except DataError as exc:
                    log.warning("data_error", error=str(exc))
                    cyc.event("data_error", error=str(exc))
                    cyc.status = "data_error"
                    if cyc.adapter_errors:
                        self._count_adapter_error(cyc, "adapter errors before a data error")
                    else:
                        self.risk.on_adapter_ok()
                    self._persist(cyc, None)
                    self._summarise(cyc)
                extra["status"] = cyc.status
        except Exception as exc:
            log_unhandled(exc, step=STEPS[cyc.step - 1] if cyc.step else "start")
            self.notifier.send(
                Alert(
                    "info",
                    "kestrel cycle crashed",
                    f"{type(exc).__name__}: {exc}\nthe process exits; the supervisor restarts it",
                    severity="critical",
                )
            )
            raise
        finally:
            unbind_cycle()
        return dict(self.last_summary)

    def _cycle(self, cyc: _Cycle, crash_at: CrashPoint | None) -> None:
        # 1. Reconcile, and mark the reconciled equity.
        cyc.step = 1
        self._reconcile(cyc)
        self._mark_equity(cyc)
        self._crash(1, crash_at)

        # 2. Halt flag.
        cyc.step = 2
        halted = self._halt_step(cyc)
        self._crash(2, crash_at)

        frames: dict[str, pd.DataFrame] | None = None
        intents: list[OrderIntent] = []
        if not halted:
            # 3. Bars through the data layer.
            cyc.step = 3
            frames = self._bars(cyc)
            self._crash(3, crash_at)
            # 4. Features, strategy, parity, risk.
            cyc.step = 4
            if frames is not None:
                intents = self._decide(cyc, frames)
            self._crash(4, crash_at)
            # 5. Execute.
            cyc.step = 5
            if intents:
                self._execute(cyc, intents)
            self._crash(5, crash_at)
        else:
            for k in (3, 4, 5):
                self._crash(k, crash_at)
        if cyc.adapter_errors:
            self._count_adapter_error(cyc, f"{cyc.adapter_errors} adapter error(s) while trading")
        else:
            self.risk.on_adapter_ok()

        # 6. Persist in one transaction.
        cyc.step = 6
        self._persist(cyc, crash_at)
        self._crash(6, crash_at)

        # 7. Summary, notification, heartbeat.
        cyc.step = 7
        self._summarise(cyc)
        self._crash(7, crash_at)

    # ------------------------------------------------------------------ step 1

    def _reconcile(self, cyc: _Cycle) -> None:
        positions = self.adapter.get_positions()
        balance = self.adapter.get_balance()
        broker_open = self.adapter.get_open_orders()
        self._resolve_orders(cyc, broker_open)
        rec = Reconciler.reconcile(
            positions, balance, self._book, self._cash, self._marks, universe=self.symbols
        )
        if rec.diffs and (self._cash is not None or self._book):
            frac = rec.drift_fraction
            cyc.event("reconcile_drift", diffs=rec.diffs, drift_fraction=frac)
            log.warning("reconcile_drift", diffs=rec.diffs, drift_fraction=frac)
            if frac > self.cfg.live.drift_notify_fraction:
                lines = [
                    f"{d['symbol']}: broker {d['broker_qty']} local {d['local_qty']}"
                    for d in rec.diffs
                ]
                self.notifier.send(
                    Alert(
                        "reconcile_drift",
                        "reconcile drift",
                        f"{frac:.2%} of equity; the broker's numbers were adopted\n"
                        + "\n".join(lines[:10]),
                    )
                )
        self._adopt(rec)
        cyc.rec = rec
        cyc.snapshot = rec.snapshot()
        cyc.equity, cyc.cash = rec.equity, rec.cash

    def _adopt(self, rec: ReconcileResult) -> None:
        """Trust the broker: its book becomes the local book.

        A venue's own average cost wins; where it reports none (0), the average entry price
        kestrel kept from its own fills fills the gap in ``rec`` before it is stored (D11).
        """
        self._book = {s: q for s, q in rec.positions.items() if q > 0}
        for s in self._book:
            broker_cost = rec.avg_costs.get(s, Decimal(0))
            if broker_cost > 0:
                self._costs[s] = broker_cost
            elif s in self._costs:
                rec.avg_costs[s] = self._costs[s]
        self._cost_qty = dict(self._book)
        self._costs = {s: c for s, c in self._costs.items() if s in self._book}
        self._cash = rec.cash
        for s in rec.positions:
            price = rec.price(s)
            if price is not None:
                self._marks[s] = price

    def _track_cost(self, fill: Mapping[str, Any]) -> None:
        """Update the average entry price with one of kestrel's fills (the backtester's rule).

        A buy moves the average to the quantity-weighted mean; a sell leaves it, and selling out
        forgets it. A holding whose cost was never known (bought before kestrel) stays unknown.
        """
        symbol = str(fill["symbol"])
        qty, price = to_decimal(fill["qty"]), to_decimal(fill["price"])
        held = self._cost_qty.get(symbol, Decimal(0))
        if fill["side"] == "buy":
            if held > 0 and symbol not in self._costs:
                self._cost_qty[symbol] = held + qty
                return
            total = held + qty  # a fill row always has a positive quantity
            old = self._costs.get(symbol, Decimal(0))
            self._costs[symbol] = (held * old + qty * price) / total
            self._cost_qty[symbol] = total
            return
        left = held - qty
        if left > 0:
            self._cost_qty[symbol] = left
        else:
            self._cost_qty.pop(symbol, None)
            self._costs.pop(symbol, None)

    def _resolve_orders(self, cyc: _Cycle, broker_open: list[Order]) -> None:
        """Resolve the stored open orders and cancel kestrel orders the store does not know.

        A stored order still open at the broker is stale and cancelled; one that is no longer
        open is looked up by order id. Either way its final state and any new fill are recorded.
        A kestrel order the store does not know was submitted just before a crash: cancelled.
        """
        stored = self.store.open_orders(self.run_id)
        matched: set[str] = set()
        for row in stored:
            cid = str(row["client_order_id"])
            match = next(
                (o for o in broker_open if client_order_id_matches(cid, o.client_order_id)), None
            )
            try:
                if match is not None:
                    matched.add(match.order_id)
                    self.adapter.cancel_order(match.order_id)
                    final = self.adapter.get_order(match.order_id)
                    cyc.event("orphan_order_cancelled", client_order_id=cid, status=final.status)
                elif row.get("order_id"):
                    final = self.adapter.get_order(str(row["order_id"]))
                    cyc.event("orphan_order_resolved", client_order_id=cid, status=final.status)
                else:
                    cyc.event("orphan_order_unknown", client_order_id=cid)
                    continue
            except AdapterError as exc:
                cyc.adapter_errors += 1
                cyc.event("orphan_order_failed", client_order_id=cid, error=str(exc))
                continue
            reason = str(row.get("reason") or "signal")
            update = order_row(final, client_order_id=cid, reason=reason, bar_ts=None)
            update.update({"bar_ts": row["bar_ts"], "run_id": row["run_id"]})
            cyc.orders.append(update)
            fill = fill_row(
                final,
                client_order_id=cid,
                reason=reason,
                already_filled=row["filled_qty"],
                already_fee=row["fee"],
                bar_ts=cyc.bar_ts,
            )
            if fill is not None:
                cyc.fills.append(fill)
                self._track_cost(fill)
        for o in broker_open:
            if (
                o.order_id in matched
                or o.symbol not in self.symbols
                or not self._ours(o.client_order_id)
            ):
                continue
            try:
                self.adapter.cancel_order(o.order_id)
            except AdapterError as exc:
                cyc.adapter_errors += 1
                cyc.event("orphan_order_failed", client_order_id=o.client_order_id, error=str(exc))
                continue
            cyc.event(
                "orphan_order_cancelled",
                client_order_id=o.client_order_id,
                note="a kestrel order the store did not know (submitted before a crash)",
            )

    def _mark_equity(self, cyc: _Cycle) -> None:
        assert cyc.equity is not None
        breach = self.risk.on_equity(cyc.now, to_float(cyc.equity))
        if breach:
            cyc.event("risk_breach", kind=breach.kind, reason=breach.reason)
            self.kill.halt(breach, cyc.bar_ts, flatten=False)

    # ------------------------------------------------------------------ step 2

    def _halt_step(self, cyc: _Cycle) -> bool:
        """Bring the risk engine and the store's flag together; flatten when halted."""
        flag = self.store.get_halt()
        rh = self.risk.halt
        if not flag["halted"]:
            if rh.halted:
                # Cleared outside the loop (kestrel resume, /resume): re-arm the limits.
                self.risk.clear_halt()
                cyc.event("resumed", previous_reason=rh.reason)
                log.warning("resumed", previous_reason=rh.reason)
                self.notifier.send(
                    Alert("info", "kestrel resumed", f"halt cleared: {rh.reason}\ntrading resumes")
                )
            return False
        since = (
            ensure_utc(datetime.fromisoformat(str(flag["since"]))) if flag.get("since") else cyc.now
        )
        if flag["until_next_day"] and self.risk.day_of(cyc.now) != self.risk.day_of(since):
            self.store.lift_halt()
            if self.risk.halt.halted and self.risk.halt.until_next_day:
                self.risk.clear_halt()
            cyc.event("halt_lifted", reason=flag["reason"], note="daily-loss halt, new day")
            self.notifier.send(
                Alert("info", "kestrel halt lifted", f"{flag['reason']}\nnew trading day")
            )
            return False
        if not rh.halted:
            kind: BreachKind = "manual"
            for k in BREACH_KINDS:
                if flag.get("kind") == k:
                    kind = k
            self.risk.set_halt(
                str(flag["reason"]), since, until_next_day=bool(flag["until_next_day"]), kind=kind
            )
            cyc.event("halt_seen", reason=flag["reason"], kind=kind)
        cyc.status = "halted"
        cyc.summary["halt_reason"] = flag["reason"]
        if flag.get("kind") == "adapter_errors":
            return True
        has_positions = any(q > 0 for q in self._book.values())
        if has_positions:
            result = self.kill.flatten(cyc.bar_ts)
            cyc.orders.extend(result.orders)
            cyc.fills.extend(result.fills)
            cyc.events.extend(result.events)
            self.orders_sent += len(result.submitted)
            cyc.flattened = result.changed
            if result.errors:
                cyc.adapter_errors += len(result.errors)
            if result.submitted or result.cancelled:
                self._reread(cyc)
        return True

    def _reread(self, cyc: _Cycle) -> None:
        """Re-read the broker after trading; the snapshot is post-trade."""
        rec = Reconciler.reconcile(
            self.adapter.get_positions(),
            self.adapter.get_balance(),
            self._book,
            self._cash,
            self._marks,
            universe=self.symbols,
        )
        self._adopt(rec)
        cyc.rec = rec
        cyc.snapshot = rec.snapshot()
        cyc.equity, cyc.cash = rec.equity, rec.cash

    # ------------------------------------------------------------------ step 3

    def _window(self, symbol: str, expected: datetime, now: datetime) -> pd.DataFrame:
        """The symbol's bar window up to ``expected``, extended by the data layer's tail."""
        assert self.data is not None
        tf = self.cfg.timeframe
        win = self._windows.get(symbol)
        if win is None or win.empty:
            span = self.bar * self.history_bars
            if self.cfg.market == "equities":
                span = span * 2 + timedelta(days=10)
            frame = self.data.get_bars(
                symbol, tf, expected - span, expected, now=now, purpose="live"
            )
        else:
            last = pd.Timestamp(win.index[-1]).to_pydatetime()
            if last >= expected:
                return win
            tail = self.data.get_bars(symbol, tf, last, expected, now=now, purpose="live")
            if tail.empty or pd.Timestamp(tail.index[0]).to_pydatetime() != last:
                # The overlap bar is gone or changed place: reload the whole window.
                self._windows.pop(symbol, None)
                return self._window(symbol, expected, now)
            frame = pd.concat([win, tail.iloc[1:]])
        if FILLED_COLUMN in frame.columns:
            frame[FILLED_COLUMN] = frame[FILLED_COLUMN].fillna(False).astype(bool)
        frame = frame.iloc[-self.history_bars :]
        self._windows[symbol] = frame
        return frame

    def _bars(self, cyc: _Cycle) -> dict[str, pd.DataFrame] | None:
        """Fetch the windows; None (and ``stale_skipped``) when there is nothing new to act on."""
        expected = cyc.bar_ts
        windows: dict[str, pd.DataFrame] = {}
        missing: list[str] = []
        for s in self.symbols:
            try:
                windows[s] = self._window(s, expected, cyc.now)
            except DataError as exc:
                missing.append(s)
                log.warning("bars_unavailable", symbol=s, error=str(exc))
        if missing:
            cyc.event("bars_unavailable", symbols=missing)
        if not windows:
            raise DataError(f"no bars for any symbol up to {expected.isoformat()}")
        newest = max(pd.Timestamp(f.index[-1]).to_pydatetime() for f in windows.values())
        filled = sorted(
            s
            for s, f in windows.items()
            if pd.Timestamp(f.index[-1]).to_pydatetime() == newest
            and FILLED_COLUMN in f.columns
            and bool(f[FILLED_COLUMN].iloc[-1])
        )
        fresh = [
            s
            for s, f in windows.items()
            if pd.Timestamp(f.index[-1]).to_pydatetime() == newest and s not in filled
        ]
        stale = self.risk.is_stale(newest, cyc.now, self.bar_seconds)
        repeat = self._last_acted_bar is not None and newest <= self._last_acted_bar
        cyc.summary["data_bar_ts"] = newest.isoformat()
        if filled:
            cyc.event("stale_data", symbols=filled, note="last bar is a filled gap")
        if stale or repeat or not fresh:
            self._stale_streak += 1
            self.risk.stale_skips += 1
            cyc.status = "stale_skipped"
            cyc.event(
                "stale_data",
                newest=newest.isoformat(),
                expected=expected.isoformat(),
                streak=self._stale_streak,
                reason="stale" if stale else ("no new bar" if repeat else "all filled"),
            )
            n = self.cfg.risk.stale_notify_after
            if n > 0 and self._stale_streak % n == 0:
                self.notifier.send(
                    Alert(
                        "stale_data",
                        "stale data",
                        f"newest bar {newest.isoformat()} (expected {expected.isoformat()}); "
                        f"{self._stale_streak} cycles skipped",
                    )
                )
            return None
        if filled and self._stale_streak + 1 >= self.cfg.risk.stale_notify_after:
            self.notifier.send(
                Alert("stale_data", "stale data", f"filled (missing) last bar: {', '.join(filled)}")
            )
        if newest < expected:
            cyc.event("late_bar", newest=newest.isoformat(), expected=expected.isoformat())
        self._stale_streak = 0
        cyc.acted_bar = newest
        return {s: f for s, f in windows.items() if s not in filled}

    # ------------------------------------------------------------------ step 4

    def _decide(self, cyc: _Cycle, frames: dict[str, pd.DataFrame]) -> list[OrderIntent]:
        assert cyc.acted_bar is not None and cyc.equity is not None and cyc.cash is not None
        ts = cyc.acted_bar
        stamp = pd.Timestamp(ts)
        before_stats = self.features.stats
        feats = self.features.build(
            frames,
            self.requires,
            timeframe=self.cfg.timeframe,
            cross_sectional=list(self.strategy.cross_sectional) or None,
        )
        after_stats = self.features.stats
        built_fresh = (
            not self.strategy.cross_sectional
            and after_stats["misses"] - before_stats["misses"] == len(frames)
            and after_stats["hits"] == before_stats["hits"]
            and after_stats["incremental"] == before_stats["incremental"]
        )
        tradable = tradable_symbols(feats, ts, self.bars_required)
        present = {s: f for s, f in frames.items() if len(f) and pd.Timestamp(f.index[-1]) == stamp}
        closes = {s: float(f["close"].iloc[-1]) for s, f in present.items()}
        for s, c in closes.items():
            self._marks[s] = to_decimal(c)
        views = {
            s: PositionView(
                s,
                to_float(q),
                to_float(cyc.rec.avg_costs.get(s, Decimal(0))) if cyc.rec else 0.0,
                to_float(q * self._marks.get(s, Decimal(0))),
            )
            for s, q in self._book.items()
            if q > 0
        }
        equity, cash = to_float(cyc.equity), to_float(cyc.cash)
        before = strategy_snapshot(self.strategy) if self.parity is not None else None
        ctx = BarContext(
            ts=ts,
            features={s: feats[s] for s in tradable},
            positions=views,
            cash=cash,
            equity=equity,
            regimes=regime_labels(feats, tradable),
            bar_index=self._bar_index,
        )
        targets = validate_targets(self.strategy.on_bar(ctx), list(self.symbols))
        off = sorted(s for s in targets if s not in tradable)
        if off:
            cyc.event("untradable_target", symbols=off)
            targets = {s: w for s, w in targets.items() if s in tradable}
        if self.parity is not None and before is not None:
            result = self.parity.check(
                targets,
                before,
                frames,
                ts=ts,
                positions=views,
                cash=cash,
                equity=equity,
                bar_index=self._bar_index,
                universe=list(self.symbols),
                fresh_features=feats if built_fresh else None,
            )
            cyc.summary["parity"] = "ok" if result.ok else "drift"
            if not result.ok:
                cyc.events.append(result.to_event(cyc.now))
                self.notifier.send(
                    Alert(
                        "parity_drift",
                        "backtest/paper parity drift",
                        f"bar {ts.isoformat()}: live and backtest targets differ\n"
                        + "\n".join(
                            f"{d['symbol']}: live {d['live']} backtest {d['shadow']}"
                            for d in result.diffs[:10]
                        )
                        + (f"\n{result.error}" if result.error else ""),
                    )
                )
        vols = None
        vol_col = f"vol_{self.cfg.risk.vol_lookback}"
        if self.cfg.risk.sizing == "vol_target":
            vols = {
                s: float(feats[s][vol_col].iloc[-1])
                for s in tradable
                if vol_col in feats[s].columns
            }
        orders, report = self.risk.targets_to_orders(
            targets,
            equity=equity,
            positions={s: to_float(q) for s, q in self._book.items()},
            prices=closes,
            meta=self.meta,
            vols=vols,
        )
        for line in report.explain().splitlines():
            log.debug("limits", line=line)
        cyc.signals = dict(targets)
        cyc.summary.update(
            {
                "n_tradable": len(tradable),
                "n_targets": len(targets),
                "n_intents": len(orders),
                "held_by_band": report.held_by_band,
                "dropped_small": report.dropped_small,
                "dropped_excess": report.dropped_excess,
            }
        )
        cyc.summary["bar_index"] = self._bar_index
        self._bar_index += 1
        self._last_acted_bar = ts
        return orders

    # ------------------------------------------------------------------ step 5

    def _order_qty(self, intent: OrderIntent) -> Decimal:
        """The order quantity as a Decimal (D22): lot-rounded, a full exit sells exactly."""
        meta = self.meta.get(intent.symbol) or default_meta(intent.symbol, self.cfg.market)
        if intent.side == "sell":
            held = self._book.get(intent.symbol, Decimal(0))
            if held <= 0:
                return Decimal(0)
            asked = to_decimal(intent.qty)
            if asked >= held * _FULL_EXIT:
                return held
            return min(to_decimal(intent.qty, meta.lot_step), held)
        return to_decimal(intent.qty, meta.lot_step)

    def _execute(self, cyc: _Cycle, intents: list[OrderIntent]) -> None:
        sells = sorted((o for o in intents if o.side == "sell"), key=lambda o: o.symbol)
        buys = sorted((o for o in intents if o.side == "buy"), key=lambda o: o.symbol)
        seq = 0
        sold = False
        for side, batch in (("sell", sells), ("buy", buys)):
            if not batch:
                continue
            cash_left: Decimal | None = None
            if side == "buy":
                cash_left = self.adapter.get_balance().cash if sold else cyc.cash
            submitted: list[tuple[str, OrderIntent, Order]] = []
            for intent in batch:
                cid = client_order_id(self.strategy.name, intent.symbol, cyc.bar_ts, seq)
                seq += 1
                qty = self._order_qty(intent)
                if side == "buy" and cash_left is not None:
                    qty = self._affordable(cyc, intent, qty, cash_left)
                if qty <= 0:
                    continue
                try:
                    order = self.adapter.place_order(
                        OrderRequest(intent.symbol, intent.side, qty, cid)
                    )
                except AdapterError as exc:
                    cyc.adapter_errors += 1
                    cyc.event("order_failed", client_order_id=cid, error=str(exc))
                    log.error("order_failed", client_order_id=cid, error=str(exc))
                    continue
                self.orders_sent += 1
                submitted.append((cid, intent, order))
                if cash_left is not None:
                    cash_left -= (
                        qty * to_decimal(intent.est_price) * self._fee_factor(intent.symbol)
                    )
            if not submitted:
                continue
            outcome = poll_orders(
                self.adapter,
                self.clock,
                [o for _, _, o in submitted],
                timeout_s=self.cfg.live.order_timeout_s,
                interval_s=self.cfg.live.poll_interval_s,
            )
            cyc.adapter_errors += len(outcome.errors)
            for (cid, intent, _), final in zip(submitted, outcome.orders, strict=True):
                cyc.orders.append(
                    order_row(final, client_order_id=cid, reason=intent.reason, bar_ts=cyc.bar_ts)
                )
                fill = fill_row(final, client_order_id=cid, reason=intent.reason, bar_ts=cyc.bar_ts)
                if fill is not None:
                    cyc.fills.append(fill)
                    self._track_cost(fill)
                    self.strategy.on_fill(
                        Fill(
                            ensure_utc(final.updated_at),
                            final.symbol,
                            final.side,
                            to_float(fill["qty"]),
                            to_float(fill["price"]),
                            to_float(fill["fee"]),
                            intent.reason,
                        )
                    )
                if final.status == "rejected":
                    cyc.event("order_rejected", client_order_id=cid, symbol=final.symbol)
                if final.client_order_id in outcome.timed_out:
                    cyc.event("order_timeout", client_order_id=cid, status=final.status)
            if side == "sell":
                sold = True
        self._reread(cyc)

    def _fee_factor(self, symbol: str) -> Decimal:
        meta = self.meta.get(symbol) or default_meta(symbol, self.cfg.market)
        return 1 + to_decimal(meta.taker_fee) + _FEE_BUFFER

    def _affordable(
        self, cyc: _Cycle, intent: OrderIntent, qty: Decimal, cash_left: Decimal
    ) -> Decimal:
        """Trim a buy to the cash left (with the fee and a small buffer); drop dust."""
        meta = self.meta.get(intent.symbol) or default_meta(intent.symbol, self.cfg.market)
        price = to_decimal(intent.est_price)
        if price <= 0:
            return qty
        cost = qty * price * self._fee_factor(intent.symbol)
        if cost <= cash_left:
            return qty
        fit = to_decimal(
            max(cash_left, Decimal(0)) / (price * self._fee_factor(intent.symbol)), meta.lot_step
        )
        if fit * price < to_decimal(meta.min_notional):
            cyc.event("order_dropped", symbol=intent.symbol, reason="not enough cash")
            return Decimal(0)
        cyc.event("order_resized", symbol=intent.symbol, qty=str(qty), to=str(fit))
        return fit

    # ------------------------------------------------------------------ errors

    def _count_adapter_error(self, cyc: _Cycle, what: str) -> None:
        breach = self.risk.on_adapter_error(cyc.now)
        cyc.summary["adapter_error_streak"] = self.risk.consecutive_adapter_errors
        if cyc.status == "ok":
            cyc.status = "adapter_error"
        if breach:
            cyc.event("risk_breach", kind=breach.kind, reason=breach.reason)
            self.kill.halt(breach, cyc.bar_ts, flatten=False)
            self.notifier.send(
                Alert("adapter_error_streak", "adapter error streak", f"{breach.reason}; {what}")
            )

    def _on_adapter_error(self, cyc: _Cycle, exc: AdapterError) -> None:
        log.error("adapter_error", error=str(exc), step=STEPS[cyc.step - 1] if cyc.step else "")
        cyc.event("adapter_error", error=str(exc), step=cyc.step)
        cyc.status = "adapter_error"
        self._count_adapter_error(cyc, str(exc))

    def _reread_after_error(self, cyc: _Cycle) -> None:
        """After an adapter error once trading began, persist the post-trade book (spec 13).

        Orders may have filled before the error, so the step-1 snapshot next to their fills would
        be a mixed state (and a false drift on the next cycle). If this re-read fails too, the
        snapshot is kept and marked stale; the next cycle's reconcile trusts the broker.
        """
        try:
            self._reread(cyc)
        except AdapterError as exc:
            log.error("snapshot_stale", error=str(exc))
            cyc.event(
                "snapshot_stale",
                error=str(exc),
                note="the broker could not be re-read after trading; step-1 snapshot kept",
            )
            cyc.summary["snapshot_stale"] = True

    # ------------------------------------------------------------------ steps 6 and 7

    def _persist(self, cyc: _Cycle, crash_at: CrashPoint | None) -> None:
        acted = cyc.acted_bar or self._last_acted_bar
        cyc.summary.update(
            {
                "status": cyc.status,
                "bar_ts": cyc.bar_ts.isoformat(),
                "n_orders": len(
                    [o for o in cyc.orders if o.get("bar_ts") == cyc.bar_ts.isoformat()]
                ),
                "n_fills": len(cyc.fills),
                "equity": to_float(cyc.equity) if cyc.equity is not None else None,
                "cash": to_float(cyc.cash) if cyc.cash is not None else None,
                "drift": cyc.rec.drift_fraction if cyc.rec is not None else None,
                "acted_bar_ts": acted.isoformat() if acted is not None else None,
                "stale_streak": self._stale_streak,
                "flattened": cyc.flattened,
            }
        )
        cyc.summary.setdefault("bar_index", self._bar_index - 1)

        def crash_inside() -> None:
            raise InjectedCrashError("fail_after_step='persist' (inside the transaction)")

        self.store.persist(
            CycleRecord(
                run_id=self.run_id,
                bar_ts=cyc.bar_ts,
                cycle_ts=cyc.now,
                status=cyc.status,
                summary=cyc.summary,
                strategy_state_json=state_to_json(self.strategy),
                risk_state=self.risk.state(),
                positions=cyc.snapshot,
                equity=cyc.equity,
                cash=cyc.cash,
                signals=cyc.signals,
                orders=cyc.orders,
                fills=cyc.fills,
                events=cyc.events,
            ),
            before_commit=crash_inside if crash_at == "persist" else None,
        )

    def _summarise(self, cyc: _Cycle) -> None:
        self.cycles_run += 1
        self.statuses[cyc.status] += 1
        self.fills_seen += len(cyc.fills)
        summary = dict(cyc.summary)
        self.last_summary = summary
        log.info("cycle_summary", **{k: v for k, v in summary.items() if k != "bar_ts"})
        changed = (
            bool(cyc.fills)
            or cyc.flattened
            or (self._last_status is not None and cyc.status != self._last_status)
        )
        self._last_status = cyc.status
        if changed and cyc.status in ("ok", "halted"):
            lines = [f"{f['side']} {f['qty']} {f['symbol']} @ {f['price']}" for f in cyc.fills[:10]]
            equity = summary.get("equity")
            self.notifier.send(
                Alert(
                    "info",
                    f"cycle {cyc.bar_ts:%Y-%m-%d %H:%M}: {cyc.status}, {len(cyc.fills)} fill(s)",
                    "\n".join(
                        [*lines, f"equity {equity:,.2f}" if equity is not None else ""]
                    ).strip(),
                )
            )
        try:
            write_heartbeat(
                self.heartbeat_path,
                run_id=self.run_id,
                bar_ts=cyc.bar_ts,
                cycle_ts=self.clock.now(),
                status=cyc.status,
                cycles=self.cycles_run,
            )
        except OSError as exc:
            log.error("heartbeat_failed", error=str(exc))
        self.deadman.beat(self.clock.now())

    # ------------------------------------------------------------------ rehearsal (I5)

    @classmethod
    def rehearse(
        cls,
        cfg: RunConfig,
        *,
        start: datetime,
        duration: timedelta,
        frames: dict[str, pd.DataFrame],
        scenario: Path | None = None,
        notifier: Notifier | None = None,
        workdir: Path | None = None,
        prefill_cache: bool = True,
        parity: bool = True,
    ) -> dict[str, Any]:
        """Replay the paper loop on ``SimClock`` + ``MockAdapter``; never touches a broker.

        The mock broker fills at the close of the last closed bar of ``frames`` (close times from
        the market calendar, :class:`~kestrel.live.feed.CalendarPriceFeed`); the loop reads the
        same frames through ``DataService`` (an in-memory source and a temporary cache); the
        state store, heartbeat, reports and model files (a strategy's ``model_dir`` parameter is
        set to ``<folder>/models``) live in a temporary folder; alerts go to the console.
        The adapter kind and notifier of ``cfg`` are ignored.

        Args:
            cfg: Run config (strategy, risk, timeframe, live timings).
            start: Simulated start (UTC); ``frames`` should hold history before it.
            duration: Simulated length, e.g. ``timedelta(days=7)``.
            frames: Symbol -> OHLCV frame (the universe).
            scenario: Mock scenario YAML (rejections, partial fills, latency ...); else
                ``cfg.adapter.mock_scenario``.
            notifier: Replaces the console notifier.
            workdir: Keep the state store here instead of a temporary folder.
            prefill_cache: Load ``frames`` into the temporary cache up front (faster); without
                it every cycle fetches its tail from the in-memory source.
            parity: Run the parity shadow step every cycle.

        Returns:
            ``cycles``, ``statuses`` (status -> count), ``orders``, ``fills``, ``halts``,
            ``drift_events``, ``parity_drifts``, ``missed_bars``, ``final_equity``,
            ``positions_match``, ``orders_match``, ``problems``, ``run_id``, ``strategy``,
            ``start``, ``end``.

        Raises:
            ConfigError: No frames, or an unusable scenario.
        """
        if not frames:
            raise ConfigError("a rehearsal needs frames for at least one symbol")
        t0 = ensure_utc(start)
        end = t0 + duration
        with ExitStack() as stack:
            if workdir is None:
                tmp = tempfile.TemporaryDirectory(
                    prefix="kestrel-rehearse-", ignore_cleanup_errors=True
                )
                stack.enter_context(tmp)
                root = Path(tmp.name)
            else:
                root = Path(workdir)
                root.mkdir(parents=True, exist_ok=True)
            rcfg = cfg.model_copy(deep=True)
            rcfg.live.state_dir = root / "state"
            rcfg.live.heartbeat_path = root / "state" / "heartbeat.json"
            rcfg.reports_dir = root / "reports"
            rcfg.artifacts_dir = root / "artifacts"
            symbols = tuple(sorted(frames))
            clock = SimClock(t0)
            scen_path = scenario or cfg.adapter.mock_scenario
            scen = Scenario.from_yaml(scen_path) if scen_path else None
            adapter = MockAdapter(
                market=cfg.market,
                clock=clock,
                price_feed=CalendarPriceFeed(frames, cfg.market, cfg.timeframe),
                bars=dict(frames),
                initial_cash=cfg.backtest.initial_cash,
                scenario=scen,
            )
            cache = ParquetCache(
                root / "cache",
                Manifest(root / "cache" / "manifest.json"),
                cfg.data.max_partition_mb,
            )
            if prefill_cache:
                for sym, frame in sorted(frames.items()):
                    if not frame.empty:
                        canonical = attach_meta(
                            strip_internal(frame), sym, cfg.market, cfg.timeframe
                        )
                        cache.write(canonical, source=FrameSource.name, now=t0)
            data = DataService(
                FrameSource(frames, cfg.market),
                cache,
                allow_gaps=cfg.data.allow_gaps,
                market=cfg.market,
                purpose="live",
            )
            store = StateStore.open(root / "state" / "kestrel.db", config_key="rehearse")
            stack.callback(store.close)
            params = dict(cfg.strategy.params)
            strategy_cls = STRATEGIES.get(cfg.strategy.name)
            if strategy_cls is not None and "model_dir" in strategy_cls.Params.model_fields:
                # Model files (xs_rank's boosters) stay in the rehearsal's folder too.
                params["model_dir"] = (root / "models").as_posix()
            strategy = build_strategy(
                cfg.strategy.name,
                params,
                timeframe=cfg.timeframe,
                universe=cfg.universe,
            )
            run_id = f"{cfg.strategy.name}-{cfg.market}-rehearse"
            runner = cls(
                rcfg,
                strategy=strategy,
                adapter=adapter,
                clock=clock,
                store=store,
                notifier=notifier or ConsoleNotifier(),
                symbols=symbols,
                run_id=run_id,
                data=data,
                reports_dir=root / "reports",
                parity=parity,
            )
            runner.start()
            runner.run_until(end)
            return runner.rehearsal_summary(t0, end)
        raise AssertionError("unreachable")  # pragma: no cover - the with block always returns

    def rehearsal_summary(self, start: datetime, end: datetime) -> dict[str, Any]:
        """Counts and the end-of-run comparison of broker, runner and store (I5)."""
        broker = {p.symbol: p.qty for p in self.adapter.get_positions() if p.qty > 0}
        broker = {s: q for s, q in broker.items() if s in self.symbols}
        snap = self.store.last_snapshot(self.run_id)
        stored = {s: q for s, q in (snap.positions if snap else {}).items() if q > 0}
        problems = positions_problems(broker, self.book, "local")
        problems += positions_problems(broker, stored, "stored")
        positions_ok = not problems
        n_orders, order_problems = orders_problems(self.store, self.run_id, self.adapter)
        problems += order_problems
        events = Counter(e["type"] for e in self.store.events(self.run_id))
        return {
            "run_id": self.run_id,
            "strategy": self.strategy.name,
            "timeframe": self.cfg.timeframe,
            "start": start.isoformat(),
            "end": end.isoformat(),
            "cycles": self.cycles_run,
            "statuses": dict(sorted(self.statuses.items())),
            "orders": n_orders,
            "fills": len(self.store.fills(self.run_id)),
            "halts": events.get("risk_breach", 0) + events.get("halt_seen", 0),
            "drift_events": events.get("reconcile_drift", 0),
            "parity_drifts": events.get("parity_drift", 0),
            "missed_bars": self.missed_bars,
            "final_equity": to_float(self.adapter.get_balance().equity),
            "positions": {s: str(q) for s, q in sorted(broker.items())},
            "positions_match": positions_ok,
            "orders_match": not order_problems,
            "problems": problems,
        }


def summary_line(summary: Mapping[str, Any]) -> str:
    """One line describing a :meth:`LiveRunner.rehearse` summary."""
    statuses = ", ".join(f"{k} {v}" for k, v in summary.get("statuses", {}).items()) or "none"
    ok = summary.get("positions_match") and summary.get("orders_match")
    return (
        f"rehearse {summary.get('strategy')} {summary.get('timeframe')}: "
        f"{summary.get('cycles')} cycles ({statuses}), {summary.get('orders')} orders, "
        f"{summary.get('fills')} fills, {summary.get('halts')} halts, "
        f"{summary.get('drift_events')} drift events, "
        f"{summary.get('parity_drifts')} parity drifts, "
        f"final equity {summary.get('final_equity', 0.0):,.2f}; "
        + (
            "broker, runner and store match"
            if ok
            else "MISMATCH: " + "; ".join(summary.get("problems", []))
        )
    )
