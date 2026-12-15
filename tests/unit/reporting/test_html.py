"""The HTML report (spec 16): one self-contained file per run, under 5 MB, no external requests,
sections in the spec's order with the verdict banner first, and byte-identical re-renders."""

from __future__ import annotations

import gzip
import json
import re
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd
import pytest

from kestrel.errors import ConfigError, KestrelError
from kestrel.reporting import html
from kestrel.reporting.html import (
    MAX_TRADE_ROWS,
    REPORT_LIMIT_BYTES,
    ReportTooLargeError,
    build_report_html,
    fmt_int,
    fmt_num,
    fmt_pct,
    fmt_ts,
    load_and_render,
    plotly_js,
    render_live_report,
    render_report,
    write_run_report,
)
from tests.unit.reporting.results import small_result, validation_for

BANGKOK = ZoneInfo("Asia/Bangkok")
NEW_YORK = ZoneInfo("America/New_York")
SECTION_ORDER = (
    'id="verdict"',
    'id="metrics"',
    'id="equity"',
    'id="monthly"',
    'id="regimes"',
    'id="trades"',
    'id="sensitivity"',
    'id="walk-forward"',
    'id="monte-carlo"',
    'id="robustness"',
    'id="config"',
    'id="manifest"',
    'id="provenance"',
)
"""Spec 16: verdict banner, headline metrics, equity curve, monthly returns, performance by
regime, trade list, parameter sensitivity, walk-forward table, Monte Carlo, (plan 03c's
robustness checks), configuration dump, data manifest (and plan 03c's provenance)."""


def body(page: str) -> str:
    """The page after ``<main>`` (the table of contents repeats every anchor before it)."""
    return page[page.index("<main>") :]


def outside_bundle(page: str) -> str:
    """The page without the inlined plotly.js bundle (third-party code, checked by hash)."""
    return page.replace(plotly_js(), "")


def external_references(page: str) -> list[str]:
    """Every URL or remote-loading construct outside the bundle, config dump and manifest."""
    rest = outside_bundle(page)
    start, end = rest.find('id="config"'), rest.find('id="provenance"')
    if start != -1 and end != -1:
        rest = rest[:start] + rest[end:]
    found = re.findall(r"(?:https?:)?//[A-Za-z0-9.-]+\.[A-Za-z]{2,}[^\s\"'<>]*", rest)
    for pattern in (r"<link\b", r"<img\b", r"<iframe\b", r"\ssrc=", r"@import", r"url\("):
        found += re.findall(pattern, rest)
    return found


# --------------------------------------------------------------------------- formatting


def test_fmt_num_examples() -> None:
    assert fmt_num(-1234.5) == "-1,234.50"
    assert fmt_num(-0.0001) == "0.00"
    assert fmt_num(1234567.891, 1) == "1,234,567.9"
    assert fmt_num(0.5, sign=True) == "+0.50"
    assert fmt_num(0.0001, sign=True) == "0.00"
    assert fmt_num(-0.5, sign=True) == "-0.50"


def test_fmt_helpers_say_na_for_missing_values() -> None:
    for missing in (None, float("nan"), float("inf"), "text", True, object()):
        assert fmt_num(missing) == "n/a"
        assert fmt_pct(missing) == "n/a"
        assert fmt_int(missing) == "n/a"


def test_fmt_pct_and_fmt_int() -> None:
    assert fmt_pct(0.1234) == "12.34%"
    assert fmt_pct(-0.05, 1) == "-5.0%"
    assert fmt_pct(0.25, 0, sign=True) == "+25%"
    assert fmt_int(1234.6) == "1,235"
    assert fmt_int(-2) == "-2"


def test_fmt_ts_shows_the_display_zone_with_its_abbreviation() -> None:
    assert fmt_ts("2024-01-01T00:00:00Z", BANGKOK) == "2024-01-01 07:00 +07"
    assert fmt_ts(datetime(2024, 1, 1, tzinfo=UTC), NEW_YORK) == "2023-12-31 19:00 EST"
    assert fmt_ts("2024-07-01T12:00:00+00:00", NEW_YORK) == "2024-07-01 08:00 EDT"
    assert fmt_ts("2024-01-01 00:00", BANGKOK) == "2024-01-01 07:00 +07"  # naive means UTC
    assert fmt_ts(pd.Timestamp("2024-01-01", tz="UTC"), BANGKOK) == "2024-01-01 07:00 +07"


