"""Re-run every "Done when" check of plan 02f (notifiers and the Telegram bot).

Standard library plus kestrel (and its dependencies) only. No network and no Telegram token:
the python-telegram-bot ``Bot`` class is patched to refuse construction and every non-loopback
socket connect is refused, and the last check proves neither was attempted. Every Telegram path
runs through injected fakes (``RecordingTransport``, ``FakeUpdateSource``, fake async senders and
a fake PTB bot object). One line per check; exit 1 if any check fails. Run from the repo root:

    uv run python scripts/checks/02f.py            # everything (about 30 s, mostly mypy)
    uv run python scripts/checks/02f.py --fast     # skip ruff, mypy, lint-imports, secrets scan

The ``bot-commands`` check is the plan's scratch run: it drives every command through
``CommandHandlers`` inside a running ``TelegramBot`` with the recording transport.
"""

from __future__ import annotations

import argparse
import ast
import asyncio
import logging
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
NOTIFY = ROOT / "src" / "kestrel" / "notify"
OWNED = [str(NOTIFY.relative_to(ROOT)), "scripts/checks/02f.py"]
SCRATCH: Path
ALLOWED = "424242"
STRANGER = "999"
GUARD: dict[str, list[str]] = {"bot_constructed": [], "connects": []}


class CheckError(Exception):
    """A check failed; the message is the one-line reason."""


def expect(cond: bool, message: str) -> None:
    if not cond:
        raise CheckError(message)


def run(cmd: list[str]) -> str:
    """Run a command; raise CheckError with the output tail on a non-zero exit."""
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
        raise CheckError(f"`{' '.join(cmd[:4])}` exited {proc.returncode}: {tail}")
    return proc.stdout


def uv() -> str:
    path = shutil.which("uv")
    if path is None:
        raise CheckError("uv not on PATH")
    return path


CHECK_TIMEOUT_S = 60.0


def with_timeout(fn: Callable[[], str], timeout: float) -> str:
    """Run one check in a daemon thread so a regression that blocks fails instead of hanging."""
    result: dict[str, Any] = {}

    def target() -> None:
        try:
            result["detail"] = fn()
        except BaseException as exc:  # noqa: BLE001 - handed back to the caller below
            result["error"] = exc

    thread = threading.Thread(target=target, name="check-02f-runner", daemon=True)
    thread.start()
    thread.join(timeout)
    if thread.is_alive():
        raise CheckError(f"timed out after {timeout:.0f}s: a call blocked the caller")
    if "error" in result:
        raise result["error"]
    return str(result["detail"])


