"""Alerts, the null and console notifiers, rate limiting and the fan-out (spec sections 14 and 16).

"Alerts are rate-limited: no more than one of the same type per 15 minutes except ``halt``."
``dead_man`` (I6) is exempt too. The rate limiter runs on a ``SimClock``.
"""

from __future__ import annotations

import threading
from datetime import UTC, datetime, timedelta
from typing import get_args

import pytest
from structlog.testing import capture_logs

from kestrel.clock import SimClock
from kestrel.notify.base import (
    ALERT_TYPES,
    DEFAULT_SEVERITY,
    RATE_LIMIT_EXEMPT,
    Alert,
    AlertType,
    CompositeNotifier,
    ConsoleNotifier,
    NullNotifier,
    RateLimitedNotifier,
    close_notifier,
)

T0 = datetime(2026, 12, 10, 1, 0, tzinfo=UTC)


class Inbox:
    """A notifier that records what it accepted; it can be told to refuse or to raise."""

    def __init__(self, name: str = "inbox") -> None:
        self.name = name
        self.alerts: list[Alert] = []
        self.accept = True
        self.error: BaseException | None = None
        self.closed: list[float] = []

    def send(self, alert: Alert) -> bool:
        if self.error is not None:
            raise self.error
        if self.accept:
            self.alerts.append(alert)
        return self.accept

    def close(self, timeout: float = 5.0) -> None:
        self.closed.append(timeout)


def limited(window_minutes: int = 15) -> tuple[RateLimitedNotifier, Inbox, SimClock]:
    clock = SimClock(T0)
    inbox = Inbox()
    return (
        RateLimitedNotifier(inbox, window=timedelta(minutes=window_minutes), clock=clock),
        inbox,
        clock,
    )


def alert(kind: AlertType = "stale_data", body: str = "BTC/USDT bar late") -> Alert:
    return Alert(kind, f"{kind} title", body)


# --------------------------------------------------------------------------- alert types


