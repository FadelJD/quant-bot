"""Notifier protocol, alert type, console and null implementations, the rate limiter and fan-out."""

from __future__ import annotations

import dataclasses
import threading
from collections.abc import Collection, Iterable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Literal, Protocol, get_args

from kestrel.clock import Clock, RealClock
from kestrel.logsetup import get_logger

log = get_logger(__name__)

AlertType = Literal[
    "halt",
    "reconcile_drift",
    "adapter_error_streak",
    "stale_data",
    "daily_report",
    "weekly_report",
    "budget_80pct",
    "info",
    "dead_man",
    "parity_drift",
]
Severity = Literal["info", "warning", "critical"]

ALERT_TYPES: tuple[str, ...] = get_args(AlertType)
"""Every alert type, in declaration order."""

DEFAULT_SEVERITY: dict[str, Severity] = {
    "halt": "critical",
    "reconcile_drift": "warning",
    "adapter_error_streak": "warning",
    "stale_data": "warning",
    "daily_report": "info",
    "weekly_report": "info",
    "budget_80pct": "info",
    "info": "info",
    "dead_man": "critical",
    "parity_drift": "warning",
}
"""Severity when an alert sets none (spec section 16; ``dead_man`` is I6, ``parity_drift`` I4)."""

RATE_LIMIT_EXEMPT: frozenset[str] = frozenset({"halt", "dead_man"})
"""Alert types that are never rate-limited."""

_RESERVED_LOG_KEYS = frozenset({"event", "alert_type", "title", "body", "level", "logger"})


@dataclass(frozen=True)
class Alert:
    """One message for the owner's phone or console."""

    type: AlertType
    title: str
    body: str
    severity: Severity | None = None
    attachment: Path | None = None
    meta: dict[str, str] = field(default_factory=dict)

    @property
    def level(self) -> Severity:
        """Explicit severity or the default for the type."""
        return self.severity or DEFAULT_SEVERITY.get(self.type, "info")


class Notifier(Protocol):
    """Deliver an alert somewhere."""

    name: str

    def send(self, alert: Alert) -> bool:
        """Deliver ``alert``; return True if it was sent."""
        ...


def close_notifier(notifier: Notifier, timeout: float = 5.0) -> None:
    """Drain and close a notifier if it holds a queue; a no-op for those that do not.

    Call it once at shutdown. It never raises.

    Args:
        notifier: Any notifier built by this package.
        timeout: Seconds to wait for queued messages.
    """
    close = getattr(notifier, "close", None)
    if not callable(close):
        return
    try:
        close(timeout)
    except Exception as exc:  # noqa: BLE001 - shutdown must not fail on a notifier
        log.error("notifier_close_failed", notifier=notifier.name, error=type(exc).__name__)


class NullNotifier:
    """Swallows everything. Used when no Telegram token is present."""

    name = "null"

    def __init__(self) -> None:
        """Keep a count for tests."""
        self.dropped = 0

    def send(self, alert: Alert) -> bool:
        """Drop the alert."""
        self.dropped += 1
        return False


class ConsoleNotifier:
    """Logs alerts through structlog at the matching level."""

    name = "console"

    def send(self, alert: Alert) -> bool:
        """Log the alert. Meta keys never override the alert's own fields."""
        payload: dict[str, str] = {
            (k if k not in _RESERVED_LOG_KEYS else f"meta_{k}"): v for k, v in alert.meta.items()
        }
        payload.update(alert_type=alert.type, title=alert.title, body=alert.body)
        if alert.level == "critical":
            log.critical("alert", **payload)
        elif alert.level == "warning":
            log.warning("alert", **payload)
        else:
            log.info("alert", **payload)
        return True


class RateLimitedNotifier:
    """At most one alert per type per window, except ``halt`` and ``dead_man``.

    A suppressed alert is counted per type; the next alert of that type that goes out says how
    many were dropped (an extra body line and ``meta["suppressed"]``). The window starts only when
    the inner notifier accepted the alert; one it refused leaves the window and the count as they
    were. Safe to call from several threads.
    """

    def __init__(
        self,
        inner: Notifier,
        *,
        window: timedelta = timedelta(minutes=15),
        clock: Clock | None = None,
        exempt: Collection[str] = RATE_LIMIT_EXEMPT,
    ) -> None:
        """Wrap ``inner``.

        Args:
            inner: The notifier to protect.
            window: One alert per type per window.
            clock: Time source; the wall clock when ``None``.
            exempt: Types that always go through.
        """
        self.inner = inner
        self.name = f"ratelimited({inner.name})"
        self.window = window
        self.clock: Clock = clock or RealClock()
        self.exempt = frozenset(exempt)
        self._last: dict[str, datetime] = {}
        self._pending: dict[str, int] = {}
        self._lock = threading.Lock()
        self.suppressed = 0

    @property
    def suppressed_by_type(self) -> dict[str, int]:
        """Suppressed alerts per type not yet reported by a delivered alert."""
        with self._lock:
            return dict(self._pending)

    def send(self, alert: Alert) -> bool:
        """Forward unless the same type was sent inside the window."""
        now = self.clock.now()
        with self._lock:
            previous = self._last.get(alert.type)
            if (
                alert.type not in self.exempt
                and previous is not None
                and now - previous < self.window
            ):
                self.suppressed += 1
                self._pending[alert.type] = self._pending.get(alert.type, 0) + 1
                return False
            # Claim the window before sending so a concurrent alert of the same type waits.
            self._last[alert.type] = now
            dropped = self._pending.pop(alert.type, 0)
        out = alert
        if dropped:
            minutes = self.window.total_seconds() / 60
            note = (
                f"({dropped} earlier {alert.type} alert(s) suppressed by the {minutes:g} min limit)"
            )
            out = dataclasses.replace(
                alert,
                body=f"{alert.body}\n{note}" if alert.body else note,
                meta={**alert.meta, "suppressed": str(dropped)},
            )
        delivered = False
        try:
            delivered = self.inner.send(out)
        finally:
            if not delivered:
                # Not delivered: release the window and keep the count for the next one.
                with self._lock:
                    if self._last.get(alert.type) == now:
                        if previous is None:
                            self._last.pop(alert.type, None)
                        else:
                            self._last[alert.type] = previous
                    if dropped:
                        self._pending[alert.type] = self._pending.get(alert.type, 0) + dropped
        return delivered

    def close(self, timeout: float = 5.0) -> None:
        """Close the inner notifier."""
        close_notifier(self.inner, timeout)


class CompositeNotifier:
    """Sends every alert to each notifier in turn; one failing never stops the others."""

    def __init__(self, notifiers: Iterable[Notifier], *, name: str | None = None) -> None:
        """Fan out to ``notifiers`` (for example console and Telegram).

        Args:
            notifiers: Children, called in order.
            name: Display name; ``composite(a+b)`` by default.
        """
        self.notifiers = list(notifiers)
        self.name = name or "composite(" + "+".join(n.name for n in self.notifiers) + ")"

    def send(self, alert: Alert) -> bool:
        """Send to every child; True if any accepted the alert."""
        delivered = False
        for notifier in self.notifiers:
            try:
                delivered = notifier.send(alert) or delivered
            except Exception as exc:  # noqa: BLE001 - one channel must not silence the others
                log.error("notifier_failed", notifier=notifier.name, error=type(exc).__name__)
        return delivered

    def close(self, timeout: float = 5.0) -> None:
        """Close every child."""
        for notifier in self.notifiers:
            close_notifier(notifier, timeout)
