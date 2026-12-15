"""``backtest``, ``validate``, ``sweep``, ``trials`` and ``report`` from a fresh project, on the
quickstart's synthetic bars cut to 2024 (spec 14; D04, D09)."""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from kestrel import wiring
from kestrel.backtest import Backtester
from kestrel.backtest import runner as backtest_runner
from kestrel.config import load_run_config
from kestrel.validation.schema import check_validation_result
from tests.integration.cli.cliutil import (
    QUICKSTART,
    fails,
    jok,
    ok,
    one_document,
    read_json,
    write_short_config,
)


@pytest.fixture
def short(kestrel_project: Path) -> str:
    return write_short_config(kestrel_project)


def test_d04_strategy_override_uses_its_own_params(kestrel_project: Path, short: str) -> None:
    """D04: ``--strategy X`` used to keep the config's params for another strategy and fail."""
    blocks = load_run_config(kestrel_project / short).strategy.params_by_name
    out = jok("backtest", "--config", short, "--strategy", "boll_revert", "--no-validate")
    assert out["strategy"] == "boll_revert"
    assert {k: out["params"][k] for k in blocks["boll_revert"]} == blocks["boll_revert"]
    assert "fast" not in out["params"] and "slow" not in out["params"]
    metrics = read_json(kestrel_project / out["out_dir"] / "metrics.json")
    assert metrics["strategy"] == "boll_revert"
    assert metrics["config"]["strategy"]["params"] == blocks["boll_revert"]
    shown = jok("config", "show", "--config", short, "--strategy", "boll_revert")
    assert out["config_fingerprint"] == shown["fingerprint"]  # verdicts and run gate share it
    sma = jok("backtest", "--config", short, "--no-validate")
    assert {k: sma["params"][k] for k in blocks["sma_cross"]} == blocks["sma_cross"]
    assert sma["run_id"] != out["run_id"]
    fails(1, "backtest", "--config", short, "--strategy", "no_such_strategy")


def test_backtest_runs_a_quick_validation_by_default(kestrel_project: Path, short: str) -> None:
    """Decision B06: ``backtest`` attaches a quick validation of the run (``--no-validate``)."""
    out = jok("backtest", "--config", short)
    assert out["verdict"] in ("pass", "caution", "fail") and out["quick"] is True
    assert out["trials"].startswith("n_trials")
    folder = kestrel_project / out["out_dir"]
    for name in ("report.html", "metrics.json", "run.json", "result.json", "validation.json",
                 "data_manifest.json"):  # fmt: skip
        assert (folder / name).is_file(), name
    validation = read_json(folder / "validation.json")
    assert check_validation_result(validation) == [] and validation["quick"] is True
    metrics = read_json(folder / "metrics.json")
    assert metrics["verdict"] == out["verdict"] and metrics["provisional"] is False
    run_json = read_json(folder / "run.json")
    assert run_json["config_fingerprint"] == out["config_fingerprint"]
    assert run_json["data_fingerprint"] == out["data_fingerprint"]
    trials = jok("trials", "--strategy", "sma_cross")
    assert trials["trials"] == {"sma_cross": 1}
    assert {r["kind"] for r in trials["runs"]} >= {"backtest", "validation"}
    human = ok("backtest", "--config", short).stdout
    assert f"sma_cross: {out['run_id']}" in human
    assert "verdict: " in human and "(quick)" in human and "n_trials" in human
    assert f"report: {out['report']}" in human


