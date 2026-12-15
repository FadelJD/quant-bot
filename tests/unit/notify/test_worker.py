"""The background worker and the queued transport (D12, notifier half).

The trading loop never waits on Telegram: a send puts the message on a bounded queue and returns;
one consumer on one background thread and event loop delivers in order, retries twice, then logs
and drops. ``close()`` drains within a timeout. No ``asyncio.run`` anywhere in ``notify/``.
"""

from __future__ import annotations

import ast
import asyncio
import threading
import weakref
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path

import pytest
from structlog.testing import capture_logs

from kestrel.notify import worker as worker_module
from kestrel.notify.telegram import PtbTransport
from kestrel.notify.worker import (
    DEFAULT_MAX_QUEUE,
    DEFAULT_RETRIES,
    MAX_RETRY_AFTER_S,
    BackgroundWorker,
    QueuedTransport,
)
from tests.helpers import REPO_ROOT
from tests.unit.notify._doubles import WAIT_S, FlakySender, GatedSender, fake_token

NOTIFY = REPO_ROOT / "src" / "kestrel" / "notify"


@pytest.fixture
def worker() -> Iterator[BackgroundWorker]:
    w = BackgroundWorker("test-worker")
    yield w
    w.close(WAIT_S)


def transport(sender: object, worker: BackgroundWorker, **kw: object) -> QueuedTransport:
    return QueuedTransport(sender, worker=worker, retry_delay=0.0, **kw)  # type: ignore[arg-type]


# --------------------------------------------------------------------------- D12


def test_d12_sends_never_block_the_caller(worker: BackgroundWorker) -> None:
    """Thirteen sends return while the first delivery is still held up on the network."""
    sender = GatedSender()
    t = transport(sender, worker)
    for i in range(13):
        t.send_message("1", f"m{i}")
    assert sender.started.wait(WAIT_S)
    assert sender.texts == []  # nothing delivered yet: the caller did not wait for any of it
    assert t.pending == 12 and t.sent == 0
    sender.gate.set()
    assert t.close(WAIT_S) == 0
    assert sender.texts == [f"m{i}" for i in range(13)]  # in order
    assert len(sender.threads) == 1 and threading.get_ident() not in sender.threads
    assert sender.threads == {worker.thread.ident if worker.thread else -1}
    assert len(sender.loops) == 1
    assert t.sent == 13 and t.failed == 0 and t.dropped == 0


def test_d12_no_asyncio_run_in_notify() -> None:
    calls = []
    for path in sorted(NOTIFY.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "run"
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "asyncio"
            ):
                calls.append(f"{path.name}:{node.lineno}")
    assert calls == []
    assert issubclass(PtbTransport, QueuedTransport)


