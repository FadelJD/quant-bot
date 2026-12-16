"""D17: one scheduling path for cycles; APScheduler runs the report jobs only.

Spec 13: one cycle per bar close on the market calendar, all scheduling through the ``Clock``
protocol, so a simulated week runs the same loop as the paper run. The defect: ``run`` used a
bare loop of its own, and the APScheduler wiring and the weekly report were unreachable.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

import kestrel.live.runner as runner_mod
import kestrel.live.scheduler as scheduler_mod
from kestrel.config import Secrets
from kestrel.live.runner import LiveRunner
from kestrel.live.scheduler import ReportScheduler
from tests.unit.live.live_rig import START, FastClock, Rig

H = timedelta(hours=1)
S5 = timedelta(seconds=5)


class StopRunError(Exception):
    """Ends a run that would otherwise go on forever."""


def record_cycles(runner: LiveRunner, stop_after: int | None = None) -> list[datetime]:
    """Wrap ``run_cycle`` to record when each cycle ran (and stop after ``stop_after``)."""
    times: list[datetime] = []
    original = runner.run_cycle

    def wrapped(**kw: Any) -> dict[str, Any]:
        times.append(runner.clock.now())
        out = original(**kw)
        if stop_after is not None and len(times) >= stop_after:
            raise StopRunError
        return out

    runner.run_cycle = wrapped  # type: ignore[method-assign]
    return times


def stub_renderer(store: Any, run_id: str, out_path: Path, display_tz: str) -> Path:
    out_path.write_text("<html></html>", encoding="utf-8")
    return out_path


def test_d17_one_scheduling_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    loops: list[dict[str, Any]] = []
    real_loop = LiveRunner._loop

    def spy_loop(self: LiveRunner, **kw: Any) -> int:
        loops.append(kw)
        return real_loop(self, **kw)

    started: list[tuple[bool, list[str]]] = []

    class SpyScheduler(ReportScheduler):
        def start(self) -> None:
            super().start()
            started.append((self.simulated, self.job_ids()))

    monkeypatch.setattr(LiveRunner, "_loop", spy_loop)
    monkeypatch.setattr(runner_mod, "ReportScheduler", SpyScheduler)
    hourly = [START + k * H + S5 for k in range(30)]  # each bar close plus cycle_offset_s

    # run_until (rehearsals, checks): the loop, on the clock, at the calendar's bar closes.
    a = Rig(tmp_path / "a")
    times = record_cycles(a.runner)
    assert a.runner.run_until(START + 3 * H) == 3
    assert times == hourly[:3]
    assert loops[-1] == {"until": START + 3 * H, "max_cycles": None, "on_cycle": None}
    a.close()

    # serve (kestrel run): the same loop; under SimClock the report jobs fire on it too, and the
    # weekly report (unreachable before the fix) runs on Monday.
    b = Rig(tmp_path / "b", report_renderer=stub_renderer)
    times = record_cycles(b.runner)
    assert b.runner.serve(until=START + 26 * H) == 26
    assert times == hourly[:26]
    assert loops[-1]["until"] == START + 26 * H and loops[-1]["max_cycles"] is None
    assert getattr(loops[-1]["on_cycle"], "__name__", "") == "run_due"
    assert started[-1] == (True, [])  # SimClock: no APScheduler thread at all
    daily = b.notifier.of("daily_report")
    weekly = b.notifier.of("weekly_report")
    assert [a.title for a in daily] == [
        "kestrel daily report 2024-03-04",
        "kestrel daily report 2024-03-05",
    ]
    assert len(weekly) == 1 and weekly[0].attachment is not None
    assert b.runner.store.latest_report() == weekly[0].attachment
    b.close()

    # run_forever (what the CLI calls) goes through serve and the same loop, forever.
    c = Rig(tmp_path / "c")
    times = record_cycles(c.runner, stop_after=2)
    with pytest.raises(StopRunError):
        c.runner.run_forever(secrets=Secrets())
    assert times == hourly[:2]
    assert loops[-1]["until"] is None and loops[-1]["max_cycles"] is None
    assert not c.runner.store.lock_path.exists()  # serve's cleanup ran
    c.close()

    # On the wall clock, APScheduler holds the daily and weekly report jobs and nothing else.
    d = Rig(tmp_path / "d", clock=FastClock(START), halt_watch_s=3600.0)
    assert d.runner.serve(max_cycles=2) == 2
    assert started[-1] == (False, ["daily_report", "weekly_report"])
    d.close()
    assert len(loops) == 4
    assert not hasattr(scheduler_mod, "build_scheduler")  # the skeleton's cycle job is gone