def test_alert_types_and_default_severities_follow_the_spec() -> None:
    assert DEFAULT_SEVERITY == {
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
    assert set(ALERT_TYPES) == set(DEFAULT_SEVERITY) == set(get_args(AlertType))
    assert set(RATE_LIMIT_EXEMPT) == {"halt", "dead_man"}


def test_alert_level_is_explicit_or_the_default() -> None:
    assert alert("halt").level == "critical"
    assert alert("daily_report").level == "info"
    assert Alert("info", "t", "b", severity="warning").level == "warning"
    assert Alert("info", "t", "b").meta == {} and Alert("info", "t", "b").attachment is None


# --------------------------------------------------------------------------- null and console


def test_null_notifier_drops_everything() -> None:
    null = NullNotifier()
    assert null.name == "null"
    assert null.send(alert()) is False and null.send(alert("halt")) is False
    assert null.dropped == 2


@pytest.mark.parametrize(
    ("kind", "level"), [("halt", "critical"), ("stale_data", "warning"), ("daily_report", "info")]
)
def test_console_notifier_logs_at_the_alert_level(kind: AlertType, level: str) -> None:
    with capture_logs() as logs:
        assert ConsoleNotifier().send(alert(kind)) is True
    assert logs == [
        {
            "event": "alert",
            "alert_type": kind,
            "title": f"{kind} title",
            "body": "BTC/USDT bar late",
            "log_level": level,
        }
    ]


def test_console_meta_never_overrides_the_alert_fields() -> None:
    a = Alert("info", "real title", "real body", meta={"title": "fake", "event": "x", "run": "r1"})
    with capture_logs() as logs:
        ConsoleNotifier().send(a)
    (entry,) = logs
    assert entry["title"] == "real title" and entry["event"] == "alert"
    assert entry["meta_title"] == "fake" and entry["meta_event"] == "x" and entry["run"] == "r1"


# --------------------------------------------------------------------------- rate limiting


def test_one_alert_per_type_per_window() -> None:
    rl, inbox, clock = limited()
    assert rl.send(alert()) is True
    clock.advance(timedelta(minutes=14, seconds=59))
    assert rl.send(alert()) is False
    assert rl.send(alert("reconcile_drift")) is True  # another type has its own window
    clock.advance(timedelta(seconds=1))
    assert rl.send(alert()) is True
    assert [a.type for a in inbox.alerts] == ["stale_data", "reconcile_drift", "stale_data"]
    assert rl.suppressed == 1


@pytest.mark.parametrize("kind", ["halt", "dead_man"])
def test_halt_and_dead_man_are_never_rate_limited(kind: AlertType) -> None:
    rl, inbox, _ = limited()
    assert all(rl.send(alert(kind)) for _ in range(5))
    assert len(inbox.alerts) == 5 and rl.suppressed == 0


@pytest.mark.parametrize(
    "kind",
    [
        "reconcile_drift",
        "adapter_error_streak",
        "stale_data",
        "daily_report",
        "weekly_report",
        "budget_80pct",
        "info",
        "parity_drift",
    ],
)
def test_every_other_type_is_rate_limited(kind: AlertType) -> None:
    rl, inbox, _ = limited()
    assert rl.send(alert(kind)) is True
    assert rl.send(alert(kind)) is False
    assert len(inbox.alerts) == 1


def test_the_next_delivered_alert_reports_the_suppressed_count() -> None:
    rl, inbox, clock = limited()
    rl.send(alert())
    rl.send(alert())
    rl.send(alert())
    assert rl.suppressed_by_type == {"stale_data": 2}
    clock.advance(timedelta(minutes=15))
    rl.send(alert(body="ETH/USDT bar late"))
    last = inbox.alerts[-1]
    assert last.body == (
        "ETH/USDT bar late\n(2 earlier stale_data alert(s) suppressed by the 15 min limit)"
    )
    assert last.meta["suppressed"] == "2"
    assert rl.suppressed_by_type == {}


def test_the_suppressed_note_stands_alone_on_an_empty_body() -> None:
    rl, inbox, clock = limited(window_minutes=5)
    rl.send(alert(body=""))
    rl.send(alert(body=""))
    clock.advance(timedelta(minutes=5))
    rl.send(alert(body=""))
    assert inbox.alerts[-1].body == "(1 earlier stale_data alert(s) suppressed by the 5 min limit)"


def test_a_refused_alert_does_not_start_the_window_or_lose_the_count() -> None:
    rl, inbox, clock = limited()
    rl.send(alert())
    rl.send(alert())  # suppressed: one pending
    clock.advance(timedelta(minutes=15))
    inbox.accept = False
    assert rl.send(alert()) is False
    assert rl.suppressed_by_type == {"stale_data": 1}
    inbox.accept = True
    assert rl.send(alert()) is True  # no window was started by the refused one
    assert inbox.alerts[-1].meta["suppressed"] == "1"


def test_a_raising_inner_notifier_releases_the_window() -> None:
    rl, inbox, _ = limited()
    inbox.error = RuntimeError("channel down")
    with pytest.raises(RuntimeError):
        rl.send(alert())
    inbox.error = None
    assert rl.send(alert()) is True


def test_a_refusal_after_an_earlier_window_restores_that_window() -> None:
    rl, inbox, clock = limited()
    rl.send(alert())
    clock.advance(timedelta(minutes=20))
    inbox.accept = False
    assert rl.send(alert()) is False
    inbox.accept = True
    clock.advance(timedelta(minutes=1))
    assert rl.send(alert()) is True  # the old window (20 min ago) has expired


def test_concurrent_alerts_of_one_type_deliver_exactly_once() -> None:
    rl, inbox, _ = limited()
    barrier = threading.Barrier(8)
    results: list[bool] = []
    lock = threading.Lock()

    def worker() -> None:
        barrier.wait()
        ok = rl.send(alert())
        with lock:
            results.append(ok)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(results) == [False] * 7 + [True]
    assert len(inbox.alerts) == 1 and rl.suppressed == 7


def test_rate_limiter_name_and_close() -> None:
    rl, inbox, _ = limited()
    assert rl.name == "ratelimited(inbox)"
    rl.close(1.5)
    assert inbox.closed == [1.5]


def test_rate_limiter_defaults_to_the_wall_clock_and_15_minutes() -> None:
    rl = RateLimitedNotifier(Inbox())
    assert rl.window == timedelta(minutes=15)
    assert rl.clock.now().tzinfo is not None


# --------------------------------------------------------------------------- fan-out


def test_composite_sends_to_every_child_and_survives_a_failing_one() -> None:
    first, broken, last = Inbox("a"), Inbox("b"), Inbox("c")
    broken.error = ConnectionError("down")
    composite = CompositeNotifier([first, broken, last])
    assert composite.name == "composite(a+b+c)"
    with capture_logs() as logs:
        assert composite.send(alert()) is True
    assert len(first.alerts) == len(last.alerts) == 1
    assert logs == [
        {
            "event": "notifier_failed",
            "notifier": "b",
            "error": "ConnectionError",
            "log_level": "error",
        }
    ]


def test_composite_reports_false_when_nobody_accepted() -> None:
    a, b = Inbox("a"), Inbox("b")
    a.accept = b.accept = False
    assert CompositeNotifier([a, b], name="both").send(alert()) is False
    assert CompositeNotifier([a, b], name="both").name == "both"


def test_composite_close_closes_every_child() -> None:
    a, b = Inbox("a"), Inbox("b")
    CompositeNotifier([a, NullNotifier(), b]).close(2.0)
    assert a.closed == b.closed == [2.0]


def test_close_notifier_never_raises() -> None:
    close_notifier(NullNotifier())  # nothing to close

    class Broken:
        name = "broken"

        def send(self, alert: Alert) -> bool:
            return True

        def close(self, timeout: float) -> None:
            raise OSError("disk full")

    with capture_logs() as logs:
        close_notifier(Broken())
    assert logs[0]["event"] == "notifier_close_failed" and logs[0]["error"] == "OSError"
