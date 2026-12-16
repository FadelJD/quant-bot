"""Daily and weekly reports of the paper loop (spec section 13, plan 03b item 12).

- **Daily**, at ``live.daily_report_time`` in ``display_tz``: equity, day and week PnL, drawdown
  from peak, open positions, trades in the last 24 h and warnings, as one ``daily_report`` alert.
- **Weekly**, on ``live.weekly_report_day`` at the same time: the HTML report of the running
  strategy, regenerated through 03c's ``render_live_report(store, run_id, out_path,
  display_tz)`` (imported when the job runs, so the loop never depends on the report stack), then
  recorded in the store (``/report`` serves it) and sent as a ``weekly_report`` alert with the
  file attached.

A report that fails is logged and reported as an ``info`` alert; it never stops trading.
"""

from __future__ import annotations

import importlib
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from kestrel.clock import ensure_utc
from kestrel.live.state import StateStore
from kestrel.logsetup import get_logger
from kestrel.notify.base import Alert, Notifier

log = get_logger(__name__)

LiveReportRenderer = Callable[[Any, str, Path, str], Path]
"""``render_live_report(store, run_id, out_path, display_tz) -> Path`` (frozen, owned by 03c)."""

WARNING_EVENTS: tuple[str, ...] = (
    "reconcile_drift",
    "stale_data",
    "adapter_error",
    "data_error",
    "order_failed",
    "order_timeout",
    "parity_drift",
    "missed_bars",
    "halt",
    "flatten",
    "dead_man",
)
"""Event types listed under "warnings" in the daily report."""


def default_renderer() -> LiveReportRenderer:
    """03c's ``kestrel.reporting.html.render_live_report``, imported when needed."""
    module = importlib.import_module("kestrel.reporting.html")
    renderer: LiveReportRenderer = module.render_live_report
    return renderer


def daily_report_text(store: StateStore, run_id: str, now: datetime, display_tz: str) -> str:
    """Equity, day and week PnL, drawdown, positions, trades in the last 24 h, warnings."""
    tz = ZoneInfo(display_tz)
    eq = store.equity_summary()
    pos = store.positions()
    since = ensure_utc(now) - timedelta(hours=24)
    trades = store.trades_since(since)
    warnings = [
        e
        for e in store.recent_events(200, WARNING_EVENTS, run_id=run_id)
        if e.get("ts") and str(e["ts"]) >= since.isoformat()
    ]
    halt = store.get_halt()
    lines = [
        f"run {run_id}",
        f"equity {eq.get('equity', 0.0):,.2f}  cash {eq.get('cash', 0.0):,.2f}",
        f"day pnl {eq.get('day_pnl', 0.0):+,.2f}  week pnl {eq.get('week_pnl', 0.0):+,.2f}",
        f"drawdown from peak {eq.get('drawdown', 0.0):.2%}",
        f"halted: {halt['reason']}" if halt["halted"] else "halted: no",
        f"open positions: {len(pos)}",
        *[f"  {p['symbol']} {p['qty']:.6g} (value {p['market_value']:,.2f})" for p in pos[:10]],
        f"trades in the last 24 h: {len(trades)}",
        *[f"  {t['side']} {t['qty']:.6g} {t['symbol']} @ {t['price']:,.4f}" for t in trades[:10]],
    ]
    if warnings:
        lines.append(f"warnings: {len(warnings)}")
        lines.extend(
            f"  {w['type']} at {datetime.fromisoformat(str(w['ts'])).astimezone(tz):%Y-%m-%d %H:%M}"
            for w in warnings[:8]
        )
    else:
        lines.append("warnings: none")
    return "\n".join(lines)


def send_daily_report(
    store: StateStore, notifier: Notifier, run_id: str, now: datetime, display_tz: str
) -> str:
    """Build and send the daily report; returns its text."""
    local = ensure_utc(now).astimezone(ZoneInfo(display_tz))
    text = daily_report_text(store, run_id, now, display_tz)
    notifier.send(Alert("daily_report", f"kestrel daily report {local:%Y-%m-%d}", text))
    log.info("daily_report_sent", lines=text.count("\n") + 1)
    return text


def send_weekly_report(
    store: StateStore,
    notifier: Notifier,
    run_id: str,
    now: datetime,
    *,
    out_dir: Path,
    display_tz: str,
    renderer: LiveReportRenderer | None = None,
) -> Path:
    """Regenerate the HTML report, record it and send it as an attachment.

    Args:
        store: A store connection owned by the calling thread.
        notifier: Where the alert goes.
        run_id: The running run.
        now: When (UTC); names the file.
        out_dir: Folder for ``<run_id>-<date>.html``.
        display_tz: Zone for the report's times.
        renderer: Replaces 03c's ``render_live_report`` (checks stub it).

    Returns:
        The report path.
    """
    render = renderer or default_renderer()
    local = ensure_utc(now).astimezone(ZoneInfo(display_tz))
    out_path = Path(out_dir) / f"{run_id}-{local:%Y%m%d}.html"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    path = Path(render(store, run_id, out_path, display_tz))
    store.record_report(run_id, now, path)
    notifier.send(
        Alert(
            "weekly_report",
            f"kestrel weekly report {local:%Y-%m-%d}",
            f"run {run_id}: HTML report attached ({path.name})",
            attachment=path,
        )
    )
    log.info("weekly_report_sent", path=str(path))
    return path
