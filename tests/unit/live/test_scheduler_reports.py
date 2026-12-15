"""``kestrel.live.scheduler`` and ``kestrel.live.reports``: the daily and weekly reports.

Spec section 13, daily report: at a configured local time (default 08:00 Asia/Bangkok) a summary
of equity, day and week PnL, drawdown from peak, open positions, trades in the last 24 h and
warnings; weekly, the HTML report regenerated and sent. D17: APScheduler runs these report jobs
and nothing else.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from kestrel.clock import RealClock, SimClock
from kestrel.live.reports import (
    WARNING_EVENTS,
    daily_report_text,
    default_renderer,
    send_daily_report,
    send_weekly_report,
)
from kestrel.live.scheduler import JobSpec, ReportScheduler, parse_hhmm
from kestrel.live.state import CycleRecord, StateStore
from tests.unit.live.live_rig import RecordingNotifier

MON = datetime(2024, 3, 4, tzinfo=UTC)  # 07:00 in Bangkok
H = timedelta(hours=1)


# --------------------------------------------------------------------------- scheduler


def test_parse_hhmm() -> None:
    assert parse_hhmm("08:00") == (8, 0)
    assert parse_hhmm(" 23:59 ") == (23, 59)
    for bad in ("8", "24:00", "07:60", "-1:00"):
        with pytest.raises(ValueError, match="HH:MM"):
            parse_hhmm(bad)


def test_simulated_jobs_fire_at_the_first_check_after_their_local_time() -> None:
    fired: list[tuple[str, datetime]] = []
    bound: list[int] = []
    sched = ReportScheduler(
        SimClock(MON),
        daily_time="08:00",
        weekly_day="mon",
        display_tz="Asia/Bangkok",
        daily=lambda now: fired.append(("daily", now)),
        weekly=lambda now: fired.append(("weekly", now)),
        context=lambda: bound.append(1),
    )
    sched.start()  # skipped under SimClock: no thread, no APScheduler
    assert sched.simulated and sched.job_ids() == [] and sched.next_run_times() == {}
    assert sched.specs == [
        JobSpec("daily_report", None, 8, 0),
        JobSpec("weekly_report", "mon", 8, 0),
    ]
    assert sched.run_due(MON + timedelta(minutes=59)) == []  # 07:59 local
    assert sched.run_due(MON + H) == ["daily_report", "weekly_report"]  # 08:00 local
    assert sched.run_due(MON + 2 * H) == []  # once per local day
    assert sched.run_due(MON + timedelta(days=1, hours=1)) == ["daily_report"]  # Tuesday
    assert sched.run_due(MON + timedelta(days=7, hours=3)) == ["daily_report", "weekly_report"]
    assert [f[0] for f in fired] == ["daily", "weekly", "daily", "daily", "weekly"]
    assert fired[0][1] == MON + H
    assert len(bound) == 5 and [f[0] for f in sched.fired] == [
        "daily_report",
        "weekly_report",
        "daily_report",
        "daily_report",
        "weekly_report",
    ]


def test_a_failing_report_job_is_logged_and_never_raises() -> None:
    def broken(now: datetime) -> None:
        raise RuntimeError("renderer broke")

    sched = ReportScheduler(SimClock(MON), daily=broken)
    assert sched.run_due(MON + H) == ["daily_report"]
    assert sched.fired == []  # it did not complete
    sched.clock.sleep_until(MON + 2 * H)  # type: ignore[attr-defined]
    assert sched.run_due() == []  # not retried the same day


def test_on_the_wall_clock_apscheduler_holds_exactly_the_two_report_jobs() -> None:
    sched = ReportScheduler(
        RealClock(),
        daily_time="08:00",
        weekly_day="mon",
        display_tz="Asia/Bangkok",
        daily=lambda _n: None,
        weekly=lambda _n: None,
    )
    assert sched.job_ids() == [] and sched.next_run_times() == {}
    sched.start()
    try:
        assert not sched.simulated
        assert sched.job_ids() == ["daily_report", "weekly_report"]
        times = sched.next_run_times()
        daily, weekly = times["daily_report"], times["weekly_report"]
        assert daily is not None and (daily.hour, daily.minute) == (1, 0)  # 08:00 Bangkok
        assert weekly is not None and weekly.weekday() == 0 and weekly.hour == 1
        assert sched.run_due() == []  # APScheduler fires them on the wall clock
    finally:
        sched.shutdown()
    assert sched.job_ids() == []
    sched.shutdown()  # twice is fine


def test_no_jobs_means_no_scheduler() -> None:
    sched = ReportScheduler(RealClock())
    sched.start()
    assert sched.job_ids() == [] and sched.specs == []


# --------------------------------------------------------------------------- reports


@pytest.fixture
def store(tmp_path: Path) -> Iterator[StateStore]:
    s = StateStore.open(tmp_path / "kestrel.db")
    s.start_run("r", "sma_cross", "crypto", {}, MON - timedelta(days=8))
    for day, eq in enumerate((1000, 1100, 1200, 1150, 1050, 1000, 980, 990, 1020)):
        bar = MON - timedelta(days=8) + timedelta(days=day)
        s.persist(
            CycleRecord(
                run_id="r",
                bar_ts=bar,
                cycle_ts=bar + H,
                status="ok",
                positions=[
                    {
                        "symbol": "SYN1/USDT",
                        "qty": Decimal("2.5"),
                        "avg_cost": 10,
                        "market_value": 30,
                    }
                ],
                equity=Decimal(eq),
                cash=Decimal(eq - 30),
            )
        )
    yield s
    s.close()


def test_daily_report_has_every_section_the_spec_lists(store: StateStore) -> None:
    now = MON + H
    store.persist(
        CycleRecord(
            run_id="r",
            bar_ts=MON,
            cycle_ts=now,
            status="ok",
            positions=[
                {"symbol": "SYN1/USDT", "qty": Decimal("2.5"), "avg_cost": 10, "market_value": 30}
            ],
            equity=Decimal(1020),
            cash=Decimal(990),
            fills=[
                {
                    "symbol": "SYN1/USDT",
                    "side": "buy",
                    "qty": Decimal("2.5"),
                    "price": Decimal(12),
                    "ts": MON - timedelta(hours=2),
                },
                {
                    "symbol": "SYN2/USDT",
                    "side": "sell",
                    "qty": Decimal(1),
                    "price": Decimal(3),
                    "ts": MON - timedelta(days=2),  # older than 24 h
                },
            ],
            events=[
                {"type": "reconcile_drift", "ts": (MON - timedelta(hours=3)).isoformat()},
                {"type": "stale_data", "ts": (MON - timedelta(days=3)).isoformat()},
                {"type": "cycle_note", "ts": MON.isoformat()},  # not a warning type
            ],
        )
    )
    text = daily_report_text(store, "r", now, "Asia/Bangkok")
    lines = text.splitlines()
    assert lines[0] == "run r"
    assert lines[1] == "equity 1,020.00  cash 990.00"
    assert lines[2] == "day pnl +30.00  week pnl -80.00"  # 990 a day ago, 1100 a week ago
    assert lines[3] == "drawdown from peak -15.00%"  # 1020 / 1200 - 1
    assert lines[4] == "halted: no"
    assert lines[5:7] == ["open positions: 1", "  SYN1/USDT 2.5 (value 30.00)"]
    assert lines[7:9] == ["trades in the last 24 h: 1", "  buy 2.5 SYN1/USDT @ 12.0000"]
    # 2024-03-03 21:00 UTC is 2024-03-04 04:00 in Bangkok.
    assert lines[9:] == ["warnings: 1", "  reconcile_drift at 2024-03-04 04:00"]
    assert "reconcile_drift" in WARNING_EVENTS and "cycle_note" not in WARNING_EVENTS


def test_daily_report_without_warnings_and_while_halted(store: StateStore) -> None:
    store.try_halt("phone stop", MON)
    text = daily_report_text(store, "r", MON + H, "UTC")
    assert "halted: phone stop" in text
    assert text.endswith("warnings: none")


def test_send_daily_report_sends_one_alert_named_by_the_local_date(store: StateStore) -> None:
    notifier = RecordingNotifier()
    # 20:00 UTC on Sunday is already Monday in Bangkok.
    now = MON - timedelta(hours=4)
    text = send_daily_report(store, notifier, "r", now, "Asia/Bangkok")
    (alert,) = notifier.alerts
    assert alert.type == "daily_report" and alert.title == "kestrel daily report 2024-03-04"
    assert alert.body == text


def test_weekly_report_renders_records_and_attaches(store: StateStore, tmp_path: Path) -> None:
    calls: list[tuple[Any, ...]] = []

    def renderer(*args: Any) -> Path:
        calls.append(args)
        out = Path(args[2])
        out.write_text("<html>report</html>", encoding="utf-8")
        return out

    notifier = RecordingNotifier()
    now = MON + H
    path = send_weekly_report(
        store,
        notifier,
        "r",
        now,
        out_dir=tmp_path / "live",
        display_tz="Asia/Bangkok",
        renderer=renderer,
    )
    assert path == tmp_path / "live" / "r-20240304.html" and path.is_file()
    assert calls == [(store, "r", path, "Asia/Bangkok")]
    assert store.latest_report() == path
    (alert,) = notifier.alerts
    assert alert.type == "weekly_report" and alert.attachment == path
    assert alert.title == "kestrel weekly report 2024-03-04"
    assert path.name in alert.body


def test_the_default_renderer_is_the_reporting_layers() -> None:
    from kestrel.reporting.html import render_live_report

    assert default_renderer() is render_live_report
