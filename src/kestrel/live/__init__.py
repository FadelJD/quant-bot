"""Live paper loop: state store, lock, reconciler, kill switch, scheduler and the runner.

Everything here is exercised by kestrel's own checks on ``SimClock`` and ``MockAdapter`` only
(:meth:`LiveRunner.rehearse`); the owner starts the loop against a paper or sandbox adapter.
"""

from kestrel.live.heartbeat import DeadManSwitch
from kestrel.live.kill_switch import KillSwitch, request_halt, resume_halt
from kestrel.live.lock import InstanceLock
from kestrel.live.parity import ParityMonitor
from kestrel.live.reconciler import Reconciler
from kestrel.live.runner import InjectedCrashError, LiveRunner
from kestrel.live.scheduler import ReportScheduler
from kestrel.live.state import SCHEMA_VERSION, StateStore

__all__ = [
    "SCHEMA_VERSION",
    "DeadManSwitch",
    "InjectedCrashError",
    "InstanceLock",
    "KillSwitch",
    "LiveRunner",
    "ParityMonitor",
    "Reconciler",
    "ReportScheduler",
    "StateStore",
    "request_halt",
    "resume_halt",
]
