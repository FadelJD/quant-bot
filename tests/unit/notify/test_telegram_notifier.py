"""``TelegramNotifier``, notifier selection and the python-telegram-bot adapters.

"If ``KESTREL_TELEGRAM_TOKEN`` is absent, the ``NullNotifier`` is used and the bot runs on.
Telegram is optional." The transport is injected; the recording transport stands in for
Telegram. PTB objects are constructed offline (a PTB ``Bot`` makes no request until used).
"""

from __future__ import annotations

import asyncio
import logging
from datetime import timedelta
from pathlib import Path

import pytest
from structlog.testing import capture_logs

from kestrel.clock import SimClock
from kestrel.config import NotifyConfig, Secrets
from kestrel.notify import telegram as telegram_module
from kestrel.notify.base import (
    Alert,
    CompositeNotifier,
    ConsoleNotifier,
    NullNotifier,
    RateLimitedNotifier,
)
from kestrel.notify.formatting import MAX_CAPTION
from kestrel.notify.telegram import (
    PtbSender,
    PtbTransport,
    RecordingTransport,
    TelegramNotifier,
    build_notifier,
    document_problem,
    format_alert,
)
from kestrel.notify.worker import BackgroundWorker, QueuedTransport
from tests.helpers import SIM_START
from tests.unit.notify._doubles import OWNER, FakePtbBot, fake_token


def secrets(*, token: bool, chat: str | None) -> Secrets:
    return Secrets(
        _env_file=None,
        KESTREL_TELEGRAM_TOKEN=fake_token() if token else None,
        KESTREL_TELEGRAM_CHAT_ID=chat,
    )


# --------------------------------------------------------------------------- selection


def test_null_notifier_when_no_token() -> None:
    for kind in ("auto", "telegram"):
        for chat in (OWNER, None):
            n = build_notifier(NotifyConfig(kind=kind), secrets(token=False, chat=chat))
            assert isinstance(n, NullNotifier), (kind, chat)
            assert n.send(Alert("halt", "t", "b")) is False  # the bot runs on


def test_auto_without_telegram_is_silent_but_telegram_asked_for_warns() -> None:
    with capture_logs() as logs:
        build_notifier(NotifyConfig(kind="auto"), secrets(token=False, chat=None))
    assert logs == []
    with capture_logs() as logs:
        build_notifier(NotifyConfig(kind="telegram"), secrets(token=True, chat="  "))
    assert [e["event"] for e in logs] == ["telegram_not_configured"]
    assert fake_token() not in str(logs)


def test_null_and_console_kinds() -> None:
    keyed = secrets(token=True, chat=OWNER)
    assert isinstance(build_notifier(NotifyConfig(kind="null"), keyed), NullNotifier)
    assert isinstance(build_notifier(NotifyConfig(kind="console"), keyed), ConsoleNotifier)


@pytest.mark.parametrize("kind", ["auto", "telegram"])
def test_telegram_is_console_plus_rate_limited_telegram(kind: str) -> None:
    transport = RecordingTransport()
    clock = SimClock(SIM_START)
    n = build_notifier(
        NotifyConfig(kind=kind, rate_limit_minutes=5),  # type: ignore[arg-type]
        secrets(token=True, chat=f" {OWNER} "),
        transport=transport,
        clock=clock,
    )
    assert isinstance(n, CompositeNotifier)
    assert n.name == "composite(console+ratelimited(telegram))"
    limiter = n.notifiers[1]
    assert isinstance(limiter, RateLimitedNotifier) and limiter.window == timedelta(minutes=5)
    with capture_logs() as logs:
        assert n.send(Alert("stale_data", "late bar", "BTC/USDT")) is True
        assert n.send(Alert("stale_data", "late bar", "ETH/USDT")) is True  # console took it
    assert len(transport.messages) == 1  # the phone got one
    assert [e["body"] for e in logs if e["event"] == "alert"] == ["BTC/USDT", "ETH/USDT"]
    assert transport.messages[0][0] == OWNER
    clock.advance(timedelta(minutes=5))
    n.send(Alert("stale_data", "late bar", "SOL/USDT"))
    assert "1 earlier stale_data alert(s) suppressed" in transport.messages[-1][1]


@pytest.mark.integration  # builds a real PTB Bot (httpx clients, SSL context): 0.1 s each
def test_a_real_ptb_transport_is_built_only_with_a_token() -> None:
    n = build_notifier(NotifyConfig(kind="telegram"), secrets(token=True, chat=OWNER))
    assert isinstance(n, CompositeNotifier)
    limiter = n.notifiers[1]
    assert isinstance(limiter, RateLimitedNotifier)
    inner = limiter.inner
    assert isinstance(inner, TelegramNotifier)
    assert isinstance(inner.transport, PtbTransport)
    assert inner.transport.worker is BackgroundWorker.shared()  # the bot polls on it too
    assert inner.transport.close(1.0) == 0  # nothing was queued


# --------------------------------------------------------------------------- the notifier