def test_fmt_ts_passes_through_what_is_not_a_time() -> None:
    assert fmt_ts(None, BANGKOK) == "n/a"
    assert fmt_ts("not a time", BANGKOK) == "not a time"
    assert fmt_ts(12, BANGKOK) == "12"
    assert fmt_ts("NaT", BANGKOK) == "NaT"


# --------------------------------------------------------------------------- vendored bundle


def test_d01_report_under_5mb_with_the_basic_plotly_bundle() -> None:
    """D01: the full plotly.js (4.8 MB) made report.html 5.11 MB; the basic bundle fixes it."""
    js = plotly_js()
    assert js.startswith("/**") and f"v{html.PLOTLY_VERSION}" in js[:200]
    assert "plotly.js (basic - minified)" in js[:200]
    for trace in ("scatter", "bar"):
        assert f'name:"{trace}"' in js
    for trace in ("heatmap", "candlestick"):  # only the full bundle registers these
        assert f'name:"{trace}"' not in js
    assert len(js.encode("utf-8")) < 1_300_000
    page = build_report_html(small_result())
    assert len(page.encode("utf-8")) < REPORT_LIMIT_BYTES
    assert len(page.encode("utf-8")) < html.REPORT_BUDGET_BYTES
    assert REPORT_LIMIT_BYTES == 5_000_000


@pytest.fixture
def fresh_bundle_cache() -> Iterator[None]:
    html.plotly_js.cache_clear()
    yield
    html.plotly_js.cache_clear()


def test_a_bundle_with_the_wrong_hash_is_never_inlined(
    monkeypatch: pytest.MonkeyPatch, fresh_bundle_cache: None
) -> None:
    monkeypatch.setattr(html, "PLOTLY_SHA256", "0" * 64)
    with pytest.raises(KestrelError, match="does not match"):
        plotly_js()


def test_an_unreadable_bundle_is_an_error(
    monkeypatch: pytest.MonkeyPatch, fresh_bundle_cache: None
) -> None:
    def broken(data: bytes) -> bytes:
        raise gzip.BadGzipFile("truncated")

    monkeypatch.setattr(html.gzip, "decompress", broken)
    with pytest.raises(KestrelError, match="unreadable"):
        plotly_js()


# --------------------------------------------------------------------------- the page


def test_unvalidated_report_is_provisional_with_a_grey_banner_first() -> None:
    page = build_report_html(small_result())
    main = body(page)
    assert main.index('<section id="verdict" class="banner none"') < main.index('id="metrics"')
    assert "Validation verdict: NOT VALIDATED" in main
    assert "provisional: not validated" in main
    assert main.count("Not available: no validation of this run.") >= 4
    positions = [main.index(marker) for marker in SECTION_ORDER]
    assert positions == sorted(positions), "sections out of the spec's order"


def test_validated_report_shows_the_verdict_banner_and_reasons() -> None:
    res = small_result()
    reasons = ["fail: deflated Sharpe 0.10 is below 0.90", "caution: <b>sharp</b> peak & more"]
    page = build_report_html(res, validation=validation_for(res, reasons=reasons))
    main = body(page)
    assert main.index('<section id="verdict" class="banner fail"') < main.index('id="metrics"')
    assert "Validation verdict: FAIL" in main
    assert "fail: deflated Sharpe 0.10 is below 0.90" in main
    assert "caution: &lt;b&gt;sharp&lt;/b&gt; peak &amp; more" in main  # escaped, never markup
    assert "<b>sharp</b>" not in main
    assert "provisional: not validated" not in main
    assert "Deflated Sharpe probability" in main
    assert "counted from the trial ledger" in main
    assert 'id="kestrel-chart-montecarlo"' in main
    assert "Pass: targets on 20 truncated bars equal the full run&#39;s." in main
    assert "Stressed costs (2.0x fees and slippage)" in main
    positions = [main.index(marker) for marker in SECTION_ORDER]
    assert positions == sorted(positions)


@pytest.mark.parametrize(("verdict", "label"), [("pass", "PASS"), ("caution", "CAUTION")])
def test_every_verdict_has_its_banner(verdict: str, label: str) -> None:
    res = small_result()
    page = build_report_html(res, validation=validation_for(res, verdict=verdict, reasons=[]))
    assert f'<section id="verdict" class="banner {verdict}"' in page
    assert f"Validation verdict: {label}" in page
    assert "Every check is inside its threshold." in page


def test_quick_validation_is_labelled() -> None:
    res = small_result()
    page = build_report_html(res, validation=validation_for(res, quick=True))
    assert "Quick validation (reduced resamples and windows)." in page


