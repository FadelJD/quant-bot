"""``kestrel.live.heartbeat``: heartbeat file and the dead-man alert (I6)."""

from __future__ import annotations

import os
import threading
from datetime import timedelta
from pathlib import Path

import pytest

from kestrel.clock import SimClock
from kestrel.live import heartbeat as hb_mod
from kestrel.live.heartbeat import (
    HEARTBEAT_SCHEMA_VERSION,
    DeadManSwitch,
    heartbeat_age,
    read_heartbeat,
    write_heartbeat,
)
from kestrel.notify.base import Alert
from tests.helpers import SIM_START
from tests.unit.live.live_rig import RecordingNotifier

H = timedelta(hours=1)


def test_heartbeat_is_rewritten_atomically(tmp_path: Path) -> None:
    path = tmp_path / "state" / "heartbeat.json"
    for i in range(2):
        out = write_heartbeat(
            path,
            run_id="r",
            bar_ts=SIM_START + i * H,
            cycle_ts=SIM_START + (i + 1) * H,
            status="ok",
            cycles=i + 1,
        )
        assert out == path
    assert read_heartbeat(path) == {
        "schema_version": HEARTBEAT_SCHEMA_VERSION,
        "run_id": "r",
        "last_bar_ts": (SIM_START + H).isoformat(),
        "cycle_ts": (SIM_START + 2 * H).isoformat(),
        "status": "ok",
        "cycles": 2,
        "pid": os.getpid(),
    }
    assert [p.name for p in path.parent.iterdir()] == ["heartbeat.json"]  # no temp file left
    assert heartbeat_age(path, SIM_START + 5 * H) == 3 * H


@pytest.mark.parametrize("content", [None, "{not json", "[1, 2]", "{}"])
def test_a_missing_or_unreadable_heartbeat_has_no_age(tmp_path: Path, content: str | None) -> None:
    path = tmp_path / "heartbeat.json"
    if content is not None:
        path.write_text(content, encoding="utf-8")
    assert heartbeat_age(path, SIM_START) is None
    expected: dict[str, object] | None = {} if content == "{}" else None
    assert read_heartbeat(path) == expected


def switch(notifier: RecordingNotifier, clock: SimClock, **kw: object) -> DeadManSwitch:
    args: dict[str, object] = {"bar_seconds": 3600, "bars": 3, "run_id": "run-1"}
    args.update(kw)
    return DeadManSwitch(notifier, clock, **args)  # type: ignore[arg-type]


def test_dead_man_alerts_once_per_silence_after_the_configured_bars() -> None:
    notifier, clock = RecordingNotifier(), SimClock(SIM_START)
    dm = switch(notifier, clock)
    assert dm.last_beat == SIM_START
    clock.advance(3 * H)
    assert not dm.check()  # exactly three bar lengths: not yet
    clock.advance(timedelta(seconds=1))
    assert dm.check()
    assert not dm.check() and not dm.check(clock.now() + 10 * H)  # once per silence
    assert dm.alerts == 1
    alert = notifier.of("dead_man")[0]
    assert alert.level == "critical" and alert.meta == {"run_id": "run-1"}
    assert "3 bars" in alert.body and SIM_START.isoformat() in alert.body
    assert alert.title == "kestrel: no cycle completed"
    # A completed cycle re-arms it.
    dm.beat()
    assert dm.last_beat == clock.now()
    assert not dm.check(clock.now() + 3 * H)
    assert dm.check(clock.now() + 4 * H)
    assert len(notifier.of("dead_man")) == 2


def test_beat_takes_an_explicit_time() -> None:
    notifier, clock = RecordingNotifier(), SimClock(SIM_START)
    dm = switch(notifier, clock, bars=1)
    dm.beat(SIM_START + 5 * H)
    assert dm.last_beat == SIM_START + 5 * H
    assert not dm.check(SIM_START + 6 * H) and dm.check(SIM_START + 6 * H + timedelta(seconds=1))


class SignallingNotifier(RecordingNotifier):
    """Records alerts and releases a semaphore per send, so a test can wait without sleeping."""

    def __init__(self, fail: bool = False) -> None:
        super().__init__()
        self.sent = threading.Semaphore(0)
        self.fail = fail

    def send(self, alert: Alert) -> bool:
        super().send(alert)
        self.sent.release()
        if self.fail:
            raise RuntimeError("network down")
        return True


def test_dead_man_thread_alerts_and_stops() -> None:
    notifier, clock = SignallingNotifier(), SimClock(SIM_START)
    bound = threading.Event()
    dm = switch(notifier, clock, check_every_s=0.005, context=bound.set)
    clock.advance(4 * H)
    dm.start()
    try:
        thread = dm._thread
        dm.start()  # a second start does nothing
        assert dm._thread is thread
        assert bound.wait(5)
        assert notifier.sent.acquire(timeout=5)
    finally:
        dm.stop()
    assert len(notifier.of("dead_man")) == 1
    assert thread is not None and not thread.is_alive() and dm._thread is None
    dm.stop()  # stopping twice is fine


def test_the_watcher_outlives_a_failing_send(monkeypatch: pytest.MonkeyPatch) -> None:
    bound: list[str] = []
    monkeypatch.setattr(hb_mod, "bind_run", bound.append)
    notifier, clock = SignallingNotifier(fail=True), SimClock(SIM_START)
    dm = DeadManSwitch(notifier, clock, bar_seconds=60, bars=1, run_id="r", check_every_s=0.005)
    clock.advance(H)
    dm.start()
    try:
        assert notifier.sent.acquire(timeout=5)
        dm.beat()  # re-arm: the thread must still be running to send the next one
        clock.advance(H)
        assert notifier.sent.acquire(timeout=5)
        assert dm._thread is not None and dm._thread.is_alive()
    finally:
        dm.stop()
    assert [a.type for a in notifier.alerts][:2] == ["dead_man", "dead_man"]
    assert bound == ["r"]  # without a context the thread binds the run id itself
