"""The Telegram bot: long polling on the background worker, dispatching to ``CommandHandlers``.

Spec section 14: long polling, no webhook, transport injected. Both ends are injectable: the
:class:`UpdateSource` that yields incoming messages and the transport that sends replies. The
checks use :class:`FakeUpdateSource` and ``RecordingTransport``; only the owner's process builds
:class:`PtbUpdateSource` over a real token (:meth:`TelegramBot.from_token`, :func:`build_bot`).
Nothing in kestrel starts the bot except the owner's ``kestrel run`` (wired by plan 03b).
"""

from __future__ import annotations

import asyncio
import queue
import threading
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol

from kestrel.config import Secrets
from kestrel.logsetup import get_logger
from kestrel.notify.formatting import scrub
from kestrel.notify.telegram import CommandHandlers, PtbTransport, StateReader, TelegramTransport
from kestrel.notify.worker import BackgroundWorker

if TYPE_CHECKING:
    from telegram import Bot

log = get_logger(__name__)

DEFAULT_POLL_TIMEOUT_S = 30.0
DEFAULT_ERROR_BACKOFF_S = 5.0
MAX_ERROR_BACKOFF_S = 60.0
STOP_TIMEOUT_S = 5.0


@dataclass(frozen=True)
class IncomingMessage:
    """One update reduced to what the bot needs. ``text`` is empty for anything but text."""

    update_id: int
    chat_id: str
    text: str


class UpdateSource(Protocol):
    """Where incoming messages come from. Awaited on the worker loop only."""

    async def start(self) -> None:
        """Prepare to poll (the PTB source removes any webhook and drops stale updates)."""
        ...

    async def fetch(self, offset: int | None, timeout: float) -> Sequence[IncomingMessage]:
        """Long-poll for updates with id ``>= offset``; return an empty batch on timeout."""
        ...

    async def close(self, offset: int | None) -> None:
        """Stop polling; confirm everything before ``offset`` so it is not delivered again."""
        ...


class FakeUpdateSource:
    """In-memory update source for checks and demos. ``push`` is safe from any thread."""

    def __init__(self, messages: Iterable[tuple[str, str]] = ()) -> None:
        """Queue ``(chat_id, text)`` pairs to deliver in order."""
        self._queue: queue.Queue[IncomingMessage] = queue.Queue()
        self._lock = threading.Lock()
        self._next_id = 1
        self._failures = 0
        self.started = False
        self.closed = False
        self.final_offset: int | None = None
        self.offsets: list[int | None] = []
        for chat_id, text in messages:
            self.push(chat_id, text)

    def push(self, chat_id: str | int, text: str) -> int:
        """Queue one message; return its update id."""
        with self._lock:
            update_id = self._next_id
            self._next_id += 1
        self._queue.put(IncomingMessage(update_id, str(chat_id), text))
        return update_id

    def fail_next(self, n: int = 1) -> None:
        """Make the next ``n`` fetches raise, as a network error would."""
        with self._lock:
            self._failures += n

    async def start(self) -> None:
        """Mark started."""
        self.started = True

    async def fetch(self, offset: int | None, timeout: float) -> Sequence[IncomingMessage]:
        """Return queued messages, waiting up to ``timeout`` seconds for the first one."""
        self.offsets.append(offset)
        with self._lock:
            fail = self._failures > 0
            if fail:
                self._failures -= 1
        if fail:
            raise ConnectionError("fake update source: simulated network failure")
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while True:
            batch: list[IncomingMessage] = []
            while True:
                try:
                    batch.append(self._queue.get_nowait())
                except queue.Empty:
                    break
            if batch or loop.time() >= deadline:
                return batch
            await asyncio.sleep(0.01)

    async def close(self, offset: int | None) -> None:
        """Record the final offset."""
        self.closed = True
        self.final_offset = offset


def message_from_update(update: Any) -> IncomingMessage:
    """Reduce a PTB ``Update`` to an :class:`IncomingMessage` (new messages only, never edits)."""
    message = getattr(update, "message", None)
    text = getattr(message, "text", None) if message is not None else None
    chat_id = getattr(message, "chat_id", None) if message is not None else None
    return IncomingMessage(
        int(update.update_id), "" if chat_id is None else str(chat_id), text or ""
    )