def test_a_validation_of_another_run_is_not_attached_and_says_why() -> None:
    res = small_result()
    other = validation_for(res, run_id="other", config_fingerprint="1" * 64, verdict="pass")
    page = build_report_html(res, validation=other)
    assert 'class="banner none"' in page and "Validation verdict: PASS" not in page
    assert "it was not attached" in page


def test_report_makes_no_external_reference() -> None:
    res = small_result()
    page = build_report_html(
        res,
        validation=validation_for(res),
        narrative="Prices rose.\n\nSee https://example.com/story for more.",
        headlines=[("Markets calm", "Wire", "https://news.example.com/a?b=c")],
        manifest=[{"series": "crypto/SYN1/USDT/1d", "source": "synthetic", "rows": 366}],
        provenance={"kestrel_version": "0.1.0", "git_sha": None, "git_dirty": False},
    )
    scripts = re.findall(r"<script>\n?(.*?)</script>", page, re.S)
    big = [s for s in scripts if len(s) > 100_000]
    assert len(big) == 1 and big[0].strip() == plotly_js().strip()
    narrative_urls = external_references(page)
    # The narrative is the owner's own text shown escaped: the only URL left is inside it.
    assert narrative_urls == ["https://example.com/story"]
    assert "news.example.com" in page  # the headline's host, as plain text
    assert "https://news.example.com" not in page  # never the link itself
    assert html.PLOTLY_CONFIG["showLink"] is False
    assert html.PLOTLY_CONFIG["showSendToCloud"] is False


def test_plain_report_has_no_url_at_all_outside_the_bundle() -> None:
    page = build_report_html(small_result(), validation=None)
    assert external_references(page) == []


def test_narrative_paragraphs_and_headlines_are_escaped() -> None:
    page = build_report_html(
        small_result(),
        narrative="  First  <i>para</i>.\n\n\n Second\n line.  ",
        headlines=[
            ("<script>x</script>", "Src", "ftp://ignored.example"),
            ("No link", "Src2", ""),
            "not a headline",  # type: ignore[list-item]
            ("too short",),  # type: ignore[list-item]
        ],
    )
    assert "<p>First &lt;i&gt;para&lt;/i&gt;.</p>" in page
    assert "<p>Second line.</p>" in page
    assert "&lt;script&gt;x&lt;/script&gt;" in page and "<script>x</script>" not in page
    assert "(Src)" in page and "(Src2)" in page
    assert "ignored.example" not in page
    assert build_report_html(small_result(), narrative="   ").count('id="narrative"') == 0


def test_unknown_display_zone_is_a_config_error() -> None:
    with pytest.raises(ConfigError, match="not a known time zone"):
        build_report_html(small_result(), display_tz="Mars/Olympus")


def test_display_zone_changes_the_times_shown() -> None:
    res = small_result()
    bkk = build_report_html(res, display_tz="Asia/Bangkok")
    utc = build_report_html(res, display_tz="UTC")
    assert "Times shown in Asia/Bangkok" in bkk and "+07" in bkk
    assert "Times shown in UTC" in utc and "+07" not in body(utc)


def test_trade_list_and_chart_are_capped_with_a_note(monkeypatch: pytest.MonkeyPatch) -> None:
    res = small_result()
    assert len(res.trades) > 5 and len(res.equity_curve) > 60
    monkeypatch.setattr(html, "MAX_TRADE_ROWS", 5)
    monkeypatch.setattr(html, "MAX_CHART_POINTS", 60)
    page = build_report_html(res)
    assert f"Showing the latest 5 of {fmt_int(len(res.trades))} fills" in page
    assert f"of {fmt_int(len(res.equity_curve))} bars" in page
    assert MAX_TRADE_ROWS == 1_000


def test_headline_reports_profit_factor_without_losses_and_halts() -> None:
    res = small_result()
    res.metrics["profit_factor"] = None
    res.metrics["n_round_trips"] = 3
    res.metrics["halts"] = [{"ts": "2024-03-01T00:00:00Z", "reason": "daily loss"}]
    page = build_report_html(res)
    assert "n/a (no losing round trips)" in page
    assert "Risk halts recorded" in page and "daily loss" in page
    assert "2024-03-01 07:00 +07" in page


