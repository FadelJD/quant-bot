"""Report scheduling: APScheduler for the daily and weekly report jobs only (D17).

The bar cycle is not scheduled here. :meth:`kestrel.live.runner.LiveRunner.run_forever` is the
one code path for cycles: it computes the next bar close from the market calendar and sleeps
through the :class:`~kestrel.clock.Clock`, so the same loop runs on the wall clock and, in
rehearsals and checks, on ``SimClock``.

:class:`ReportScheduler` is a thin wrapper over an APScheduler ``BackgroundScheduler`` with two
cron jobs in ``display_tz``: the daily report at ``live.daily_report_time`` and the weekly report
on ``live.weekly_report_day`` at the same time. Under ``SimClock`` it is skipped (no thread, no
APScheduler); :meth:`ReportScheduler.run_due` then fires due jobs at simulated times when the
loop calls it after a cycle. Jobs run on APScheduler's thread, so each job binds its own log
context (contextvars do not cross threads) and opens its own state store connection.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any, Literal
from zoneinfo import ZoneInfo

from kestrel.clock import Clock, SimClock, ensure_utc
from kestrel.logsetup import get_logger

log = get_logger(__name__)

Weekday = Literal["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
WEEKDAYS: tuple[Weekday, ...] = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")

ReportJob = Callable[[datetime], object]
"""A report job: called with the current time."""


def parse_hhmm(text: str) -> tuple[int, int]:
    """``"08:00"`` -> ``(8, 0)``.

    Raises:
        ValueError: Not a valid ``HH:MM`` time.
    """
    hh, sep, mm = text.strip().partition(":")
    if not sep:
        raise ValueError(f"report time {text!r} is not HH:MM")
    h, m = int(hh), int(mm)
    if not (0 <= h < 24 and 0 <= m < 60):
        raise ValueError(f"report time {text!r} is not HH:MM")
    return h, m


@dataclass(frozen=True)
class JobSpec:
    """One scheduled report job."""

    id: str
    weekday: Weekday | None
    """None for every day."""
    hour: int
    minute: int


class ReportScheduler:
    """Daily and weekly report jobs on APScheduler's background thread; skipped under SimClock."""

    def __init__(
        self,
        clock: Clock,
        *,
        daily_time: str = "08:00",
        weekly_day: Weekday = "mon",
        display_tz: str = "Asia/Bangkok",
        daily: ReportJob | None = None,
        weekly: ReportJob | None = None,
        context: Callable[[], None] | None = None,
    ) -> None:
        """Configure the jobs (nothing starts until :meth:`start`).

        Args:
            clock: Time source; a ``SimClock`` skips APScheduler.
            daily_time: ``HH:MM`` local time of both jobs.
            weekly_day: Weekday of the weekly job.
            display_tz: Zone the times are in.
            daily: The daily job, or None for none.
            weekly: The weekly job, or None for none.
            context: Called on the job thread before each job (binds the log context).
        """
        self.clock = clock
        self.tz = ZoneInfo(display_tz)
        self.display_tz = display_tz
        hour, minute = parse_hhmm(daily_time)
        self.specs: list[JobSpec] = []
        self._jobs: dict[str, ReportJob] = {}
        if daily is not None:
            self.specs.append(JobSpec("daily_report", None, hour, minute))
            self._jobs["daily_report"] = daily
        if weekly is not None:
            self.specs.append(JobSpec("weekly_report", weekly_day, hour, minute))
            self._jobs["weekly_report"] = weekly
        self._context = context
        self.simulated = isinstance(clock, SimClock)
        self._scheduler: Any | None = None
        self._last_fired: dict[str, date] = {}
        self.fired: list[tuple[str, datetime]] = []

    # ------------------------------------------------------------------ running a job

    def _run(self, job_id: str, now: datetime | None = None) -> None:
        when = ensure_utc(now) if now is not None else self.clock.now()
        if self._context is not None:
            self._context()
        try:
            self._jobs[job_id](when)
            self.fired.append((job_id, when))
        except Exception as exc:  # noqa: BLE001 - a failed report never stops trading
            log.error("report_job_failed", job=job_id, error=f"{type(exc).__name__}: {exc}")

    # ------------------------------------------------------------------ wall clock

    def start(self) -> None:
        """Start APScheduler's background thread, unless the clock is simulated or no job is set."""
        if self.simulated or not self.specs:
            log.info("report_scheduler_skipped", simulated=self.simulated, jobs=len(self.specs))
            return
        from apscheduler.schedulers.background import BackgroundScheduler
        from apscheduler.triggers.cron import CronTrigger

        sched = BackgroundScheduler(timezone="UTC")
        for spec in self.specs:
            trigger = CronTrigger(
                day_of_week=spec.weekday if spec.weekday is not None else "*",
                hour=spec.hour,
                minute=spec.minute,
                timezone=self.display_tz,
            )
            sched.add_job(
                self._run,
                trigger,
                args=[spec.id],
                id=spec.id,
                replace_existing=True,
                coalesce=True,
                misfire_grace_time=3600,
                max_instances=1,
            )
        sched.start()
        self._scheduler = sched
        log.info("report_scheduler_started", jobs=[s.id for s in self.specs])

    def job_ids(self) -> list[str]:
        """Ids of the jobs APScheduler holds (empty when skipped or not started)."""
        if self._scheduler is None:
            return []
        return sorted(str(job.id) for job in self._scheduler.get_jobs())

    def next_run_times(self) -> dict[str, datetime | None]:
        """Next fire time per APScheduler job (UTC), for checks and ``state show``."""
        if self._scheduler is None:
            return {}
        out: dict[str, datetime | None] = {}
        for job in self._scheduler.get_jobs():
            nxt = getattr(job, "next_run_time", None)
            out[str(job.id)] = ensure_utc(nxt) if isinstance(nxt, datetime) else None
        return out

    def shutdown(self) -> None:
        """Stop APScheduler without waiting for a running job."""
        if self._scheduler is not None:
            self._scheduler.shutdown(wait=False)
            self._scheduler = None

    # ------------------------------------------------------------------ simulated clock

    def _due(self, spec: JobSpec, local: datetime) -> bool:
        if (local.hour, local.minute) < (spec.hour, spec.minute):
            return False
        if spec.weekday is not None and WEEKDAYS[local.weekday()] != spec.weekday:
            return False
        return self._last_fired.get(spec.id) != local.date()

    def run_due(self, now: datetime | None = None) -> list[str]:
        """Under ``SimClock``: fire each job that is due at ``now`` and has not fired that day.

        The loop calls this after every cycle; a job fires at the first cycle at or after its
        local time. Does nothing on the wall clock (APScheduler fires the jobs there).

        Returns:
            Ids of the jobs fired.
        """
        if not self.simulated:
            return []
        t = ensure_utc(now) if now is not None else self.clock.now()
        local = t.astimezone(self.tz)
        fired = []
        for spec in self.specs:
            if self._due(spec, local):
                self._last_fired[spec.id] = local.date()
                self._run(spec.id, t)
                fired.append(spec.id)
        return fired