def wait_until(cond: Callable[[], bool], timeout: float = 10.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if cond():
            return True
        time.sleep(0.01)
    return cond()


# --------------------------------------------------------------------------- guards


def install_guards() -> None:
    """Refuse PTB Bot construction and non-loopback connects for the whole run."""
    for name in ("KESTREL_TELEGRAM_TOKEN", "KESTREL_TELEGRAM_CHAT_ID"):
        os.environ.pop(name, None)

    import telegram

    def refuse_bot(self: object, *args: object, **kwargs: object) -> None:
        GUARD["bot_constructed"].append("telegram.Bot")
        raise RuntimeError("checks/02f: constructing a python-telegram-bot Bot is not allowed")

    telegram.Bot.__init__ = refuse_bot  # type: ignore[assignment, method-assign]

    original_connect = socket.socket.connect

    def guarded_connect(self: socket.socket, address: Any) -> None:
        host = address[0] if isinstance(address, tuple) else str(address)
        if host not in ("127.0.0.1", "::1", "localhost") and self.family != socket.AF_UNIX:
            GUARD["connects"].append(str(host))
            raise OSError("checks/02f: network access is not allowed")
        original_connect(self, address)

    socket.socket.connect = guarded_connect  # type: ignore[method-assign]


def quiet_logging() -> None:
    from kestrel.logsetup import configure_logging

    configure_logging(None, level="WARNING", console=False)
    logging.getLogger().addHandler(logging.NullHandler())


# --------------------------------------------------------------------------- fakes


class FakeState:
    """A StateReader with fixed, realistic data and a mutable halt."""

    def __init__(self) -> None:
        self.halt: dict[str, Any] = {"halted": False, "reason": "", "since": None}
        self.report: Path | None = None
        self.n_positions = 3
        self.fail = False
        self.trade_requests: list[int] = []

    def status(self) -> dict[str, Any]:
        if self.fail:
            raise RuntimeError("database is locked")
        return {
            "run_id": "sma_cross-crypto-paper-mock",
            "strategy": "sma_cross",
            "market": "crypto",
            "last_cycle_ts": "2026-12-10T01:00:05+00:00",
            "last_bar_ts": "2026-12-10T01:00:00+00:00",
            "last_status": "ok",
            "halt": dict(self.halt),
        }

    def equity_summary(self) -> dict[str, Any]:
        return {
            "equity": 1234567.891,
            "cash": 23456.5,
            "day_pnl": -1234.5,
            "week_pnl": 5678.25,
            "drawdown": -0.0345,
            "peak": 1300000.0,
        }

    def positions(self) -> list[dict[str, Any]]:
        rows = [
            {"symbol": "BTC/USDT", "qty": 1.5, "avg_cost": 60000.0, "market_value": 97500.0},
            {"symbol": "ETH/USDT", "qty": 12.25, "avg_cost": 3100.0, "market_value": 41650.0},
            {"symbol": "PEPE/USDT", "qty": 1e8, "avg_cost": 0.00001234, "market_value": 1300.0},
        ]
        extra = [
            {"symbol": f"SYM{i:03d}/USDT", "qty": i, "avg_cost": 1.0, "market_value": float(i)}
            for i in range(max(0, self.n_positions - 3))
        ]
        return (rows + extra)[: self.n_positions]

    def recent_trades(self, n: int) -> list[dict[str, Any]]:
        self.trade_requests.append(n)
        base = datetime(2026, 12, 10, 1, 0, tzinfo=UTC)
        return [
            {
                "symbol": "BTC/USDT",
                "side": "buy" if i % 2 else "sell",
                "qty": 0.0125,
                "price": 65000.5,
                "fee": 0.8,
                "ts": (base - timedelta(hours=i)).isoformat(),
                "reason": "signal",
            }
            for i in range(min(n, 50))
        ]

    def last_signals(self) -> dict[str, float]:
        return {"BTC/USDT": 0.25, "ETH/USDT": 0.125, "SOL/USDT": 0.0}

    def latest_report(self) -> Path | None:
        return self.report


class Callbacks:
    """Injected halt and resume, mirroring the kill switch's rules."""

    def __init__(self, state: FakeState) -> None:
        self.state = state
        self.halts: list[str] = []
        self.resumes: list[str] = []

    def halt(self, reason: str) -> None:
        self.halts.append(reason)
        self.state.halt = {"halted": True, "reason": reason, "since": "2026-12-10T02:00:00+00:00"}

    def resume(self, typed: str) -> bool:
        self.resumes.append(typed)
        if typed.strip().lower() != str(self.state.halt["reason"]).strip().lower():
            return False
        self.state.halt = {"halted": False, "reason": "", "since": None}
        return True


def make_handlers(state: FakeState | None = None) -> tuple[Any, FakeState, Callbacks]:
    from kestrel.notify.telegram import CommandHandlers

    st = state or FakeState()
    cb = Callbacks(st)
    handlers = CommandHandlers(
        st, allowed_chat_id=ALLOWED, halt=cb.halt, resume=cb.resume, display_tz="Asia/Bangkok"
    )
    return handlers, st, cb


def check_reply_caps(text: str, where: str) -> None:
    from kestrel.notify.formatting import FENCE, MAX_CHARS, MAX_LINES, tg_len

    lines = text.split("\n")
    expect(len(lines) <= MAX_LINES, f"{where}: {len(lines)} lines > {MAX_LINES}")
    expect(tg_len(text) <= MAX_CHARS, f"{where}: {tg_len(text)} chars > {MAX_CHARS}")
    fences = sum(1 for ln in lines if ln.strip() == FENCE)
    expect(fences % 2 == 0, f"{where}: unbalanced fixed-width block")


# --------------------------------------------------------------------------- static checks


def check_ruff() -> str:
    run([uv(), "run", "ruff", "check", *OWNED])
    run([uv(), "run", "ruff", "check", "."])
    return "ruff check clean on owned files and the tree"


def check_format() -> str:
    run([uv(), "run", "ruff", "format", "--check", *OWNED])
    run([uv(), "run", "ruff", "format", "--check", "."])
    return "ruff format --check clean on owned files and the tree"


def check_mypy() -> str:
    run([uv(), "run", "mypy", "--strict"])
    return "mypy --strict: whole tree at zero errors"


def check_lint_imports() -> str:
    out = run([uv(), "run", "lint-imports"])
    expect("0 broken" in out, "import-linter reports broken contracts")
    return "lint-imports: contracts kept"


def check_secrets_scan() -> str:
    files = [str(p.relative_to(ROOT)) for p in sorted(NOTIFY.glob("*.py"))]
    files += ["scripts/checks/02f.py", "docs/handoff/02f.md"]
    files = [f for f in files if (ROOT / f).is_file()]
    run([uv(), "run", "detect-secrets-hook", "--baseline", ".secrets.baseline", *files])
    return f"detect-secrets clean on {len(files)} owned files"


def check_boundaries() -> str:
    """notify/ never imports live/ or execution/, never places orders, never asyncio.run."""
    problems: list[str] = []
    for path in sorted(NOTIFY.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            names: list[str] = []
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                names = [node.module]
            for name in names:
                if name.startswith(("kestrel.live", "kestrel.execution")):
                    problems.append(f"{path.name} imports {name}")
            if isinstance(node, ast.Attribute) and node.attr in (
                "place_order",
                "run_polling",
                "set_webhook",
                "start_webhook",
                "run_webhook",
            ):
                problems.append(f"{path.name} uses .{node.attr}")
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "run"
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "asyncio"
            ):
                problems.append(f"{path.name}:{node.lineno} calls asyncio.run (D12)")
    expect(not problems, "; ".join(problems))
    return "no live/ or execution/ import, no order call, no webhook, no asyncio.run (D12)"


# --------------------------------------------------------------------------- behaviour


def check_alert_types() -> str:
    from typing import get_args

    from kestrel.notify import base, telegram

    want = {
        "halt": "critical",
        "reconcile_drift": "warning",
        "adapter_error_streak": "warning",
        "stale_data": "warning",
        "daily_report": "info",
        "weekly_report": "info",
        "budget_80pct": "info",
        "dead_man": "critical",
        "parity_drift": "warning",
        "info": "info",
    }
    types = set(get_args(base.AlertType))
    expect(set(want) <= types, f"AlertType lacks {sorted(set(want) - types)}")
    wrong = {
        t: base.Alert(t, "t", "b").level  # type: ignore[arg-type]
        for t in want
        if base.Alert(t, "t", "b").level != want[t]  # type: ignore[arg-type]
    }
    expect(not wrong, f"default severity wrong: {wrong}")
    expect(base.Alert("info", "t", "b", severity="critical").level == "critical", "override")
    expect(set(base.RATE_LIMIT_EXEMPT) == {"halt", "dead_man"}, "rate-limit exemptions")
    members = {m for m in vars(telegram.StateReader) if not m.startswith("_")}
    frozen = {
        "status",
        "equity_summary",
        "positions",
        "recent_trades",
        "last_signals",
        "latest_report",
    }
    expect(members == frozen, f"StateReader changed: {sorted(members ^ frozen)}")
    return f"{len(types)} alert types with plan severities; StateReader frozen in notify.telegram"


def check_rate_limit() -> str:
    from kestrel.clock import SimClock
    from kestrel.notify.base import Alert, RateLimitedNotifier
    from kestrel.notify.telegram import RecordingTransport, TelegramNotifier

    clock = SimClock(datetime(2026, 12, 10, tzinfo=UTC))
    rec = RecordingTransport()
    rl = RateLimitedNotifier(TelegramNotifier(rec, ALLOWED), clock=clock)
    sent = [rl.send(Alert("stale_data", "stale BTC", "no bar")) for _ in range(3)]
    clock.advance(timedelta(minutes=10))
    sent.append(rl.send(Alert("stale_data", "stale BTC", "no bar")))
    expect(sent == [True, False, False, False], f"stale_data inside the window: {sent}")
    expect(rl.suppressed_by_type == {"stale_data": 3}, f"counts {rl.suppressed_by_type}")
    expect(rl.send(Alert("reconcile_drift", "drift", "1.2%")), "other types are independent")
    clock.advance(timedelta(minutes=5))
    expect(rl.send(Alert("stale_data", "stale BTC", "no bar")), "next window delivers")
    last = rec.messages[-1][1]
    expect("3 earlier stale_data alert(s) suppressed" in last, f"no drop count in: {last!r}")
    expect(rl.suppressed_by_type == {}, "count reset after delivery")
    for kind in ("halt", "dead_man"):
        n = sum(rl.send(Alert(kind, kind, "x")) for _ in range(5))  # type: ignore[arg-type]
        expect(n == 5, f"{kind} was rate-limited ({n}/5)")
    # A refused delivery does not start the window and keeps the count.
    from kestrel.notify.base import NullNotifier

    rl2 = RateLimitedNotifier(NullNotifier(), clock=clock)
    expect(not rl2.send(Alert("info", "a", "b")), "null refuses")
    expect(rl2._last == {}, "window started on a refused delivery")
    return "1 per type per 15 min; halt and dead_man exempt; next alert reports 3 dropped"


def check_selection() -> str:
    from structlog.testing import capture_logs

    from kestrel.clock import SimClock
    from kestrel.config import NotifyConfig, Secrets
    from kestrel.notify.base import (
        ALERT_TYPES,
        Alert,
        CompositeNotifier,
        ConsoleNotifier,
        NullNotifier,
        RateLimitedNotifier,
        close_notifier,
    )
    from kestrel.notify.telegram import RecordingTransport, TelegramNotifier, build_notifier

    empty = Secrets()
    expect(not empty.has("kestrel_telegram_token"), "a token leaked into the check environment")
    results = []
    for kind in ("auto", "telegram", "null"):
        n = build_notifier(NotifyConfig(kind=kind), empty)  # type: ignore[arg-type]
        expect(isinstance(n, NullNotifier), f"kind={kind} without a token gave {n.name}")
        for t in ALERT_TYPES:
            results.append(n.send(Alert(t, "title", "body")))  # type: ignore[arg-type]
        close_notifier(n)
    expect(not any(results), "NullNotifier.send must be a no-op returning False")
    console = build_notifier(NotifyConfig(kind="console"), empty)
    expect(isinstance(console, ConsoleNotifier), "console on request")

    # A token value is never written here: it is built at run time and only checked for presence.
    fake_value = "-".join(["placeholder", "value"])
    chat_only = Secrets.model_validate({"KESTREL_TELEGRAM_CHAT_ID": ALLOWED})
    with_both = Secrets.model_validate(
        {"KESTREL_TELEGRAM_CHAT_ID": ALLOWED, "KESTREL_TELEGRAM_TOKEN": fake_value}
    )
    token_only = Secrets.model_validate({"KESTREL_TELEGRAM_TOKEN": fake_value})
    rec = RecordingTransport()
    expect(
        isinstance(build_notifier(NotifyConfig(), chat_only, transport=rec), NullNotifier),
        "chat id without token must give NullNotifier",
    )
    expect(
        isinstance(build_notifier(NotifyConfig(), token_only, transport=rec), NullNotifier),
        "token without chat id must give NullNotifier",
    )
    clock = SimClock(datetime(2026, 12, 10, tzinfo=UTC))
    comp = build_notifier(NotifyConfig(rate_limit_minutes=5), with_both, transport=rec, clock=clock)
    expect(isinstance(comp, CompositeNotifier), f"auto with token gave {comp.name}")
    assert isinstance(comp, CompositeNotifier)
    kinds = [type(c).__name__ for c in comp.notifiers]
    expect(kinds == ["ConsoleNotifier", "RateLimitedNotifier"], f"composite children {kinds}")
    rl = comp.notifiers[1]
    assert isinstance(rl, RateLimitedNotifier)
    expect(isinstance(rl.inner, TelegramNotifier), "telegram behind the rate limiter")
    expect(rl.window == timedelta(minutes=5), "rate_limit_minutes not honoured")
    with capture_logs() as logs:
        for _ in range(3):
            comp.send(Alert("adapter_error_streak", "adapter errors", "5 in a row"))
    alerts = [e for e in logs if e.get("event") == "alert"]
    expect(len(alerts) == 3, f"console must log every alert, got {len(alerts)}")
    expect(len(rec.messages) == 1, f"telegram must be rate-limited, got {len(rec.messages)}")
    expect(rec.messages[0][0] == ALLOWED, "sent to the configured chat id")
    expect(rec.messages[0][1].startswith("WARNING: adapter errors"), "severity prefix")
    with capture_logs() as logs:
        ok = ConsoleNotifier().send(Alert("info", "t", "b", meta={"event": "x", "title": "y"}))
    expect(ok and logs[-1]["title"] == "t" and logs[-1]["meta_event"] == "x", "meta collision")
    close_notifier(comp)
    expect(rec.closed, "close_notifier reaches the transport")
    expect(not GUARD["bot_constructed"], "a PTB Bot was constructed")
    return "no token -> NullNotifier (send no-op); console on request; console+telegram composite"


def _slow_sender(delay: float) -> Any:
    class Slow:
        def __init__(self) -> None:
            self.calls: list[tuple[str, str, int, int]] = []

        async def send_message(self, chat_id: str, text: str) -> None:
            await asyncio.sleep(delay)
            loop_id = id(asyncio.get_running_loop())
            self.calls.append((chat_id, text, threading.get_ident(), loop_id))

        async def send_document(self, chat_id: str, path: Path, caption: str = "") -> None:
            await self.send_message(chat_id, f"doc:{path.name}:{caption}")

    return Slow()


def check_transport_nonblocking() -> str:
    from kestrel.notify.worker import BackgroundWorker, QueuedTransport

    sender = _slow_sender(0.25)
    worker = BackgroundWorker(name="check-02f")
    qt = QueuedTransport(sender, worker=worker)
    t0 = time.perf_counter()
    for i in range(12):
        qt.send_message(ALLOWED, f"m{i}")
    qt.send_document(ALLOWED, ROOT / "README.md", "cap")
    enqueue_s = time.perf_counter() - t0
    expect(enqueue_s < 0.25, f"13 sends took {enqueue_s:.3f}s to enqueue: the caller waited")
    expect(len(sender.calls) <= 1, "messages were delivered synchronously")
    undelivered = qt.close(timeout=15.0)
    worker.close()
    expect(undelivered == 0 and qt.sent == 13, f"sent {qt.sent}, undelivered {undelivered}")
    texts = [c[1] for c in sender.calls]
    expect(texts == [f"m{i}" for i in range(12)] + ["doc:README.md:cap"], "order not kept")
    threads = {c[2] for c in sender.calls}
    loops = {c[3] for c in sender.calls}
    expect(len(threads) == 1 and threading.get_ident() not in threads, "not one worker thread")
    expect(len(loops) == 1, f"{len(loops)} event loops used; must be one")
    return f"13 sends enqueued in {enqueue_s * 1000:.1f} ms; delivered in order on one thread"


def check_transport_retries() -> str:
    from kestrel.notify.worker import BackgroundWorker, QueuedTransport

    class Flaky:
        def __init__(self, fail_times: int) -> None:
            self.fail_times = fail_times
            self.attempts: list[str] = []
            self.delivered: list[str] = []

        async def send_message(self, chat_id: str, text: str) -> None:
            self.attempts.append(text)
            if text.startswith("always") or len(self.attempts) <= self.fail_times:
                raise ConnectionError("simulated outage")
            self.delivered.append(text)

        async def send_document(self, chat_id: str, path: Path, caption: str = "") -> None:
            raise FileNotFoundError(path)

    worker = BackgroundWorker(name="check-02f-retry")
    flaky = Flaky(fail_times=2)
    qt = QueuedTransport(flaky, worker=worker, retry_delay=0.01)
    qt.send_message(ALLOWED, "eventually")
    qt.send_message(ALLOWED, "always fails")
    qt.send_message(ALLOWED, "after")
    qt.close(timeout=10.0)
    worker.close()
    expect(flaky.delivered == ["eventually", "after"], f"delivered {flaky.delivered}")
    expect(flaky.attempts.count("eventually") == 3, "two retries then success")
    expect(flaky.attempts.count("always fails") == 3, "dropped after exactly two retries")
    expect(qt.failed == 1 and qt.sent == 2, f"sent={qt.sent} failed={qt.failed}")
    return "a failure is retried twice; then logged and dropped; the queue keeps going"


def check_transport_bounded() -> str:
    from kestrel.notify.worker import BackgroundWorker, QueuedTransport

    release = threading.Event()

    class Blocked:
        def __init__(self) -> None:
            self.delivered: list[str] = []

        async def send_message(self, chat_id: str, text: str) -> None:
            while not release.is_set():
                await asyncio.sleep(0.01)
            self.delivered.append(text)

        async def send_document(self, chat_id: str, path: Path, caption: str = "") -> None:
            await self.send_message(chat_id, caption)

    worker = BackgroundWorker(name="check-02f-bounded")
    sender = Blocked()
    qt = QueuedTransport(sender, worker=worker, max_queue=5)
    qt.send_message(ALLOWED, "first")
    expect(wait_until(lambda: qt.pending == 0, 5.0), "consumer did not take the first message")
    t0 = time.perf_counter()
    for i in range(8):
        qt.send_message(ALLOWED, f"q{i}")
    elapsed = time.perf_counter() - t0
    expect(elapsed < 0.2, f"enqueue on a full queue blocked for {elapsed:.3f}s")
    expect(qt.dropped == 3 and qt.pending == 5, f"dropped={qt.dropped} pending={qt.pending}")
    release.set()
    qt.close(timeout=10.0)
    worker.close()
    expect(sender.delivered == ["first", "q0", "q1", "q2", "q3", "q4"], f"{sender.delivered}")
    return "queue bound 5: 3 extra messages dropped and counted, enqueue never blocked"


def check_transport_close_timeout() -> str:
    from kestrel.notify.worker import BackgroundWorker, QueuedTransport

    class Hangs:
        async def send_message(self, chat_id: str, text: str) -> None:
            await asyncio.Event().wait()

        async def send_document(self, chat_id: str, path: Path, caption: str = "") -> None:
            await asyncio.Event().wait()

    worker = BackgroundWorker(name="check-02f-hang")
    qt = QueuedTransport(Hangs(), worker=worker, send_timeout=60.0)
    for i in range(3):
        qt.send_message(ALLOWED, f"h{i}")
    t0 = time.perf_counter()
    undelivered = qt.close(timeout=0.5)
    elapsed = time.perf_counter() - t0
    worker.close(1.0)
    expect(elapsed < 2.0, f"close took {elapsed:.2f}s with a 0.5 s timeout")
    expect(undelivered == 3, f"undelivered {undelivered}, want 3")
    qt.send_message(ALLOWED, "late")
    expect(qt.dropped == 4, "a send after close must be dropped, not raise")
    return f"close(0.5) returned in {elapsed:.2f}s with 3 undelivered reported; later sends dropped"


def check_ptb_adapters() -> str:
    """PTB transport is queued; PtbSender and PtbUpdateSource speak PTB's API (fake bot)."""
    import inspect

    from telegram import Update

    from kestrel.notify.bot import PtbUpdateSource, message_from_update
    from kestrel.notify.telegram import PtbSender, PtbTransport
    from kestrel.notify.worker import QueuedTransport

    expect(issubclass(PtbTransport, QueuedTransport), "PtbTransport must queue (D12)")
    expect("asyncio.run(" not in inspect.getsource(PtbTransport), "asyncio.run in PtbTransport")

    class FakeBot:
        def __init__(self, updates: tuple[Any, ...]) -> None:
            self.calls: list[tuple[str, dict[str, Any]]] = []
            self.updates = updates

        async def send_message(self, **kw: Any) -> None:
            self.calls.append(("send_message", kw))

        async def send_document(self, **kw: Any) -> None:
            self.calls.append(("send_document", kw))

        async def delete_webhook(self, **kw: Any) -> bool:
            self.calls.append(("delete_webhook", kw))
            return True

        async def get_updates(self, **kw: Any) -> tuple[Any, ...]:
            self.calls.append(("get_updates", kw))
            return self.updates

    date = int(datetime(2026, 12, 10, tzinfo=UTC).timestamp())
    chat = {"id": int(ALLOWED), "type": "private"}
    raw = [
        {"update_id": 7, "message": {"message_id": 1, "date": date, "chat": chat, "text": "/x"}},
        {"update_id": 8, "edited_message": {"message_id": 1, "date": date, "chat": chat}},
        {"update_id": 9, "message": {"message_id": 2, "date": date, "chat": chat}},
    ]
    updates = tuple(Update.de_json(r, None) for r in raw)
    got = [message_from_update(u) for u in updates]
    expect(
        [(m.update_id, m.chat_id, m.text) for m in got]
        == [(7, ALLOWED, "/x"), (8, "", ""), (9, ALLOWED, "")],
        f"PTB Update conversion: {got}",
    )
    bot = FakeBot(updates)
    sender = PtbSender(bot)  # type: ignore[arg-type]
    source = PtbUpdateSource(bot)  # type: ignore[arg-type]

    async def drive() -> list[Any]:
        await sender.send_message(ALLOWED, "a < b & c\n```\nx  1\n```")
        await sender.send_document(ALLOWED, ROOT / "README.md", "caption")
        await source.start()
        batch = await source.fetch(5, 30.0)
        await source.close(10)
        return list(batch)

    batch = asyncio.run(drive())
    names = [c[0] for c in bot.calls]
    expect(
        names == ["send_message", "send_document", "delete_webhook", "get_updates", "get_updates"],
        f"calls {names}",
    )
    msg = bot.calls[0][1]
    expect(msg["parse_mode"] == "HTML", "text must go out as HTML for the fixed-width block")
    expect(msg["text"] == "a &lt; b &amp; c\n<pre>x  1</pre>", f"html {msg['text']!r}")
    doc = bot.calls[1][1]
    expect(isinstance(doc["document"], Path) and doc["filename"] == "README.md", "document path")
    expect(bot.calls[2][1] == {"drop_pending_updates": True}, "webhook removed, stale dropped")
    poll = bot.calls[3][1]
    expect(poll["offset"] == 5 and poll["timeout"] == 30, f"poll args {poll}")
    expect(poll["allowed_updates"] == ["message"], "only new messages are polled")
    expect(bot.calls[4][1]["offset"] == 10, "close confirms the offset")
    expect(len(batch) == 3, "fetch converts every update")
    return "PtbTransport queues; HTML <pre> tables; long polling via getUpdates, no webhook"


def check_commands() -> str:
    handlers, state, cb = make_handlers()
    replies: dict[str, Any] = {}
    for cmd in (
        "/status",
        "/equity",
        "/positions",
        "/trades",
        "/signals",
        "/report",
        "/help",
        "/start",
        "/nonsense",
    ):
        replies[cmd] = handlers.handle(cmd, [], ALLOWED)
    for cmd, reply in replies.items():
        expect(isinstance(reply, str), f"{cmd} gave {type(reply).__name__}")
        check_reply_caps(reply, cmd)
    status = replies["/status"]
    expect("last cycle: 2026-12-10 08:00 +07 (ok)" in status, f"status time not local: {status}")
    expect("halted: no" in status, "status halt line")
    equity = replies["/equity"]
    for needle in ("1,234,567.89", "-1,234.50", "+5,678.25", "-3.45%", "1,300,000.00"):
        expect(needle in equity, f"equity lacks {needle}: {equity!r}")
    positions = replies["/positions"]
    expect("```" in positions and "97,500.00" in positions, "positions table")
    expect("100,000,000" in positions and "0.00001234" in positions, "qty and small prices")
    trades = replies["/trades"]
    expect(state.trade_requests[-1] == 10, "default /trades is 10")
    expect("12-10 08:00" in trades and "65,000.50" in trades, f"trades: {trades!r}")
    expect(handlers.handle("/trades", ["5"], ALLOWED).count("BTC/USDT") == 5, "/trades 5")
    handlers.handle("/trades", ["500"], ALLOWED)
    expect(state.trade_requests[-1] == 30, "/trades is capped at 30")
    expect(handlers.handle("/trades", ["abc"], ALLOWED).startswith("usage"), "/trades abc")
    expect(handlers.handle("/trades", ["0"], ALLOWED).startswith("usage"), "/trades 0")
    signals = replies["/signals"]
    expect(signals.index("BTC/USDT") < signals.index("ETH/USDT"), "largest weight first")
    expect("25.0%" in signals, "weights as percentages")
    expect(replies["/report"] == "no report yet", "no report")
    help_text = replies["/help"]
    for name in ("status", "equity", "positions", "trades", "signals", "halt", "resume"):
        expect(f"/{name}" in help_text, f"help lacks /{name}")
    expect("/report" in help_text and replies["/start"] == help_text, "/start shows help")
    expect(replies["/nonsense"].startswith("Unknown command"), "unknown command")
    expect(handlers.handle("/status@kestrel_bot", [], ALLOWED) == status, "@botname suffix")
    expect(handlers.handle_text("hello there", ALLOWED) is None, "plain text gets no reply")
    expect(not cb.halts and not cb.resumes, "read commands changed state")
    return "all 9 commands answer within 40 lines / 4 096 chars; local times; separators"


def check_halt_resume() -> str:
    handlers, state, cb = make_handlers()
    expect(handlers.handle("/halt", [], ALLOWED).startswith("usage"), "/halt needs a reason")
    expect(not cb.halts, "/halt without a reason called the callback")
    reply = handlers.handle("/halt", ["manual", "stop"], ALLOWED)
    expect(cb.halts == ["manual stop"] and reply.startswith("halt set: manual stop"), reply)
    again = handlers.handle("/halt", ["other"], ALLOWED)
    expect(again.startswith("already halted: manual stop") and len(cb.halts) == 1, again)
    expect("HALTED: manual stop" in handlers.handle("/status", [], ALLOWED), "status shows halt")
    wrong = handlers.handle("/resume", ["please"], ALLOWED)
    expect(wrong.startswith("resume refused") and not cb.resumes, f"wrong reason: {wrong}")
    expect(handlers.handle("/resume", [], ALLOWED).startswith("usage"), "/resume needs text")
    ok = handlers.handle("/resume", ["Manual", "STOP"], ALLOWED)
    expect(ok.startswith("resumed") and cb.resumes == ["Manual STOP"], f"resume: {ok}")
    expect(state.halt["halted"] is False, "halt not cleared")
    expect(handlers.handle("/resume", ["x"], ALLOWED).startswith("not halted"), "not halted")
    # When status cannot be read, the callback still decides, and /halt still goes through.
    state.fail = True
    expect(handlers.handle("/halt", ["db", "down"], ALLOWED).startswith("halt set"), "fail-safe")
    expect(handlers.handle("/resume", ["nope"], ALLOWED).startswith("resume refused"), "cb")
    return "/resume only with the active reason (case-insensitive); /halt never overwrites"


def check_formatting() -> str:
    from zoneinfo import ZoneInfo

    from kestrel.notify.base import Alert
    from kestrel.notify.formatting import (
        ELLIPSIS,
        MAX_CHARS,
        fit_message,
        fmt_money,
        fmt_ts,
        tg_len,
        to_telegram_html,
    )
    from kestrel.notify.telegram import format_alert

    handlers, state, _ = make_handlers()
    state.n_positions = 200
    long_table = handlers.handle("/positions", [], ALLOWED)
    check_reply_caps(long_table, "/positions x200")
    lines = long_table.split("\n")
    expect(len(lines) == 40 and lines[-1] == ELLIPSIS, f"{len(lines)} lines, last {lines[-1]!r}")
    expect(lines[-2] == "```", "the cut closes the fixed-width block before '...'")
    huge = format_alert(Alert("info", "big", "\n".join(["x" * 300] * 30)))
    expect(tg_len(huge) <= MAX_CHARS and huge.endswith(ELLIPSIS), f"alert {tg_len(huge)} chars")
    one_line = fit_message("y" * 10_000)
    expect(tg_len(one_line) <= MAX_CHARS and one_line.endswith(ELLIPSIS), "single long line")
    emoji = fit_message("\U0001f600" * 3000)
    expect(tg_len(emoji) <= MAX_CHARS, f"UTF-16 count: {tg_len(emoji)}")
    expect(fit_message("short\ntext") == "short\ntext", "a short message is unchanged")
    expect(fmt_money(1234567.891) == "1,234,567.89", "thousands separators")
    tz = ZoneInfo("Asia/Bangkok")
    expect(fmt_ts("2026-12-10T01:00:00+00:00", tz) == "2026-12-10 08:00 +07", "display_tz")
    expect(fmt_ts("2026-12-10T01:00:00", tz) == "2026-12-10 08:00 +07", "naive taken as UTC")
    html = to_telegram_html("<b>x</b>\n```\na & b\n```")
    expect(html == "&lt;b&gt;x&lt;/b&gt;\n<pre>a &amp; b</pre>", f"html {html!r}")
    expect(format_alert(Alert("halt", "HALT", "dd")).startswith("CRITICAL: HALT"), "prefix")
    return "40-line and 4 096-char caps with a final '...'; blocks closed; +07 times; 1,234.56"


def check_report_delivery() -> str:
    from kestrel.notify.base import Alert
    from kestrel.notify.telegram import RecordingTransport, TelegramNotifier

    handlers, state, _ = make_handlers()
    small = SCRATCH / "report.html"
    small.write_text("<html>report</html>", encoding="utf-8")
    state.report = small
    reply = handlers.handle("/report", [], ALLOWED)
    expect(isinstance(reply, tuple) and reply[1] == small, f"/report gave {reply!r}")
    state.report = SCRATCH / "gone.html"
    missing = handlers.handle("/report", [], ALLOWED)
    expect(isinstance(missing, str) and "file missing: gone.html" in missing, f"{missing!r}")
    big = SCRATCH / "big.html"
    with big.open("wb") as fh:  # sparse: no disk is used
        fh.truncate(50_000_001)
    state.report = big
    too_big = handlers.handle("/report", [], ALLOWED)
    expect(isinstance(too_big, str) and "50 MB limit" in too_big, f"{too_big!r}")
    rec = RecordingTransport()
    tn = TelegramNotifier(rec, ALLOWED)
    tn.send(Alert("weekly_report", "weekly", "see attached", attachment=small))
    tn.send(Alert("weekly_report", "weekly", "see attached", attachment=SCRATCH / "gone.html"))
    expect(len(rec.documents) == 1 and rec.documents[0][1] == small, "one document sent")
    expect("attachment not sent: file missing" in rec.messages[1][1], "missing attachment said")
    return "/report sends the file; missing and over-50 MB files are reported, not sent"


def _start_bot(handlers: Any, source: Any, transport: Any, name: str) -> tuple[Any, Any]:
    from kestrel.notify.bot import TelegramBot
    from kestrel.notify.worker import BackgroundWorker

    worker = BackgroundWorker(name=name)
    bot = TelegramBot(
        handlers, transport, source, worker=worker, poll_timeout=0.05, error_backoff=0.01
    )
    t0 = time.perf_counter()
    bot.start()
    expect(time.perf_counter() - t0 < 0.5, "start() blocked")
    return bot, worker


def check_bot_commands() -> str:
    """The scratch run: every command through a running bot with the recording transport."""
    from kestrel.notify.bot import FakeUpdateSource
    from kestrel.notify.telegram import RecordingTransport

    handlers, state, cb = make_handlers()
    report = SCRATCH / "latest.html"
    report.write_text("<html>latest</html>", encoding="utf-8")
    state.report = report
    script = [
        "/help",
        "/status",
        "/equity",
        "/positions",
        "/trades 3",
        "/signals",
        "/report",
        "/halt scratch run",
        "/status",
        "/resume wrong text",
        "/resume scratch run",
        "/status",
    ]
    source = FakeUpdateSource()
    rec = RecordingTransport()
    bot, worker = _start_bot(handlers, source, rec, "check-02f-bot")
    for text in script:
        source.push(ALLOWED, text)
    expect(wait_until(lambda: bot.seen == len(script)), f"bot saw {bot.seen}/{len(script)}")
    stopped = bot.stop(timeout=5.0)
    worker.close()
    expect(stopped and not bot.running, "stop() did not finish the polling task")
    expect(source.started and source.closed, "update source not started and closed")
    expect(source.final_offset == len(script) + 1, f"final offset {source.final_offset}")
    expect(len(rec.messages) == len(script) - 1, f"{len(rec.messages)} text replies")
    expect(len(rec.documents) == 1 and rec.documents[0][1] == report, "/report document")
    expect({c for c, _ in rec.messages} == {ALLOWED}, "a reply went to another chat")
    for (_, text), cmd in zip(rec.messages, [s for s in script if s != "/report"], strict=True):
        check_reply_caps(text, cmd)
    texts = [t for _, t in rec.messages]
    expect(texts[7].startswith("HALTED") or "HALTED: scratch run" in texts[7], "halt shown")
    expect(texts[8].startswith("resume refused") and texts[9].startswith("resumed"), "resume")
    expect(cb.halts == ["scratch run"] and cb.resumes == ["scratch run"], "callbacks")
    expect(not state.halt["halted"], "halt left set")
    return f"{len(script)} messages, every command answered by the running bot; stop() clean"


def check_unknown_chat() -> str:
    from structlog.testing import capture_logs

    from kestrel.notify.bot import FakeUpdateSource
    from kestrel.notify.telegram import RecordingTransport

    handlers, _, cb = make_handlers()
    source = FakeUpdateSource()
    rec = RecordingTransport()
    with capture_logs() as logs:
        bot, worker = _start_bot(handlers, source, rec, "check-02f-unknown")
        for chat, text in (
            (STRANGER, "/status"),
            (STRANGER, "/halt pwned"),
            ("-100" + ALLOWED, "/positions"),
            (STRANGER, "/resume x"),
            (int(ALLOWED), "/status"),
        ):
            source.push(chat, text)
        expect(wait_until(lambda: bot.seen == 5), f"bot saw {bot.seen}/5")
        bot.stop()
        worker.close()
    warned = [e["chat_id"] for e in logs if e.get("event") == "telegram_unknown_sender"]
    expect(sorted(warned) == sorted([STRANGER, "-100" + ALLOWED]), f"logged {warned}")
    expect(len(rec.messages) == 1 and rec.messages[0][0] == ALLOWED, f"replies {rec.messages}")
    expect(not cb.halts and not cb.resumes, "an unknown chat changed state")
    expect(bot.ignored == 4 and handlers.ignored == 4, f"ignored {bot.ignored}")
    expect(handlers.handle("/status", [], "") is None, "empty sender")
    empty, _, _ = make_handlers()
    empty.allowed = ""
    expect(empty.handle("/status", [], "") is None, "an empty allowed id serves nobody")
    return "unknown chats get no reply and are logged once each; int chat id matched as string"


def check_bot_resilience() -> str:
    from kestrel.notify.bot import FakeUpdateSource
    from kestrel.notify.telegram import RecordingTransport

    handlers, state, _ = make_handlers()
    source = FakeUpdateSource()
    source.fail_next(3)

    class Exploding(RecordingTransport):
        def send_message(self, chat_id: str, text: str) -> None:
            if text.startswith("status"):
                raise RuntimeError("transport broke")
            super().send_message(chat_id, text)

    rec = Exploding()
    bot, worker = _start_bot(handlers, source, rec, "check-02f-resilience")
    source.push(ALLOWED, "/help")
    expect(wait_until(lambda: bot.seen == 1), "bot did not recover from poll failures")
    expect(bot.errors >= 3, f"poll failures not counted: {bot.errors}")
    state.fail = True
    source.push(ALLOWED, "/status")
    expect(wait_until(lambda: bot.seen == 2), "bot died on a failing state read")
    state.fail = False
    source.push(ALLOWED, "/status")
    source.push(ALLOWED, "/equity")
    expect(wait_until(lambda: bot.seen == 4), "bot died on a failing transport")
    expect(bot.running, "bot stopped after errors")
    bot.stop()
    worker.close()
    texts = [t for _, t in rec.messages]
    expect(texts[1].startswith("/status failed (RuntimeError)"), f"error reply {texts[1:2]}")
    expect(texts[-1].startswith("equity"), "bot kept answering after a transport error")
    return "poll errors back off and recover; failing reads and sends never stop the bot"


def check_statestore_compat() -> str:
    """The real live StateStore satisfies StateReader structurally (read-only use)."""
    from kestrel.live.state import StateStore
    from kestrel.notify.telegram import CommandHandlers

    store = StateStore(":memory:")
    store.set_halt(True, "owner check", datetime(2026, 12, 10, tzinfo=UTC))
    seen: list[str] = []
    handlers = CommandHandlers(
        store, allowed_chat_id=ALLOWED, halt=seen.append, resume=lambda _: False
    )
    for cmd in ("/status", "/equity", "/positions", "/trades", "/signals", "/report"):
        reply = handlers.handle(cmd, [], ALLOWED)
        expect(isinstance(reply, str) and "failed" not in reply, f"{cmd}: {reply!r}")
    expect("HALTED: owner check" in str(handlers.handle("/status", [], ALLOWED)), "halt shown")
    expect(not seen, "read commands called halt")
    return "every read command works on an empty StateStore"


def check_handoff() -> str:
    path = ROOT / "docs" / "handoff" / "02f.md"
    expect(path.is_file(), "docs/handoff/02f.md missing")
    text = path.read_text(encoding="utf-8")
    headings = (
        "Summary line",
        "Done:",
        "Not done and why:",
        "Defects closed",
        "Contract changes",
        "Dependency requests",
        "Requests for other owners:",
        "Owner decisions",
        "Decisions (",
        "Owner checks",
        "Smoke gate",
    )
    missing = [h for h in headings if h not in text]
    expect(not missing, f"handoff lacks {missing}")
    expect("D12" in text and "d12-nonblocking" in text, "handoff does not name the D12 check")
    return "docs/handoff/02f.md has every template heading and names the D12 checks"


def check_no_network() -> str:
    expect(not GUARD["bot_constructed"], f"PTB Bot constructed: {GUARD['bot_constructed']}")
    expect(not GUARD["connects"], f"network connects attempted: {GUARD['connects']}")
    return "no python-telegram-bot Bot constructed, no non-loopback connect attempted"


CHECKS: tuple[tuple[str, Callable[[], str], bool], ...] = (
    # (name, function, static)
    ("ruff-check", check_ruff, True),
    ("ruff-format", check_format, True),
    ("mypy", check_mypy, True),
    ("lint-imports", check_lint_imports, True),
    ("secrets-scan", check_secrets_scan, True),
    ("boundaries", check_boundaries, False),
    ("alert-types", check_alert_types, False),
    ("rate-limit", check_rate_limit, False),
    ("selection", check_selection, False),
    ("d12-nonblocking", check_transport_nonblocking, False),
    ("d12-retries", check_transport_retries, False),
    ("d12-bounded", check_transport_bounded, False),
    ("d12-close-timeout", check_transport_close_timeout, False),
    ("ptb-adapters", check_ptb_adapters, False),
    ("commands", check_commands, False),
    ("halt-resume", check_halt_resume, False),
    ("formatting", check_formatting, False),
    ("report-delivery", check_report_delivery, False),
    ("bot-commands", check_bot_commands, False),
    ("unknown-chat", check_unknown_chat, False),
    ("bot-resilience", check_bot_resilience, False),
    ("statestore-compat", check_statestore_compat, False),
    ("handoff", check_handoff, False),
    ("no-network", check_no_network, False),
)


def main(argv: list[str] | None = None) -> int:
    global SCRATCH
    parser = argparse.ArgumentParser(description="plan 02f done-when checks")
    parser.add_argument("--fast", action="store_true", help="skip the static tool runs")
    args = parser.parse_args(argv)
    sys.path.insert(0, str(ROOT / "src"))
    install_guards()
    quiet_logging()
    failed: list[str] = []
    started = time.perf_counter()
    with tempfile.TemporaryDirectory(prefix="kestrel-check02f-", ignore_cleanup_errors=True) as tmp:
        SCRATCH = Path(tmp)
        for name, fn, static in CHECKS:
            if static and args.fast:
                print(f"SKIP  {name} (--fast)")
                continue
            t0 = time.perf_counter()
            try:
                detail, ok = with_timeout(fn, 900.0 if static else CHECK_TIMEOUT_S), True
            except CheckError as exc:
                detail, ok = str(exc), False
            except Exception as exc:  # noqa: BLE001 - any crash is a failed check
                detail, ok = f"{type(exc).__name__}: {exc}", False
                traceback.print_exc()
            print(
                f"{'PASS' if ok else 'FAIL':5} {name}: {detail} [{time.perf_counter() - t0:.1f}s]",
                flush=True,
            )
            if not ok:
                failed.append(name)
    total = time.perf_counter() - started
    if failed:
        print(f"checks/02f: FAIL ({', '.join(failed)}) in {total:.1f}s")
        return 1
    print(f"checks/02f: ok in {total:.1f}s")
    return 0


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    sys.exit(main())
