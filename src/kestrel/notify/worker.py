"""One background thread with one event loop, and a bounded send queue on top of it (D12).

The trading loop never waits on Telegram. :class:`QueuedTransport` puts each message on a bounded
queue and returns at once; a single consumer task on the :class:`BackgroundWorker` loop delivers
the messages in order, retries each failure twice, then logs and drops it. ``close()`` drains what
is queued within a timeout. The Telegram bot's long polling (``kestrel.notify.bot``) runs on the
same loop, so the PTB client is only ever used from that one thread.
"""

from __future__ import annotations

import asyncio
import atexit
import concurrent.futures
import queue
import threading
import weakref
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Any, ClassVar, Literal, Protocol, TypeVar

from kestrel.logsetup import get_logger
from kestrel.notify.formatting import scrub

log = get_logger(__name__)

T = TypeVar("T")

DEFAULT_MAX_QUEUE = 200
DEFAULT_RETRIES = 2
DEFAULT_RETRY_DELAY_S = 1.0
DEFAULT_SEND_TIMEOUT_S = 30.0
DEFAULT_CLOSE_TIMEOUT_S = 5.0
MAX_RETRY_AFTER_S = 60.0


class BackgroundWorker:
    """One daemon thread that owns one asyncio event loop.

    The thread starts on first use. :meth:`shared` returns the process-wide instance that the
    PTB transport and the bot use by default, so both run on the same thread.
    """

    _shared: ClassVar[BackgroundWorker | None] = None
    _shared_lock: ClassVar[threading.Lock] = threading.Lock()

    def __init__(self, name: str = "kestrel-notify") -> None:
        """Create a stopped worker.

        Args:
            name: Thread name, visible in logs and debuggers.
        """
        self.name = name
        self._lock = threading.Lock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._closed = False

    @classmethod
    def shared(cls) -> BackgroundWorker:
        """Return the process-wide worker, creating it (or replacing a closed one) on demand."""
        with cls._shared_lock:
            if cls._shared is None or cls._shared.closed:
                cls._shared = cls()
            return cls._shared

    @property
    def closed(self) -> bool:
        """Whether :meth:`close` has been called."""
        return self._closed

    @property
    def thread(self) -> threading.Thread | None:
        """The worker thread, once started."""
        return self._thread

    @property
    def running(self) -> bool:
        """Whether the thread is alive."""
        return self._thread is not None and self._thread.is_alive()

    def in_worker_thread(self) -> bool:
        """Whether the caller is running on the worker thread."""
        return self._thread is not None and threading.current_thread() is self._thread

    def loop(self) -> asyncio.AbstractEventLoop:
        """Return the event loop, starting the thread on first use.

        Raises:
            RuntimeError: If the worker was closed.
        """
        with self._lock:
            if self._closed:
                raise RuntimeError(f"background worker {self.name!r} is closed")
            if self._loop is None:
                loop = asyncio.new_event_loop()
                loop.set_exception_handler(_log_loop_exception)
                ready = threading.Event()
                thread = threading.Thread(
                    target=self._run, args=(loop, ready), name=self.name, daemon=True
                )
                thread.start()
                ready.wait()
                self._loop, self._thread = loop, thread
            return self._loop

    @staticmethod
    def _run(loop: asyncio.AbstractEventLoop, ready: threading.Event) -> None:
        asyncio.set_event_loop(loop)
        loop.call_soon(ready.set)
        try:
            loop.run_forever()
        finally:
            try:
                pending = [t for t in asyncio.all_tasks(loop) if not t.done()]
                for task in pending:
                    task.cancel()
                if pending:
                    loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
                loop.run_until_complete(loop.shutdown_asyncgens())
            finally:
                loop.close()

    def submit(self, factory: Callable[[], Coroutine[Any, Any, T]]) -> concurrent.futures.Future[T]:
        """Run ``factory()`` on the loop and return a thread-safe future for its result.

        The coroutine is created only once the loop is known to be running, so a refused
        submission never leaves an un-awaited coroutine behind.

        Args:
            factory: A zero-argument callable that returns the coroutine to run.

        Returns:
            A :class:`concurrent.futures.Future`; ``cancel()`` on it cancels the task.
        """
        loop = self.loop()
        return asyncio.run_coroutine_threadsafe(factory(), loop)

    def call_soon(self, fn: Callable[[], object]) -> None:
        """Schedule a plain callable on the loop from any thread."""
        self.loop().call_soon_threadsafe(fn)

    def close(self, timeout: float = DEFAULT_CLOSE_TIMEOUT_S) -> None:
        """Cancel every task, stop the loop and join the thread (at most ``timeout`` seconds).

        Close the transports and the bot that use this worker first, so they can drain.
        """
        with self._lock:
            if self._closed:
                return
            self._closed = True
            loop, thread = self._loop, self._thread
        if loop is None or thread is None:
            return
        try:
            loop.call_soon_threadsafe(loop.stop)
        except RuntimeError:  # the loop already closed
            return
        if threading.current_thread() is not thread:
            thread.join(timeout)