def test_backtest_options(kestrel_project: Path) -> None:
    out = jok(
        "backtest", "--config", QUICKSTART, "--no-validate", "--enforce-halts",
        "--from", "2024-03-01", "--to", "2024-09-30", "--show-config",
    )  # fmt: skip
    assert out["verdict"] is None and out["quick"] is None and out["reasons"] == []
    folder = kestrel_project / out["out_dir"]
    assert not (folder / "validation.json").exists()
    metrics = read_json(folder / "metrics.json")
    assert metrics["config"]["risk"]["backtest_halts"] == "enforce"
    assert metrics["config"]["backtest"]["start"] == "2024-03-01"
    assert metrics["config"]["backtest"]["end"] == "2024-09-30"
    assert metrics["provisional"] is True
    human = ok("backtest", "--config", QUICKSTART, "--no-validate", "--show-config",
               "--from", "2024-03-01", "--to", "2024-09-30")  # fmt: skip
    assert human.stdout.startswith("# resolved config, fingerprint ")
    assert "verdict: not validated (provisional numbers); run `kestrel validate`" in human.stdout
    fails(1, "backtest", "--config", QUICKSTART, "--from", "2024-09-30", "--to", "2024-03-01")


def test_validate_quick_with_a_trial_count(kestrel_project: Path, short: str) -> None:
    out = jok("validate", "--config", short, "--quick", "--n-trials", "7")
    assert out["quick"] is True
    assert check_validation_result(out["validation"]) == []
    assert out["validation"]["trials"] == {**out["validation"]["trials"], "n_trials": 7,
                                           "source": "cli"}  # fmt: skip
    folder = kestrel_project / out["out_dir"]
    report = (folder / "report.html").read_text(encoding="utf-8")
    assert f"Validation verdict: {out['verdict'].upper()}" in report
    human = ok("validate", "--config", short, "--quick").stdout
    assert f"sma_cross validation: {out['run_id']}" in human and "verdict: " in human
    fails(2, "validate", "--config", short, "--n-trials", "0")  # click: out of range


def test_sweep_writes_csv_heatmap_and_ledger_rows(kestrel_project: Path, short: str) -> None:
    out = jok("sweep", "--config", short, "--param", "fast=5:10:5", "--param", "slow=30",
              "--jobs", "1")  # fmt: skip
    assert out["n_points"] == out["n_trials"] == 2 and out["jobs"] == 1 and out["n_errors"] == 0
    assert out["axes"] == {"fast": [5, 10], "slow": [30]}
    lines = (kestrel_project / out["csv"]).read_text(encoding="utf-8").splitlines()
    assert lines[0] == "fast,slow,sharpe,total_return,max_drawdown,n_trades,n_round_trips,error"
    assert len(lines) == 3
    heat = (kestrel_project / out["heatmap"]).read_text(encoding="utf-8")
    assert "<table>" in heat and "Sharpe" in heat and "http" not in heat
    assert jok("trials", "--strategy", "sma_cross")["trials"]["sma_cross"] == 2
    human = ok("sweep", "--config", short, "--param", "fast=5,7", "--jobs", "1").stdout
    assert "grid size 2 (0 invalid) on 1 worker(s): n_trials 2" in human
    assert "csv: " in human and "heatmap: " in human
    bad = fails(1, "sweep", "--config", short, "--param", "fast=5:1:1")
    assert "lo <= hi" in bad.stderr


