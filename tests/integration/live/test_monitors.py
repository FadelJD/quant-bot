"""The loop's monitors: backtest/paper parity (I4), heartbeat and the dead-man alert (I6)."""

from __future__ import annotations

import threading
from datetime import timedelta
from pathlib import Path
from typing import Any

from kestrel.live.heartbeat import heartbeat_age, read_heartbeat
from kestrel.notify.base import Alert
from kestrel.strategies.base import BarContext
from kestrel.strategies.sma_cross import SmaCross
from tests.unit.live.live_rig import RUN_ID, START, FastClock, RecordingNotifier, Rig

H = timedelta(hours=1)


class LeakyState(SmaCross):
    """``sma_cross`` with state outside ``state()``: a counter shared by every copy flips targets.

    The live strategy and its parity shadow both bump the same counter, so they see different
    values on the same bar: a planted mismatch of the kind the monitor exists to catch.
    """

    calls = [0]

    def on_bar(self, ctx: BarContext) -> dict[str, float]:
        self.calls[0] += 1
        targets = super().on_bar(ctx)
        return targets if self.calls[0] % 2 else {}


def test_the_parity_monitor_fires_on_a_planted_mismatch(tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    try:
        rig.until_positions()
        rig.cycle(3)
        monitor = rig.runner.parity
        assert monitor is not None and monitor.checks >= 4 and monitor.drifts == 0
        assert rig.events("parity_drift") == []
        rig.runner.strategy = LeakyState(SmaCross.Params(), timeframe="1h")

        summaries = rig.cycle(4)

        assert all(s["status"] == "ok" for s in summaries)  # a drift never stops the loop
        assert all(s["parity"] == "drift" for s in summaries)
        drifts = rig.events("parity_drift")
        assert len(drifts) == 4 and monitor.drifts == 4
        diff = drifts[0]["diffs"][0]
        assert set(diff) == {"symbol", "live", "shadow"} and diff["live"] != diff["shadow"]
        alerts = rig.notifier.of("parity_drift")
        assert len(alerts) == 4
        assert alerts[0].title == "backtest/paper parity drift"
        assert f"{diff['symbol']}: live {diff['live']} backtest {diff['shadow']}" in alerts[0].body
    finally:
        rig.close()


def test_parity_can_be_switched_off(tmp_path: Path) -> None:
    rig = Rig(tmp_path, parity=False)
    try:
        rig.runner.strategy = LeakyState(SmaCross.Params(), timeframe="1h")
        summaries = rig.cycle(3)
        assert rig.runner.parity is None
        assert all("parity" not in s for s in summaries)
        assert rig.events("parity_drift") == []
    finally:
        rig.close()


def test_heartbeat_and_dead_man_follow_completed_cycles(tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    try:
        rig.cycle(2)
        path = rig.cfg.live.heartbeat_file
        beat = read_heartbeat(path)
        assert beat is not None and beat["run_id"] == RUN_ID and beat["cycles"] == 2
        assert beat["last_bar_ts"] == rig.runner.last_summary["bar_ts"]
        assert heartbeat_age(path, rig.clock.now()) == timedelta(0)
        dm = rig.runner.deadman
        assert dm.last_beat == rig.clock.now() and dm.bars == rig.cfg.live.dead_man_bars == 3
        # The loop stops completing cycles: nothing for three bar lengths is still fine...
        rig.clock.advance(3 * H)
        assert not dm.check()
        # ...one second more and the owner hears about it, once.
        rig.clock.advance(timedelta(seconds=1))
        assert dm.check() and not dm.check()
        (alert,) = rig.notifier.of("dead_man")
        assert alert.level == "critical" and alert.meta == {"run_id": RUN_ID}
        assert heartbeat_age(path, rig.clock.now()) == 3 * H + timedelta(seconds=1)
        # A completed cycle re-arms it.
        rig.cycle()
        assert not dm.check()
        rig.clock.advance(4 * H)
        assert dm.check() and len(rig.notifier.of("dead_man")) == 2
    finally:
        rig.close()


class SignallingNotifier(RecordingNotifier):
    def __init__(self) -> None:
        super().__init__()
        self.dead_man = threading.Event()

    def send(self, alert: Alert) -> bool:
        super().send(alert)
        if alert.type == "dead_man":
            self.dead_man.set()
        return True


def test_the_dead_man_thread_alerts_while_a_cycle_hangs(tmp_path: Path) -> None:
    clock = FastClock(START)
    rig = Rig(tmp_path, clock=clock, halt_watch_s=3600.0)
    notifier = SignallingNotifier()
    rig.notifier = notifier
    rig.runner.store.close()
    rig.runner = rig.new_runner()
    rig.runner.deadman.check_every_s = 0.005
    hung: dict[str, Any] = {}
    strategy = rig.runner.strategy
    original = strategy.on_bar

    def hang_once(ctx: BarContext) -> dict[str, float]:
        if ctx.bar_index == 2 and not hung:
            # The process freezes inside a cycle while four bar lengths pass.
            hung["at"] = clock.now()
            clock.advance(4 * H)
            hung["alerted"] = notifier.dead_man.wait(10)
        return original(ctx)

    strategy.on_bar = hang_once  # type: ignore[method-assign]
    try:
        assert rig.runner.serve(max_cycles=4) == 4
        assert hung.get("alerted") is True
        (alert,) = notifier.of("dead_man")
        assert alert.level == "critical"
        assert "no cycle has completed" in alert.body
        assert rig.runner.deadman._thread is None  # stopped with the loop
        assert not rig.runner.store.lock_path.exists()
    finally:
        rig.close()
