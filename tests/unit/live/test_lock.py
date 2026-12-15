"""``kestrel.live.lock``: one paper loop per state database (spec section 13, restart safety)."""

from __future__ import annotations

import atexit
import json
import os
from pathlib import Path

import psutil
import pytest

from kestrel.errors import ConfigError
from kestrel.live.lock import InstanceLock, pid_alive


def dead_pid() -> int:
    """A pid no process has right now."""
    pid = 4_000_000
    while psutil.pid_exists(pid):
        pid += 1
    return pid


def is_held(lock: InstanceLock) -> bool:
    return lock.held


def other_live_process() -> tuple[int, float]:
    """The parent process: alive, not us, with its real start time."""
    ppid = os.getppid()
    return ppid, psutil.Process(ppid).create_time()


def test_acquire_writes_pid_and_start_time_and_release_removes_it(tmp_path: Path) -> None:
    path = tmp_path / "state" / "kestrel.lock"
    lock = InstanceLock(path)
    assert not is_held(lock)
    lock.acquire()
    try:
        assert is_held(lock)
        doc = json.loads(path.read_text(encoding="utf-8"))
        assert doc["pid"] == os.getpid()
        assert doc["started"] == pytest.approx(psutil.Process().create_time())
        assert lock.holder() == doc
        lock.acquire()  # holding already: a no-op
    finally:
        lock.release()
    assert not path.exists() and not is_held(lock)
    lock.release()  # idempotent


def test_a_second_lock_in_the_same_process_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "kestrel.lock"
    with InstanceLock(path) as first:
        with pytest.raises(ConfigError, match="in this process"):
            InstanceLock(path).acquire()
        assert first.held and path.exists()
    assert not path.exists()
    with InstanceLock(path):  # free again
        pass


def test_a_lock_held_by_another_live_process_is_refused_naming_its_pid(tmp_path: Path) -> None:
    path = tmp_path / "kestrel.lock"
    pid, started = other_live_process()
    path.write_text(json.dumps({"pid": pid, "started": started}), encoding="utf-8")
    with pytest.raises(ConfigError, match=rf"another kestrel instance \(pid {pid}\)"):
        InstanceLock(path).acquire()
    assert json.loads(path.read_text(encoding="utf-8"))["pid"] == pid  # left alone


@pytest.mark.parametrize(
    "content",
    [
        pytest.param(lambda: {"pid": dead_pid(), "started": 1.0}, id="dead-holder"),
        pytest.param(lambda: {"pid": os.getppid(), "started": 12345.0}, id="recycled-pid"),
        pytest.param(lambda: {"pid": os.getpid(), "started": 1.0}, id="own-pid-earlier-run"),
        pytest.param(lambda: os.getpid(), id="skeleton-bare-pid"),
        pytest.param(lambda: "not json at all", id="unreadable"),
    ],
)
def test_a_stale_lock_is_reclaimed(tmp_path: Path, content: object) -> None:
    path = tmp_path / "kestrel.lock"
    value = content() if callable(content) else content
    text = value if isinstance(value, str) else json.dumps(value)
    path.write_text(text, encoding="utf-8")
    lock = InstanceLock(path)
    lock.acquire()
    try:
        assert json.loads(path.read_text(encoding="utf-8"))["pid"] == os.getpid()
    finally:
        lock.release()
    assert not path.exists()


def test_holder_reads_the_skeleton_format_and_tolerates_garbage(tmp_path: Path) -> None:
    path = tmp_path / "kestrel.lock"
    lock = InstanceLock(path)
    assert lock.holder() is None
    path.write_text("4242", encoding="utf-8")
    assert lock.holder() == {"pid": 4242, "started": None}
    path.write_text("[1, 2]", encoding="utf-8")
    assert lock.holder() is None


def test_release_leaves_a_lock_that_another_process_took_over(tmp_path: Path) -> None:
    path = tmp_path / "kestrel.lock"
    lock = InstanceLock(path)
    lock.acquire()
    pid, started = other_live_process()
    path.write_text(json.dumps({"pid": pid, "started": started}), encoding="utf-8")
    lock.release()
    assert path.exists() and not lock.held
    with pytest.raises(ConfigError):
        InstanceLock(path).acquire()


def test_release_is_registered_at_exit_and_unregistered_on_release(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    registered: list[object] = []
    monkeypatch.setattr(atexit, "register", registered.append)
    monkeypatch.setattr(atexit, "unregister", registered.remove)
    lock = InstanceLock(tmp_path / "kestrel.lock")
    lock.acquire()
    assert registered == [lock.release]
    lock.release()
    assert registered == []


def test_pid_alive() -> None:
    me = psutil.Process()
    assert pid_alive(os.getpid())
    assert pid_alive(os.getpid(), me.create_time())
    assert pid_alive(os.getpid(), me.create_time() + 0.5)  # within the tolerance
    assert not pid_alive(os.getpid(), me.create_time() - 100)  # recycled
    assert not pid_alive(0) and not pid_alive(-3)
    assert not pid_alive(dead_pid())


def test_pid_alive_counts_a_process_we_may_not_inspect_as_alive(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Denied:
        def __init__(self, pid: int) -> None:
            raise psutil.AccessDenied(pid)

    monkeypatch.setattr(psutil, "Process", Denied)
    assert pid_alive(1234, 99.0)


def test_pid_alive_counts_a_zombie_as_dead(monkeypatch: pytest.MonkeyPatch) -> None:
    class Zombie:
        def __init__(self, pid: int) -> None:
            self.pid = pid

        def status(self) -> str:
            return psutil.STATUS_ZOMBIE

    monkeypatch.setattr(psutil, "Process", Zombie)
    assert not pid_alive(1234)