def test_notify_never_imports_live_or_execution() -> None:
    bad = []
    for path in sorted(NOTIFY.glob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            names: list[str] = []
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                names = [node.module]
            bad += [
                f"{path.name}: {n}"
                for n in names
                if n.startswith(("kestrel.live", "kestrel.execution"))
            ]
    assert bad == []


# --------------------------------------------------------------------------- delivery


def test_documents_and_messages_share_the_queue(worker: BackgroundWorker, tmp_path: Path) -> None:
    sender = GatedSender(open_gate=True)
    t = transport(sender, worker)
    t.send_message("1", "first")
    t.send_document("1", tmp_path / "r.html", "caption")
    t.send_message(1, "last")  # type: ignore[arg-type]
    assert t.close(WAIT_S) == 0
    assert sender.texts == ["first", "last"]
    assert sender.documents == [("1", tmp_path / "r.html", "caption")]


def test_a_failure_is_retried_twice_then_logged_and_dropped(worker: BackgroundWorker) -> None:
    sender = FlakySender(failures=99, error=ConnectionError(f"bot{fake_token()} unreachable"))
    t = QueuedTransport(sender, worker=worker, retry_delay=0.0, scrub_values=(fake_token(),))
    with capture_logs() as logs:
        t.send_message("1", "alert")
        assert t.close(WAIT_S) == 0
    assert DEFAULT_RETRIES == 2
    assert sender.attempts == 3 and t.attempts == 3
    assert t.failed == 1 and t.sent == 0
    events = [e["event"] for e in logs]
    assert events == ["telegram_send_retry", "telegram_send_retry", "telegram_send_dropped"]
    assert logs[-1]["attempts"] == 3
    assert fake_token() not in str(logs)


def test_a_retry_that_succeeds_delivers_once(worker: BackgroundWorker) -> None:
    sender = FlakySender(failures=1)
    t = transport(sender, worker)
    t.send_message("1", "alert")
    assert t.close(WAIT_S) == 0
    assert sender.texts == ["alert"] and t.sent == 1 and t.attempts == 2


def test_retries_are_configurable(worker: BackgroundWorker) -> None:
    sender = FlakySender(failures=99)
    t = transport(sender, worker, retries=0)
    t.send_message("1", "alert")
    t.close(WAIT_S)
    assert sender.attempts == 1 and t.failed == 1


def test_a_send_that_hangs_times_out_and_counts_as_failed(worker: BackgroundWorker) -> None:
    sender = GatedSender()  # never released
    t = transport(sender, worker, retries=0, send_timeout=0.01)
    t.send_message("1", "alert")
    t.send_message("1", "next")
    assert t.close(WAIT_S) == 0
    assert t.failed == 2 and sender.texts == []
    sender.gate.set()


def test_retry_delay_doubles_and_honours_retry_after_up_to_the_cap() -> None:
    t = QueuedTransport(GatedSender(), retry_delay=1.0)
    plain = RuntimeError("x")
    assert [t._delay(plain, n) for n in (1, 2, 3)] == [1.0, 2.0, 4.0]

    class RetryAfterError(Exception):
        def __init__(self, hint: object) -> None:
            super().__init__("flood")
            self.retry_after = hint

    assert t._delay(RetryAfterError(5), 1) == 5.0
    assert t._delay(RetryAfterError(timedelta(seconds=7)), 1) == 7.0
    assert t._delay(RetryAfterError(3600), 1) == MAX_RETRY_AFTER_S == 60.0
    assert t._delay(RetryAfterError(0.5), 2) == 2.0  # the backoff is longer
    assert t._delay(RetryAfterError(-1), 1) == 1.0
    assert t._delay(RetryAfterError("soon"), 1) == 1.0
    t.close(0.1)


# --------------------------------------------------------------------------- bounds and close


def test_the_queue_is_bounded_and_overflow_is_counted(worker: BackgroundWorker) -> None:
    assert DEFAULT_MAX_QUEUE == 200
    sender = GatedSender()
    t = transport(sender, worker, max_queue=3)
    t.send_message("1", "in flight")
    assert sender.started.wait(WAIT_S)  # taken by the consumer: the queue is empty again
    with capture_logs() as logs:
        for i in range(5):
            t.send_message("1", f"q{i}")
    assert t.pending == 3 and t.dropped == 2
    assert [e["event"] for e in logs] == ["telegram_queue_full"] * 2
    sender.gate.set()
    assert t.close(WAIT_S) == 0
    assert sender.texts == ["in flight", "q0", "q1", "q2"]


def test_close_gives_up_at_the_timeout_and_counts_what_was_left(worker: BackgroundWorker) -> None:
    sender = GatedSender()
    t = transport(sender, worker)
    for i in range(4):
        t.send_message("1", f"m{i}")
    assert sender.started.wait(WAIT_S)
    with capture_logs() as logs:
        assert t.close(0.02) == 4  # one in flight, three queued
    assert t.dropped == 4
    assert logs[-1]["event"] == "telegram_close_undelivered" and logs[-1]["undelivered"] == 4
    sender.gate.set()


def test_sends_after_close_are_dropped_and_counted(worker: BackgroundWorker) -> None:
    t = transport(GatedSender(open_gate=True), worker)
    assert t.close(WAIT_S) == 0
    assert t.close(WAIT_S) == 0  # a second close does nothing
    with capture_logs() as logs:
        t.send_message("1", "late")
        t.send_document("1", Path("x"), "late")
    assert t.dropped == 2
    assert [e["event"] for e in logs] == ["telegram_send_after_close"] * 2


def test_a_transport_without_a_worker_owns_and_stops_its_own() -> None:
    sender = GatedSender(open_gate=True)
    t = QueuedTransport(sender)
    t.send_message("1", "hello")
    assert t.close(WAIT_S) == 0
    assert sender.texts == ["hello"]
    assert t.worker.closed and not t.worker.running


def test_a_closed_worker_drops_new_sends(worker: BackgroundWorker) -> None:
    t = transport(GatedSender(open_gate=True), worker)
    worker.close(WAIT_S)
    t.send_message("1", "late")
    assert t.dropped == 1


def test_close_from_the_worker_thread_returns_at_once(worker: BackgroundWorker) -> None:
    sender = GatedSender(open_gate=True)
    t = transport(sender, worker)
    t.send_message("1", "a")

    async def close_here() -> int:
        return t.close(WAIT_S)

    assert worker.submit(close_here).result(WAIT_S) == 0


def test_a_consumer_that_died_is_reported_on_close(worker: BackgroundWorker) -> None:
    class Cancelling:
        async def send_message(self, chat_id: str, text: str) -> None:
            raise asyncio.CancelledError  # escapes the retry loop: the consumer task ends

        async def send_document(self, chat_id: str, path: Path, caption: str = "") -> None: ...

    t = transport(Cancelling(), worker)
    t.send_message("1", "x")
    with capture_logs() as logs:
        assert t.close(WAIT_S) == 1  # the message it was delivering never went out
    assert [e["event"] for e in logs] == ["telegram_close_error", "telegram_close_undelivered"]


# --------------------------------------------------------------------------- the worker


def _thread(w: BackgroundWorker) -> threading.Thread | None:
    return w.thread


def _closed(w: BackgroundWorker) -> bool:
    return w.closed


def test_worker_starts_on_first_use_and_runs_coroutines_on_its_thread() -> None:
    w = BackgroundWorker("lazy")
    assert _thread(w) is None and not _closed(w)
    assert not w.in_worker_thread()

    async def where() -> tuple[int, bool]:
        return threading.get_ident(), w.in_worker_thread()

    ident, inside = w.submit(where).result(WAIT_S)
    thread = _thread(w)
    assert inside and thread is not None and thread.is_alive() and ident == thread.ident
    hit = threading.Event()
    w.call_soon(hit.set)
    assert hit.wait(WAIT_S)
    w.close(WAIT_S)
    w.close(WAIT_S)  # idempotent
    assert _closed(w) and not w.running
    with pytest.raises(RuntimeError, match="is closed"):
        w.loop()


def test_closing_a_worker_that_never_started() -> None:
    w = BackgroundWorker()
    w.close()
    assert w.closed and w.thread is None


def test_closing_cancels_pending_tasks() -> None:
    w = BackgroundWorker()
    started = threading.Event()

    async def forever() -> None:
        started.set()
        await asyncio.Event().wait()

    future = w.submit(forever)
    assert started.wait(WAIT_S)
    w.close(WAIT_S)
    assert future.cancelled() or future.done()


def test_the_shared_worker_is_one_per_process_and_replaced_when_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(BackgroundWorker, "_shared", None)
    first = BackgroundWorker.shared()
    assert BackgroundWorker.shared() is first
    first.close()
    second = BackgroundWorker.shared()
    assert second is not first and not second.closed
    second.close()


def test_loop_errors_are_logged_scrubbed() -> None:
    loop = asyncio.new_event_loop()
    try:
        with capture_logs() as logs:
            worker_module._log_loop_exception(
                loop, {"exception": RuntimeError(f"url bot{fake_token()}/x")}
            )
            worker_module._log_loop_exception(loop, {"message": "Task was destroyed"})
    finally:
        loop.close()
    assert [e["event"] for e in logs] == ["notify_loop_error"] * 2
    assert fake_token() not in str(logs)
    assert logs[1]["error"] == "Task was destroyed"


def test_queued_messages_are_drained_at_interpreter_exit(monkeypatch: pytest.MonkeyPatch) -> None:
    w = BackgroundWorker("exit")
    sender = GatedSender(open_gate=True)
    t = QueuedTransport(sender, worker=w)
    monkeypatch.setattr(worker_module, "_LIVE", weakref.WeakSet([t]))
    monkeypatch.setattr(BackgroundWorker, "_shared", w)
    t.send_message("1", "last words")
    worker_module._drain_at_exit()
    assert sender.texts == ["last words"]
    assert w.closed
