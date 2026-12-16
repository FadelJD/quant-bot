"""Re-run every "Done when" check of plan 03c (HTML report and exports).

Standard library plus kestrel (and its dependencies) only. No network. One line per check; exit 1
if any check fails. A ``PEND`` line is a step that waits for another lane's request (named in the
line); it is not a failure. Run from the repo root:

    uv run python scripts/checks/03c.py                # everything (about a minute)
    uv run python scripts/checks/03c.py --fast         # skip static checks, spec workload, browser
    uv run python scripts/checks/03c.py --screenshots  # also re-render docs/img/report_*.png

The browser checks run ``node scripts/screenshot_report.mjs`` (Node Playwright with its
Chromium), offline. Defects proved closed here: D01 (``size-*``, ``vendored-plotly``,
``smoke-report-under-5mb``), D09 (``regenerate``; the CLI half is ``cli-report``), D24 report half
(``byte-identical``).
"""

from __future__ import annotations

import argparse
import ast
import gzip
import inspect
import json
import math
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import traceback
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from functools import cache
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import structlog.testing

from kestrel.backtest import engine as engine_module
from kestrel.backtest.engine import THIS_CLOSE_BANNER, Backtester, BacktestResult
from kestrel.backtest.portfolio import normalise_curve, normalise_trades
from kestrel.backtest.runner import run_backtest
from kestrel.config import RunConfig, install_templates, load_run_config, parse_run_config
from kestrel.data.service import DataService
from kestrel.data.synthetic import make_synthetic_ohlcv
from kestrel.data.universe import load_universe
from kestrel.errors import ConfigError, KestrelError
from kestrel.ledger import provenance
from kestrel.logsetup import configure_logging
from kestrel.reporting import export, html
from kestrel.reporting.metrics import compute_metrics, match_round_trips
from kestrel.strategies.base import build_strategy

ROOT = Path(__file__).resolve().parents[2]
OWNED_PY = [
    "src/kestrel/reporting/html.py",
    "src/kestrel/reporting/export.py",
    "src/kestrel/reporting/__init__.py",
    "scripts/checks/03c.py",
]
OWNED_ALL = [
    *OWNED_PY,
    "src/kestrel/reporting/templates/report.html.j2",
    "src/kestrel/reporting/templates/vendor/plotly-basic.min.js.gz",
    "src/kestrel/reporting/templates/vendor/plotly.js-LICENSE.txt",
    "scripts/screenshot_report.mjs",
]
SPEC_ORDER = (
    "verdict",
    "metrics",
    "equity",
    "monthly",
    "regimes",
    "trades",
    "sensitivity",
    "walk-forward",
    "monte-carlo",
    "robustness",
    "config",
    "manifest",
    "provenance",
)
SCREENSHOTS = {"report_mobile.png": 375, "report_verdict.png": 750}
SCRATCH: Path
NO_BROWSER = False


class CheckError(Exception):
    """A check failed; the message is the one-line reason."""


class Pending(Exception):  # noqa: N818 - a status, not an error
    """A check waits on another lane's request; not a failure."""


def expect(cond: bool, msg: str) -> None:
    if not cond:
        raise CheckError(msg)


def run(cmd: list[str], *, timeout: int = 900, ok_codes: tuple[int, ...] = (0,)) -> str:
    env = {**os.environ, "NO_COLOR": "1", "PYTHONIOENCODING": "utf-8"}
    env.pop("VIRTUAL_ENV", None)
    proc = subprocess.run(
        cmd,
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
    )
    if proc.returncode not in ok_codes:
        tail = " | ".join((proc.stdout + proc.stderr).strip().splitlines()[-4:])
        raise CheckError(f"`{' '.join(cmd[:4])}` exited {proc.returncode}: {tail}")
    return proc.stdout


def uv() -> str:
    path = shutil.which("uv")
    if path is None:
        raise CheckError("uv not on PATH")
    return path


# --------------------------------------------------------------------------- fixtures


@cache
def project() -> Path:
    """A scratch project with the packaged configs (data caches land here, not in the repo)."""
    folder = SCRATCH / "project"
    folder.mkdir(parents=True, exist_ok=True)
    install_templates(folder)
    return folder


@cache
def quickstart() -> tuple[RunConfig, dict[str, pd.DataFrame], list[dict[str, Any]], str]:
    """Quickstart config, its frames, the data manifest rows and the data fingerprint."""
    root = project()
    cfg = load_run_config(root / "configs" / "quickstart_synthetic.yaml")
    universe = load_universe(cfg.universe, root / cfg.universe_dir)
    service = DataService.from_config(cfg.data, cfg.market, root=root)
    frames = dict(
        service.get_universe_bars(
            universe.symbols, cfg.timeframe, cfg.backtest.start_ts, cfg.backtest.end_ts
        )
    )
    return cfg, frames, service.data_manifest(), service.fingerprint()


@cache
def quick_result() -> BacktestResult:
    cfg, frames, _, _ = quickstart()
    return run_backtest(cfg, frames=frames, root=project())


def example_doc() -> dict[str, Any]:
    """The frozen schema-2 example (``validation_example.json``), as written for another run."""
    from kestrel.config import template_dir

    path = template_dir() / "examples" / "validation_example.json"
    doc: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    return doc


def rekeyed(result: BacktestResult) -> dict[str, Any]:
    """The frozen example re-keyed to ``result`` (test input: every schema-2 panel present)."""
    doc = example_doc()
    doc["run_id"] = result.run_id
    doc["strategy"] = result.strategy
    doc["params"] = dict(result.params)
    fp = export.config_fingerprint_of(result)
    expect(fp is not None, "result config has no fingerprint")
    doc["config_fingerprint"] = fp
    return doc


def render(result: BacktestResult, **kw: Any) -> str:
    return html.build_report_html(result, display_tz=kw.pop("display_tz", "Asia/Bangkok"), **kw)


