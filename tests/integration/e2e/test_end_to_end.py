"""Spec 17, integration: ``data fetch`` (fixtures) then ``backtest`` then ``validate`` then
``report``; the report exists, is under 5 MB, carries the verdict banner and no external URL, is
byte-identical when rendered twice, and ``metrics.json`` matches a golden file within 1e-9.
Spec 10 and 14 along the way: ``kestrel run`` refuses without a verdict and with ``fail``."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from markupsafe import escape

from kestrel import wiring
from kestrel.validation.schema import check_validation_result
from tests.helpers import run_cli
from tests.integration.e2e.pipeline import (
    CONFIG,
    GOLDEN_METRICS,
    cli_json,
    differences,
    prepare_project,
    run_pipeline,
)
from tests.unit.reporting.results import external_references

pytestmark = pytest.mark.slow


def refuse_to_build_a_runner(*args: Any, **kwargs: Any) -> Any:
    raise AssertionError("the run gate let a paper loop start")


def test_end_to_end_fixtures_pipeline_matches_golden(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = prepare_project(tmp_path / "project")
    monkeypatch.chdir(project)
    monkeypatch.setattr(wiring, "build_runner", refuse_to_build_a_runner)

    no_verdict = run_cli("run", "--config", CONFIG)
    assert no_verdict.exit_code == 1 and "no validation verdict" in no_verdict.stderr

    out = run_pipeline(project)

    # data fetch: the five fixture pairs, two years of daily bars, read once.
    assert out.fetch["source"] == "fixtures" and out.fetch["fetches"] == 5
    assert [s["bars"] for s in out.fetch["series"]] == [731] * 5
    assert cli_json("data", "fetch", "--config", CONFIG)["fetches"] == 0

    # backtest, then validate: the same run (same config fingerprint), now with a full verdict.
    assert out.backtest["verdict"] is None
    assert out.validate["run_id"] == out.backtest["run_id"]
    assert out.validate["quick"] is False and out.validate["verdict"] == "fail"
    validation = json.loads((out.run_dir / "validation.json").read_text(encoding="utf-8"))
    assert check_validation_result(validation) == []

    # the run gate: a fail verdict refuses (exit 1) and names the override.
    refused = run_cli("run", "--config", CONFIG)
    assert refused.exit_code == 1
    assert "verdict for this config is FAIL" in refused.stderr
    assert "--i-understand-this-is-overfit" in refused.stderr

    # report: regenerated from the run folder, byte-identical twice and to validate's render.
    report = out.run_dir / "report.html"
    assert out.report == {"run_id": out.validate["run_id"], "report": out.validate["report"]}
    first = report.read_bytes()
    second_doc = cli_json("report", "--run-id", out.validate["run_id"])
    assert second_doc["report"] == out.validate["report"]
    assert report.read_bytes() == first
    report.unlink()
    cli_json("report", "--run-id", out.validate["run_id"])
    assert report.read_bytes() == first

    # the report: under 5 MB, verdict banner first, no external URL.
    assert len(first) < 5_000_000
    page = first.decode("utf-8")
    main = page[page.index("<main>") :]
    assert main.index('<section id="verdict" class="banner fail"') < main.index('id="metrics"')
    assert "Validation verdict: FAIL" in main
    assert validation["reasons"]
    for reason in validation["reasons"]:
        assert f"<li>{escape(reason)}</li>" in main
    assert external_references(page) == []

    # metrics.json: the golden file, within 1e-9.
    golden = json.loads(GOLDEN_METRICS.read_text(encoding="utf-8"))
    problems = differences(out.metrics, golden)
    assert not problems, "metrics.json differs from the golden file:\n" + "\n".join(problems[:20])
    assert out.metrics["validation"]["quick"] is False

    # a later backtest of the same config reuses the full verdict, never a quick one.
    again = cli_json("backtest", "--config", CONFIG)
    assert again["run_id"] == out.validate["run_id"]
    assert again["verdict"] == "fail" and again["quick"] is False
    assert not differences(out.metrics, golden)


def test_golden_comparison_catches_a_drift() -> None:
    golden = json.loads(GOLDEN_METRICS.read_text(encoding="utf-8"))
    assert differences(golden, golden) == []
    nudged = json.loads(GOLDEN_METRICS.read_text(encoding="utf-8"))
    nudged["metrics"]["sharpe"] += 1e-6
    assert differences(nudged, golden) == [
        f"$.metrics.sharpe: {nudged['metrics']['sharpe']!r} != {golden['metrics']['sharpe']!r} "
        "(tolerance 1e-09)"
    ]
    within = json.loads(GOLDEN_METRICS.read_text(encoding="utf-8"))
    within["metrics"]["sharpe"] += 1e-12
    assert differences(within, golden) == []
    renamed = dict(golden, extra=1)
    del renamed["run_id"]
    assert differences(renamed, golden) == [
        "$: missing key 'run_id'",
        "$: unexpected key 'extra'",
    ]
    assert differences({"a": [1, 2]}, {"a": [1]}) == ["$.a: length 2 != 1"]
    assert differences({"a": True}, {"a": 1}) == ["$.a: True != 1"]
    assert differences({"a": "x"}, {"a": "y"}) == ["$.a: 'x' != 'y'"]
    assert differences({"n": 3}, {"n": 4}) == ["$.n: 3 != 4"]
