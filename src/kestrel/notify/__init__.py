"""Notifiers: Telegram (optional), console, and null. Alerts are rate-limited per type.

The Telegram transport queues on one background thread so the trading loop never waits on the
network; the bot (``kestrel.notify.bot``) long-polls on the same thread. This package never
imports ``kestrel.live`` or ``kestrel.execution``.
"""

from kestrel.notify.base import (
    ALERT_TYPES,
    DEFAULT_SEVERITY,
    RATE_LIMIT_EXEMPT,
    Alert,
    AlertType,
    CompositeNotifier,
    ConsoleNotifier,
    Notifier,
    NullNotifier,
    RateLimitedNotifier,
    Severity,
    close_notifier,
)
from kestrel.notify.bot import (
    FakeUpdateSource,
    IncomingMessage,
    PtbUpdateSource,
    TelegramBot,
    UpdateSource,
    build_bot,
)
from kestrel.notify.telegram import (
    CommandHandlers,
    PtbTransport,
    RecordingTransport,
    StateReader,
    TelegramNotifier,
    TelegramTransport,
    build_notifier,
)
from kestrel.notify.worker import BackgroundWorker, QueuedTransport

__all__ = [
    "ALERT_TYPES",
    "DEFAULT_SEVERITY",
    "RATE_LIMIT_EXEMPT",
    "Alert",
    "AlertType",
    "BackgroundWorker",
    "CommandHandlers",
    "CompositeNotifier",
    "ConsoleNotifier",
    "FakeUpdateSource",
    "IncomingMessage",
    "Notifier",
    "NullNotifier",
    "PtbTransport",
    "PtbUpdateSource",
    "QueuedTransport",
    "RateLimitedNotifier",
    "RecordingTransport",
    "Severity",
    "StateReader",
    "TelegramBot",
    "TelegramNotifier",
    "TelegramTransport",
    "UpdateSource",
    "build_bot",
    "build_notifier",
    "close_notifier",
]
