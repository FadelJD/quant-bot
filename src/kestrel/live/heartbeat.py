"""Heartbeat file and dead-man alert (I6).

After every completed cycle the runner rewrites ``live.heartbeat_file`` (``<state_dir>/
heartbeat.json`` by default) atomically with the run id, the last bar timestamp, the cycle time,
the status and the pid. Two watchers read it:

- **In process**: :class:`DeadManSwitch` runs a timer thread that sends one ``dead_man`` alert
  (critical, never rate-limited) when no cycle has completed for ``live.dead_man_bars`` bar
  lengths, and re-arms when a cycle completes.
- **External** (the owner's supervisor, documented in ``docs/runbook.md``): a health check that
  fails when the file is older than ``dead_man_bars`` bar lengths, for example
  ``kestrel`` itself via :func:`heartbeat_age`, a Docker ``HEALTHCHECK`` comparing the file's
  ``mtime`` with the current time, or a systemd timer. That catches what the in-process thread
  cannot: a frozen or dead process.
"""

from __future__ import annotations

import json
import os
import threading
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from kestrel.clock import Clock, ensure_utc
from kestrel.logsetup import bind_run, get_logger
from kestrel.notify.base import Alert, Notifier

log = get_logger(__name__)

HEARTBEAT_SCHEMA_VERSION = 1


def write_heartbeat(
    path: Path,
    *,
    run_id: str,
    bar_ts: datetime,
    cycle_ts: datetime,
    status: str,
    cycles: int,
) -> Path:
    """Rewrite the heartbeat file atomically (temporary sibling, then ``os.replace``).

    Returns:
        The path written.
    """
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    doc = {
        "schema_version": HEARTBEAT_SCHEMA_VERSION,
        "run_id": run_id,
        "last_bar_ts": ensure_utc(bar_ts).isoformat(),
        "cycle_ts": ensure_utc(cycle_ts).isoformat(),
        "status": status,
        "cycles": cycles,
        "pid": os.getpid(),
    }
    tmp = target.with_name(f".{target.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(doc, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, target)
    return target


def read_heartbeat(path: Path) -> dict[str, Any] | None:
    """The heartbeat document, or None when missing or unreadable."""
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return raw if isinstance(raw, dict) else None


def heartbeat_age(path: Path, now: datetime) -> timedelta | None:
    """Time since the last completed cycle written in the heartbeat, or None without one."""
    doc = read_heartbeat(path)
    if not doc or not doc.get("cycle_ts"):
        return None
    return ensure_utc(now) - ensure_utc(datetime.fromisoformat(str(doc["cycle_ts"])))


class DeadManSwitch:
    """Raise one ``dead_man`` alert when no cycle has completed for ``bars`` bar lengths.

    :meth:`beat` is called by the runner after each completed cycle; :meth:`check` compares the
    clock with the last beat. :meth:`start` runs :meth:`check` on a daemon timer thread every
    ``check_every_s`` real seconds (the clock itself may be simulated).
    """

    def __init__(
        self,
        notifier: Notifier,
        clock: Clock,
        *,
        bar_seconds: int,
        bars: int,
        run_id: str,
        check_every_s: float = 30.0,
        context: Callable[[], None] | None = None,
    ) -> None:
        """Configure the switch.

        Args:
            notifier: Where the alert goes.
            clock: Time source shared with the loop.
            bar_seconds: Bar length.
            bars: ``live.dead_man_bars``.
            run_id: For the log context and the alert.
            check_every_s: Real seconds between checks on the timer thread.
            context: Called once on the timer thread to bind the log context.
        """
        self.notifier = notifier
        self.clock = clock
        self.limit = timedelta(seconds=bar_seconds * bars)
        self.bars = bars
        self.run_id = run_id
        self.check_every_s = check_every_s
        self._context = context
        self._last: datetime = clock.now()
        self._alerted = False
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.alerts = 0

    def beat(self, when: datetime | None = None) -> None:
        """A cycle completed: restart the countdown and re-arm the alert."""
        with self._lock:
            self._last = ensure_utc(when) if when is not None else self.clock.now()
            self._alerted = False

    @property
    def last_beat(self) -> datetime:
        """When the last cycle completed (or the switch was created)."""
        with self._lock:
            return self._last

    def check(self, now: datetime | None = None) -> bool:
        """Send the alert if the loop has been silent too long (once per silence).

        Returns:
            True when this call sent the alert.
        """
        t = ensure_utc(now) if now is not None else self.clock.now()
        with self._lock:
            silent = t - self._last
            if silent <= self.limit or self._alerted:
                return False
            self._alerted = True
            last = self._last
        self.alerts += 1
        hours = silent.total_seconds() / 3600
        log.critical("dead_man", silent_s=silent.total_seconds(), last_cycle=last.isoformat())
        self.notifier.send(
            Alert(
                "dead_man",
                "kestrel: no cycle completed",
                f"no cycle has completed for {hours:.1f} h ({self.bars} bars); last cycle "
                f"{last.isoformat()}. Check the process and the logs.",
                severity="critical",
                meta={"run_id": self.run_id},
            )
        )
        return True

    def _run(self) -> None:
        if self._context is not None:
            self._context()
        else:
            bind_run(self.run_id)
        while not self._stop.wait(self.check_every_s):
            try:
                self.check()
            except Exception as exc:  # noqa: BLE001 - the watcher must outlive a failed send
                log.error("dead_man_check_failed", error=type(exc).__name__)

    def start(self) -> None:
        """Start the timer thread (daemon). A second call does nothing."""
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="kestrel-dead-man", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 2.0) -> None:
        """Stop the timer thread."""
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout)
            self._thread = None