class PtbUpdateSource:
    """Long polling through ``python-telegram-bot``'s ``Bot.get_updates``. Owner's process only."""

    def __init__(
        self, bot: Bot, *, drop_pending: bool = True, scrub_values: tuple[str, ...] = ()
    ) -> None:
        """Wrap a PTB ``Bot`` (the one the transport sends with, so both share the loop).

        Args:
            bot: The PTB bot.
            drop_pending: Discard commands sent while the bot was down, so a stale ``/halt`` or
                ``/resume`` never runs later; the owner sees no reply and sends it again.
            scrub_values: Exact strings (the token) removed from logged errors.
        """
        self.bot = bot
        self.drop_pending = drop_pending
        self._scrub_values = scrub_values

    async def start(self) -> None:
        """Remove any webhook (long polling only) and drop stale updates."""
        await self.bot.delete_webhook(drop_pending_updates=self.drop_pending)

    async def fetch(self, offset: int | None, timeout: float) -> Sequence[IncomingMessage]:
        """One ``getUpdates`` long poll for new messages."""
        updates = await self.bot.get_updates(
            offset=offset,
            timeout=int(timeout),
            allowed_updates=["message"],
            read_timeout=timeout + 10.0,
        )
        return [message_from_update(u) for u in updates]

    async def close(self, offset: int | None) -> None:
        """Confirm the last handled update so a restart does not see it again."""
        if offset is None:
            return
        try:
            await self.bot.get_updates(offset=offset, timeout=0, limit=1, read_timeout=10.0)
        except Exception as exc:  # noqa: BLE001 - best effort; start() drops stale updates anyway
            log.warning("telegram_confirm_failed", error=scrub(str(exc), *self._scrub_values))


class TelegramBot:
    """Polls an :class:`UpdateSource` on the background worker and answers through a transport.

    ``start()`` and ``stop()`` return promptly and never block the caller on Telegram. Replies go
    only to the handlers' allowed chat; an unknown sender gets nothing. A failing poll is logged
    and retried with a growing pause (5 s doubling to 60 s); a failing command is answered with an
    error line. Neither stops the bot.
    """

    def __init__(
        self,
        handlers: CommandHandlers,
        transport: TelegramTransport,
        updates: UpdateSource,
        *,
        worker: BackgroundWorker | None = None,
        poll_timeout: float = DEFAULT_POLL_TIMEOUT_S,
        error_backoff: float = DEFAULT_ERROR_BACKOFF_S,
        max_backoff: float = MAX_ERROR_BACKOFF_S,
        scrub_values: tuple[str, ...] = (),
    ) -> None:
        """Wire handlers, transport and update source.

        Args:
            handlers: Command dispatch (authorisation included).
            transport: Sends replies; a queued transport keeps the loop free.
            updates: Where messages come from.
            worker: Loop to poll on; the transport's worker when it has one (so polling and
                sending share one thread), else the shared worker.
            poll_timeout: Long-poll timeout in seconds.
            error_backoff: First pause after a failed poll, in seconds.
            max_backoff: Longest pause between failed polls.
            scrub_values: Exact strings (the token) removed from logged errors.
        """
        self.handlers = handlers
        self.transport = transport
        self.updates = updates
        transport_worker = getattr(transport, "worker", None)
        self.worker: BackgroundWorker = worker or (
            transport_worker
            if isinstance(transport_worker, BackgroundWorker)
            else BackgroundWorker.shared()
        )
        self.poll_timeout = poll_timeout
        self.error_backoff = error_backoff
        self.max_backoff = max_backoff
        self._scrub_values = scrub_values
        self._stopping = False
        self._closing = False
        self._task: asyncio.Task[None] | None = None
        self._done = threading.Event()
        self._done.set()
        self._offset: int | None = None
        self.seen = 0
        self.replied = 0
        self.ignored = 0
        self.errors = 0

    @classmethod
    def from_token(
        cls, token: str, handlers: CommandHandlers, *, worker: BackgroundWorker | None = None
    ) -> TelegramBot:
        """Build the real bot: PTB transport and PTB long polling on one worker. Owner only.

        Args:
            token: ``KESTREL_TELEGRAM_TOKEN``.
            handlers: The command handlers to serve.
            worker: Loop to run on; the shared worker by default.

        Returns:
            A bot that is not started yet.
        """
        transport = PtbTransport(token, worker=worker)
        source = PtbUpdateSource(transport.bot, scrub_values=(token,))
        return cls(handlers, transport, source, worker=transport.worker, scrub_values=(token,))

    @property
    def running(self) -> bool:
        """Whether the polling task is alive."""
        return not self._done.is_set()

    def start(self) -> None:
        """Start polling on the worker loop and return at once. A second call does nothing."""
        if self.running:
            return
        self._stopping = False
        self._done.clear()
        try:
            self.worker.submit(self._run)
        except RuntimeError:
            self._done.set()
            raise
        log.info("telegram_bot_started", poll_timeout_s=self.poll_timeout)

    def stop(self, timeout: float = STOP_TIMEOUT_S) -> bool:
        """Cancel polling, confirm the last update and wait up to ``timeout`` seconds.

        Returns:
            True when the polling task has finished.
        """
        if not self.running:
            return True
        self._stopping = True
        try:
            self.worker.call_soon(self._cancel)
        except RuntimeError:  # the worker is gone, so is the task
            self._done.set()
            return True
        if self.worker.in_worker_thread():
            return False
        finished = self._done.wait(timeout)
        if not finished:
            log.warning("telegram_bot_stop_timeout", timeout_s=timeout)
        return finished

    def _cancel(self) -> None:
        # Cancel the polling only: once the task is confirming the last update (the finally
        # block of _run), a cancel would abort the confirmation. Both run on the loop thread.
        if self._task is not None and not self._task.done() and not self._closing:
            self._task.cancel()

    async def _run(self) -> None:
        self._task = asyncio.current_task()
        self._closing = False
        try:
            await self._poll()
        except asyncio.CancelledError:
            if not self._stopping:
                raise
        finally:
            self._closing = True
            try:
                await asyncio.wait_for(self.updates.close(self._offset), STOP_TIMEOUT_S)
            except Exception as exc:  # noqa: BLE001 - stopping must not fail
                log.warning("telegram_bot_close_failed", error=self._clean(exc))
            finally:
                self._task = None
                self._done.set()
                log.info("telegram_bot_stopped", seen=self.seen, replied=self.replied)

    async def _poll(self) -> None:
        try:
            await self.updates.start()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - keep polling; fetch errors back off below
            self.errors += 1
            log.warning("telegram_bot_start_failed", error=self._clean(exc))
        backoff = self.error_backoff
        while not self._stopping:
            try:
                batch = await self.updates.fetch(self._offset, self.poll_timeout)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - a network error must not end the bot
                self.errors += 1
                log.warning("telegram_poll_failed", error=self._clean(exc), retry_in_s=backoff)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, self.max_backoff)
                continue
            backoff = self.error_backoff
            for message in batch:
                self._offset = max(self._offset or 0, message.update_id + 1)
                self._dispatch(message)

    def _dispatch(self, message: IncomingMessage) -> None:
        self.seen += 1
        try:
            reply = self.handlers.handle_text(message.text, message.chat_id)
        except Exception as exc:  # noqa: BLE001 - handlers already catch; belt and braces
            self.errors += 1
            log.error("telegram_dispatch_failed", error=self._clean(exc))
            return
        if reply is None:
            self.ignored += 1
            return
        chat_id = self.handlers.allowed
        try:
            if isinstance(reply, tuple):
                caption, path = reply
                self.transport.send_document(chat_id, path, caption)
            else:
                self.transport.send_message(chat_id, reply)
        except Exception as exc:  # noqa: BLE001 - a transport failure must not end the bot
            self.errors += 1
            log.error("telegram_reply_failed", error=self._clean(exc))
            return
        self.replied += 1

    def _clean(self, exc: BaseException) -> str:
        return scrub(f"{type(exc).__name__}: {exc}", *self._scrub_values)


