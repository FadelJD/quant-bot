"""Self-contained HTML report: one file per run, offline, responsive, verdict first.

Sections, in the order of spec section 16: verdict banner (with reasons), headline metrics table,
equity curve with drawdown shading, monthly returns heatmap, performance by regime, trade list
(sortable), parameter sensitivity heatmap, walk-forward table, Monte Carlo drawdown distribution,
the robustness checks added by plan 03c (deflated Sharpe with its trial count and source, cost
stress, lookahead audit, bootstrap, memorisation), configuration dump, data manifest and run
provenance.

Rules the renderer keeps:

- **Verdict first, numbers provisional without one.** A backtest number without a validation
  verdict is not to be trusted (spec section 10): without a validation of *this* run the banner is
  grey ("not validated") and every headline number is marked provisional. A validation for
  another run or config is never attached (:func:`kestrel.reporting.export.match_validation`).
- **Offline.** Charts use the vendored plotly.js *basic* bundle (scatter, bar, pie; version
  :data:`PLOTLY_VERSION`, MIT licence beside it), inlined once. It is stored gzip-compressed and
  checked against :data:`PLOTLY_SHA256` before use. The two heatmaps are coloured HTML tables
  (text in every cell), so the basic bundle covers every chart. No CDN, web font or remote image.
- **Size.** Under :data:`REPORT_BUDGET_BYTES` (2 MB) for the spec workload; :func:`render_report`
  refuses to write a file of :data:`REPORT_LIMIT_BYTES` (5 000 000 bytes) or more. The trade list
  keeps the latest :data:`MAX_TRADE_ROWS` fills and the equity chart at most
  :data:`MAX_CHART_POINTS` points (each bucket's low and high kept), both with a note.
- **Deterministic (D24).** No wall-clock value: the "as of" line is the run's last bar and the
  validation's ``generated_at`` is not shown. Chart ids are fixed, floats are formatted with fixed
  rules, mappings are sorted, so two renders of the same inputs are byte-identical.
- **Display time zone.** Every timestamp is shown in ``display_tz`` with the zone abbreviation;
  stored values stay UTC.

Persistence and regeneration (D09): :func:`write_run_report` saves the result
(:meth:`BacktestResult.save`), ``validation.json``, ``data_manifest.json``, ``run.json`` and
``metrics.json`` into the run folder and renders ``report.html`` from those files;
:func:`load_and_render` (``kestrel report --run-id``) renders the same bytes again from disk.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import math
import re
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from importlib import resources
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import numpy as np
import pandas as pd
from jinja2 import Environment, PackageLoader, StrictUndefined

from kestrel.backtest.engine import BacktestResult
from kestrel.backtest.portfolio import normalise_curve, normalise_trades
from kestrel.config import TIMEFRAME_SECONDS, annualisation_factor
from kestrel.errors import ConfigError, KestrelError
from kestrel.logsetup import get_logger
from kestrel.reporting.export import (
    ValidationInput,
    as_validation_dict,
    dumps_stable,
    match_validation,
    write_metrics_json,
)
from kestrel.reporting.metrics import compute_metrics, match_round_trips

log = get_logger(__name__)

REPORT_LIMIT_BYTES = 5_000_000
"""Hard limit: :func:`render_report` raises :class:`ReportTooLargeError` at or above it."""

REPORT_BUDGET_BYTES = 2_000_000
"""Budget for the spec workload; a larger report logs a ``report_over_budget`` warning."""

MAX_TRADE_ROWS = 1_000
"""The trade list shows at most this many fills (the latest), with a note."""

MAX_CHART_POINTS = 3_000
"""The equity chart keeps at most about this many points (each bucket's low and high)."""

REPORT_FILE = "report.html"
METRICS_FILE = "metrics.json"
VALIDATION_FILE = "validation.json"
MANIFEST_FILE = "data_manifest.json"
RUN_JSON_FILE = "run.json"
DIAGNOSTICS_FILE = "diagnostics.json"
NARRATIVE_FILE = "narrative.json"

Headline = tuple[str, str, str]
"""A news headline for context: ``(title, source, url)`` (03e's ``NewsSource``)."""

PLOTLY_RESOURCE = "templates/vendor/plotly-basic.min.js.gz"
"""The vendored bundle, relative to the ``kestrel.reporting`` package."""
PLOTLY_PACKAGE = "plotly.js-basic-dist-min"
PLOTLY_VERSION = "4.1.1"
"""Same plotly.js version as the one inside the installed plotly Python package."""
# Public integrity hashes, not secrets; the pragmas keep detect-secrets quiet.
PLOTLY_NPM_INTEGRITY = (
    "sha512-1oNF8PeQx2hv/y7tqEVWKD3JGwn/MGEMQ8mL9HUwsaqG9FGy/"  # pragma: allowlist secret
    "OU5FHUHvzqbqxN4mnwZGI9abTiE775C4kkjMQ=="  # pragma: allowlist secret
)
"""npm registry integrity of the tarball the bundle was taken from."""
PLOTLY_SHA256 = (
    "99784e3abfb07b142a15e521a439e6d9addceadb3f79553fd24c72774f0649ba"  # pragma: allowlist secret
)
"""SHA-256 of the decompressed ``plotly-basic.min.js`` (1 191 749 bytes)."""

PLOTLY_CONFIG: dict[str, Any] = {
    "responsive": True,
    "displaylogo": False,
    "showLink": False,
    "showSendToCloud": False,
    "showEditInChartStudio": False,
    "modeBarButtonsToRemove": ["select2d", "lasso2d", "toImage"],
}
"""Plotly config for every chart: responsive, and no button that could reach a server."""

_FONT = "system-ui, -apple-system, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif"
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
_GREEN = (22, 163, 74)
_RED = (220, 38, 38)
_TRIALS_SOURCE = {
    "cli": "the --n-trials flag",
    "sweep": "the sweep grid size",
    "ledger": "the trial ledger",
    "default": "the default of 1 (no record of other variants)",
}
_VERDICT_TEXT = {
    "pass": "PASS",
    "caution": "CAUTION",
    "fail": "FAIL",
    "none": "NOT VALIDATED",
}

_env = Environment(
    loader=PackageLoader("kestrel.reporting", "templates"),
    autoescape=True,
    undefined=StrictUndefined,
    trim_blocks=True,
    lstrip_blocks=True,
    keep_trailing_newline=True,
)


class ReportTooLargeError(KestrelError):
    """The rendered report reached :data:`REPORT_LIMIT_BYTES`; nothing was written."""


# =========================================================================== formatting


def _float(value: object) -> float | None:
    """``value`` as a finite float, else ``None``."""
    if value is None or isinstance(value, bool | str):
        return None
    try:
        v = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def fmt_num(value: object, digits: int = 2, *, sign: bool = False) -> str:
    """A number with thousands separators and ``digits`` decimals; ``n/a`` when missing.

    Example: ``fmt_num(-1234.5)`` is ``"-1,234.50"``; ``fmt_num(-0.0001)`` is ``"0.00"``.
    """
    v = _float(value)
    if v is None:
        return "n/a"
    text = f"{v:,.{digits}f}"
    if text.startswith("-") and float(text[1:].replace(",", "")) == 0:
        text = text[1:]
    if sign and v > 0 and float(text.replace(",", "")) != 0:
        text = "+" + text
    return text


def fmt_pct(value: object, digits: int = 2, *, sign: bool = False) -> str:
    """A fraction as a percentage: ``fmt_pct(0.1234)`` is ``"12.34%"``; ``n/a`` when missing."""
    v = _float(value)
    return "n/a" if v is None else fmt_num(v * 100.0, digits, sign=sign) + "%"


def fmt_int(value: object) -> str:
    """An integer with thousands separators; ``n/a`` when missing."""
    v = _float(value)
    return "n/a" if v is None else f"{round(v):,}"


def _zone(display_tz: str) -> ZoneInfo:
    try:
        return ZoneInfo(display_tz)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ConfigError(f"display_tz {display_tz!r} is not a known time zone") from exc


def _mapping(value: object) -> Mapping[str, Any]:
    """``value`` when it is a mapping, else an empty one (tolerates partial documents)."""
    return value if isinstance(value, Mapping) else {}


def _utc_ts(value: object) -> pd.Timestamp | None:
    """A UTC timestamp from a string, datetime or Timestamp; naive values are taken as UTC."""
    if not isinstance(value, datetime | str):
        return None
    try:
        ts: object = pd.Timestamp(value)
    except (TypeError, ValueError):
        return None
    if not isinstance(ts, pd.Timestamp):  # NaT
        return None
    out: pd.Timestamp = ts.tz_localize("UTC") if ts.tzinfo is None else ts.tz_convert("UTC")
    return out


def fmt_ts(value: object, tz: ZoneInfo) -> str:
    """A timestamp in the display zone with its abbreviation, e.g. ``2024-01-01 07:00 +07``."""
    ts = _utc_ts(value)
    if ts is None:
        return "n/a" if value is None else str(value)
    return ts.tz_convert(tz).strftime("%Y-%m-%d %H:%M %Z")


def _ts_column(values: pd.Series, tz: ZoneInfo, fmt: str) -> list[str]:
    """Vectorised :func:`fmt_ts` for a column; missing values become ``n/a``."""
    stamps = pd.to_datetime(values, utc=True, errors="coerce")
    text = stamps.dt.tz_convert(tz).dt.strftime(fmt)
    return [str(t) if isinstance(t, str) else "n/a" for t in text.tolist()]


def _heat(value: float | None, scale: float) -> str:
    """Background colour for a heatmap cell: green above zero, red below, white at zero."""
    if value is None or not scale > 0:
        return "#f3f4f6"
    t = min(1.0, abs(value) / scale)
    alpha = 0.65 * t
    base = _GREEN if value >= 0 else _RED
    r, g, b = (round(255 * (1 - alpha) + c * alpha) for c in base)
    return f"#{r:02x}{g:02x}{b:02x}"


def _round_sig(value: object, digits: int) -> float | None:
    v = _float(value)
    return None if v is None else float(f"{v:.{digits}g}")


def _script_json(obj: object) -> str:
    """JSON safe to place inside a ``<script>`` element (no ``<``, ``>`` or ``&``)."""
    text = json.dumps(obj, separators=(",", ":"), ensure_ascii=True, allow_nan=False)
    return text.replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")


# =========================================================================== vendored plotly


@lru_cache(maxsize=1)
def plotly_js() -> str:
    """The vendored plotly.js basic bundle as text, checked against :data:`PLOTLY_SHA256`.

    Raises:
        KestrelError: If the bundle is missing or its hash does not match (a corrupted or
            replaced file must never be inlined into a report).
    """
    ref = resources.files("kestrel.reporting").joinpath(PLOTLY_RESOURCE)
    try:
        raw = gzip.decompress(ref.read_bytes())
    except (OSError, EOFError) as exc:
        raise KestrelError(f"vendored plotly.js bundle unreadable ({PLOTLY_RESOURCE})") from exc
    digest = hashlib.sha256(raw).hexdigest()
    if digest != PLOTLY_SHA256:
        raise KestrelError(
            f"vendored plotly.js bundle hash {digest[:12]} does not match {PLOTLY_SHA256[:12]}"
        )
    text = raw.decode("utf-8").replace("\r\n", "\n")
    return text.replace("</script", "<\\/script").replace("</SCRIPT", "<\\/SCRIPT")


# =========================================================================== figures


def _decimate(values: np.ndarray, limit: int) -> np.ndarray:
    """Indices to plot: all when short, else each bucket's argmin and argmax plus both ends."""
    n = len(values)
    if n <= limit:
        return np.arange(n)
    size = math.ceil(n / max(1, limit // 2))
    keep = {0, n - 1}
    for start in range(0, n, size):
        chunk = values[start : start + size]
        keep.add(start + int(np.argmin(chunk)))
        keep.add(start + int(np.argmax(chunk)))
    return np.array(sorted(keep), dtype=np.int64)


def _equity_figure(curve: pd.DataFrame, tz: ZoneInfo, tz_name: str) -> dict[str, Any] | None:
    """Equity with its running peak (the gap is shaded) over a drawdown panel.

    Only the x labels and the equity values are shipped (``series``); the page derives the running
    peak and the drawdown ``equity / peak - 1`` from them, which keeps the file small.
    """
    if curve.empty or "equity" not in curve.columns:
        return None
    equity = curve["equity"].to_numpy(dtype=float)
    finite = np.isfinite(equity)
    if finite.sum() < 2:
        return None
    index = pd.DatetimeIndex(pd.to_datetime(curve.index, utc=True))[finite]
    equity = equity[finite]
    keep = _decimate(equity, MAX_CHART_POINTS)
    x = [str(t) for t in index[keep].tz_convert(tz).strftime("%Y-%m-%d %H:%M")]
    data = [
        {
            "type": "scatter",
            "mode": "lines",
            "name": "running peak",
            "line": {"color": "#6b7280", "width": 1, "dash": "dot"},
            "hoverinfo": "skip",
        },
        {
            "type": "scatter",
            "mode": "lines",
            "name": "equity",
            "line": {"color": "#1d4ed8", "width": 1.5},
            "fill": "tonexty",
            "fillcolor": "rgba(185, 28, 28, 0.18)",
            "hovertemplate": "%{x}<br>%{y:,.2f}<extra>equity</extra>",
        },
        {
            "type": "scatter",
            "mode": "lines",
            "name": "drawdown",
            "xaxis": "x",
            "yaxis": "y2",
            "line": {"color": "#b91c1c", "width": 1},
            "fill": "tozeroy",
            "fillcolor": "rgba(185, 28, 28, 0.25)",
            "hovertemplate": "%{x}<br>%{y:.2%}<extra>drawdown</extra>",
        },
    ]
    layout = {
        "height": 420,
        "margin": {"l": 64, "r": 12, "t": 8, "b": 40},
        "showlegend": False,
        "hovermode": "closest",
        "font": {"family": _FONT, "size": 12, "color": "#111827"},
        "paper_bgcolor": "#ffffff",
        "plot_bgcolor": "#ffffff",
        "xaxis": {
            "type": "date",
            "anchor": "y2",
            "showgrid": False,
            "title": {"text": f"time ({tz_name})"},
        },
        "yaxis": {
            "domain": [0.36, 1.0],
            "title": {"text": "equity"},
            "tickformat": ",.0f",
            "gridcolor": "#e5e7eb",
            "zeroline": False,
        },
        "yaxis2": {
            "domain": [0.0, 0.28],
            "title": {"text": "drawdown"},
            "tickformat": ".0%",
            "gridcolor": "#e5e7eb",
            "rangemode": "tozero",
        },
    }
    note = ""
    if len(keep) < len(equity):
        note = (
            f"Chart shows {fmt_int(len(keep))} of {fmt_int(len(equity))} bars "
            "(the low and the high of each bucket are kept)."
        )
    series = {"x": x, "equity": [_round_sig(v, 9) for v in equity[keep]]}
    return {
        "id": "kestrel-chart-equity",
        "series": series,
        "data": data,
        "layout": layout,
        "note": note,
    }


def _mc_figure(
    mc: Mapping[str, Any], backtest_mdd: float | None, limit: float | None
) -> dict[str, Any] | None:
    """Horizontal bars: the run's max drawdown against the Monte Carlo median and 5th percentile."""
    bars = [
        ("this run", backtest_mdd, "#1d4ed8"),
        ("MC median", _float(mc.get("median_max_drawdown")), "#6b7280"),
        ("MC 5th percentile", _float(mc.get("p05_max_drawdown")), "#b91c1c"),
    ]
    shown = [(label, v, colour) for label, v, colour in bars if v is not None]
    if len(shown) < 2:
        return None
    lowest = min([v for _, v, _ in shown] + ([-abs(limit)] if limit else []))
    layout: dict[str, Any] = {
        "height": 240,
        "margin": {"l": 12, "r": 16, "t": 28, "b": 36},
        "showlegend": False,
        "font": {"family": _FONT, "size": 12, "color": "#111827"},
        "paper_bgcolor": "#ffffff",
        "plot_bgcolor": "#ffffff",
        "xaxis": {
            "tickformat": ".0%",
            "range": [_round_sig(lowest * 1.15 - 0.01, 6), 0],
            "gridcolor": "#e5e7eb",
            "title": {"text": "maximum drawdown"},
        },
        "yaxis": {"autorange": "reversed", "automargin": True},
    }
    if limit:
        x = _round_sig(-abs(limit), 6)
        layout["shapes"] = [
            {
                "type": "line",
                "x0": x,
                "x1": x,
                "y0": 0,
                "y1": 1,
                "yref": "paper",
                "line": {"color": "#111827", "width": 1.5, "dash": "dash"},
            }
        ]
        layout["annotations"] = [
            {
                "x": x,
                "y": 1,
                "yref": "paper",
                "text": f"risk limit {fmt_pct(-abs(limit), 0)}",
                "showarrow": False,
                "xanchor": "left",
                "yanchor": "bottom",
                "font": {"size": 11},
            }
        ]
    data = [
        {
            "type": "bar",
            "orientation": "h",
            "y": [label for label, _, _ in shown],
            "x": [_round_sig(v, 6) for _, v, _ in shown],
            "text": [fmt_pct(v, 1) for _, v, _ in shown],
            "textposition": "auto",
            "marker": {"color": [colour for _, _, colour in shown]},
            "hovertemplate": "%{y}: %{x:.1%}<extra></extra>",
        }
    ]
    return {"id": "kestrel-chart-montecarlo", "data": data, "layout": layout, "note": ""}


# =========================================================================== sections


def _cell(text: str, key: object = None, cls: str = "", style: str = "") -> dict[str, str]:
    """A table cell: display text, sort key, CSS class and inline background colour."""
    return {"t": text, "k": "" if key is None else str(key), "c": cls, "s": style}


def _headline(
    metrics: Mapping[str, Any], validation: Mapping[str, Any] | None
) -> list[dict[str, str]]:
    """Rows of the headline metrics table: label, value, note."""
    m = metrics
    pf = m.get("profit_factor")
    pf_text = "n/a (no losing round trips)" if pf is None and m.get("n_round_trips") else ""
    rows = [
        ("Total return", fmt_pct(m.get("total_return")), ""),
        ("CAGR", fmt_pct(m.get("cagr")), ""),
        ("Sharpe (rf 0, annualised)", fmt_num(m.get("sharpe")), ""),
        ("Sortino", fmt_num(m.get("sortino")), ""),
        ("Volatility (annualised)", fmt_pct(m.get("volatility")), ""),
        (
            "Max drawdown",
            fmt_pct(m.get("max_drawdown")),
            f"longest {fmt_int(m.get('max_drawdown_duration_bars'))} bars under water",
        ),
        ("Calmar", fmt_num(m.get("calmar")), ""),
        ("Hit rate", fmt_pct(m.get("hit_rate"), 1), "per FIFO round trip"),
        ("Average win", fmt_num(m.get("avg_win")), "per round trip, net of fees"),
        ("Average loss", fmt_num(m.get("avg_loss")), "per round trip, net of fees"),
        ("Profit factor", pf_text or fmt_num(pf), ""),
        ("Fills", fmt_int(m.get("n_trades")), "orders filled, each side counted"),
        ("Round trips", fmt_int(m.get("n_round_trips")), "FIFO-matched buy and sell"),
        ("Average bars held", fmt_num(m.get("avg_bars_held"), 1), "per round trip"),
        ("Turnover (annual)", fmt_num(m.get("turnover_annual")) + "x", ""),
        ("Exposure", fmt_pct(m.get("exposure"), 1), "mean share of equity invested"),
        ("Fees paid", fmt_num(m.get("fees_paid")), ""),
        ("Slippage paid", fmt_num(m.get("slippage_paid")), ""),
        ("Fees as share of gross PnL", fmt_pct(m.get("fees_pct_of_gross_pnl"), 1), ""),
        ("Clamped shorts", fmt_int(m.get("clamped_shorts")), "negative targets set to 0"),
        ("Initial equity", fmt_num(m.get("initial_equity")), ""),
        ("Final equity", fmt_num(m.get("final_equity")), ""),
    ]
    halts = m.get("halts")
    if isinstance(halts, list):
        rows.append(("Risk halts recorded", fmt_int(len(halts)), "see the list below the table"))
    if validation is not None:
        ds = _mapping(validation.get("deflated_sharpe"))
        trials = _mapping(validation.get("trials"))
        n_trials = trials.get("n_trials", ds.get("n_trials"))
        source = _TRIALS_SOURCE.get(str(trials.get("source")))
        counted = f"counted from {source}" if source else "source of the count not reported"
        rows.append(
            (
                "Deflated Sharpe probability",
                fmt_num(ds.get("dsr"), 3),
                f"{fmt_int(n_trials)} trial(s), {counted}",
            )
        )
    return [{"label": a, "value": b, "note": c} for a, b, c in rows]


def _monthly(curve: pd.DataFrame, initial: float | None) -> dict[str, Any] | None:
    """Calendar-month returns (UTC months) as a coloured year x month table."""
    if curve.empty or "equity" not in curve.columns:
        return None
    eq = curve["equity"].astype(float).dropna()
    if len(eq) < 2:
        return None
    idx = pd.DatetimeIndex(pd.to_datetime(eq.index, utc=True))
    month_end = eq.groupby([idx.year, idx.month]).last()
    first = initial if initial and initial > 0 else float(eq.iloc[0])
    ends = month_end.to_numpy(dtype=float)
    bases = np.concatenate([[first], ends[:-1]])
    with np.errstate(divide="ignore", invalid="ignore"):
        rets = np.where(bases > 0, ends / bases - 1.0, np.nan)
    table: dict[int, dict[int, float]] = {}
    for (year, month), r in zip(month_end.index, rets, strict=True):
        if math.isfinite(float(r)):
            table.setdefault(int(year), {})[int(month)] = float(r)
    if not table:
        return None
    scale = max(abs(v) for row in table.values() for v in row.values())
    rows = []
    for year in sorted(table):
        cells = []
        for month in range(1, 13):
            v = table[year].get(month)
            cells.append(
                _cell("" if v is None else fmt_pct(v, 1), v, "", f"background:{_heat(v, scale)}")
                if v is not None
                else _cell("", None, "empty")
            )
        total = float(np.prod([1.0 + v for v in table[year].values()]) - 1.0)
        cells.append(_cell(fmt_pct(total, 1), total, "total", ""))
        rows.append({"year": str(year), "cells": cells})
    return {"months": list(_MONTHS), "rows": rows, "scale": fmt_pct(scale, 1)}


def _regime_label(key: str) -> tuple[str, str]:
    """``trend_regime_200=1`` -> ("Trend (200-bar SMA)", "close above SMA")."""
    name, _, value = key.partition("=")
    parts = name.split("_")
    if name.startswith("trend_regime_") and len(parts) == 3:
        trend = {"1": "close above SMA", "0": "close at or below SMA"}
        return f"Trend ({parts[2]}-bar SMA)", trend.get(value, value)
    if name.startswith("vol_regime_") and len(parts) == 4:
        vol = {"0": "low third", "1": "middle third", "2": "high third"}
        return f"Volatility ({parts[2]}-bar, ranked over {parts[3]})", vol.get(value, value)
    return name, value


def _regimes(metrics: Mapping[str, Any]) -> list[dict[str, str]]:
    by = metrics.get("by_regime")
    if not isinstance(by, Mapping):
        return []
    rows = []
    for key in sorted(by):
        stats = by[key] if isinstance(by[key], Mapping) else {}
        regime, state = _regime_label(str(key))
        rows.append(
            {
                "regime": regime,
                "state": state,
                "sharpe": fmt_num(stats.get("sharpe")),
                "total_return": fmt_pct(stats.get("total_return")),
                "bars": fmt_int(stats.get("n_bars")),
            }
        )
    return rows


_TRADE_COLUMNS: tuple[tuple[str, str, str], ...] = (
    ("ts_signal", "Signal", "time"),
    ("ts_fill", "Fill", "time"),
    ("symbol", "Symbol", "text"),
    ("side", "Side", "text"),
    ("reason", "Reason", "text"),
    ("qty", "Qty", "num"),
    ("price", "Price", "num"),
    ("fee", "Fee", "num"),
    ("slippage_cost", "Slippage", "num"),
    ("realised_pnl", "Realised PnL", "num"),
)
"""Trade list columns: text columns first, numbers last (the template right-aligns from the
sixth column on). Time columns sort by the log's own order, which is chronological."""


def _trades(trades: pd.DataFrame, tz: ZoneInfo) -> dict[str, Any]:
    """The latest :data:`MAX_TRADE_ROWS` fills as rows of display strings."""
    total = len(trades)
    shown = trades.iloc[-MAX_TRADE_ROWS:] if total > MAX_TRADE_ROWS else trades
    n = len(shown)
    text_cols: list[list[str]] = []
    for col, _, kind in _TRADE_COLUMNS:
        if col not in shown.columns:
            text_cols.append(["n/a"] * n)
        elif kind == "time":
            text_cols.append(_ts_column(shown[col], tz, "%Y-%m-%d %H:%M %Z"))
        elif kind == "num":
            digits = 6 if col == "qty" else 2
            text_cols.append([fmt_num(v, digits) for v in shown[col].tolist()])
        else:
            text_cols.append([str(v) for v in shown[col].tolist()])
    rows = [[column[i] for column in text_cols] for i in range(n)]
    note = ""
    if total > MAX_TRADE_ROWS:
        note = (
            f"Showing the latest {fmt_int(MAX_TRADE_ROWS)} of {fmt_int(total)} fills; the full "
            "log is trades.parquet in the run folder."
        )
    return {
        "columns": [{"label": label, "type": kind} for _, label, kind in _TRADE_COLUMNS],
        "rows": rows,
        "total": fmt_int(total),
        "note": note,
    }


def _sensitivity(validation: Mapping[str, Any]) -> dict[str, Any] | None:
    """Parameter sensitivity as a coloured grid (two axes) or a list (any other count)."""
    sens = validation.get("sensitivity")
    if not isinstance(sens, Mapping):
        return None
    axes = [str(a) for a in sens.get("axes") or []]
    points = [p for p in sens.get("points") or [] if isinstance(p, Mapping)]
    chosen = _mapping(validation.get("params"))
    values = [_float(p.get("sharpe")) for p in points]
    scale = max([abs(v) for v in values if v is not None] or [0.0])

    def params_of(p: Mapping[str, Any]) -> Mapping[str, Any]:
        raw = p.get("params")
        return raw if isinstance(raw, Mapping) else {}

    def is_chosen(p: Mapping[str, Any]) -> bool:
        pp = params_of(p)
        return bool(axes) and all(pp.get(a) == chosen.get(a) for a in axes)

    def cell(p: Mapping[str, Any] | None) -> dict[str, str]:
        if p is None:
            return _cell("", None, "empty")
        v = _float(p.get("sharpe"))
        cls = "chosen" if is_chosen(p) else ""
        if v is None:
            return _cell("invalid", None, f"invalid {cls}".strip())
        return _cell(fmt_num(v), v, cls, f"background:{_heat(v, scale)}")

    out: dict[str, Any] = {
        "axes": axes,
        "centre": fmt_num(sens.get("centre")),
        "min_neighbour": fmt_num(sens.get("min_neighbour")),
        "sharp_peak": bool(sens.get("sharp_peak")),
        "grid": None,
        "list": [],
    }
    if len(axes) == 2:

        def sort_key(v: object) -> tuple[int, float, str]:
            f = _float(v)
            return (0, f, "") if f is not None else (1, 0.0, str(v))

        xs = sorted({params_of(p).get(axes[0]) for p in points}, key=sort_key)
        ys = sorted({params_of(p).get(axes[1]) for p in points}, key=sort_key)
        lookup = {(params_of(p).get(axes[0]), params_of(p).get(axes[1])): p for p in points}
        out["grid"] = {
            "x_axis": axes[0],
            "y_axis": axes[1],
            "xs": [str(x) for x in xs],
            "rows": [{"y": str(y), "cells": [cell(lookup.get((x, y))) for x in xs]} for y in ys],
        }
    else:
        for p in points:
            pp = params_of(p)
            label = ", ".join(f"{k}={pp[k]}" for k in sorted(pp)) or "(defaults)"
            out["list"].append({"params": label, "sharpe": cell(p)})
    return out


def _walk_forward(validation: Mapping[str, Any], tz: ZoneInfo) -> dict[str, Any] | None:
    wf = validation.get("walk_forward")
    if not isinstance(wf, Mapping):
        return None
    windows = []
    for i, w in enumerate(wf.get("windows") or [], start=1):
        if not isinstance(w, Mapping):
            continue
        params = _mapping(w.get("params"))
        windows.append(
            {
                "n": str(i),
                "is_window": f"{fmt_ts(w.get('is_start'), tz)} to {fmt_ts(w.get('is_end'), tz)}",
                "oos_window": (
                    f"{fmt_ts(w.get('oos_start'), tz)} to {fmt_ts(w.get('oos_end'), tz)}"
                ),
                "is_sharpe": fmt_num(w.get("is_sharpe")),
                "oos_sharpe": fmt_num(w.get("oos_sharpe")),
                "oos_return": fmt_pct(w.get("oos_return")),
                "params": ", ".join(f"{k}={params[k]}" for k in sorted(params)),
            }
        )
    positive = wf.get("fraction_positive_oos", wf.get("fraction_positive"))
    return {
        "mode": str(wf.get("mode") or "n/a"),
        "windows": windows,
        "is_mean": fmt_num(wf.get("is_sharpe_mean")),
        "oos_mean": fmt_num(wf.get("oos_sharpe_mean")),
        "ratio": fmt_num(wf.get("oos_is_ratio")),
        "positive": fmt_pct(positive, 0),
    }


def _robustness(validation: Mapping[str, Any], tz: ZoneInfo) -> dict[str, Any]:
    """Deflated Sharpe and trials (I1), cost stress (I2), lookahead audit (I3), and the rest."""
    ds = _mapping(validation.get("deflated_sharpe"))
    trials = _mapping(validation.get("trials"))
    boot = _mapping(validation.get("bootstrap"))
    cost = validation.get("cost_stress")
    audit = validation.get("lookahead_audit")
    memo = _mapping(validation.get("memorisation"))
    checks = _mapping(validation.get("checks"))
    out: dict[str, Any] = {
        "dsr": fmt_num(ds.get("dsr"), 3),
        "psr": fmt_num(ds.get("psr_vs_zero"), 3),
        "sr_star": fmt_num(ds.get("sr_star"), 4),
        "n_trials": fmt_int(trials.get("n_trials", ds.get("n_trials"))),
        "trials_source": _TRIALS_SOURCE.get(
            str(trials.get("source")), "a source this validation file does not report"
        ),
        "sharpe_variance": fmt_num(trials.get("sharpe_variance"), 4)
        if trials.get("sharpe_variance") is not None
        else "n/a (fewer than 5 trials on record)",
        "boot_sharpe": fmt_num(boot.get("sharpe")),
        "boot_low": fmt_num(boot.get("ci_low")),
        "boot_high": fmt_num(boot.get("ci_high")),
        "boot_n": fmt_int(boot.get("n_obs")),
        "cost": None,
        "audit": None,
        "memo_flagged": bool(memo.get("flagged")),
        "memo_retained": fmt_pct(memo.get("retained"), 0),
        "memo_sharpes": ", ".join(fmt_num(v) for v in memo.get("resampled_sharpes") or []),
        "memo_reason": str(memo.get("reason") or ""),
        "implausible": bool(checks.get("implausible")),
        "implausible_reason": str(checks.get("implausible_reason") or ""),
    }
    if isinstance(cost, Mapping):
        mult = _float(cost.get("multiplier"))
        out["cost"] = {
            "rows": [
                {"label": "Base costs (1.0x)", "sharpe": fmt_num(cost.get("sharpe_base"))},
                {
                    "label": f"Stressed costs ({fmt_num(mult, 1)}x fees and slippage)",
                    "sharpe": fmt_num(cost.get("sharpe_stressed")),
                },
            ],
            "flag": str(cost.get("flag") or "n/a"),
        }
    if isinstance(audit, Mapping):
        passed = bool(audit.get("passed"))
        n = fmt_int(audit.get("n_bars_checked"))
        out["audit"] = {
            "passed": passed,
            "text": (
                f"Pass: targets on {n} truncated bars equal the full run's."
                if passed
                else f"Fail: first mismatch at {fmt_ts(audit.get('first_mismatch_ts'), tz)} "
                f"({n} bars checked)."
            ),
        }
    return out


def _manifest(manifest: object, tz: ZoneInfo) -> dict[str, Any] | None:
    """Rows of the data manifest (``DataService.data_manifest()``), or a JSON dump."""
    if manifest is None:
        return None
    rows: list[Mapping[str, Any]] = []
    if isinstance(manifest, Mapping):
        inner = manifest.get("rows", manifest.get("entries"))
        if isinstance(inner, Mapping):
            rows = [{"series": k, **v} for k, v in sorted(inner.items()) if isinstance(v, Mapping)]
        elif isinstance(inner, list):
            rows = [r for r in inner if isinstance(r, Mapping)]
        else:
            return {"rows": [], "dump": json.dumps(manifest, indent=2, sort_keys=True, default=str)}
    elif isinstance(manifest, Sequence) and not isinstance(manifest, str):
        rows = [r for r in manifest if isinstance(r, Mapping)]
    out = []
    for r in sorted(rows, key=lambda r: str(r.get("series", r.get("key", "")))):
        sha = str(r.get("sha256") or "")
        out.append(
            {
                "series": str(r.get("series", r.get("key", ""))),
                "source": str(r.get("source") or "n/a"),
                "rows": fmt_int(r.get("rows")),
                "first": fmt_ts(r.get("first", r.get("first_ts")), tz),
                "last": fmt_ts(r.get("last", r.get("last_ts")), tz),
                "sha256": sha[:16] if sha else "n/a",
                "sha_full": sha,
                "filled": fmt_int(r.get("filled", 0)),
            }
        )
    return {"rows": out, "dump": ""}


_PROVENANCE_LABELS: tuple[tuple[str, str], ...] = (
    ("kestrel_version", "kestrel version"),
    ("git_sha", "git commit"),
    ("git_dirty", "uncommitted changes"),
    ("python_version", "Python"),
    ("platform", "platform"),
    ("uv_lock_sha256", "uv.lock SHA-256"),
    ("config_fingerprint", "config fingerprint"),
    ("data_fingerprint", "data fingerprint"),
)


def _provenance(doc: Mapping[str, Any] | None) -> list[dict[str, str]]:
    """Rows of the provenance block from ``run.json`` (I7)."""
    if not doc:
        return []
    rows = []
    for key, label in _PROVENANCE_LABELS:
        if key in doc:
            v = doc[key]
            text = "n/a" if v is None else ("yes" if v is True else "no" if v is False else str(v))
            rows.append({"label": label, "value": text})
    packages = doc.get("packages")
    if isinstance(packages, Mapping):
        listed = ", ".join(f"{k} {packages[k]}" for k in sorted(packages))
        rows.append({"label": "packages", "value": listed or "n/a"})
    known = {k for k, _ in _PROVENANCE_LABELS} | {"packages", "run_id", "schema_version"}
    for key in sorted(k for k in doc if k not in known):
        rows.append({"label": str(key), "value": json.dumps(doc[key], sort_keys=True, default=str)})
    return rows


def _purged_cv(diagnostics: object, tz: ZoneInfo) -> dict[str, Any] | None:
    """Purged k-fold panel from a strategy's ``diagnostics()`` (``xs_rank``); ``None`` if absent.

    Shape (``XsRank.diagnostics``): ``method``, ``n_splits``, ``label_horizon``, ``embargo``,
    ``n_samples``, ``n_timestamps``, ``model_fold``, ``folds`` (``fold``, ``test_start``,
    ``test_end``, ``n_train``, ``n_test``, ``n_test_timestamps``, ``rank_ic``), ``mean_rank_ic``
    and, when ``folds`` is empty, ``reason``. Missing keys render as ``n/a``.
    """
    if not isinstance(diagnostics, Mapping) or "folds" not in diagnostics:
        return None
    folds = []
    for f in diagnostics.get("folds") or []:
        if isinstance(f, Mapping):
            folds.append(
                {
                    "fold": fmt_int(f.get("fold")),
                    "test": (
                        f"{fmt_ts(f.get('test_start'), tz)} to {fmt_ts(f.get('test_end'), tz)}"
                    ),
                    "n_train": fmt_int(f.get("n_train")),
                    "n_test": fmt_int(f.get("n_test")),
                    "n_stamps": fmt_int(f.get("n_test_timestamps")),
                    "rank_ic": fmt_num(f.get("rank_ic"), 3),
                }
            )
    return {
        "method": str(diagnostics.get("method") or "purged_kfold"),
        "n_splits": fmt_int(diagnostics.get("n_splits")),
        "horizon": fmt_int(diagnostics.get("label_horizon")),
        "embargo": fmt_int(diagnostics.get("embargo")),
        "n_samples": fmt_int(diagnostics.get("n_samples")),
        "n_timestamps": fmt_int(diagnostics.get("n_timestamps")),
        "mean_rank_ic": fmt_num(diagnostics.get("mean_rank_ic"), 3),
        "reason": str(diagnostics.get("reason") or ""),
        "folds": folds,
    }


def _narrative(text: str | None) -> list[str]:
    """Paragraphs of an AI narrative (blank-line separated); whitespace inside is collapsed."""
    if not text or not text.strip():
        return []
    paragraphs = (" ".join(p.split()) for p in re.split(r"\n\s*\n", text.strip()))
    return [p for p in paragraphs if p]


def _headlines(items: Sequence[Sequence[str]] | None) -> list[dict[str, str]]:
    """Headlines as title, source and the link's host name.

    The link itself is not rendered: the report makes no external reference (plan 03c item 6),
    and a host name is enough to tell where the story came from.
    """
    out = []
    for item in items or []:
        if isinstance(item, str) or not isinstance(item, Sequence) or len(item) < 2:
            continue
        url = str(item[2]) if len(item) > 2 and item[2] else ""
        host = ""
        if url.lower().startswith(("http://", "https://")):
            host = urlsplit(url).hostname or ""
        out.append({"title": str(item[0]), "source": str(item[1]), "host": host})
    return out


def _halts(metrics: Mapping[str, Any], tz: ZoneInfo) -> list[dict[str, str]]:
    halts = metrics.get("halts")
    if not isinstance(halts, list):
        return []
    rows = []
    for h in halts[:50]:
        if isinstance(h, Mapping):
            rows.append({"ts": fmt_ts(h.get("ts"), tz), "reason": str(h.get("reason", ""))})
    return rows


# =========================================================================== the page


def _context(
    result: BacktestResult,
    *,
    validation: ValidationInput,
    manifest: object,
    display_tz: str,
    provenance: Mapping[str, Any] | None,
    live: bool,
    extra_note: str | None = None,
    diagnostics: Mapping[str, Any] | None = None,
    narrative: str | None = None,
    headlines: Sequence[Sequence[str]] | None = None,
) -> dict[str, Any]:
    tz = _zone(display_tz)
    if live:
        # The caller picked the strategy's verdict (``latest_verdict`` matches the config); a
        # paper run id never equals the validation's backtest run id.
        doc, mismatch = as_validation_dict(validation), None
    else:
        doc, mismatch = match_validation(result, validation)
    note = mismatch or extra_note
    verdict = str(doc.get("verdict")) if doc is not None else "none"
    if verdict not in ("pass", "caution", "fail"):
        verdict, doc = "none", None
    metrics = result.metrics
    curve = result.equity_curve
    cfg = result.config
    risk = _mapping(cfg.get("risk"))
    figures = []
    equity_fig = _equity_figure(curve, tz, display_tz)
    mc = _mapping(doc.get("monte_carlo")) if doc is not None else None
    mc_fig = (
        _mc_figure(mc, _float(metrics.get("max_drawdown")), _float(risk.get("max_drawdown")))
        if isinstance(mc, Mapping)
        else None
    )
    for fig in (equity_fig, mc_fig):
        if fig is not None:
            figures.append({"id": fig["id"], "json": _script_json(fig)})
    start = metrics.get("start") or (curve.index[0] if len(curve) else None)
    end = metrics.get("end") or (curve.index[-1] if len(curve) else None)
    params = result.params or {}
    kind = "paper trading" if live else "backtest"
    validation_ctx = None
    if doc is not None:
        reasons = [str(r) for r in doc.get("reasons") or []]
        validation_ctx = {
            "quick": bool(doc.get("quick")),
            "reasons": reasons,
            "sensitivity": _sensitivity(doc),
            "walk_forward": _walk_forward(doc, tz),
            "monte_carlo": {
                "n": fmt_int(mc.get("n_trades")),
                "median": fmt_pct(mc.get("median_max_drawdown")),
                "p05": fmt_pct(mc.get("p05_max_drawdown")),
                "ruin": fmt_pct(mc.get("probability_of_ruin"), 1),
                "limit": fmt_pct(-abs(_float(risk.get("max_drawdown")) or 0.0), 0)
                if _float(risk.get("max_drawdown"))
                else "the configured limit",
            }
            if isinstance(mc, Mapping)
            else None,
            "robustness": _robustness(doc, tz),
            "run_id": str(doc.get("run_id") or result.run_id),
        }
    return {
        "kind": kind,
        "title": f"kestrel {kind} report: {result.strategy}",
        "run_id": result.run_id,
        "strategy": result.strategy,
        "market": str(cfg.get("market") or "n/a"),
        "timeframe": str(cfg.get("timeframe") or "n/a"),
        "params": ", ".join(f"{k}={params[k]}" for k in sorted(params)) or "defaults",
        "start": fmt_ts(start, tz),
        "end": fmt_ts(end, tz),
        "n_bars": fmt_int(metrics.get("n_bars", len(curve))),
        "display_tz": display_tz,
        "verdict": verdict,
        "verdict_text": _VERDICT_TEXT[verdict],
        "validation_note": note,
        "provisional": doc is None,
        "banners": [str(b) for b in result.banners],
        "headline": _headline(metrics, doc),
        "halts": _halts(metrics, tz),
        "figures": figures,
        "equity_note": equity_fig["note"] if equity_fig else "",
        "has_equity": equity_fig is not None,
        "has_mc_chart": mc_fig is not None,
        "monthly": _monthly(curve, _float(metrics.get("initial_equity"))),
        "regimes": _regimes(metrics),
        "trades": _trades(result.trades, tz),
        "n_round_trips": fmt_int(len(result.round_trips)),
        "validation": validation_ctx,
        "config_dump": json.dumps(cfg, indent=2, sort_keys=True, ensure_ascii=False, default=str),
        "manifest": _manifest(manifest, tz),
        "provenance": _provenance(provenance),
        "purged_cv": _purged_cv(diagnostics, tz),
        "narrative": _narrative(narrative),
        "headlines": _headlines(headlines),
        "plotly_js": plotly_js() if figures else "",
        "plotly_config": _script_json(PLOTLY_CONFIG),
        "plotly_version": PLOTLY_VERSION,
    }


def build_report_html(
    result: BacktestResult,
    *,
    validation: ValidationInput = None,
    manifest: object = None,
    display_tz: str = "Asia/Bangkok",
    provenance: Mapping[str, Any] | None = None,
    live: bool = False,
    note: str | None = None,
    diagnostics: Mapping[str, Any] | None = None,
    narrative: str | None = None,
    headlines: Sequence[Headline] | None = None,
) -> str:
    """Render the report to a string (no file is written; no size check).

    Args:
        result: The backtest (or live) result.
        validation: Its validation (``validation.json`` dict or ``ValidationReport``); attached
            only when it belongs to this run.
        manifest: ``DataService.data_manifest()`` rows (or a mapping with ``rows``/``entries``).
        display_tz: IANA zone every timestamp is shown in.
        provenance: The ``run.json`` document (I7), if any.
        live: Word the report as a paper-trading record instead of a backtest.
        note: Extra line for the banner (e.g. why ``validation.json`` could not be read).
        diagnostics: A strategy's ``diagnostics()`` output (``xs_rank``'s purged k-fold rank
            IC); shown in the robustness section when given, absent means no panel.
        narrative: Plain-text AI narrative (03e); shown escaped in a "Narrative" section.
        headlines: ``(title, source, url)`` news items (03e); listed without links.

    Returns:
        The complete HTML document. Without ``diagnostics``, ``narrative`` and ``headlines``
        the output is the same as before those arguments existed.
    """
    ctx = _context(
        result,
        validation=validation,
        manifest=manifest,
        display_tz=display_tz,
        provenance=provenance,
        live=live,
        extra_note=note,
        diagnostics=diagnostics,
        narrative=narrative,
        headlines=headlines,
    )
    return _env.get_template("report.html.j2").render(**ctx)


def _write_checked(html: str, path: Path) -> Path:
    data = html.encode("utf-8")
    if len(data) >= REPORT_LIMIT_BYTES:
        raise ReportTooLargeError(
            f"report for {path.parent.name} would be {len(data):,} bytes, at or above the "
            f"{REPORT_LIMIT_BYTES:,}-byte limit; nothing was written"
        )
    if len(data) > REPORT_BUDGET_BYTES:
        log.warning("report_over_budget", path=str(path), bytes=len(data))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def render_report(
    result: BacktestResult,
    path: Path,
    *,
    validation: ValidationInput = None,
    manifest: object = None,
    display_tz: str = "Asia/Bangkok",
    provenance: Mapping[str, Any] | None = None,
    diagnostics: Mapping[str, Any] | None = None,
    narrative: str | None = None,
    headlines: Sequence[Headline] | None = None,
) -> Path:
    """Render the report to ``path`` (UTF-8, LF line endings).

    Args:
        result: The backtest result.
        path: Target file; parent folders are created.
        validation: Its validation, if any (see :func:`build_report_html`).
        manifest: Data manifest rows from ``DataService.data_manifest()``, if any.
        display_tz: IANA zone for every timestamp shown.
        provenance: The ``run.json`` document, if any.
        diagnostics: A strategy's ``diagnostics()`` output, if any.
        narrative: Plain-text AI narrative, if any.
        headlines: ``(title, source, url)`` news items, if any.

    Returns:
        ``path``.

    Raises:
        ReportTooLargeError: If the report reaches :data:`REPORT_LIMIT_BYTES`.
        ConfigError: If ``display_tz`` is not a known zone.
    """
    html = build_report_html(
        result,
        validation=validation,
        manifest=manifest,
        display_tz=display_tz,
        provenance=provenance,
        diagnostics=diagnostics,
        narrative=narrative,
        headlines=headlines,
    )
    return _write_checked(html, Path(path))


# =========================================================================== run folders


def _read_json(path: Path) -> tuple[Any, str | None]:
    """``(document, None)``, or ``(None, reason)`` when the file is missing or unreadable."""
    if not path.is_file():
        return None, None
    try:
        return json.loads(path.read_text(encoding="utf-8")), None
    except (OSError, ValueError) as exc:
        return None, f"{path.name} could not be read ({type(exc).__name__}), so it is not shown"


def write_run_report(
    result: BacktestResult,
    out_dir: Path,
    *,
    validation: ValidationInput = None,
    manifest: object = None,
    provenance: Mapping[str, Any] | None = None,
    display_tz: str | None = None,
    diagnostics: Mapping[str, Any] | None = None,
    narrative: str | None = None,
    headlines: Sequence[Headline] | None = None,
) -> Path:
    """Save everything a run needs to be re-rendered, then render ``report.html`` from disk.

    Writes into ``out_dir``: the result files (:meth:`BacktestResult.save`), ``validation.json``
    (when ``validation`` is given), ``data_manifest.json`` (when ``manifest`` is given),
    ``run.json`` (when ``provenance`` is given, through :func:`kestrel.ledger.write_run_json`),
    ``diagnostics.json`` (when ``diagnostics`` is given), ``narrative.json`` (when
    ``narrative`` or ``headlines`` is given), ``metrics.json`` and ``report.html``.
    The report is rendered by :func:`load_and_render`, so ``kestrel report --run-id`` later
    produces the same bytes.

    Args:
        result: The backtest result.
        out_dir: The run folder, usually ``<reports_dir>/<run_id>``.
        validation: Its validation, if any.
        manifest: ``DataService.data_manifest()`` rows, if any.
        provenance: ``kestrel.ledger.provenance(...)`` output, if any; ``run_id`` is added.
        display_tz: Zone for the report; defaults to the run config's ``display_tz``.
        diagnostics: The strategy's ``diagnostics()`` output (``xs_rank``), if any.
        narrative: Plain-text AI narrative, if any.
        headlines: ``(title, source, url)`` news items, if any.

    Returns:
        The path of ``report.html``.
    """
    from kestrel.ledger import write_run_json

    folder = Path(out_dir)
    result.save(folder)
    doc = as_validation_dict(validation)
    if doc is not None:
        (folder / VALIDATION_FILE).write_bytes(
            (json.dumps(doc, indent=2, sort_keys=True, ensure_ascii=True) + "\n").encode("ascii")
        )
    if manifest is not None:
        if isinstance(manifest, Mapping):
            payload: dict[str, Any] = dict(manifest)
        elif isinstance(manifest, Sequence) and not isinstance(manifest, str):
            payload = {"rows": [dict(r) for r in manifest if isinstance(r, Mapping)]}
        else:
            raise ConfigError(f"manifest must be rows or a mapping; got {type(manifest)!r}")
        (folder / MANIFEST_FILE).write_bytes(dumps_stable(payload).encode("ascii"))
    if provenance is not None:
        write_run_json(folder, {**dict(provenance), "run_id": result.run_id})
    if diagnostics is not None:
        (folder / DIAGNOSTICS_FILE).write_bytes(dumps_stable(dict(diagnostics)).encode("ascii"))
    if narrative is not None or headlines is not None:
        story = {"narrative": narrative, "headlines": [list(h) for h in headlines or []]}
        (folder / NARRATIVE_FILE).write_bytes(dumps_stable(story).encode("ascii"))
    write_metrics_json(result, folder / METRICS_FILE, doc)
    return load_and_render(folder, display_tz=display_tz)


def load_and_render(
    run_dir: Path, *, display_tz: str | None = None, out_path: Path | None = None
) -> Path:
    """Re-render a run's report from its folder, with no re-run (D09, ``kestrel report``).

    Reads the saved result (:meth:`BacktestResult.load`), and when present ``validation.json``,
    ``data_manifest.json``, ``run.json``, ``diagnostics.json`` and ``narrative.json``.

    Args:
        run_dir: The run folder written by :func:`write_run_report`.
        display_tz: Zone for the report; defaults to the run config's ``display_tz``.
        out_path: Target file; defaults to ``<run_dir>/report.html``.

    Returns:
        The path written.

    Raises:
        ConfigError: If the folder holds no saved result.
        ReportTooLargeError: If the report reaches :data:`REPORT_LIMIT_BYTES`.
    """
    folder = Path(run_dir)
    if not (folder / "result.json").is_file():
        raise ConfigError(
            f"{folder} holds no saved backtest result (result.json); run `kestrel backtest` "
            "again with this version to create one"
        )
    result = BacktestResult.load(folder)
    validation, v_note = _read_json(folder / VALIDATION_FILE)
    manifest, m_note = _read_json(folder / MANIFEST_FILE)
    provenance, p_note = _read_json(folder / RUN_JSON_FILE)
    diagnostics, d_note = _read_json(folder / DIAGNOSTICS_FILE)
    story, s_note = _read_json(folder / NARRATIVE_FILE)
    story = story if isinstance(story, Mapping) else {}
    notes = "; ".join(n for n in (v_note, m_note, p_note, d_note, s_note) if n) or None
    text = story.get("narrative")
    items = story.get("headlines")
    tz = display_tz or str(result.config.get("display_tz") or "Asia/Bangkok")
    html = build_report_html(
        result,
        validation=validation if isinstance(validation, Mapping) else None,
        manifest=manifest,
        display_tz=tz,
        provenance=provenance if isinstance(provenance, Mapping) else None,
        note=notes,
        diagnostics=diagnostics if isinstance(diagnostics, Mapping) else None,
        narrative=text if isinstance(text, str) else None,
        headlines=items if isinstance(items, list) else None,
    )
    return _write_checked(html, Path(out_path) if out_path else folder / REPORT_FILE)


# =========================================================================== live report


def _infer_per_year(stamps: pd.DatetimeIndex, market: str) -> tuple[str, float]:
    """Timeframe and bars per year from the median spacing of the recorded bars."""
    if len(stamps) < 2:
        return "1d", annualisation_factor(market, "1d")
    step = float(np.median(np.diff(stamps.as_unit("ns").asi8))) / 1e9
    timeframe = min(TIMEFRAME_SECONDS, key=lambda tf: abs(TIMEFRAME_SECONDS[tf] - step))
    return timeframe, annualisation_factor(market, timeframe)


def render_live_report(
    store: Any,
    run_id: str | None = None,
    out_path: Path | None = None,
    display_tz: str = "Asia/Bangkok",
    *,
    validation: ValidationInput = None,
    narrative: str | None = None,
    headlines: Sequence[Headline] | None = None,
) -> Path:
    """Build the report of a paper run from the state store (weekly Telegram report).

    ``store`` is any object with the state store's read methods: ``equity_frame(run_id)`` (rows of
    ``(bar_ts, equity, cash)``) and ``trades_since(ts)`` or ``recent_trades(n)`` (fill dicts with
    ``ts, symbol, side, qty, price, fee, reason``); ``status()`` (strategy and market of the latest
    run) is used when it describes ``run_id``. ``reporting/`` never imports ``live/``.

    The frozen call is ``render_live_report(store, run_id, out_path, display_tz)``. For the
    scheduler written before wave 3, a runner passed alone (``render_live_report(runner)``) is
    still accepted: its ``store``, ``run_id``, ``cfg.display_tz`` and ``reports_dir`` are used.

    Args:
        store: The state store (or, legacy, a live runner).
        run_id: The paper run.
        out_path: Target file.
        display_tz: IANA zone for every timestamp shown.
        validation: The strategy's validation verdict, if the caller has it.
        narrative: Plain-text AI narrative for the weekly report (03e), if any.
        headlines: ``(title, source, url)`` news items (03e), if any; listed without links.

    Returns:
        The path written.
    """
    if run_id is None and hasattr(store, "store") and hasattr(store, "run_id"):
        runner = store
        store, run_id = runner.store, str(runner.run_id)
        display_tz = str(getattr(getattr(runner, "cfg", None), "display_tz", display_tz))
        if out_path is None:
            when = runner.clock.now() if hasattr(runner, "clock") else datetime.now(tz=UTC)
            out_path = Path(runner.reports_dir) / run_id / f"live-{when:%Y%m%d}.html"
    if run_id is None or out_path is None:
        raise ConfigError("render_live_report needs run_id and out_path")
    rows = list(store.equity_frame(run_id))
    status = store.status() if hasattr(store, "status") else {}
    same = isinstance(status, Mapping) and status.get("run_id") == run_id
    market = str(status.get("market") or "crypto") if same else "crypto"
    strategy = str(status.get("strategy") or "paper") if same else "paper"
    stamps = pd.DatetimeIndex(pd.to_datetime([r[0] for r in rows], utc=True), name="ts")
    equity = np.array([float(r[1]) for r in rows], dtype=float)
    cash = np.array([float(r[2]) for r in rows], dtype=float)
    with np.errstate(divide="ignore", invalid="ignore"):
        exposure = np.where(equity > 0, (equity - cash) / equity, 0.0)
        peak = np.maximum.accumulate(equity) if len(equity) else equity
        drawdown = np.where(peak > 0, equity / peak - 1.0, 0.0) if len(equity) else equity
    curve = normalise_curve(
        pd.DataFrame(
            {
                "equity": equity,
                "cash": cash,
                "exposure": exposure,
                "drawdown": drawdown,
                "n_positions": 0,
            },
            index=stamps,
        )
    )
    if len(stamps) and hasattr(store, "trades_since"):
        fills = list(store.trades_since(stamps[0].to_pydatetime() - timedelta(days=1)))
    elif hasattr(store, "recent_trades"):
        fills = list(reversed(list(store.recent_trades(100_000))))
    else:
        fills = []
    raw = pd.DataFrame(fills)
    if not raw.empty:
        raw = raw.rename(columns={"ts": "ts_fill"})
        raw["ts_signal"] = raw["ts_fill"]
        raw["slippage_cost"] = np.nan
        raw["realised_pnl"] = np.nan
    trades = normalise_trades(raw) if not raw.empty else normalise_trades(pd.DataFrame())
    timeframe, per_year = _infer_per_year(stamps, market)
    initial = float(equity[0]) if len(equity) else 0.0
    round_trips = match_round_trips(trades, stamps)
    notional = (trades["qty"] * trades["price"]).fillna(0.0)
    metrics = compute_metrics(
        curve,
        trades,
        per_year=per_year,
        initial_cash=initial if initial > 0 else 1.0,
        gross_buys=float(notional[trades["side"] == "buy"].sum()),
        gross_sells=float(notional[trades["side"] == "sell"].sum()),
        fees_paid=float(trades["fee"].fillna(0.0).sum()),
        round_trips=round_trips,
    )
    result = BacktestResult(
        run_id=run_id,
        strategy=strategy,
        params={},
        equity_curve=curve,
        trades=trades,
        metrics=metrics,
        config={
            "market": market,
            "timeframe": timeframe,
            "display_tz": display_tz,
            "source": "live state store",
        },
        round_trips=round_trips,
        banners=[
            "Paper trading record read from the state store, not a backtest. Slippage is not "
            "recorded separately for paper fills; the timeframe is inferred from bar spacing."
        ],
    )
    html = build_report_html(
        result,
        validation=validation,
        display_tz=display_tz,
        live=True,
        narrative=narrative,
        headlines=headlines,
    )
    return _write_checked(html, Path(out_path))
