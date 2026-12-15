"""Health check for a supervised paper loop: is ``kestrel run`` still completing cycles? (I6).

Exit 0 when healthy, 1 when not, with one line on stdout saying why. Paper and sandbox only: this
reads two local files and never contacts a broker.

The run config (``--config``, else ``$KESTREL_CONFIG``, else ``configs/paper_crypto.yaml``, relative
to the working directory) gives the heartbeat file (``live.heartbeat_path`` or
``<state_dir>/heartbeat.json``), the market calendar and the limit. The loop is healthy while the
next ``live.dead_man_bars`` bar closes after its reference time, plus ``live.cycle_offset_s`` and
``live.order_timeout_s`` for the cycle itself, have not all passed: the in-process dead-man alert's
limit, counted on the market calendar so that nights, weekends and holidays of an equities run do
not count as silence.

The reference time is the newer of the last completed cycle (``cycle_ts`` in the heartbeat) and
the start of the live process holding the instance lock (``<state_dir>/kestrel.lock``), so a loop
that has just started and is waiting for its first bar is healthy until the limit has passed. No
heartbeat and no live lock holder is unhealthy.

Used by the Docker ``HEALTHCHECK`` (copied into the image as ``/opt/kestrel/healthcheck.py``) and
usable from a systemd timer or Task Scheduler. The same command in PowerShell and bash, from the
project folder:

    uv run python deploy/healthcheck.py --config configs/paper_crypto.yaml
    uv run python deploy/healthcheck.py --max-age-s 10800      # a fixed limit instead

Standard library plus kestrel. Owner: plan 04b.
"""

from __future__ import annotations

import argparse
import os
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

DEFAULT_CONFIG = "configs/paper_crypto.yaml"
LOCK_NAME = "kestrel.lock"


def reference_time(heartbeat: Path, lock: Path) -> tuple[datetime | None, str]:
    """The newer of the last completed cycle and the live lock holder's start.

    Args:
        heartbeat: The heartbeat file the loop rewrites after every cycle.
        lock: The instance lock file the loop holds while it runs.

    Returns:
        The reference time (None when there is neither) and what it is, for the message.
    """
    from kestrel.live.heartbeat import read_heartbeat
    from kestrel.live.lock import InstanceLock, pid_alive

    candidates: list[tuple[datetime, str]] = []
    doc = read_heartbeat(heartbeat)
    if doc and doc.get("cycle_ts"):
        try:
            cycle = datetime.fromisoformat(str(doc["cycle_ts"]))
        except ValueError:
            cycle = None
        if cycle is not None and cycle.tzinfo is not None:
            candidates.append((cycle.astimezone(UTC), f"last cycle ({doc.get('status', '?')})"))
    holder = InstanceLock(lock).holder()
    if holder:
        pid = int(holder.get("pid") or 0)
        started = holder.get("started")
        if isinstance(started, int | float) and started > 0 and pid_alive(pid, float(started)):
            candidates.append((datetime.fromtimestamp(started, tz=UTC), f"loop start (pid {pid})"))
    if not candidates:
        return None, "no heartbeat and no live lock holder"
    return max(candidates)


def deadline(config: Path, ref: datetime) -> datetime:
    """When the loop counts as silent: ``dead_man_bars`` bar closes after ``ref``, plus slack.

    Args:
        config: The run config the loop was started with.
        ref: The reference time from :func:`reference_time`.

    Returns:
        The time after which the loop is unhealthy.
    """
    from kestrel.config import load_run_config
    from kestrel.data.calendar import calendar_for

    cfg = load_run_config(config)
    calendar = calendar_for(cfg.market)
    t = ref
    for _ in range(max(cfg.live.dead_man_bars, 1)):
        t = calendar.next_bar_close(t, cfg.timeframe)
    return t + timedelta(seconds=cfg.live.cycle_offset_s + cfg.live.order_timeout_s)


def check(config: Path, max_age_s: float | None, now: datetime) -> tuple[bool, str]:
    """Decide health.

    Args:
        config: The run config (for the state folder, heartbeat path, calendar and limits).
        max_age_s: A fixed limit in seconds instead of the calendar rule, or None.
        now: The current time (timezone-aware).

    Returns:
        ``(healthy, one-line reason)``.
    """
    from kestrel.config import load_run_config

    live = load_run_config(config).live
    ref, what = reference_time(live.heartbeat_file, Path(live.state_dir) / LOCK_NAME)
    if ref is None:
        return False, f"unhealthy: {what} in {live.state_dir}"
    fixed = max_age_s is not None
    limit = ref + timedelta(seconds=max_age_s or 0) if fixed else deadline(config, ref)
    age = (now - ref).total_seconds()
    if now > limit:
        return False, f"unhealthy: {what} at {ref.isoformat()}, {age:.0f} s ago, past {limit}"
    return True, f"healthy: {what} at {ref.isoformat()}, {age:.0f} s ago, limit {limit}"


def main(argv: list[str] | None = None) -> int:
    """Command-line entry point.

    Args:
        argv: Arguments (default: ``sys.argv[1:]``).

    Returns:
        0 when healthy, 1 when not (or when the config cannot be read).
    """
    parser = argparse.ArgumentParser(description="kestrel paper loop health check")
    parser.add_argument(
        "--config",
        type=Path,
        default=Path(os.environ.get("KESTREL_CONFIG") or DEFAULT_CONFIG),
        help="run config the loop was started with (default: $KESTREL_CONFIG or %(default)s)",
    )
    parser.add_argument(
        "--max-age-s",
        type=float,
        default=None,
        help="fixed limit in seconds instead of live.dead_man_bars bars on the market calendar",
    )
    args = parser.parse_args(argv)
    from kestrel.errors import KestrelError

    try:
        healthy, reason = check(args.config, args.max_age_s, datetime.now(tz=UTC))
    except (KestrelError, OSError, ValueError) as exc:
        healthy, reason = False, f"unhealthy: cannot check ({type(exc).__name__}: {exc})"
    print(reason)
    return 0 if healthy else 1


if __name__ == "__main__":
    sys.exit(main())
