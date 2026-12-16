"""The lock file blocks a second instance (spec section 13: "A lock file prevents two instances on
the same config"; plan 03b item 2).

The lock is per state database: ``serve()`` (what ``kestrel run`` calls) takes
``<state dir>/kestrel.lock`` before it touches the store or the broker, and releases it on any
exit, SIGTERM included.
"""

from __future__ import annotations

import contextlib
import os
import signal
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from kestrel.errors import ConfigError
from kestrel.live.lock import InstanceLock
from kestrel.strategies.base import BarContext
from tests.helpers import REPO_ROOT
from tests.unit.live.live_rig import Rig

HOLDER = textwrap.dedent(
    """
    import os
    import sys
    from contextlib import ExitStack
    from pathlib import Path

    from kestrel.live.lock import InstanceLock
    from kestrel.live.runner import LiveRunner

    lock = InstanceLock(Path(sys.argv[1]))
    with ExitStack() as stack:
        lock.acquire()
        stack.callback(lock.release)
        LiveRunner._install_sigterm(stack)
        print("held", os.getpid(), flush=True)
        sys.stdin.read()  # until the parent closes it, or SIGTERM arrives
    """
)


def _start_holder(lock_path: Path) -> tuple[subprocess.Popen[str], int]:
    """Start a process that takes the lock; return it and the pid of the process holding it.

    On Windows a virtual environment's ``python.exe`` is a launcher that runs the interpreter as a
    child process, so the lock holder's pid is not ``Popen.pid``: the holder prints its own.
    """
    env = {**os.environ, "PYTHONPATH": str(REPO_ROOT / "src")}
    proc = subprocess.Popen(
        [sys.executable, "-c", HOLDER, str(lock_path)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
        env=env,
    )
    assert proc.stdout is not None
    word, pid = proc.stdout.readline().split()
    assert word == "held"
    return proc, int(pid)


def _kill(proc: subprocess.Popen[str], holder: int) -> None:
    """Kill the holder (no chance to clean up) and wait for the process that was started."""
    if proc.poll() is None:
        # SIGKILL on POSIX; on Windows os.kill with SIGTERM is TerminateProcess, as hard a stop.
        with contextlib.suppress(OSError):
            os.kill(holder, getattr(signal, "SIGKILL", signal.SIGTERM))
        proc.wait(30)


def test_a_second_runner_on_the_same_database_is_refused(tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    try:
        first = InstanceLock(rig.runner.store.lock_path)
        first.acquire()  # the first instance, already running
        second = rig.new_runner()
        try:
            with pytest.raises(ConfigError, match="holds"):
                second.serve(max_cycles=1)
        finally:
            second.store.close()
        # Refused before it did anything: no run registered, no broker call, no cycle.
        assert rig.mock.calls == []
        assert rig.raw("SELECT COUNT(*) FROM runs")[0][0] == 0
        first.release()
        assert rig.runner.serve(max_cycles=2) == 2
        assert not rig.runner.store.lock_path.exists()  # released on the way out
    finally:
        rig.close()


def test_the_lock_is_released_when_serve_fails(tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    try:

        def explode(ctx: BarContext) -> dict[str, float]:
            raise ZeroDivisionError("strategy bug")

        rig.runner.strategy.on_bar = explode  # type: ignore[method-assign]
        with pytest.raises(ZeroDivisionError):
            rig.runner.serve(max_cycles=3)
        assert not rig.runner.store.lock_path.exists()
        assert rig.notifier.closed == 1  # the notifier is drained on the way out too
        second = rig.new_runner()
        try:
            assert second.serve(max_cycles=1) == 1  # the next instance starts
        finally:
            second.store.close()
    finally:
        rig.close()


def test_another_process_holding_the_lock_blocks_a_start_until_it_stops(tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    lock_path = rig.runner.store.lock_path
    proc, holder = _start_holder(lock_path)
    try:
        with pytest.raises(ConfigError, match=rf"another kestrel instance \(pid {holder}\)"):
            rig.runner.serve(max_cycles=1)
        assert rig.mock.calls == []
        os.kill(holder, signal.SIGTERM)  # a supervisor stopping the first instance
        code = proc.wait(30)
        if os.name != "nt":  # on Windows SIGTERM is a hard kill: the lock is reclaimed instead
            assert code == 128 + signal.SIGTERM
            assert not lock_path.exists()  # the handler released it
        assert rig.runner.serve(max_cycles=1) == 1
        assert not lock_path.exists()
    finally:
        _kill(proc, holder)
        rig.close()


def test_a_lock_left_by_a_killed_process_is_reclaimed(tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    lock_path = rig.runner.store.lock_path
    proc, holder = _start_holder(lock_path)
    try:
        _kill(proc, holder)  # no chance to clean up: the lock file stays behind
        assert proc.poll() is not None
        assert lock_path.exists()
        assert rig.runner.serve(max_cycles=1) == 1
        assert not lock_path.exists()
    finally:
        _kill(proc, holder)
        rig.close()