def build_bot(
    secrets: Secrets,
    state: StateReader,
    *,
    halt: Callable[[str], None],
    resume: Callable[[str], bool],
    display_tz: str = "Asia/Bangkok",
    transport: TelegramTransport | None = None,
    update_source: UpdateSource | None = None,
    worker: BackgroundWorker | None = None,
) -> TelegramBot | None:
    """Build the bot for ``kestrel run``, or ``None`` when Telegram is not configured.

    ``None`` when ``KESTREL_TELEGRAM_CHAT_ID`` is empty, or when the token is absent and the
    transport and update source are not both injected. The bot is returned stopped; the caller
    starts it. A PTB transport is constructed only when a token exists and something is missing.

    Args:
        secrets: Token and chat id.
        state: Read-only state for the handlers.
        halt: Sets the halt flag.
        resume: Clears the halt when given the active reason.
        display_tz: IANA zone for times in replies.
        transport: Replaces the PTB transport.
        update_source: Replaces PTB long polling.
        worker: Loop to run on.

    Returns:
        A stopped :class:`TelegramBot`, or ``None``.
    """
    chat_id = (secrets.kestrel_telegram_chat_id or "").strip()
    if not chat_id:
        log.info("telegram_bot_disabled", reason="KESTREL_TELEGRAM_CHAT_ID is not set")
        return None
    handlers = CommandHandlers(
        state, allowed_chat_id=chat_id, halt=halt, resume=resume, display_tz=display_tz
    )
    if transport is not None and update_source is not None:
        return TelegramBot(handlers, transport, update_source, worker=worker)
    token = secrets.kestrel_telegram_token
    if token is None:
        log.info("telegram_bot_disabled", reason="KESTREL_TELEGRAM_TOKEN is not set")
        return None
    value = token.get_secret_value()
    real = PtbTransport(value, worker=worker)
    return TelegramBot(
        handlers,
        transport or real,
        update_source or PtbUpdateSource(real.bot, scrub_values=(value,)),
        worker=real.worker,
        scrub_values=(value,),
    )