def test_regimes_get_readable_labels() -> None:
    res = small_result()
    res.metrics["by_regime"] = {
        "trend_regime_200=1": {"sharpe": 1.2, "total_return": 0.1, "n_bars": 100},
        "vol_regime_20_250=2": {"sharpe": -0.4, "total_return": -0.02, "n_bars": 50},
        "custom=x": "not a mapping",
    }
    page = build_report_html(res)
    assert "Trend (200-bar SMA)" in page and "close above SMA" in page
    assert "Volatility (20-bar, ranked over 250)" in page and "high third" in page
    assert "custom" in page


def test_sensitivity_grid_list_and_walk_forward(monkeypatch: pytest.MonkeyPatch) -> None:
    res = small_result()
    grid = validation_for(
        res,
        sensitivity={
            "axes": ["fast", "slow"],
            "centre": 0.5,
            "min_neighbour": 0.1,
            "sharp_peak": True,
            "points": [
                {"params": {"fast": 10, "slow": 30}, "sharpe": 0.5},
                {"params": {"fast": 15, "slow": 30}, "sharpe": None},
                {"params": {"fast": 10, "slow": 40}, "sharpe": -0.2},
            ],
        },
        params={"fast": 10, "slow": 30},
        walk_forward={
            "mode": "anchored",
            "windows": [
                {
                    "is_start": "2024-01-01T00:00:00Z",
                    "is_end": "2024-06-30T00:00:00Z",
                    "oos_start": "2024-07-01T00:00:00Z",
                    "oos_end": "2024-09-30T00:00:00Z",
                    "is_sharpe": 1.0,
                    "oos_sharpe": 0.4,
                    "oos_return": 0.03,
                    "params": {"fast": 10},
                },
                "not a window",
            ],
            "is_sharpe_mean": 1.0,
            "oos_sharpe_mean": 0.4,
            "oos_is_ratio": 0.4,
            "fraction_positive_oos": 1.0,
        },
    )
    page = build_report_html(res, validation=grid)
    assert "0.50 (chosen)" in page and "invalid" in page and "-0.20" in page
    assert "Sharp peak" in page
    assert "Mode anchored" in page and "2024-07-01 07:00 +07" in page and "fast=10" in page
    listed = validation_for(
        res,
        sensitivity={"axes": ["fast"], "points": [{"params": {"fast": 10}, "sharpe": 0.5}]},
    )
    assert "fast=10" in build_report_html(res, validation=listed)
    empty = validation_for(res, sensitivity={"axes": [], "points": []})
    assert "No sensitivity points were reported." in build_report_html(res, validation=empty)


def test_robustness_panel_reports_a_failed_audit_and_missing_parts() -> None:
    res = small_result()
    doc = validation_for(
        res,
        lookahead_audit={
            "passed": False,
            "n_bars_checked": 12,
            "first_mismatch_ts": "2024-05-01T00:00:00Z",
        },
        trials={"n_trials": 3, "source": "cli", "sharpe_variance": 0.04},
        memorisation={
            "flagged": True,
            "retained": 0.1,
            "reason": "memorised",
            "resampled_sharpes": [],
        },
        checks={"implausible": True, "implausible_reason": "Sharpe above 5"},
    )
    page = build_report_html(res, validation=doc)
    assert "Fail: first mismatch at 2024-05-01 07:00 +07 (12 bars checked)." in page
    assert "counted from the --n-trials flag" in page and "0.0400" in page
    assert "memorised" in page and "Sharpe above 5" in page
    bare = {
        k: v for k, v in validation_for(res).items() if k not in ("cost_stress", "lookahead_audit")
    }
    bare["monte_carlo"] = {"median_max_drawdown": None, "p05_max_drawdown": None}
    page = build_report_html(res, validation=bare)
    assert page.count("Not reported by this validation file.") == 2
    assert 'id="kestrel-chart-montecarlo"' not in page


def test_purged_cv_panel_from_diagnostics() -> None:
    res = small_result()
    diag = {
        "method": "purged_kfold",
        "n_splits": 3,
        "label_horizon": 5,
        "embargo": 2,
        "n_samples": 900,
        "n_timestamps": 300,
        "mean_rank_ic": 0.0123,
        "folds": [
            {"fold": 1, "test_start": "2024-01-01", "test_end": "2024-04-01", "n_train": 600,
             "n_test": 300, "n_test_timestamps": 100, "rank_ic": 0.02},
            "skip me",
        ],
    }  # fmt: skip
    page = build_report_html(res, diagnostics=diag)
    assert 'id="purged-cv"' in page and "0.012" in page and "2024-04-01 07:00 +07" in page
    none = build_report_html(res, diagnostics={"folds": [], "reason": "too few rows"})
    assert "No folds: too few rows." in none
    assert 'id="purged-cv"' not in build_report_html(res, diagnostics={"other": 1})