def size_mb(n: int) -> str:
    return f"{n / 1e6:.2f} MB"


class FakeStore:
    """Duck-typed state store: the read methods ``render_live_report`` uses."""

    def __init__(self, run_id: str = "paper-check") -> None:
        self.run_id = run_id
        t0 = datetime(2025, 1, 6, tzinfo=UTC)
        eq = 100_000.0
        self.rows: list[tuple[str, float, float]] = []
        self.fills: list[dict[str, Any]] = []
        for i in range(24 * 14):
            ts = t0 + timedelta(hours=i)
            eq *= 1 + 0.003 * math.sin(i / 7) + 0.0004 * math.cos(i / 3)
            self.rows.append((ts.isoformat(), eq, eq * 0.35))
            if i % 12 == 0:
                side = "buy" if (i // 12) % 2 == 0 else "sell"
                price = 40_000 + 300 * math.sin(i / 11)
                self.fills.append(
                    {"symbol": "BTC/USDT", "side": side, "qty": 0.4, "price": price,
                     "fee": price * 0.4 * 0.001, "ts": ts.isoformat(), "reason": "signal"}
                )  # fmt: skip

    def equity_frame(self, run_id: str | None = None) -> list[tuple[str, float, float]]:
        return list(self.rows) if run_id in (None, self.run_id) else []

    def trades_since(self, since: datetime) -> list[dict[str, Any]]:
        return [f for f in self.fills if f["ts"] >= since.isoformat()]

    def status(self) -> dict[str, Any]:
        return {"run_id": self.run_id, "strategy": "sma_cross", "market": "crypto"}


def synthetic_result(n_bars: int, n_fills: int) -> BacktestResult:
    """A large hourly result built without the engine (for caps and limits)."""
    idx = pd.date_range("2020-01-01", periods=n_bars, freq="1h", tz="UTC", name="ts")
    rng = np.random.default_rng(7)
    equity = 100_000 * np.exp(np.cumsum(rng.normal(0, 0.002, n_bars)))
    peak = np.maximum.accumulate(equity)
    curve = normalise_curve(
        pd.DataFrame(
            {"equity": equity, "cash": equity * 0.5, "exposure": 0.5,
             "drawdown": equity / peak - 1, "n_positions": 1},
            index=idx,
        )
    )  # fmt: skip
    pos = np.sort(rng.choice(n_bars - 1, n_fills, replace=False))
    trades = normalise_trades(
        pd.DataFrame(
            {
                "ts_signal": idx[pos],
                "ts_fill": idx[pos + 1],
                "symbol": [f"SYN{i % 20:02d}/USDT" for i in range(n_fills)],
                "side": ["buy" if (i // 20) % 2 == 0 else "sell" for i in range(n_fills)],
                "qty": 1.25,
                "price": 100 + rng.normal(0, 5, n_fills),
                "fee": 0.1,
                "slippage_cost": 0.05,
                "reason": "signal",
                "realised_pnl": 0.0,
            }
        )
    )
    rt = match_round_trips(trades, pd.DatetimeIndex(idx))
    metrics = compute_metrics(curve, trades, per_year=8760, initial_cash=100_000, round_trips=rt)
    cfg = quick_result().config
    return BacktestResult(
        "synthetic-large", "sma_cross", {}, curve, trades, metrics, cfg, round_trips=rt
    )


def section_positions(text: str) -> dict[str, int]:
    out: dict[str, int] = {}
    for sid in SPEC_ORDER:
        m = re.search(rf'<(?:section|h2) id="{re.escape(sid)}"', text)
        if m:
            out[sid] = m.start()
    return out


def node_check(report: Path, out_dir: Path | None = None) -> dict[str, Any]:
    """Run the screenshot script; return its JSON summary."""
    node = shutil.which("node")
    if node is None:
        raise CheckError("node not on PATH (needed for the offline browser check)")
    cmd = [node, str(ROOT / "scripts" / "screenshot_report.mjs"), str(report)]
    if out_dir is not None:
        cmd += ["--out-dir", str(out_dir)]
    out = run(cmd, timeout=180, ok_codes=(0, 1, 2))
    line = out.strip().splitlines()[-1] if out.strip() else "{}"
    data: dict[str, Any] = json.loads(line)
    if data.get("error") == "playwright not installed":
        raise CheckError("Node Playwright is not installed (`npm i -g playwright`)")
    return data


# --------------------------------------------------------------------------- static checks


def check_ruff() -> str:
    run([uv(), "run", "ruff", "check", *OWNED_PY])
    return "ruff check clean on owned files"


def check_format() -> str:
    run([uv(), "run", "ruff", "format", "--check", *OWNED_PY])
    return "ruff format --check clean on owned files"


def check_mypy() -> str:
    run([uv(), "run", "mypy", "--strict"])
    return "mypy --strict clean (whole tree)"


def check_lint_imports() -> str:
    out = run([uv(), "run", "lint-imports"])
    expect("0 broken" in out, "import contracts broken")
    for rel in OWNED_PY[:3]:
        tree = ast.parse((ROOT / rel).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            names = []
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom):
                names = [node.module or ""]
            bad = [n for n in names if n.startswith("kestrel.live")]
            expect(not bad, f"{rel} imports {bad} (reporting/ never imports live/)")
    return "lint-imports: contracts kept; reporting/ never imports live/"


def check_secrets() -> str:
    run([uv(), "run", "detect-secrets-hook", "--baseline", ".secrets.baseline", *OWNED_ALL])
    return f"detect-secrets clean on {len(OWNED_ALL)} owned files (vendored bundle included)"


# --------------------------------------------------------------------------- D01 size


def check_vendored() -> str:
    js = html.plotly_js()
    expect("plotly.js (basic - minified) v" + html.PLOTLY_VERSION in js[:200], "bundle header")
    for trace in ("scatter", "bar"):
        expect(f'name:"{trace}"' in js, f"bundle lacks the {trace} trace the report uses")
    for trace in ("heatmap", "candlestick"):
        expect(f'name:"{trace}"' not in js, f"bundle registers {trace}; not the basic bundle")
    gz = ROOT / "src/kestrel/reporting" / html.PLOTLY_RESOURCE
    expect(gz.stat().st_size < 1024 * 1024, "bundle over the 1 MB pre-commit large-file limit")
    lic = (gz.parent / "plotly.js-LICENSE.txt").read_text(encoding="utf-8")
    expect(lic.startswith("MIT License"), "plotly.js licence missing")
    saved = html.PLOTLY_SHA256
    try:
        html.plotly_js.cache_clear()
        html.PLOTLY_SHA256 = "0" * 64
        html.plotly_js()
    except KestrelError:
        pass
    else:
        raise CheckError("a bundle with the wrong hash was accepted")
    finally:
        html.PLOTLY_SHA256 = saved
        html.plotly_js.cache_clear()
    pkg = "not installed"
    try:  # informational only: the report never imports the plotly Python package
        import plotly

        full = Path(plotly.__file__).parent / "package_data" / "plotly.min.js"
        head = full.read_text(encoding="utf-8", errors="replace")[:200] if full.is_file() else ""
        m = re.search(r"plotly\.js v(\d+\.\d+\.\d+)", head)
        pkg = m.group(1) if m else "unknown"
    except ImportError:
        pass
    raw = len(gzip.decompress(gz.read_bytes()))
    return (
        f"{html.PLOTLY_PACKAGE} {html.PLOTLY_VERSION} ({size_mb(raw)}, {gz.stat().st_size // 1024} "
        f"KB gzip) hash-checked, tamper refused; plotly package bundles plotly.js {pkg}"
    )


def check_size_quickstart() -> str:
    res = quick_result()
    plain = SCRATCH / "size" / "plain.html"
    html.render_report(res, plain)
    full = html.write_run_report(
        res,
        SCRATCH / "size" / res.run_id,
        validation=rekeyed(res),
        manifest=quickstart()[2],
        provenance=provenance(export.config_fingerprint_of(res), quickstart()[3]),
    )
    a, b = plain.stat().st_size, full.stat().st_size
    expect(a < html.REPORT_BUDGET_BYTES and b < html.REPORT_BUDGET_BYTES, f"{a}, {b} bytes")
    return f"quickstart report {size_mb(a)} (no verdict), {size_mb(b)} (all panels) < 2 MB"


def check_size_spec_workload() -> str:
    """Spec workload (spec section 9): 20 symbols, 4 years of daily bars, each strategy."""
    start = datetime(2022, 1, 1, tzinfo=UTC)
    frames = {
        f"SYN{i:02d}/USDT": make_synthetic_ohlcv(
            seed=1000 + i, drift=0.05 + 0.05 * (i % 5), vol=0.5 + 0.05 * (i % 4), n=1461,
            start=start, symbol=f"SYN{i:02d}/USDT", regime_length=90 + 10 * (i % 3),
        )
        for i in range(20)
    }  # fmt: skip
    manifest = [
        {"series": f"synthetic:SYN{i:02d}/USDT:1d", "source": "synthetic", "rows": 1461,
         "first": "2022-01-01T00:00:00+00:00", "last": "2025-12-31T00:00:00+00:00",
         "sha256": f"{i:064x}", "filled": 0}
        for i in range(20)
    ]  # fmt: skip
    sizes = []
    for name in ("sma_cross", "boll_revert", "xs_rank"):
        params: dict[str, Any] = {"model_dir": str(SCRATCH / "models")} if name == "xs_rank" else {}
        try:
            strategy = build_strategy(name, params)
        except ConfigError as exc:
            sizes.append(f"{name} skipped ({exc})")
            continue
        cfg = parse_run_config(
            {"market": "crypto", "timeframe": "1d", "universe": "bench_20",
             "data": {"source": "synthetic"}, "strategy": {"name": name},
             "backtest": {"start": "2022-01-01", "end": "2025-12-31"}},
            source="checks/03c",
        )  # fmt: skip
        res = Backtester(cfg, strategy, frames, run_id=f"spec-{name}").run()
        path = html.render_report(
            res, SCRATCH / "spec" / f"{name}.html", validation=rekeyed(res), manifest=manifest
        )
        n = path.stat().st_size
        expect(n < html.REPORT_BUDGET_BYTES, f"{name} spec-workload report {size_mb(n)} >= 2 MB")
        sizes.append(f"{name} {size_mb(n)} ({res.metrics['n_trades']} fills)")
    return "spec workload (20 symbols x 1 461 daily bars, all panels): " + "; ".join(sizes)


def check_caps_and_limit() -> str:
    big = synthetic_result(60_000, 25_000)
    text = render(big)
    n = len(text.encode("utf-8"))
    expect(n < html.REPORT_BUDGET_BYTES, f"60 000-bar, 25 000-fill report {size_mb(n)} >= 2 MB")
    fig = re.search(r'data-target="kestrel-chart-equity">(.*?)</script>', text, re.S)
    expect(fig is not None, "equity figure missing")
    points = len(json.loads(fig.group(1) if fig else "{}")["series"]["x"])
    expect(points <= html.MAX_CHART_POINTS + 2, f"equity chart has {points} points")
    body = text[text.index('id="trades"') : text.index('id="sensitivity"')]
    rows = body.count("<tr><td>")
    expect(rows == html.MAX_TRADE_ROWS, f"trade list has {rows} rows")
    expect("Showing the latest 1,000 of 25,000 fills" in body, "trade cap note missing")
    expect("of 60,000 bars" in text, "chart decimation note missing")
    huge = replace(big, config={**big.config, "blob": "x" * html.REPORT_LIMIT_BYTES})
    target = SCRATCH / "limit" / "huge.html"
    try:
        html.render_report(huge, target)
    except html.ReportTooLargeError:
        pass
    else:
        raise CheckError("a report over 5 000 000 bytes was written")
    expect(not target.exists(), "an oversized report left a file behind")
    over = replace(big, config={**big.config, "blob": "x" * 1_500_000})
    with structlog.testing.capture_logs() as logs:
        html.render_report(over, SCRATCH / "limit" / "over.html")
    expect(any(e.get("event") == "report_over_budget" for e in logs), "no over-budget warning")
    return (
        f"60 000 bars + 25 000 fills -> {size_mb(n)}, {points} chart points, {rows} trade rows; "
        "5 MB refused with nothing written; over 2 MB warns"
    )


def check_smoke_step() -> str:
    out = run([sys.executable, str(ROOT / "scripts" / "smoke.py"), "--only", "report-under-5mb"])
    line = next((ln for ln in out.splitlines() if "report-under-5mb" in ln), "")
    expect(line.startswith("PASS"), f"smoke report-under-5mb: {line or out[-200:]}")
    detail = re.sub(r" \[[\d.]+s\]$", "", line.split(": ", 1)[-1])
    return f"smoke step report-under-5mb passes (flip to required requested): {detail}"


# --------------------------------------------------------------------------- sections, verdict


def check_sections() -> str:
    res = quick_result()
    text = render(res, validation=rekeyed(res), manifest=quickstart()[2])
    pos = section_positions(text)
    missing = [s for s in SPEC_ORDER if s not in pos]
    expect(not missing, f"sections missing: {missing}")
    order = sorted(pos, key=pos.__getitem__)
    expect(order == list(SPEC_ORDER), f"sections out of order: {order}")
    first = re.search(r"<section[^>]*>", text)
    expect(first is not None and 'id="verdict"' in first.group(0), "verdict is not first")
    sortable = text[pos["trades"] : pos["sensitivity"]]
    expect('class="sortable trades"' in sortable and "aria-sort" in text, "trade list not sortable")
    heat = text[pos["sensitivity"] : pos["walk-forward"]]
    expect("(chosen)" in heat and "invalid" in heat, "sensitivity heatmap lacks chosen/invalid")
    return f"{len(SPEC_ORDER)} sections in the spec's order, verdict first, trades sortable"


def check_no_verdict() -> str:
    res = quick_result()
    plain = render(res)
    expect('class="banner none"' in plain and "NOT VALIDATED" in plain, "no grey banner")
    expect("provisional: not validated" in plain, "metrics not marked provisional")
    expect('class="headline provisional"' in plain, "headline table not styled provisional")
    expect(plain.count("Not available: no validation of this run.") >= 4, "panels not marked")
    foreign = {
        **example_doc(),
        "run_id": "sma_cross-crypto-x-0badc0de",
        "config_fingerprint": "0" * 64,
    }
    other = render(res, validation=foreign)
    expect('class="banner none"' in other, "a verdict for another config was attached")
    expect("belongs to run sma_cross-crypto-x-0badc0de" in other, "no mismatch note")
    payload = export.metrics_payload(res, foreign)
    expect(payload["verdict"] is None and payload["provisional"] is True, "metrics.json verdict")
    expect("0badc0de" in str(payload["validation_note"]), "metrics.json validation_note")
    wrong_strategy = {**rekeyed(res), "strategy": "boll_revert"}
    expect('class="banner none"' in render(res, validation=wrong_strategy), "strategy mismatch")
    # A verdict from another run with this run's config fingerprint must attach. The fingerprint
    # is taken from the run itself: the example JSON's stored value goes stale whenever a config
    # field is added, and that is not what this check is about.
    same_config = {
        **example_doc(),
        "run_id": "validation-run-elsewhere",
        "config_fingerprint": export.config_fingerprint_of(res),
    }
    expect(
        'class="banner fail"' in render(res, validation=same_config),
        "a verdict for the same config fingerprint was not attached",
    )
    good = render(res, validation=rekeyed(res))
    expect('class="banner fail"' in good and "Validation verdict: FAIL" in good, "fail banner")
    for reason in example_doc()["reasons"]:
        expect(reason.replace("<", "&lt;") in good, f"reason missing: {reason[:40]}")
    expect("provisional: not validated" not in good, "validated numbers marked provisional")
    return (
        "no verdict: grey NOT VALIDATED banner, provisional metrics; another config's or "
        "strategy's verdict refused; same config fingerprint accepted"
    )


def check_requests_02c() -> str:
    res = quick_result()
    pf = replace(res, metrics={**res.metrics, "profit_factor": None, "n_round_trips": 3})
    expect("n/a (no losing round trips)" in render(pf), "profit_factor None not rendered as n/a")
    cfg, frames, _, _ = quickstart()
    diag_cfg = cfg.model_copy(
        update={"backtest": cfg.backtest.model_copy(update={"fill_at": "this_close"})}
    )
    diag = run_backtest(diag_cfg, frames=frames, root=project())
    expect(THIS_CLOSE_BANNER in diag.banners, "engine did not set the this_close banner")
    text = render(diag)
    expect(text.find(THIS_CLOSE_BANNER) < text.find('id="metrics"'), "banner not above metrics")
    for label in ("Round trips", "Average bars held"):
        expect(f'<tr><th scope="row">{label}' in text, f"headline lacks {label}")
    return "profit factor None -> 'n/a (no losing round trips)'; banners above metrics; round trips"


def check_addition_panels() -> str:
    res = quick_result()
    doc = rekeyed(res)
    text = render(res, validation=doc)
    expect("9 trial(s), counted from the trial ledger" in text, "trials next to DSR missing")
    expect("<strong>9</strong> trial(s), counted from the trial ledger" in text, "robustness I1")
    expect("Base costs (1.0x)" in text and "Stressed costs (2.0x" in text, "cost stress rows")
    expect(">0.28<" in text and ">0.11<" in text, "cost stress Sharpe values")
    expect("Pass: targets on 20 truncated bars" in text, "lookahead pass text")
    doc["lookahead_audit"] = {
        "n_bars_checked": 20, "passed": False, "first_mismatch_ts": "2024-03-01T00:00:00+00:00",
    }  # fmt: skip
    failed = render(res, validation=doc)
    expect("Fail: first mismatch at 2024-03-01 07:00 +07" in failed, "lookahead failure text")
    return "I1 trials and source beside the deflated Sharpe; I2 two-row cost stress; I3 audit"


DIAGNOSTICS = {
    "method": "purged_kfold", "model_fold": 3, "n_splits": 3, "label_horizon": 5, "embargo": 5,
    "n_samples": 4200, "n_timestamps": 840,
    "folds": [
        {"fold": k, "test_start": f"2024-0{k}-01T00:00:00+00:00",
         "test_end": f"2024-0{k}-28T00:00:00+00:00", "n_train": 3000, "n_test": 1000,
         "n_test_timestamps": 200, "rank_ic": ic}
        for k, ic in ((1, 0.0213), (2, -0.0151), (3, None))
    ],
    "mean_rank_ic": 0.0031,
}  # fmt: skip
"""Test input in the shape of ``XsRank.diagnostics()`` (03d's optional panel request)."""


def check_purged_cv() -> str:
    res = quick_result()
    plain = render(res)
    expect("Purged k-fold" not in plain, "purged CV panel shown without diagnostics")
    text = render(res, diagnostics=DIAGNOSTICS)
    expect("Purged k-fold cross-validation" in text, "purged CV panel missing")
    pos = section_positions(text)
    cv = text.index('id="purged-cv"')
    expect(pos["robustness"] < cv < pos["config"], "purged CV panel outside robustness")
    expect("mean <strong>0.003</strong> over 3 contiguous folds" in text, "mean rank IC")
    expect(">0.021<" in text and ">-0.015<" in text and ">n/a<" in text, "fold rank ICs")
    expect("2024-01-01 07:00 +07 to 2024-01-28 07:00 +07" in text, "fold window not in tz")
    empty = {**DIAGNOSTICS, "folds": [], "reason": "no model trained in this process yet"}
    expect("No folds: no model trained in this process yet" in render(res, diagnostics=empty), "")
    folder = SCRATCH / "cv" / res.run_id
    first = html.write_run_report(res, folder, diagnostics=DIAGNOSTICS).read_bytes()
    expect((folder / "diagnostics.json").is_file(), "diagnostics.json not saved")
    expect(html.load_and_render(folder).read_bytes() == first, "regenerated panel differs")
    return "xs_rank purged k-fold panel (optional, 03d): shown when given, absent otherwise, saved"


NARRATIVE = (
    "Equity rose 19.5% <script>alert(1)</script> over four years.\n\nFees took 21% of gross PnL."
)
HEADLINES = [
    ("Bitcoin ETF flows & volume", "Example Wire", "https://news.example.com/a?b=1"),
    ("Rates on hold", "Example Daily", "ftp://not-a-web-link"),
]


def check_narrative_headlines() -> str:
    res = quick_result()
    plain = render(res)
    expect('id="narrative"' not in plain and 'id="headlines"' not in plain, "shown when absent")
    expect(render(res, narrative=None, headlines=None) == plain, "absent arguments change bytes")
    text = render(res, validation=rekeyed(res), narrative=NARRATIVE, headlines=HEADLINES)
    pos = section_positions(text)
    n, h = text.index('id="narrative"'), text.index('id="headlines"')
    expect(pos["robustness"] < n < h < pos["config"], "narrative/headlines out of place")
    expect("&lt;script&gt;alert(1)&lt;/script&gt;" in text, "narrative not escaped")
    expect("<script>alert(1)" not in text, "narrative injected markup")
    expect(text.count("<p>Fees took 21% of gross PnL.</p>") == 1, "paragraphs not split")
    expect("Bitcoin ETF flows &amp; volume" in text and "news.example.com" in text, "headline")
    expect("https://news.example.com" not in text and "ftp://" not in text, "links rendered")
    live = html.render_live_report(
        FakeStore(), "paper-check", SCRATCH / "nh" / "live.html", "Asia/Bangkok",
        narrative=NARRATIVE, headlines=HEADLINES,
    ).read_text(encoding="utf-8")  # fmt: skip
    expect('id="narrative"' in live and 'id="headlines"' in live, "live report lacks them")
    folder = SCRATCH / "nh" / res.run_id
    first = html.write_run_report(res, folder, narrative=NARRATIVE, headlines=HEADLINES)
    expect((folder / "narrative.json").is_file(), "narrative.json not saved")
    expect(html.load_and_render(folder).read_bytes() == first.read_bytes(), "regenerated differs")
    return "optional narrative and headlines (03e): escaped, no links, absent = same bytes, saved"


# --------------------------------------------------------------------------- determinism, D09


def check_byte_identical() -> str:
    res = quick_result()
    doc = rekeyed(res)
    a = render(res, validation=doc, manifest=quickstart()[2])
    b = render(res, validation=doc, manifest=quickstart()[2])
    expect(a == b, "two renders of the same inputs differ")
    later = {**doc, "generated_at": "2031-05-05T05:05:05+00:00"}
    expect(render(res, validation=later, manifest=quickstart()[2]) == a, "generated_at leaks")
    expect(
        export.metrics_payload(res, later) == export.metrics_payload(res, doc),
        "generated_at leaks into metrics.json",
    )
    today = datetime.now(tz=UTC).strftime("%Y-%m-%d")
    expect(today not in a, "today's date appears in the report (wall clock)")
    cfg, frames, manifest, data_fp = quickstart()
    outs = []
    for i in (1, 2):
        fresh = run_backtest(cfg, frames=frames, root=project())
        folder = SCRATCH / f"twice{i}" / fresh.run_id
        html.write_run_report(
            fresh,
            folder,
            validation=rekeyed(fresh),
            manifest=manifest,
            provenance=provenance(cfg.fingerprint(), data_fp),
        )
        outs.append(((folder / "report.html").read_bytes(), (folder / "metrics.json").read_bytes()))
    expect(outs[0][0] == outs[1][0], "two backtests gave different report.html")
    expect(outs[0][1] == outs[1][1], "two backtests gave different metrics.json")
    return "renders, re-runs and metrics.json byte-identical; no wall-clock value (D24 report half)"


def check_regenerate() -> str:
    res = quick_result()
    cfg, _, manifest, data_fp = quickstart()
    folder = SCRATCH / "regen" / res.run_id
    report = html.write_run_report(
        res,
        folder,
        validation=rekeyed(res),
        manifest=manifest,
        provenance=provenance(cfg.fingerprint(), data_fp),
        display_tz=cfg.display_tz,
    )
    first = report.read_bytes()
    names = {*engine_module.RESULT_FILES, "validation.json", "data_manifest.json", "run.json"}
    missing = sorted(n for n in names | {"metrics.json"} if not (folder / n).is_file())
    expect(not missing, f"run folder lacks {missing}")
    report.unlink()

    def refuse(*_: Any, **__: Any) -> Any:
        raise CheckError("regeneration re-ran the backtest")

    saved = Backtester.run
    Backtester.run = refuse  # type: ignore[method-assign]
    try:
        again = html.load_and_render(folder)
    finally:
        Backtester.run = saved  # type: ignore[method-assign]
    expect(again.read_bytes() == first, "regenerated report differs from the first render")
    text = first.decode("utf-8")
    expect("SHA-256" in text and "Filled bars" in text, "manifest not shown")
    expect("git commit" in text and "config fingerprint" in text, "provenance block missing")
    try:
        html.load_and_render(SCRATCH / "regen" / "nothing-here")
    except ConfigError as exc:
        expect("result.json" in str(exc), f"unhelpful error: {exc}")
    else:
        raise CheckError("an empty folder rendered")
    return "write_run_report saves result + manifest + run.json; load_and_render gives same bytes"


def check_cli_report() -> str:
    from kestrel import cli

    source = inspect.getsource(cli.report)
    if "load_and_render" not in source:
        raise Pending(
            "`kestrel report` does not call load_and_render yet (request to 04a in "
            "docs/handoff/03c.md); library half proved by `regenerate`"
        )
    res = quick_result()
    folder = SCRATCH / "cli" / res.run_id
    first = html.write_run_report(res, folder, validation=rekeyed(res)).read_bytes()
    (folder / "report.html").unlink()
    run(
        [sys.executable, "-m", "kestrel.cli", "report", "--run-id", res.run_id,
         "--reports-dir", str(folder.parent)]
    )  # fmt: skip
    expect((folder / "report.html").read_bytes() == first, "kestrel report gave other bytes")
    return "kestrel report --run-id regenerates the same bytes from disk"


# --------------------------------------------------------------------------- exports, tz, a11y


def check_metrics_json() -> str:
    res = quick_result()
    doc = rekeyed(res)
    path = export.write_metrics_json(res, SCRATCH / "mj" / "metrics.json", doc)
    raw = path.read_bytes()
    expect(raw.endswith(b"\n") and b"\r" not in raw, "metrics.json line endings")
    raw.decode("ascii")
    data = json.loads(raw)
    keys = {
        "schema_version", "run_id", "strategy", "market", "timeframe", "params", "metrics",
        "banners", "verdict", "provisional", "validation", "validation_note", "config",
        "n_events", "n_trades", "n_round_trips",
    }  # fmt: skip
    expect(set(data) == keys, f"keys differ: {sorted(set(data) ^ keys)}")
    expect(data["schema_version"] == export.METRICS_SCHEMA_VERSION == 2, "schema_version")
    expect(data["verdict"] == "fail" and data["provisional"] is False, "verdict fields")
    expect("generated_at" not in data["validation"], "generated_at exported")
    expect(list(data) == sorted(data), "top-level keys not sorted")
    for k, v in res.metrics.items():
        if isinstance(v, float):
            got = data["metrics"][k]
            expect(abs(got - v) <= 1e-9 * max(1.0, abs(v)), f"{k}: {got} vs {v}")
    weird = replace(res, metrics={**res.metrics, "nan": math.nan, "inf": math.inf,
                                  "third": 1 / 3, "tenths": 0.1 + 0.2})  # fmt: skip
    w = json.loads(export.dumps_stable(export.metrics_payload(weird)))["metrics"]
    expect(w["nan"] is None and w["inf"] is None, "NaN/inf not null")
    expect(w["third"] == 0.333333333333 and w["tenths"] == 0.3, "not 12 significant digits")
    again = export.write_metrics_json(res, SCRATCH / "mj" / "again.json", doc).read_bytes()
    expect(again == raw, "two writes differ")
    return "metrics.json schema 2: stable sorted keys, 12 significant digits, NaN/inf -> null"


def check_display_tz() -> str:
    res = quick_result()
    ny = render(res, display_tz="America/New_York")
    expect("Times shown in America/New_York" in ny, "display zone not stated")
    body = ny[ny.index('id="trades"') : ny.index('id="sensitivity"')]
    expect(re.search(r"\d{2}:\d{2} E[SD]T<", body) is not None, "trade times lack EST/EDT")
    fig = re.search(r'data-target="kestrel-chart-equity">(.*?)</script>', ny, re.S)
    x0 = json.loads(fig.group(1) if fig else "{}")["series"]["x"][0]
    expect(x0 == "2021-12-31 19:00", f"chart x not in display zone: {x0}")
    bkk = render(res)
    expect("2022-01-01 07:00 +07" in bkk, "Bangkok times lack +07")
    expect(export.metrics_payload(res)["metrics"]["start"].endswith("+00:00"), "stored not UTC")
    try:
        render(res, display_tz="Mars/Olympus")
    except ConfigError:
        pass
    else:
        raise CheckError("unknown display_tz accepted")
    return "timestamps in display_tz with abbreviation (+07, EST/EDT); stored values stay UTC"


def _luminance(hex_colour: str) -> float:
    r, g, b = (int(hex_colour[i : i + 2], 16) / 255 for i in (1, 3, 5))

    def lin(c: float) -> float:
        return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4

    return 0.2126 * lin(r) + 0.7152 * lin(g) + 0.0722 * lin(b)


def _contrast(a: str, b: str) -> float:
    la, lb = sorted((_luminance(a), _luminance(b)), reverse=True)
    return (la + 0.05) / (lb + 0.05)


def check_accessibility() -> str:
    res = quick_result()
    text = render(res, validation=rekeyed(res), manifest=quickstart()[2])
    expect('<html lang="en">' in text, "no lang attribute")
    ths = re.findall(r"<th\b[^>]*>", text)
    unscoped = [t for t in ths if "scope=" not in t]
    expect(not unscoped, f"{len(unscoped)} table headers without scope")
    expect(text.count('role="img"') == 2 and text.count("aria-label=") >= 3, "chart labels")
    tpl = (ROOT / "src/kestrel/reporting/templates/report.html.j2").read_text(encoding="utf-8")
    worst = 99.0
    for var in ("pass", "caution", "fail", "none"):
        m = re.search(rf"--{var}:(#[0-9a-f]{{6}})", tpl)
        expect(m is not None, f"--{var} colour not found")
        worst = min(worst, _contrast(m.group(1) if m else "#000000", "#ffffff"))
    muted = re.search(r"--muted:(#[0-9a-f]{6})", tpl)
    worst = min(worst, _contrast(muted.group(1) if muted else "#ffffff", "#ffffff"))
    for v in (1.0, -1.0):
        worst = min(worst, _contrast(html._heat(v, 1.0), "#111827"))
    expect(worst >= 4.5, f"contrast {worst:.2f} below 4.5")
    for verdict in ("PASS", "CAUTION", "FAIL", "NOT VALIDATED"):
        expect(verdict in html._VERDICT_TEXT.values(), f"verdict text {verdict}")
    return (
        f"lang, {len(ths)} headers all scoped, labelled charts, verdict in text, "
        f"contrast >= {worst:.1f}"
    )


def check_live_report() -> str:
    sig = inspect.signature(html.render_live_report)
    names = list(sig.parameters)[:4]
    expect(names == ["store", "run_id", "out_path", "display_tz"], f"signature {names}")
    expect(sig.parameters["display_tz"].default == "Asia/Bangkok", "display_tz default")
    store = FakeStore()
    out = SCRATCH / "live" / "weekly.html"
    path = html.render_live_report(store, store.run_id, out, "Asia/Bangkok")
    first = path.read_bytes()
    text = first.decode("utf-8")
    expect(path == out and len(first) < html.REPORT_BUDGET_BYTES, "live report path or size")
    expect("kestrel paper trading report: sma_cross" in text, "live title")
    expect("· crypto · 1h ·" in text, "timeframe not inferred as 1h")
    expect("No validation verdict is attached to this paper run" in text, "live banner")
    expect(">28<" in text, "live fills not listed")
    again = html.render_live_report(store, store.run_id, out, "Asia/Bangkok").read_bytes()
    expect(again == first, "live report not byte-identical")
    with_verdict = html.render_live_report(
        store, store.run_id, SCRATCH / "live" / "v.html", validation=example_doc()
    ).read_text(encoding="utf-8")
    expect('class="banner fail"' in with_verdict, "live verdict not shown")

    class Runner:
        store = FakeStore()
        run_id = "paper-check"
        reports_dir = SCRATCH / "live" / "reports"

        class cfg:  # noqa: N801 - mimics runner.cfg
            display_tz = "Europe/London"

        class clock:  # noqa: N801 - mimics runner.clock
            @staticmethod
            def now() -> datetime:
                return datetime(2025, 3, 3, tzinfo=UTC)

    legacy = html.render_live_report(Runner())
    expect(legacy.name == "live-20250303.html" and legacy.is_file(), "legacy runner call")
    return "frozen signature; 1h paper record from a duck-typed store; legacy runner call works"


def check_no_external() -> str:
    res = quick_result()
    js = html.plotly_js()
    reports = {
        "validated": render(
            res,
            validation=rekeyed(res),
            manifest=quickstart()[2],
            narrative=NARRATIVE,
            headlines=HEADLINES,
        ),
        "plain": render(res),
        "live": html.render_live_report(
            FakeStore(), "paper-check", SCRATCH / "ext" / "live.html"
        ).read_text(encoding="utf-8"),
    }
    for name, text in reports.items():
        scripts = re.findall(r"<script>\n?(.*?)</script>", text, re.S)
        big = [s for s in scripts if len(s) > 100_000]
        expect(len(big) == 1 and big[0].strip() == js.strip(), f"{name}: unexpected big script")
        rest = text.replace(big[0], "")
        cfg_start, man_end = rest.index('id="config"'), rest.index('id="provenance"')
        rest = rest[:cfg_start] + rest[man_end:]
        urls = re.findall(r"https?://[^\s\"'<>]+", rest)
        expect(not urls, f"{name}: URLs outside config and manifest: {urls[:3]}")
        for pat in (r"<link\b", r"<img\b", r"<iframe\b", r"\ssrc=", r"@import", r"url\("):
            expect(re.search(pat, rest) is None, f"{name}: external reference {pat}")
    cfg = html.PLOTLY_CONFIG
    expect(not cfg["showLink"] and not cfg["showSendToCloud"], "plotly cloud buttons enabled")
    return "no http(s):// outside config dump and data manifest; only the verified bundle inlined"


def check_browser() -> str:
    if NO_BROWSER:
        raise Pending("--no-browser given")
    res = quick_result()
    cfg, _, manifest, data_fp = quickstart()
    full = html.write_run_report(
        res,
        SCRATCH / "browser" / res.run_id,
        validation=rekeyed(res),
        manifest=manifest,
        provenance=provenance(cfg.fingerprint(), data_fp),
        diagnostics=DIAGNOSTICS,
    )
    plain = html.render_report(res, SCRATCH / "browser" / "plain.html")
    live = html.render_live_report(FakeStore(), "paper-check", SCRATCH / "browser" / "live.html")
    lines = []
    for name, path, charts in (("validated", full, 2), ("plain", plain, 1), ("live", live, 1)):
        data = node_check(path)
        expect(bool(data.get("ok")), f"{name}: {data.get('failures') or data.get('error')}")
        expect(data.get("charts") == charts, f"{name}: {data.get('charts')} charts")
        expect(data.get("online") is False and not data.get("blocked"), f"{name}: network")
        lines.append(f"{name} {data['charts']} charts")
    return "offline Chromium at 375 px: no requests, no errors, no sideways scroll; " + ", ".join(
        lines
    )


def check_screenshots_committed() -> str:
    parts = []
    for name, width in SCREENSHOTS.items():
        path = ROOT / "docs" / "img" / name
        expect(path.is_file(), f"docs/img/{name} missing (run with --screenshots)")
        head = path.read_bytes()[:24]
        expect(head[:8] == b"\x89PNG\r\n\x1a\n", f"{name} is not a PNG")
        w, h = struct.unpack(">II", head[16:24])
        expect(w == width, f"{name} is {w} px wide, expected {width}")
        size = path.stat().st_size
        expect(size < 700_000, f"{name} is {size} bytes")
        parts.append(f"{name} {w}x{h} ({size // 1024} KB)")
    return "screenshots committed: " + ", ".join(parts)


def make_screenshots() -> str:
    """Render the demo report (quickstart + `run_validation` as it is on this branch) and shoot."""
    from kestrel.validation.runner import run_validation

    res = quick_result()
    cfg, frames, manifest, data_fp = quickstart()
    rep = run_validation(cfg, frames, result=res)
    folder = SCRATCH / "demo" / res.run_id
    report = html.write_run_report(
        res,
        folder,
        validation=rep,
        manifest=manifest,
        provenance=provenance(cfg.fingerprint(), data_fp),
        display_tz=cfg.display_tz,
    )
    data = node_check(report, ROOT / "docs" / "img")
    expect(bool(data.get("ok")), f"demo report: {data.get('failures') or data.get('error')}")
    return f"docs/img screenshots re-rendered from {res.run_id} (verdict {rep.verdict})"


CHECKS: tuple[tuple[str, Callable[[], str], bool], ...] = (
    ("ruff-check", check_ruff, True),
    ("ruff-format", check_format, True),
    ("mypy", check_mypy, True),
    ("lint-imports", check_lint_imports, True),
    ("secrets", check_secrets, True),
    ("vendored-plotly", check_vendored, False),
    ("size-quickstart", check_size_quickstart, False),
    ("size-spec-workload", check_size_spec_workload, True),
    ("size-caps-and-limit", check_caps_and_limit, False),
    ("sections-in-order", check_sections, False),
    ("no-verdict-no-numbers", check_no_verdict, False),
    ("requests-02c", check_requests_02c, False),
    ("addition-panels", check_addition_panels, False),
    ("purged-cv-panel", check_purged_cv, False),
    ("narrative-headlines", check_narrative_headlines, False),
    ("byte-identical", check_byte_identical, False),
    ("regenerate", check_regenerate, False),
    ("cli-report", check_cli_report, False),
    ("metrics-json", check_metrics_json, False),
    ("display-tz", check_display_tz, False),
    ("accessibility", check_accessibility, False),
    ("live-report", check_live_report, False),
    ("no-external-requests", check_no_external, False),
    ("offline-375px", check_browser, True),
    ("screenshots-committed", check_screenshots_committed, False),
    ("smoke-report-under-5mb", check_smoke_step, True),
)


def main(argv: list[str] | None = None) -> int:
    global SCRATCH, NO_BROWSER
    parser = argparse.ArgumentParser(description="plan 03c done-when checks")
    parser.add_argument("--fast", action="store_true", help="skip static, spec workload, browser")
    parser.add_argument("--no-browser", action="store_true", help="mark the browser check PEND")
    parser.add_argument("--screenshots", action="store_true", help="re-render docs/img PNGs first")
    args = parser.parse_args(argv)
    NO_BROWSER = bool(args.no_browser)
    configure_logging(level="ERROR", console=False)
    failed: list[str] = []
    pending = 0
    started = time.perf_counter()
    with tempfile.TemporaryDirectory(prefix="kestrel-check03c-", ignore_cleanup_errors=True) as tmp:
        SCRATCH = Path(tmp)
        checks = list(CHECKS)
        if args.screenshots:
            checks.insert(0, ("screenshots", make_screenshots, False))
        for name, fn, slow in checks:
            if slow and args.fast:
                print(f"SKIP  {name} (--fast)")
                continue
            t0 = time.perf_counter()
            label = "PASS"
            try:
                detail = fn()
            except Pending as exc:
                detail, label = str(exc), "PEND"
                pending += 1
            except CheckError as exc:
                detail, label = str(exc), "FAIL"
            except Exception as exc:  # noqa: BLE001 - any crash is a failed check
                detail, label = f"{type(exc).__name__}: {exc}", "FAIL"
                traceback.print_exc()
            print(f"{label:5} {name}: {detail} [{time.perf_counter() - t0:.1f}s]", flush=True)
            if label == "FAIL":
                failed.append(name)
    total = time.perf_counter() - started
    if failed:
        print(f"checks/03c: FAIL ({', '.join(failed)}) in {total:.1f}s")
        return 1
    note = f" ({pending} pending on other lanes)" if pending else ""
    print(f"checks/03c: ok{note} in {total:.1f}s")
    return 0


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    sys.exit(main())
