"""D26: with ``--json`` stdout holds exactly one JSON document; log lines go to stderr (and the
daily log file), never to stdout. Spec 14: ``--json`` on read commands prints machine-readable
output."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from tests.helpers import run_cli
from tests.integration.cli.cliutil import QUICKSTART, jok, one_document, write_short_config


def test_d26_json_is_one_document(kestrel_project: Path) -> None:
    """D26: log lines on stdout made ``--json`` output invalid JSON."""
    short = write_short_config(kestrel_project)
    fetched = run_cli("data", "fetch", "--config", short, "--json")
    assert fetched.exit_code == 0
    assert one_document(fetched.stdout)["fetches"] == 2
    assert '"event": "fetch"' in fetched.stderr  # the logs exist, on stderr
    assert '"event"' not in fetched.stdout
    assert list((kestrel_project / "logs").glob("kestrel-*.jsonl"))
    backtest = jok("backtest", "--config", short, "--no-validate")
    kept = jok("run", "--rehearse", "1d", "--config", QUICKSTART, "--keep-state", "kept",
               "--start", "2025-03-03")  # fmt: skip
    commands: list[tuple[str, ...]] = [
        ("doctor", "--offline"),
        ("data", "check", "--config", short),
        ("features", "list"),
        ("strategies", "list"),
        ("strategies", "schema", "sma_cross"),
        ("config", "show", "--config", short),
        ("config", "validate"),
        ("trials",),
        ("state", "show", "--state-dir", "kept/state"),
        ("report", "--run-id", backtest["run_id"]),
        ("backtest", "--config", short, "--no-validate", "--show-config"),
        ("sweep", "--config", short, "--param", "fast=5", "--jobs", "1"),
        ("halt", "--reason", "check", "--state-dir", "kept/state"),
        ("resume", "--reason", "check", "--state-dir", "kept/state"),
        ("state", "export", "backup.db", "--state-dir", "kept/state"),
        ("trials", "reset", "--strategy", "boll_revert", "--yes"),
        ("init", "--path", "."),
    ]
    docs: dict[str, Any] = {}
    errs: dict[str, str] = {}
    for args in commands:
        result = run_cli(*args, "--json")
        label = " ".join(args)
        assert result.exit_code == 0, f"{label}: {result.output}"
        docs[label] = one_document(result.stdout)  # exactly one document, ASCII
        errs[label] = result.stderr
        assert '"event": ' not in result.stdout, f"{label}: a log line reached stdout"
    assert kept["ok"] is True
    assert isinstance(docs["features list"], list) and isinstance(docs["strategies list"], list)
    assert docs["report --run-id " + backtest["run_id"]]["run_id"] == backtest["run_id"]
    shown = errs[f"backtest --config {short} --no-validate --show-config"]
    assert shown.startswith("# resolved config")  # --show-config moves to stderr


def test_json_failures_are_one_document_too(kestrel_project: Path) -> None:
    for args, code in (
        (("backtest", "--config", "missing.yaml"), 1),
        (("state", "show"), 1),
        (("report", "--run-id", "nope"), 1),
        (("data", "check", "--config", "configs/missing.yaml"), 1),
        (("run", "--rehearse", "0d", "--config", QUICKSTART), 1),
    ):
        result = run_cli(*args, "--json")
        assert result.exit_code == code, result.output
        doc = one_document(result.stdout)
        assert doc["ok"] is False and doc["exit_code"] == code


def test_strategies_schema_always_prints_json(kestrel_project: Path) -> None:
    plain = run_cli("strategies", "schema", "sma_cross")
    assert one_document(plain.stdout)["title"]