def test_alerts_carry_a_severity_prefix_and_their_body() -> None:
    transport = RecordingTransport()
    t = TelegramNotifier(transport, f"{OWNER} ")
    assert t.name == "telegram" and t.chat_id == OWNER
    assert t.send(Alert("halt", "Trading halted", "daily loss 3.1%\nflattening")) is True
    assert t.send(Alert("stale_data", "Stale data", "BTC/USDT")) is True
    assert t.send(Alert("daily_report", "Daily report", "")) is True
    assert [m[1] for m in transport.messages] == [
        "CRITICAL: Trading halted\ndaily loss 3.1%\nflattening",
        "WARNING: Stale data\nBTC/USDT",
        "Daily report",
    ]


def test_an_attachment_goes_out_when_it_exists_and_fits(tmp_path: Path) -> None:
    report = tmp_path / "daily.html"
    report.write_text("<html></html>", encoding="utf-8")
    transport = RecordingTransport()
    t = TelegramNotifier(transport, OWNER)
    t.send(Alert("daily_report", "D" * 2000, "", attachment=report))
    assert transport.documents == [(OWNER, report, "D" * MAX_CAPTION)]
    t.send(Alert("daily_report", "Daily", "", attachment=tmp_path / "missing.html"))
    assert len(transport.documents) == 1
    assert (
        transport.messages[-1][1]
        == "Daily\nattachment not sent: file missing: missing.html ("
        + str(tmp_path / "missing.html")
        + ")"
    )


def test_document_problem(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    f = tmp_path / "r.html"
    f.write_bytes(b"x" * 10)
    assert document_problem(f) is None
    assert document_problem(tmp_path) == f"not a file: {tmp_path}"
    monkeypatch.setattr(telegram_module, "MAX_DOCUMENT_BYTES", 5)
    assert "over Telegram's 50 MB limit" in (document_problem(f) or "")

    class Unreadable(type(tmp_path)):  # type: ignore[misc]
        def exists(self, **kwargs: object) -> bool:
            raise PermissionError("denied")

    assert document_problem(Unreadable(f)) == "cannot read r.html: PermissionError"


def test_a_failing_transport_never_raises_and_never_logs_the_token() -> None:
    class Broken(RecordingTransport):
        def send_message(self, chat_id: str, text: str) -> None:
            raise ConnectionError(f"POST https://api.telegram.org/bot{fake_token()}/sendMessage")

    with capture_logs() as logs:
        assert TelegramNotifier(Broken(), OWNER).send(Alert("halt", "t", "b")) is False
    assert logs[0]["event"] == "telegram_send_failed"
    assert fake_token() not in str(logs) and "<redacted>" in logs[0]["error"]


def test_format_alert_is_capped() -> None:
    body = "\n".join(f"line {i}" for i in range(100))
    out = format_alert(Alert("info", "title", body), extra=["note"])
    assert len(out.split("\n")) == 40 and out.endswith("...")


def test_close_drains_a_queueing_transport_only() -> None:
    recording = RecordingTransport()
    assert TelegramNotifier(recording, OWNER).close() == 0 and recording.closed

    class NoClose:
        def send_message(self, chat_id: str, text: str) -> None: ...

        def send_document(self, chat_id: str, path: Path, caption: str = "") -> None: ...

    assert TelegramNotifier(NoClose(), OWNER).close() == 0

    class OddClose(RecordingTransport):
        def close(self, timeout: float = 0.0) -> int:
            return None  # type: ignore[return-value]

    assert TelegramNotifier(OddClose(), OWNER).close() == 0


# --------------------------------------------------------------------------- PTB adapters


@pytest.mark.integration  # builds a real PTB Bot (httpx clients, SSL context): 0.1 s each
def test_ptb_transport_queues_and_quiets_the_http_loggers() -> None:
    logging.getLogger("httpx").setLevel(logging.DEBUG)
    worker = BackgroundWorker("test-ptb")
    transport = PtbTransport(fake_token(), worker=worker, max_queue=3, retries=0)
    try:
        assert isinstance(transport, QueuedTransport)
        assert isinstance(transport.sender, PtbSender)
        assert transport.retries == 0 and transport._queue.maxsize == 3
        assert fake_token() in transport._scrub_values
        assert logging.getLogger("httpx").level == logging.WARNING
        assert worker.running is False  # nothing sent, nothing started
    finally:
        transport.close(1.0)
        worker.close()


def test_ptb_sender_sends_html_and_documents(tmp_path: Path) -> None:
    bot = FakePtbBot()
    sender = PtbSender(bot)  # type: ignore[arg-type]
    doc = tmp_path / "report.html"
    doc.write_text("x", encoding="utf-8")

    async def go() -> None:
        await sender.send_message(OWNER, "a < b\n```\nx & y\n```")
        await sender.send_document(OWNER, doc, "c" * 2000)
        await sender.send_document(OWNER, doc)

    asyncio.run(go())
    assert bot.sent == [
        {"chat_id": OWNER, "text": "a &lt; b\n<pre>x &amp; y</pre>", "parse_mode": "HTML"}
    ]
    assert bot.documents[0] == {
        "chat_id": OWNER,
        "document": doc,
        "filename": "report.html",
        "caption": "c" * MAX_CAPTION,
    }
    assert bot.documents[1]["caption"] is None