def _log_loop_exception(loop: asyncio.AbstractEventLoop, context: dict[str, Any]) -> None:
    """Event-loop exception handler: log through structlog, scrubbed, never raise."""
    exc = context.get("exception")
    detail = f"{type(exc).__name__}: {exc}" if exc is not None else str(context.get("message"))
    log.error("notify_loop_error", error=scrub(detail))


class AsyncSender(Protocol):
    """What actually talks to Telegram; awaited on the worker loop only."""

    async def send_message(self, chat_id: str, text: str) -> None:
        """Send one plain-text message."""
        ...

    async def send_document(self, chat_id: str, path: Path, caption: str = "") -> None:
        """Upload one file."""
        ...


@dataclass(frozen=True)
class _Job:
    kind: Literal["message", "document"]
    chat_id: str
    text: str
    path: Path | None = None


class QueuedTransport:
    """A ``TelegramTransport`` that enqueues and returns; delivery happens on the worker loop.

    ``send_message`` and ``send_document`` never block and never raise: a full queue, a closed
    transport or a failed delivery is logged and counted, nothing more.
    """

    def __init__(
        self,
        sender: AsyncSender,
        *,
        worker: BackgroundWorker | None = None,
        max_queue: int = DEFAULT_MAX_QUEUE,
        retries: int = DEFAULT_RETRIES,
        retry_delay: float = DEFAULT_RETRY_DELAY_S,
        send_timeout: float = DEFAULT_SEND_TIMEOUT_S,
        scrub_values: tuple[str, ...] = (),
    ) -> None:
        """Bind a sender to a worker.

        Args:
            sender: Awaited on the worker loop for each queued message.
            worker: The loop to deliver on. ``None`` creates a private worker that
                :meth:`close` also stops.
            max_queue: Queue bound; messages beyond it are dropped and counted.
            retries: Extra attempts after a failure (two by default, three attempts in all).
            retry_delay: Seconds before the first retry; doubles each retry. A Telegram
                ``retry_after`` hint is honoured up to 60 seconds.
            send_timeout: Seconds one attempt may take before it counts as failed.
            scrub_values: Exact strings (the token) removed from every logged error.
        """
        self.sender = sender
        self._owns_worker = worker is None
        self.worker = worker or BackgroundWorker()
        self.retries = retries
        self.retry_delay = retry_delay
        self.send_timeout = send_timeout
        self._scrub_values = scrub_values
        self._queue: queue.Queue[_Job] = queue.Queue(maxsize=max_queue)
        self._lock = threading.Lock()
        self._consumer: concurrent.futures.Future[None] | None = None
        self._wake: asyncio.Event | None = None
        self._closing = False
        self._inflight: _Job | None = None
        self.sent = 0
        self.failed = 0
        self.dropped = 0
        self.attempts = 0
        _LIVE.add(self)

    # ------------------------------------------------------------------ caller side (any thread)

    def send_message(self, chat_id: str, text: str) -> None:
        """Queue a text message and return immediately."""
        self._enqueue(_Job("message", str(chat_id), text))

    def send_document(self, chat_id: str, path: Path, caption: str = "") -> None:
        """Queue a document and return immediately."""
        self._enqueue(_Job("document", str(chat_id), caption, Path(path)))

    @property
    def pending(self) -> int:
        """Messages queued and not yet taken by the consumer."""
        return self._queue.qsize()

    def _enqueue(self, job: _Job) -> None:
        with self._lock:
            if self._closing or self.worker.closed:
                self.dropped += 1
                log.warning("telegram_send_after_close", kind=job.kind)
                return
            try:
                self._queue.put_nowait(job)
            except queue.Full:
                self.dropped += 1
                log.warning("telegram_queue_full", kind=job.kind, dropped=self.dropped)
                return
            try:
                if self._consumer is None:
                    self._consumer = self.worker.submit(self._consume)
                self.worker.call_soon(self._wake_up)
            except RuntimeError as exc:  # the worker was closed under us
                log.error("telegram_worker_unavailable", error=str(exc))

    def close(self, timeout: float = DEFAULT_CLOSE_TIMEOUT_S) -> int:
        """Stop accepting messages and drain the queue for at most ``timeout`` seconds.

        Args:
            timeout: Seconds to wait for queued messages to go out.

        Returns:
            How many queued messages were not delivered (dropped at the deadline).
        """
        with self._lock:
            if self._closing:
                return 0
            self._closing = True
            consumer = self._consumer
        _LIVE.discard(self)
        if self.worker.in_worker_thread():
            # Cannot wait on our own loop: the consumer drains on its own after this returns.
            self.worker.call_soon(self._wake_up)
            return 0
        if consumer is not None:
            try:
                self.worker.call_soon(self._wake_up)
                consumer.result(timeout)
            except concurrent.futures.TimeoutError:
                consumer.cancel()
            except Exception as exc:  # noqa: BLE001 - closing must never raise
                log.error("telegram_close_error", error=scrub(str(exc), *self._scrub_values))
        undelivered = 1 if self._inflight is not None else 0
        while True:
            try:
                self._queue.get_nowait()
            except queue.Empty:
                break
            undelivered += 1
        if undelivered:
            with self._lock:
                self.dropped += undelivered
            log.warning("telegram_close_undelivered", undelivered=undelivered, timeout_s=timeout)
        if self._owns_worker:
            self.worker.close(timeout)
        return undelivered

    # ------------------------------------------------------------------ worker side (loop thread)

    def _wake_up(self) -> None:
        if self._wake is not None:
            self._wake.set()

    async def _consume(self) -> None:
        self._wake = asyncio.Event()
        while True:
            self._wake.clear()
            while True:
                try:
                    job = self._queue.get_nowait()
                except queue.Empty:
                    break
                self._inflight = job
                await self._deliver(job)
                self._inflight = None
            if self._closing:
                return
            await self._wake.wait()

    async def _deliver(self, job: _Job) -> None:
        attempt = 0
        while True:
            attempt += 1
            self.attempts += 1
            try:
                await asyncio.wait_for(self._send(job), timeout=self.send_timeout)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - every delivery failure is logged, never raised
                error = scrub(f"{type(exc).__name__}: {exc}", *self._scrub_values)
                if attempt > self.retries:
                    self.failed += 1
                    log.error("telegram_send_dropped", kind=job.kind, attempts=attempt, error=error)
                    return
                delay = self._delay(exc, attempt)
                log.warning(
                    "telegram_send_retry",
                    kind=job.kind,
                    attempt=attempt,
                    delay_s=delay,
                    error=error,
                )
                await asyncio.sleep(delay)
            else:
                self.sent += 1
                return

    def _send(self, job: _Job) -> Awaitable[None]:
        if job.kind == "document" and job.path is not None:
            return self.sender.send_document(job.chat_id, job.path, job.text)
        return self.sender.send_message(job.chat_id, job.text)

    def _delay(self, exc: Exception, attempt: int) -> float:
        delay = self.retry_delay * float(1 << (attempt - 1))
        hint = getattr(exc, "retry_after", None)
        if isinstance(hint, timedelta):
            hint = hint.total_seconds()
        if isinstance(hint, int | float) and hint > 0:
            delay = max(delay, min(float(hint), MAX_RETRY_AFTER_S))
        return delay


_LIVE: weakref.WeakSet[QueuedTransport] = weakref.WeakSet()


def _drain_at_exit() -> None:
    """Give queued alerts a last chance to go out when the interpreter exits."""
    for transport in list(_LIVE):
        transport.close(2.0)
    worker = BackgroundWorker._shared
    if worker is not None and not worker.closed:
        worker.close(1.0)


atexit.register(_drain_at_exit)