def test_manifest_and_provenance_shapes() -> None:
    res = small_result()
    rows = [{"series": "b", "source": "x", "rows": 2, "sha256": "a" * 64, "first": "2024-01-01"}]
    page = build_report_html(res, manifest=rows)
    assert "aaaaaaaaaaaaaaaa" in page and 'title="' + "a" * 64 in page
    entries = {"entries": {"crypto/X/1d": {"source": "fixtures", "rows": 3}, "bad": 1}}
    assert "crypto/X/1d" in build_report_html(res, manifest=entries)
    listed = {"rows": [{"key": "k1", "source": "s"}, "junk"]}
    assert "k1" in build_report_html(res, manifest=listed)
    dumped = build_report_html(res, manifest={"note": "free form"})
    assert "free form" in dumped
    assert "No data manifest was recorded" in build_report_html(res)
    prov = {
        "kestrel_version": "0.1.0",
        "git_dirty": True,
        "git_sha": None,
        "packages": {"pandas": "3.0", "numpy": "2.0"},
        "extra_field": {"z": 1},
        "run_id": "ignored",
    }
    page = build_report_html(res, provenance=prov)
    assert "numpy 2.0, pandas 3.0" in page and "extra_field" in page and "<code>yes</code>" in page
    assert "No run.json was recorded for this run." in build_report_html(res)


def test_a_result_without_bars_renders_without_charts() -> None:
    res = small_result()
    res.equity_curve = res.equity_curve.iloc[:1]
    res.trades = res.trades.iloc[:0]
    page = build_report_html(res)
    assert "No fills." in page
    assert plotly_js() not in page  # no chart, so no bundle


# --------------------------------------------------------------------------- files


def test_d24_report_byte_identical_renders(tmp_path: Path) -> None:
    """D24 (report half): no wall-clock value, so the same inputs give the same bytes."""
    res = small_result()
    early = validation_for(res, generated_at="2026-01-01T00:00:00+00:00")
    late = validation_for(res, generated_at="2026-12-31T23:59:59+00:00")
    a = render_report(res, tmp_path / "a" / "report.html", validation=early).read_bytes()
    b = render_report(small_result(), tmp_path / "b" / "report.html", validation=late).read_bytes()
    assert a == b
    assert b"2026-01-01" not in a and b"2026-12-31" not in a
    assert b"\r\n" not in a


def test_report_at_the_size_limit_is_refused_and_nothing_written(tmp_path: Path) -> None:
    target = tmp_path / "run" / "report.html"
    with pytest.raises(ReportTooLargeError, match="nothing was written"):
        html._write_checked("x" * REPORT_LIMIT_BYTES, target)
    assert not target.exists()
    html._write_checked("x" * (REPORT_LIMIT_BYTES - 1), target)  # one byte under is allowed
    assert target.stat().st_size == REPORT_LIMIT_BYTES - 1
    assert issubclass(ReportTooLargeError, KestrelError)


def test_write_run_report_saves_everything_and_renders_from_disk(tmp_path: Path) -> None:
    res = small_result()
    folder = tmp_path / res.run_id
    path = write_run_report(
        res,
        folder,
        validation=validation_for(res),
        manifest=[{"series": "crypto/SYN1/USDT/1d", "rows": 366}],
        provenance={"kestrel_version": "0.1.0", "config_fingerprint": "abc"},
        diagnostics={"folds": []},
        narrative="Plain words.",
        headlines=[("Title", "Source", "https://example.com/x")],
    )
    assert path == folder / "report.html"
    for name in (
        "result.json", "equity.parquet", "trades.parquet", "validation.json",
        "data_manifest.json", "run.json", "diagnostics.json", "narrative.json", "metrics.json",
    ):  # fmt: skip
        assert (folder / name).is_file(), name
    first = path.read_bytes()
    path.unlink()
    again = load_and_render(folder)
    assert again.read_bytes() == first  # D09 library half: regenerate from disk, same bytes
    run_json = json.loads((folder / "run.json").read_text(encoding="utf-8"))
    assert run_json["run_id"] == res.run_id
    metrics = json.loads((folder / "metrics.json").read_text(encoding="utf-8"))
    assert metrics["verdict"] == "fail"
    manifest_doc = json.loads((folder / "data_manifest.json").read_text(encoding="utf-8"))
    assert manifest_doc == {"rows": [{"rows": 366, "series": "crypto/SYN1/USDT/1d"}]}