def test_sweep_on_workers_gives_the_same_rows(
    kestrel_project: Path, short: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``--jobs 2`` hands the points to a pool; the rows equal an inline run's.

    Threads stand in for processes: forking a multi-threaded test worker can deadlock.
    """
    inline = jok("sweep", "--config", short, "--param", "fast=5,7", "--jobs", "1")
    monkeypatch.setattr(wiring, "ProcessPoolExecutor", ThreadPoolExecutor)
    pooled = jok("sweep", "--config", short, "--param", "fast=5,7", "--jobs", "2")
    assert pooled["jobs"] == 2 and pooled["rows"] == inline["rows"]
    default = jok("sweep", "--config", short, "--param", "fast=5,7")
    assert 1 <= default["jobs"] <= 2


def test_sweep_lists_an_invalid_point_without_recording_it(
    kestrel_project: Path, short: str
) -> None:
    out = jok("sweep", "--config", short, "--param", "fast=10,40", "--param", "slow=30",
              "--jobs", "1")  # fmt: skip
    assert out["n_points"] == 2 and out["n_errors"] == 1
    invalid = [r for r in out["rows"] if r["error"]]
    assert len(invalid) == 1 and invalid[0]["fast"] == 40
    assert jok("trials", "--strategy", "sma_cross")["trials"]["sma_cross"] == 1


def test_trials_view_filter_and_reset(kestrel_project: Path, short: str) -> None:
    jok("backtest", "--config", short, "--no-validate")
    jok("backtest", "--config", short, "--strategy", "boll_revert", "--no-validate")
    only = jok("trials", "--strategy", "boll_revert", "--limit", "5")
    assert list(only["trials"]) == ["boll_revert"]
    assert only["runs"] and all(r["strategy"] == "boll_revert" for r in only["runs"])
    assert only["ledger"] == "state/ledger.db"
    human = ok("trials").stdout
    assert "sma_cross" in human and "boll_revert" in human and "latest runs" in human
    refused = fails(1, "trials", "reset", "--strategy", "boll_revert")
    assert "less strict" in refused.stderr and "--yes" in refused.stderr
    done = jok("trials", "reset", "--strategy", "boll_revert", "--yes")
    assert done["deleted"] == 1 and "less strict" in done["warning"]
    assert jok("trials")["trials"].get("boll_revert", 0) == 0
    said = ok("trials", "reset", "--strategy", "sma_cross", "--yes")
    assert "deleted 1 recorded run(s) of sma_cross" in said.stdout
    assert "warning: resetting the trial ledger for sma_cross" in said.stderr


def test_d09_report_run_id_regenerates(
    kestrel_project: Path, short: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """D09: ``kestrel report --run-id`` re-renders from the run folder without running again."""
    out = jok("backtest", "--config", short)
    report = kestrel_project / out["report"]
    first = report.read_bytes()
    report.unlink()

    def no_rerun(*args: object, **kwargs: object) -> object:
        raise AssertionError("kestrel report ran a backtest")

    monkeypatch.setattr(Backtester, "run", no_rerun)
    monkeypatch.setattr(backtest_runner, "run_backtest", no_rerun)
    again = jok("report", "--run-id", out["run_id"])
    assert again == {"run_id": out["run_id"], "report": out["report"]}
    assert report.read_bytes() == first
    human = ok("report", "--run-id", out["run_id"], "--reports-dir", "reports")
    assert human.stdout.strip() == f"report: {out['report']}"
    assert report.read_bytes() == first
    utc = ok("report", "--run-id", out["run_id"], "--display-tz", "UTC", "--config", short)
    assert "Times shown in UTC" in report.read_text(encoding="utf-8") and utc.exit_code == 0
    missing = fails(1, "report", "--run-id", "no-such-run")
    assert "no run folder reports/no-such-run" in missing.stderr
    fails(1, "report", "--run-id", "../escape")
    (kestrel_project / "reports" / "empty-run").mkdir()
    assert "no saved backtest result" in fails(1, "report", "--run-id", "empty-run").stderr


def test_report_json_failure_is_one_document(kestrel_project: Path) -> None:
    doc = one_document(fails(1, "report", "--run-id", "nope", "--json").stdout)
    assert doc["ok"] is False and doc["error"] == "ConfigError" and doc["exit_code"] == 1


def test_human_backtest_output_lists_banners(kestrel_project: Path, short: str) -> None:
    text = (kestrel_project / short).read_text(encoding="utf-8")
    (kestrel_project / "configs" / "close.yaml").write_text(
        text + "\n# diagnostics only\n", encoding="utf-8"
    )
    cfg = load_run_config(kestrel_project / "configs" / "close.yaml")
    raw = json.loads(cfg.model_dump_json())
    raw["backtest"]["fill_at"] = "this_close"
    (kestrel_project / "configs" / "close.yaml").write_text(json.dumps(raw), encoding="utf-8")
    human = ok("backtest", "--config", "configs/close.yaml", "--no-validate").stdout
    assert "note: " in human and "this_close" in human
