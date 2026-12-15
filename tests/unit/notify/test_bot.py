"""The Telegram bot (spec section 14): long polling, handlers, recording transport.

``TelegramBot`` polls an injected update source on a background worker and answers through an
injected transport. Here both ends are fakes (``FakeUpdateSource``, a recording transport), so a
whole conversation runs offline; waits are on events, never on sleeps.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace

import pytest
from structlog.testing import capture_logs

from kestrel.config import Secrets
from kestrel.notify.bot import (
    FakeUpdateSource,
    IncomingMessage,
    PtbUpdateSource,
    TelegramBot,
    build_bot,
    message_from_update,
)
from kestrel.notify.telegram import CommandHandlers, PtbTransport, RecordingTransport
from kestrel.notify.worker import BackgroundWorker
from tests.unit.notify._doubles import (
    OWNER,
    STRANGER,
    WAIT_S,
    Callbacks,
    FakePtbBot,
    FakeState,
    WaitingTransport,
    fake_token,
)


@pytest.fixture
def worker() -> Iterator[BackgroundWorker]:
    w = BackgroundWorker("test-bot")
    yield w
    w.close(WAIT_S)


def make_bot(
    worker: BackgroundWorker,
    state: FakeState | None = None,
    *,
    error_backoff: float = 0.0,
    max_backoff: float = 60.0,
) -> tuple[TelegramBot, FakeUpdateSource, WaitingTransport, Callbacks]:
    st = state or FakeState()
    cb = Callbacks(st)
    handlers = CommandHandlers(st, allowed_chat_id=OWNER, halt=cb.halt, resume=cb.resume)
    source = FakeUpdateSource()
    transport = WaitingTransport()
    bot = TelegramBot(
        handlers,
        transport,
        source,
        worker=worker,
        poll_timeout=0.05,
        error_backoff=error_backoff,
        max_backoff=max_backoff,
    )
    return bot, source, transport, cb


def running(bot: TelegramBot) -> bool:
    """Read the flag afresh (a local assert would pin its type for the rest of the test)."""
    return bot.running


def test_a_conversation_with_the_owner(worker: BackgroundWorker, tmp_path: Path) -> None:
    state = FakeState()
    state.report = tmp_path / "report.html"
    state.report.write_text("<html></html>", encoding="utf-8")
    bot, source, transport, cb = make_bot(worker, state)
    bot.start()
    assert running(bot)
    for text in ("/status", "/halt stop for now", "/report", "/resume stop for now", "/equity"):
        source.push(OWNER, text)
    assert transport.wait_for(5)
    assert bot.stop(WAIT_S) and not running(bot)
    replies = [m[1] for m in transport.messages]
    assert replies[0].startswith("status\nrun: sma_cross-crypto-paper-mock")
    assert replies[1].startswith("halt set: stop for now")
    assert replies[2] == "resumed: halt cleared"
    assert replies[3].startswith("equity")
    assert transport.documents == [(OWNER, state.report, "latest report: report.html (0.00 MB)")]
    assert all(chat == OWNER for chat, _ in transport.messages)
    assert cb.halts == ["stop for now"] and cb.resumes == ["stop for now"]
    assert (bot.seen, bot.replied, bot.ignored, bot.errors) == (5, 5, 0, 0)
    assert source.started and source.closed and source.final_offset == 6


def test_unknown_chat_is_ignored(worker: BackgroundWorker) -> None:
    bot, source, transport, cb = make_bot(worker)
    with capture_logs() as logs:
        bot.start()
        source.push(STRANGER, "/halt let me in")
        source.push(STRANGER, "/status")
        source.push(OWNER, "hello there")  # the owner's chatter gets no reply either
        source.push(OWNER, "/help")
        assert transport.wait_for(1)
        bot.stop(WAIT_S)
    assert len(transport.messages) == 1 and transport.messages[0][1].startswith("kestrel bot")
    assert cb.halts == []
    assert bot.ignored == 3 and bot.seen == 4
    warned = [e for e in logs if e["event"] == "telegram_unknown_sender"]
    assert [e["chat_id"] for e in warned] == [STRANGER]


def test_poll_failures_back_off_and_recover(worker: BackgroundWorker) -> None:
    bot, source, transport, _ = make_bot(worker)
    source.fail_next(2)
    with capture_logs() as logs:
        bot.start()
        source.push(OWNER, "/signals")
        assert transport.wait_for(1)
        bot.stop(WAIT_S)
    assert bot.errors == 2
    assert [e["event"] for e in logs].count("telegram_poll_failed") == 2
    assert source.offsets[0] is None and source.offsets[-1] == 2


def test_backoff_doubles_up_to_the_ceiling(worker: BackgroundWorker) -> None:
    bot, source, transport, _ = make_bot(worker, error_backoff=0.001, max_backoff=0.002)
    source.fail_next(4)
    with capture_logs() as logs:
        bot.start()
        source.push(OWNER, "/help")
        assert transport.wait_for(1)
        bot.stop(WAIT_S)
    waits = [e["retry_in_s"] for e in logs if e["event"] == "telegram_poll_failed"]
    assert waits == [0.001, 0.002, 0.002, 0.002]


def test_a_failing_start_does_not_stop_polling(worker: BackgroundWorker) -> None:
    bot, source, transport, _ = make_bot(worker)

    async def broken_start() -> None:
        raise ConnectionError("deleteWebhook failed")

    source.start = broken_start  # type: ignore[method-assign]
    with capture_logs() as logs:
        bot.start()
        source.push(OWNER, "/help")
        assert transport.wait_for(1)
        bot.stop(WAIT_S)
    assert bot.errors == 1
    assert "telegram_bot_start_failed" in [e["event"] for e in logs]


def test_a_failing_reply_and_a_failing_handler_do_not_stop_the_bot(
    worker: BackgroundWorker, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, source, transport, _ = make_bot(worker)
    original = transport.send_message
    calls: list[str] = []

    def flaky(chat_id: str, text: str) -> None:
        calls.append(text)
        if len(calls) == 1:
            raise ConnectionError("queue gone")
        original(chat_id, text)

    monkeypatch.setattr(transport, "send_message", flaky)
    handle_text = bot.handlers.handle_text

    def exploding(text: str, sender: str) -> str | tuple[str, Path] | None:
        if text == "/boom":
            raise RuntimeError("bug")
        return handle_text(text, sender)

    monkeypatch.setattr(bot.handlers, "handle_text", exploding)
    with capture_logs() as logs:
        bot.start()
        for text in ("/help", "/boom", "/status"):
            source.push(OWNER, text)
        assert transport.wait_for(1)
        bot.stop(WAIT_S)
    assert bot.errors == 2 and bot.replied == 1 and bot.seen == 3
    events = [e["event"] for e in logs]
    assert "telegram_reply_failed" in events and "telegram_dispatch_failed" in events


def test_start_twice_and_stop_when_stopped(worker: BackgroundWorker) -> None:
    bot, _, _, _ = make_bot(worker)
    assert bot.stop() is True
    bot.start()
    bot.start()  # no second polling task
    assert bot.stop(WAIT_S) is True
    assert bot.stop() is True


def test_a_failing_close_of_the_source_is_logged(worker: BackgroundWorker) -> None:
    bot, source, _, _ = make_bot(worker)

    async def broken_close(offset: int | None) -> None:
        raise ConnectionError("confirm failed")

    source.close = broken_close  # type: ignore[method-assign]
    with capture_logs() as logs:
        bot.start()
        assert bot.stop(WAIT_S)
    assert "telegram_bot_close_failed" in [e["event"] for e in logs]


def test_starting_on_a_closed_worker_raises_and_leaves_it_stopped() -> None:
    w = BackgroundWorker()
    w.close()
    bot, _, _, _ = make_bot(w)
    with pytest.raises(RuntimeError, match="is closed"):
        bot.start()
    assert not bot.running


def test_stop_after_the_worker_closed_is_done(worker: BackgroundWorker) -> None:
    bot, _, _, _ = make_bot(worker)
    bot.start()
    worker.close(WAIT_S)
    assert bot.stop(WAIT_S) is True


def test_stop_from_the_worker_thread_does_not_wait(worker: BackgroundWorker) -> None:
    bot, _, _, _ = make_bot(worker)
    bot.start()

    async def stop_here() -> bool:
        return bot.stop(WAIT_S)

    assert worker.submit(stop_here).result(WAIT_S) is False
    assert bot.stop(WAIT_S) is True


def test_a_stop_that_times_out_is_logged(worker: BackgroundWorker) -> None:
    bot, source, _, _ = make_bot(worker)
    release = asyncio.Event()

    async def slow_close(offset: int | None) -> None:
        await release.wait()

    source.close = slow_close  # type: ignore[method-assign]
    bot.start()
    with capture_logs() as logs:
        assert bot.stop(0.05) is False
    assert logs[-1]["event"] == "telegram_bot_stop_timeout"
    worker.call_soon(release.set)
    assert bot._done.wait(WAIT_S)


def test_the_bot_shares_its_transport_worker() -> None:
    w = BackgroundWorker("shared-by-transport")
    try:
        state = FakeState()
        handlers = CommandHandlers(state, allowed_chat_id=OWNER, halt=print, resume=lambda r: True)
        transport = RecordingTransport()
        transport.worker = w  # type: ignore[attr-defined]
        bot = TelegramBot(handlers, transport, FakeUpdateSource())
        assert bot.worker is w
        plain = TelegramBot(handlers, RecordingTransport(), FakeUpdateSource())
        assert plain.worker is BackgroundWorker.shared()
    finally:
        w.close()


# --------------------------------------------------------------------------- build_bot


def _secrets(*, token: bool, chat: str | None) -> Secrets:
    return Secrets(
        _env_file=None,
        KESTREL_TELEGRAM_TOKEN=fake_token() if token else None,
        KESTREL_TELEGRAM_CHAT_ID=chat,
    )


def test_build_bot_is_none_without_a_chat_id_or_a_token() -> None:
    st = FakeState()
    cb = Callbacks(st)
    for secrets in (_secrets(token=True, chat=None), _secrets(token=True, chat=" ")):
        assert build_bot(secrets, st, halt=cb.halt, resume=cb.resume) is None
    assert build_bot(_secrets(token=False, chat=OWNER), st, halt=cb.halt, resume=cb.resume) is None


def test_build_bot_with_injected_ends_needs_no_token(worker: BackgroundWorker) -> None:
    st = FakeState()
    cb = Callbacks(st)
    source, transport = FakeUpdateSource([(OWNER, "/help")]), WaitingTransport()
    bot = build_bot(
        _secrets(token=False, chat=OWNER),
        st,
        halt=cb.halt,
        resume=cb.resume,
        display_tz="America/New_York",
        transport=transport,
        update_source=source,
        worker=worker,
    )
    assert bot is not None
    bot.start()
    assert transport.wait_for(1)
    bot.stop(WAIT_S)
    assert transport.messages[0][1].endswith("times in America/New_York")


@pytest.mark.integration  # builds a real PTB Bot (httpx clients, SSL context): 0.1 s each
def test_build_bot_with_a_token_wires_ptb_offline(worker: BackgroundWorker) -> None:
    st = FakeState()
    cb = Callbacks(st)
    bot = build_bot(
        _secrets(token=True, chat=OWNER), st, halt=cb.halt, resume=cb.resume, worker=worker
    )
    assert bot is not None and not bot.running
    assert isinstance(bot.transport, PtbTransport) and isinstance(bot.updates, PtbUpdateSource)
    assert bot.worker is worker and bot.updates.drop_pending is True
    assert fake_token() in bot._scrub_values
    assert bot.transport.close(1.0) == 0


@pytest.mark.integration  # builds a real PTB Bot (httpx clients, SSL context): 0.1 s each
def test_from_token_builds_both_ptb_ends_on_one_worker(worker: BackgroundWorker) -> None:
    st = FakeState()
    handlers = CommandHandlers(st, allowed_chat_id=OWNER, halt=print, resume=lambda r: True)
    bot = TelegramBot.from_token(fake_token(), handlers, worker=worker)
    assert isinstance(bot.transport, PtbTransport) and isinstance(bot.updates, PtbUpdateSource)
    assert bot.updates.bot is bot.transport.bot and bot.worker is worker
    bot.transport.close(1.0)


# --------------------------------------------------------------------------- PTB update source


def test_message_from_update_keeps_new_text_messages_only() -> None:
    msg = SimpleNamespace(update_id=7, message=SimpleNamespace(text="/status", chat_id=424242))
    assert message_from_update(msg) == IncomingMessage(7, "424242", "/status")
    edit = SimpleNamespace(update_id=8, message=None)
    assert message_from_update(edit) == IncomingMessage(8, "", "")
    photo = SimpleNamespace(update_id="9", message=SimpleNamespace(text=None, chat_id=None))
    assert message_from_update(photo) == IncomingMessage(9, "", "")


def test_ptb_update_source_long_polls_messages_only() -> None:
    bot = FakePtbBot()
    bot.updates = [SimpleNamespace(update_id=3, message=SimpleNamespace(text="/help", chat_id=1))]
    source = PtbUpdateSource(bot, scrub_values=(fake_token(),))  # type: ignore[arg-type]

    async def go() -> list[IncomingMessage]:
        await source.start()
        got = await source.fetch(3, 30.0)
        await source.close(None)  # nothing handled: nothing to confirm
        await source.close(4)
        return list(got)

    assert asyncio.run(go()) == [IncomingMessage(3, "1", "/help")]
    assert bot.webhook_deleted == [True]
    assert bot.update_calls[0] == {
        "offset": 3,
        "timeout": 30,
        "allowed_updates": ["message"],
        "read_timeout": 40.0,
    }
    assert bot.update_calls[1] == {"offset": 4, "timeout": 0, "limit": 1, "read_timeout": 10.0}


def test_ptb_update_source_close_failure_is_logged_without_the_token() -> None:
    bot = FakePtbBot()
    bot.fail_updates = True
    source = PtbUpdateSource(bot, drop_pending=False, scrub_values=(fake_token(),))  # type: ignore[arg-type]
    with capture_logs() as logs:
        asyncio.run(source.close(5))
    assert logs[0]["event"] == "telegram_confirm_failed"
    assert fake_token() not in str(logs)


class _EagerSource(FakeUpdateSource):
    """Answers every poll at once, so the loop sees the stop flag before the cancel arrives."""

    def __init__(self) -> None:
        super().__init__([(OWNER, "/help")])
        self.confirmed: list[int | None] = []

    async def fetch(self, offset: int | None, timeout: float) -> list[IncomingMessage]:
        self.offsets.append(offset)
        batch: list[IncomingMessage] = []
        while not self._queue.empty():
            batch.append(self._queue.get_nowait())
        return batch

    async def close(self, offset: int | None) -> None:
        await asyncio.sleep(0.05)  # confirming takes a round trip to Telegram
        self.confirmed.append(offset)


def test_stop_always_confirms_the_last_update(worker: BackgroundWorker) -> None:
    """``stop()`` cancels the polling, never the confirmation of the last handled update."""
    st = FakeState()
    handlers = CommandHandlers(st, allowed_chat_id=OWNER, halt=print, resume=lambda r: True)
    source, transport = _EagerSource(), WaitingTransport()
    bot = TelegramBot(handlers, transport, source, worker=worker)
    bot.start()
    assert transport.wait_for(1)
    assert bot.stop(WAIT_S) is True
    assert source.confirmed == [2]
