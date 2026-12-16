"""Telegram notifier, notifier selection and the bot's command handlers.

The transport is the only thing that talks to Telegram, and it is injected: the checks use
:class:`RecordingTransport`, the owner's process uses :class:`PtbTransport`, which queues every
message for the background worker (``kestrel.notify.worker``) and returns at once. The command
handlers read through :class:`StateReader` only and change state through two injected callbacks,
so this package never imports ``kestrel.live``. The bot that feeds the handlers is
``kestrel.notify.bot.TelegramBot``; nothing here starts it.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable, Sequence
from datetime import timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol
from zoneinfo import ZoneInfo

from kestrel.clock import Clock
from kestrel.config import NotifyConfig, Secrets
from kestrel.logsetup import get_logger
from kestrel.notify.base import (
    Alert,
    CompositeNotifier,
    ConsoleNotifier,
    Notifier,
    NullNotifier,
    RateLimitedNotifier,
)
from kestrel.notify.formatting import (
    MAX_CAPTION,
    MAX_DOCUMENT_BYTES,
    MAX_LINES,
    as_float,
    fit_message,
    fmt_money,
    fmt_pct,
    fmt_price,
    fmt_qty,
    fmt_ts,
    scrub,
    table,
    to_telegram_html,
)
from kestrel.notify.worker import BackgroundWorker, QueuedTransport

if TYPE_CHECKING:
    from telegram import Bot

    from kestrel.notify.bot import TelegramBot

log = get_logger(__name__)

__all__ = [
    "COMMANDS",
    "MAX_LINES",
    "CommandHandlers",
    "PtbSender",
    "PtbTransport",
    "RecordingTransport",
    "StateReader",
    "TelegramNotifier",
    "TelegramTransport",
    "build_notifier",
    "document_problem",
    "format_alert",
    "run_bot",
]

COMMANDS: tuple[str, ...] = (
    "status",
    "equity",
    "positions",
    "trades",
    "signals",
    "halt",
    "resume",
    "report",
    "help",
)
"""Every command the bot serves (spec section 14). None of them places an order."""

DEFAULT_TRADES = 10
MAX_TRADES = 30
_MAX_WARNED = 1000

_LEVEL_PREFIX = {"critical": "CRITICAL: ", "warning": "WARNING: ", "info": ""}


# ----------------------------------------------------------------------------- transports


class TelegramTransport(Protocol):
    """Minimal sending interface. Implementations must not block the caller on the network."""

    def send_message(self, chat_id: str, text: str) -> None:
        """Send plain text."""
        ...

    def send_document(self, chat_id: str, path: Path, caption: str = "") -> None:
        """Send a file."""
        ...


class RecordingTransport:
    """Fake transport for tests and checks: records every message and document."""

    def __init__(self) -> None:
        """Start empty."""
        self.messages: list[tuple[str, str]] = []
        self.documents: list[tuple[str, Path, str]] = []
        self.closed = False

    def send_message(self, chat_id: str, text: str) -> None:
        """Record."""
        self.messages.append((str(chat_id), text))

    def send_document(self, chat_id: str, path: Path, caption: str = "") -> None:
        """Record."""
        self.documents.append((str(chat_id), Path(path), caption))

    def close(self, timeout: float = 0.0) -> int:
        """Mark closed; nothing is ever pending."""
        self.closed = True
        return 0


class PtbSender:
    """Awaits ``python-telegram-bot`` calls; used on the worker loop only.

    Text goes out with ``parse_mode="HTML"`` after :func:`to_telegram_html`, so fixed-width
    blocks render as ``<pre>`` and everything else is escaped plain text.
    """

    def __init__(self, bot: Bot) -> None:
        """Wrap a PTB ``Bot`` (or any object with the same two coroutine methods)."""
        self.bot = bot

    async def send_message(self, chat_id: str, text: str) -> None:
        """Send one message."""
        await self.bot.send_message(chat_id=chat_id, text=to_telegram_html(text), parse_mode="HTML")

    async def send_document(self, chat_id: str, path: Path, caption: str = "") -> None:
        """Upload one local file (PTB reads a ``Path`` that is a file from disk)."""
        await self.bot.send_document(
            chat_id=chat_id,
            document=Path(path),
            filename=Path(path).name,
            caption=caption[:MAX_CAPTION] or None,
        )


def _quiet_http_loggers() -> None:
    """Keep httpx and httpcore at WARNING: their request log lines carry the token in the URL."""
    for name in ("httpx", "httpcore"):
        logger = logging.getLogger(name)
        if logger.getEffectiveLevel() < logging.WARNING:
            logger.setLevel(logging.WARNING)


class PtbTransport(QueuedTransport):
    """``python-telegram-bot`` transport. Constructed only when a token exists (the owner's run).

    Sends are queued on the shared background worker (D12): the caller never waits on
    Telegram, failures are retried twice and then logged and dropped, and :meth:`close` drains
    with a timeout. The PTB ``Bot`` makes no request until the first send.
    """

    def __init__(
        self,
        token: str,
        *,
        worker: BackgroundWorker | None = None,
        max_queue: int | None = None,
        retries: int | None = None,
    ) -> None:
        """Create the bot object (no network until a send) and bind it to the worker.

        Args:
            token: The bot token from ``KESTREL_TELEGRAM_TOKEN``. Never logged.
            worker: Loop to deliver on; the shared worker by default, so the bot polls on the
                same thread.
            max_queue: Queue bound; the worker module's default when ``None``.
            retries: Extra attempts after a failure; two when ``None``.
        """
        from telegram import Bot

        _quiet_http_loggers()
        self.bot = Bot(token)
        kwargs: dict[str, Any] = {}
        if max_queue is not None:
            kwargs["max_queue"] = max_queue
        if retries is not None:
            kwargs["retries"] = retries
        super().__init__(
            PtbSender(self.bot),
            worker=worker or BackgroundWorker.shared(),
            scrub_values=(token,),
            **kwargs,
        )


# ----------------------------------------------------------------------------- notifier


def document_problem(path: Path) -> str | None:
    """Say why a file cannot go to Telegram, or ``None`` when it can.

    Args:
        path: The file to send.

    Returns:
        A one-line reason (missing, not a file, over Telegram's 50 MB upload limit), or ``None``.
    """
    try:
        if not path.exists():
            return f"file missing: {path.name} ({path})"
        if not path.is_file():
            return f"not a file: {path}"
        size = path.stat().st_size
    except OSError as exc:
        return f"cannot read {path.name}: {type(exc).__name__}"
    if size > MAX_DOCUMENT_BYTES:
        return (
            f"{path.name} is {size / 1e6:,.1f} MB, over Telegram's 50 MB limit; "
            f"open it on the PC: {path}"
        )
    return None


def format_alert(alert: Alert, *, extra: Sequence[str] = ()) -> str:
    """Plain text for one alert: severity and title, the body, then ``extra`` lines; capped.

    Args:
        alert: The alert.
        extra: Lines appended after the body (for example a missing-attachment note).

    Returns:
        At most 40 lines and 4 096 characters.
    """
    lines = [f"{_LEVEL_PREFIX[alert.level]}{alert.title}", *alert.body.splitlines(), *extra]
    return fit_message("\n".join(lines))


class TelegramNotifier:
    """Sends alerts to one chat id through an injected transport. Never raises."""

    name = "telegram"

    def __init__(self, transport: TelegramTransport, chat_id: str) -> None:
        """Create a notifier bound to ``chat_id`` (compared and sent as a string)."""
        self.transport = transport
        self.chat_id = str(chat_id).strip()

    def send(self, alert: Alert) -> bool:
        """Queue the text, and the attachment when it exists and fits.

        Returns:
            True when the transport accepted the message.
        """
        try:
            extra: list[str] = []
            document: Path | None = None
            if alert.attachment is not None:
                problem = document_problem(alert.attachment)
                if problem is None:
                    document = alert.attachment
                else:
                    extra.append(f"attachment not sent: {problem}")
            self.transport.send_message(self.chat_id, format_alert(alert, extra=extra))
            if document is not None:
                self.transport.send_document(self.chat_id, document, alert.title[:MAX_CAPTION])
        except Exception as exc:  # noqa: BLE001 - a notifier must never crash the loop
            log.error("telegram_send_failed", error=scrub(f"{type(exc).__name__}: {exc}"))
            return False
        return True

    def close(self, timeout: float = 5.0) -> int:
        """Drain the transport if it queues (see :meth:`QueuedTransport.close`)."""
        close = getattr(self.transport, "close", None)
        if callable(close):
            result = close(timeout)
            return result if isinstance(result, int) else 0
        return 0


def build_notifier(
    cfg: NotifyConfig,
    secrets: Secrets,
    *,
    transport: TelegramTransport | None = None,
    clock: Clock | None = None,
) -> Notifier:
    """Choose the notifier from ``notify.kind`` and the secrets.

    - ``null``: :class:`NullNotifier`.
    - ``console``: :class:`ConsoleNotifier` (every alert in the log).
    - ``auto`` or ``telegram`` with ``KESTREL_TELEGRAM_TOKEN`` and ``KESTREL_TELEGRAM_CHAT_ID``:
      a :class:`CompositeNotifier` of the console (every alert) and Telegram behind the per-type
      rate limiter, so the log always has the full record and the phone is not flooded.
    - otherwise: :class:`NullNotifier`; ``telegram`` without both values logs a warning.

    Args:
        cfg: The ``notify`` config section.
        secrets: Read for presence; the token is passed to the PTB transport only.
        transport: Replaces the PTB transport (tests and checks); a token is still required.
        clock: Clock for the rate limiter; the wall clock when ``None``.

    Returns:
        A notifier whose ``send`` never raises.
    """
    if cfg.kind == "null":
        return NullNotifier()
    if cfg.kind == "console":
        return ConsoleNotifier()
    chat_id = (secrets.kestrel_telegram_chat_id or "").strip()
    token = secrets.kestrel_telegram_token
    if token is None or not chat_id:
        if cfg.kind == "telegram":
            log.warning(
                "telegram_not_configured",
                note="KESTREL_TELEGRAM_TOKEN and KESTREL_TELEGRAM_CHAT_ID are both required; "
                "using NullNotifier",
            )
        return NullNotifier()
    if transport is None:
        transport = PtbTransport(token.get_secret_value())
    telegram = RateLimitedNotifier(
        TelegramNotifier(transport, chat_id),
        window=timedelta(minutes=cfg.rate_limit_minutes),
        clock=clock,
    )
    return CompositeNotifier([ConsoleNotifier(), telegram])


# ----------------------------------------------------------------------------- bot commands


class StateReader(Protocol):
    """What the bot needs to read; implemented by the live state store."""

    def status(self) -> dict[str, Any]:
        """Last cycle, halt state, run id."""
        ...

    def equity_summary(self) -> dict[str, Any]:
        """Equity, PnL figures."""
        ...

    def positions(self) -> list[dict[str, Any]]:
        """Open positions."""
        ...

    def recent_trades(self, n: int) -> list[dict[str, Any]]:
        """Last ``n`` fills."""
        ...

    def last_signals(self) -> dict[str, float]:
        """Target weights from the last cycle."""
        ...

    def latest_report(self) -> Path | None:
        """Path of the latest HTML report."""
        ...


def _normalise(text: str) -> str:
    """Compare halt reasons the way the kill switch does: case and spacing do not matter."""
    return " ".join(text.split()).casefold()


class CommandHandlers:
    """Pure command dispatch: ``handle(command, args, sender) -> reply``.

    A reply is text, ``(caption, path)`` for a document, or ``None`` (no reply at all, for a
    sender that is not the owner's chat). Text replies are capped at 40 lines and 4 096
    characters. Handlers read through :class:`StateReader`; the only state changes are the
    injected ``halt`` and ``resume`` callbacks. When the bot runs, these methods run on the
    background worker thread, so the callbacks must be quick and thread-safe (set or clear the
    flag; the trading loop acts on it).
    """

    def __init__(
        self,
        state: StateReader,
        *,
        allowed_chat_id: str,
        halt: Callable[[str], None],
        resume: Callable[[str], bool],
        display_tz: str = "Asia/Bangkok",
    ) -> None:
        """Create handlers bound to one allowed chat id.

        Args:
            state: Read-only view of the live state.
            allowed_chat_id: ``KESTREL_TELEGRAM_CHAT_ID``; every other sender is ignored. An
                empty value serves nobody.
            halt: Sets the halt flag with the owner's reason.
            resume: Clears the halt when given the active reason; returns whether it did.
            display_tz: IANA zone for every time shown.
        """
        self.state = state
        self.allowed = str(allowed_chat_id).strip()
        self._halt = halt
        self._resume = resume
        self.tz = ZoneInfo(display_tz)
        self._warned: set[str] = set()
        self._lock = threading.Lock()
        self.ignored = 0

    # ------------------------------------------------------------------ dispatch

    def is_allowed(self, sender_chat_id: object) -> bool:
        """Whether ``sender_chat_id`` is the owner's chat; others are logged once per chat id."""
        sender = str(sender_chat_id).strip()
        if self.allowed and sender == self.allowed:
            return True
        with self._lock:
            self.ignored += 1
            first = sender not in self._warned and len(self._warned) < _MAX_WARNED
            if first:
                self._warned.add(sender)
        if first:
            log.warning("telegram_unknown_sender", chat_id=sender)
        return False

    def handle(
        self, command: str, args: list[str], sender_chat_id: str
    ) -> str | tuple[str, Path] | None:
        """Dispatch one command. Unknown senders get ``None`` (no reply).

        Args:
            command: ``/status``, ``status`` or ``/status@botname``.
            args: Words after the command.
            sender_chat_id: The chat the message came from.

        Returns:
            The reply text, ``(caption, path)`` for a document, or ``None``.
        """
        if not self.is_allowed(sender_chat_id):
            return None
        cmd = command.strip().lstrip("/").split("@", 1)[0].lower()
        if cmd == "start":
            cmd = "help"
        if cmd not in COMMANDS:
            return "Unknown command. Send /help."
        handler: Callable[[list[str]], str | tuple[str, Path]] = getattr(self, f"cmd_{cmd}")
        try:
            reply = handler(list(args))
        except Exception as exc:  # noqa: BLE001 - a failing read must not stop the bot
            error = scrub(f"{type(exc).__name__}: {exc}")
            if cmd == "halt":
                log.critical("telegram_halt_failed", error=error)
            else:
                log.error("telegram_command_failed", command=cmd, error=error)
            return f"/{cmd} failed ({type(exc).__name__}). See the logs."
        if isinstance(reply, tuple):
            caption, path = reply
            return fit_message(caption, max_chars=MAX_CAPTION), path
        return fit_message(reply)

    def handle_text(self, text: str, sender_chat_id: str) -> str | tuple[str, Path] | None:
        """Dispatch a raw message. Text that is not a command gets no reply.

        Args:
            text: The message text.
            sender_chat_id: The chat the message came from.

        Returns:
            As :meth:`handle`.
        """
        if not self.is_allowed(sender_chat_id):
            return None
        parts = text.strip().split()
        if not parts or not parts[0].startswith("/"):
            return None
        return self.handle(parts[0], parts[1:], sender_chat_id)

    def _active_halt(self) -> dict[str, Any] | None:
        """The halt record from ``status()``, or ``None`` when it cannot be read."""
        try:
            halt = self.state.status().get("halt")
        except Exception as exc:  # noqa: BLE001 - fall back to the callback's own check
            log.error("telegram_halt_state_unreadable", error=scrub(str(exc)))
            return None
        return halt if isinstance(halt, dict) else None

    # ------------------------------------------------------------------ commands

    def cmd_help(self, args: list[str]) -> str:
        """List commands."""
        return "\n".join(
            [
                "kestrel bot: read-only, plus /halt and /resume. No command places an order.",
                *table(
                    None,
                    [
                        ["/status", "run, last cycle, halt"],
                        ["/equity", "equity and PnL"],
                        ["/positions", "open positions"],
                        ["/trades [n]", f"last n fills (max {MAX_TRADES})"],
                        ["/signals", "last target weights"],
                        ["/halt <reason>", "stop trading"],
                        ["/resume <reason>", "type the halt reason back"],
                        ["/report", "latest HTML report"],
                        ["/help", "this list"],
                    ],
                    align="<<",
                ),
                f"times in {self.tz.key}",
            ]
        )

    def cmd_status(self, args: list[str]) -> str:
        """Run status and halt state."""
        s = self.state.status()
        halt = s.get("halt") or {}
        lines = ["status"]
        if s.get("run_id"):
            lines += [
                f"run: {s['run_id']}",
                f"strategy: {s.get('strategy', '-')}  market: {s.get('market', '-')}",
                f"last cycle: {fmt_ts(s.get('last_cycle_ts'), self.tz)}"
                + (f" ({s['last_status']})" if s.get("last_status") else ""),
                f"last bar: {fmt_ts(s.get('last_bar_ts'), self.tz)}",
            ]
        else:
            lines.append("no paper run recorded yet")
        if halt.get("halted"):
            lines.append(
                f"HALTED: {halt.get('reason') or '-'} (since {fmt_ts(halt.get('since'), self.tz)})"
            )
        else:
            lines.append("halted: no")
        return "\n".join(lines)

    def cmd_equity(self, args: list[str]) -> str:
        """Equity summary."""
        e = self.state.equity_summary()
        if not e:
            return "no equity recorded yet"
        rows = [
            ["equity", fmt_money(e.get("equity"))],
            ["cash", fmt_money(e.get("cash"))],
            ["day pnl", fmt_money(e.get("day_pnl"), signed=True)],
            ["week pnl", fmt_money(e.get("week_pnl"), signed=True)],
            ["drawdown", fmt_pct(e.get("drawdown"))],
        ]
        if "peak" in e:
            rows.append(["peak", fmt_money(e.get("peak"))])
        return "\n".join(["equity", *table(None, rows)])

    def cmd_positions(self, args: list[str]) -> str:
        """Open positions table."""
        rows = self.state.positions()
        if not rows:
            return "no open positions"
        total = sum(as_float(r.get("market_value")) or 0.0 for r in rows)
        body = [
            [
                str(r.get("symbol", "?")),
                fmt_qty(r.get("qty")),
                fmt_price(r.get("avg_cost")),
                fmt_money(r.get("market_value")),
            ]
            for r in rows
        ]
        return "\n".join(
            [
                f"positions: {len(rows)}, value {fmt_money(total)}",
                *table(["symbol", "qty", "avg cost", "value"], body),
            ]
        )

    def cmd_trades(self, args: list[str]) -> str:
        """Recent fills, newest first."""
        n = DEFAULT_TRADES
        if args:
            word = args[0]
            if not (word.isdecimal() and len(word) <= 4 and int(word) >= 1):
                return f"usage: /trades [n]  (n from 1 to {MAX_TRADES})"
            n = min(int(word), MAX_TRADES)
        rows = self.state.recent_trades(n)
        if not rows:
            return "no trades yet"
        body = [
            [
                fmt_ts(r.get("ts"), self.tz, short=True),
                str(r.get("symbol", "?")),
                str(r.get("side", "?")),
                fmt_qty(r.get("qty")),
                fmt_price(r.get("price")),
            ]
            for r in rows
        ]
        return "\n".join(
            [
                f"last {len(rows)} fill(s), times in {self.tz.key}",
                *table(["time", "symbol", "side", "qty", "price"], body, align="<<<>>"),
            ]
        )

    def cmd_signals(self, args: list[str]) -> str:
        """Last target weights, largest first."""
        sig = self.state.last_signals()
        if not sig:
            return "no signals yet"
        items = sorted(sig.items(), key=lambda kv: (-(as_float(kv[1]) or 0.0), kv[0]))
        gross = sum(abs(as_float(w) or 0.0) for _, w in items)
        return "\n".join(
            [
                f"target weights from the last cycle (gross {fmt_pct(gross, digits=1)})",
                *table(["symbol", "weight"], [[s, fmt_pct(w, digits=1)] for s, w in items]),
            ]
        )

    def cmd_halt(self, args: list[str]) -> str:
        """Set the halt flag with a reason; refuses to overwrite an active halt's reason."""
        reason = " ".join(args).strip()
        if not reason:
            return "usage: /halt <reason>"
        current = self._active_halt()
        if current is not None and current.get("halted"):
            return (
                f"already halted: {current.get('reason') or '-'}\n"
                "resume with /resume followed by that reason"
            )
        self._halt(reason)
        log.critical("telegram_halt", reason=reason)
        return f"halt set: {reason}\nresume with: /resume {reason}"

    def cmd_resume(self, args: list[str]) -> str:
        """Clear the halt only when the typed text matches the active halt reason."""
        typed = " ".join(args).strip()
        if not typed:
            return "usage: /resume <reason>  (type the active halt reason back)"
        current = self._active_halt()
        if current is not None:
            if not current.get("halted"):
                return "not halted; nothing to resume"
            if _normalise(typed) != _normalise(str(current.get("reason") or "")):
                log.warning("telegram_resume_refused")
                return "resume refused: that is not the active halt reason (see /status)"
        if self._resume(typed):
            log.warning("telegram_resume", reason=typed)
            return "resumed: halt cleared"
        return "resume refused: that is not the active halt reason (see /status)"

    def cmd_report(self, args: list[str]) -> str | tuple[str, Path]:
        """Latest HTML report as a document, or why it cannot be sent."""
        latest = self.state.latest_report()
        if latest is None:
            return "no report yet"
        path = Path(latest)
        problem = document_problem(path)
        if problem is not None:
            return f"report not sent: {problem}"
        return f"latest report: {path.name} ({path.stat().st_size / 1e6:,.2f} MB)", path


def run_bot(token: str, handlers: CommandHandlers) -> None:  # pragma: no cover - needs a real token
    """Long-poll Telegram on the background worker until Ctrl+C. The owner runs this, not CI.

    Args:
        token: ``KESTREL_TELEGRAM_TOKEN``.
        handlers: The command handlers to serve.
    """
    from kestrel.notify.bot import TelegramBot

    bot: TelegramBot = TelegramBot.from_token(token, handlers)
    bot.start()
    try:
        while bot.running:
            time.sleep(1.0)
    except KeyboardInterrupt:
        pass
    finally:
        bot.stop()
