"""A lock file that prevents two instances of the paper loop on the same state.

The lock is created exclusively (``O_CREAT | O_EXCL``) and holds JSON with the holder's pid and
process start time. A lock whose holder is gone is stale and is reclaimed: liveness is checked
with ``psutil`` (``os.kill(pid, 0)`` is not reliable on Windows), and the start time guards
against a recycled pid (a container restart often reuses the same low pid). Inside one process a
second :class:`InstanceLock` on the same file is refused too. The lock is released on normal
exit, on ``SIGTERM`` (the runner turns it into ``SystemExit``) and, as a last resort, at
interpreter exit.
"""

from __future__ import annotations

import atexit
import contextlib
import json
import os
import threading
from pathlib import Path
from types import TracebackType
from typing import Any

import psutil

from kestrel.errors import ConfigError

_HELD: set[str] = set()
"""Lock files held by this process (resolved paths)."""
_HELD_GUARD = threading.Lock()
_START_TOLERANCE_S = 1.0


def _process_started(pid: int) -> float | None:
    """Start time (epoch seconds) of a live process, or None when it does not exist."""
    try:
        proc = psutil.Process(pid)
        if proc.status() == psutil.STATUS_ZOMBIE:
            return None
        return float(proc.create_time())
    except (psutil.NoSuchProcess, psutil.ZombieProcess):
        return None
    except psutil.AccessDenied:
        # Alive but not ours to inspect (another user's process): treat as alive.
        return -1.0


def pid_alive(pid: int, started: float | None = None) -> bool:
    """Whether ``pid`` is a running process (and, when given, the one started at ``started``).

    Args:
        pid: Process id.
        started: The process start time recorded in the lock; a different start time means the
            pid was recycled by an unrelated process.

    Returns:
        True when the process exists (and matches).
    """
    if pid <= 0:
        return False
    actual = _process_started(pid)
    if actual is None:
        return False
    if started is None or actual < 0:
        return True
    return abs(actual - started) <= _START_TOLERANCE_S


class InstanceLock:
    """Create ``<path>`` exclusively with our pid; stale locks (dead holder) are reclaimed."""

    def __init__(self, path: Path | str) -> None:
        """Bind to ``path`` without acquiring."""
        self.path = Path(path)
        self._held = False

    @property
    def held(self) -> bool:
        """Whether this object holds the lock."""
        return self._held

    def _key(self) -> str:
        return str(self.path.resolve())

    def holder(self) -> dict[str, Any] | None:
        """The lock file's content (``pid``, ``started``), or None when absent or unreadable."""
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if isinstance(raw, int):  # the skeleton wrote a bare pid
            return {"pid": raw, "started": None}
        return raw if isinstance(raw, dict) else None

    def _create(self) -> bool:
        try:
            fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
        except FileExistsError:
            return False
        me = os.getpid()
        doc = {"pid": me, "started": _process_started(me)}
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(doc))
        return True

    def acquire(self) -> None:
        """Acquire, reclaiming a stale lock, or raise :class:`ConfigError` naming the holder.

        Raises:
            ConfigError: Another live process holds the lock, or this process already does
                through another :class:`InstanceLock`.
        """
        if self._held:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        key = self._key()
        with _HELD_GUARD:
            if key in _HELD:
                raise ConfigError(
                    f"another kestrel loop in this process (pid {os.getpid()}) holds {self.path}"
                )
            for _ in range(3):
                if self._create():
                    break
                holder = self.holder() or {}
                pid = int(holder.get("pid") or 0)
                started = holder.get("started")
                if pid != os.getpid() and pid_alive(
                    pid, float(started) if isinstance(started, int | float) else None
                ):
                    raise ConfigError(
                        f"another kestrel instance (pid {pid}) holds {self.path}; "
                        "stop it first, or delete the file if that process is not kestrel"
                    )
                # Stale: the holder is gone (or is our own previous incarnation's pid).
                with contextlib.suppress(FileNotFoundError):
                    self.path.unlink()
            else:  # pragma: no cover - three lost races in a row
                raise ConfigError(f"could not acquire {self.path}; another instance is starting")
            _HELD.add(key)
            self._held = True
        atexit.register(self.release)

    def release(self) -> None:
        """Remove the lock if we hold it (idempotent)."""
        if not self._held:
            return
        key = self._key()
        with _HELD_GUARD:
            holder = self.holder() or {}
            if int(holder.get("pid") or 0) == os.getpid():
                with contextlib.suppress(FileNotFoundError):
                    self.path.unlink()
            _HELD.discard(key)
            self._held = False
        atexit.unregister(self.release)

    def __enter__(self) -> InstanceLock:
        """Acquire."""
        self.acquire()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        """Release."""
        self.release()