def test_write_run_report_with_a_mapping_manifest_and_bad_manifest(tmp_path: Path) -> None:
    res = small_result()
    write_run_report(res, tmp_path / "m", manifest={"entries": {}})
    assert json.loads((tmp_path / "m" / "data_manifest.json").read_text()) == {"entries": {}}
    with pytest.raises(ConfigError, match="manifest must be rows or a mapping"):
        write_run_report(res, tmp_path / "bad", manifest=42)


def test_load_and_render_needs_a_saved_result(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="no saved backtest result"):
        load_and_render(tmp_path)


def test_load_and_render_notes_an_unreadable_file_and_takes_a_zone(tmp_path: Path) -> None:
    res = small_result()
    folder = tmp_path / "run"
    write_run_report(res, folder, validation=validation_for(res))
    (folder / "validation.json").write_text("{ not json", encoding="utf-8")
    out = load_and_render(folder, display_tz="UTC", out_path=tmp_path / "other.html")
    page = out.read_text(encoding="utf-8")
    assert out == tmp_path / "other.html"
    assert "validation.json could not be read (JSONDecodeError), so it is not shown" in page
    assert "Times shown in UTC" in page and 'class="banner none"' in page


# --------------------------------------------------------------------------- live report


class FakeStore:
    """The read methods of the state store that :func:`render_live_report` uses."""

    def __init__(self) -> None:
        stamps = pd.date_range("2024-03-01", periods=6, freq="1h", tz="UTC")
        self.rows = [(ts.isoformat(), 10_000.0 + 10 * i, 5_000.0) for i, ts in enumerate(stamps)]
        self.fills: list[dict[str, Any]] = [
            {"ts": stamps[1].isoformat(), "symbol": "BTC/USDT", "side": "buy", "qty": 0.1,
             "price": 50_000.0, "fee": 5.0, "reason": "signal"},
            {"ts": stamps[4].isoformat(), "symbol": "BTC/USDT", "side": "sell", "qty": 0.1,
             "price": 51_000.0, "fee": 5.1, "reason": "signal"},
        ]  # fmt: skip

    def equity_frame(self, run_id: str) -> list[tuple[str, float, float]]:
        return list(self.rows)

    def status(self) -> dict[str, Any]:
        return {"run_id": "paper-1", "strategy": "sma_cross", "market": "crypto"}

    def recent_trades(self, n: int) -> list[dict[str, Any]]:
        return list(reversed(self.fills))


class FakeStoreWithSince(FakeStore):
    """The current store: fills since a time (``trades_since``) as well as the latest ones."""

    def trades_since(self, ts: datetime) -> list[dict[str, Any]]:
        return list(self.fills)


def test_live_report_is_a_paper_record(tmp_path: Path) -> None:
    res = small_result()
    out = render_live_report(
        FakeStoreWithSince(), "paper-1", tmp_path / "live.html", "Asia/Bangkok",
        validation=validation_for(res, verdict="pass", reasons=[]),
    )  # fmt: skip
    page = out.read_text(encoding="utf-8")
    assert "kestrel paper trading report: sma_cross" in page
    assert "Paper trading record read from the state store" in page
    assert 'class="banner pass"' in page and f"<code>{res.run_id}</code>" in page
    assert "BTC/USDT" in page and external_references(page) == []


def test_live_report_without_verdict_or_trades_since(tmp_path: Path) -> None:
    page = render_live_report(FakeStore(), "other-run", tmp_path / "l.html").read_text()
    assert "No validation verdict is attached to this paper run." in page
    assert "BTC/USDT" in page  # fills from recent_trades
    assert "kestrel paper trading report: paper" in page  # status describes another run


def test_live_report_needs_a_run_id_and_a_path(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="needs run_id and out_path"):
        render_live_report(FakeStoreWithSince(), "paper-1", None)


def test_live_report_accepts_a_runner_for_the_old_call(tmp_path: Path) -> None:
    class Cfg:
        display_tz = "UTC"

    class Clock:
        def now(self) -> datetime:
            return datetime(2024, 3, 8, tzinfo=UTC)

    class Runner:
        store = FakeStoreWithSince()
        run_id = "paper-1"
        cfg = Cfg()
        clock = Clock()
        reports_dir = tmp_path / "reports"

    out = render_live_report(Runner())
    assert out == tmp_path / "reports" / "paper-1" / "live-20240308.html"
    assert "Times shown in UTC" in out.read_text(encoding="utf-8")
