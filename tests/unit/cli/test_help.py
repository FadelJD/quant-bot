"""Spec 14: every command has ``--help`` with an example; read commands take ``--json``; the AI
commands are absent without a config that enables them and a key (spec 15)."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest
import typer.main

from kestrel import __version__, cli
from tests.helpers import run_cli

SPEC_COMMANDS = {
    "init",
    "doctor",
    "data fetch",
    "data check",
    "backtest",
    "validate",
    "sweep",
    "run",
    "halt",
    "resume",
    "state show",
    "report",
    "strategies list",
    "strategies schema",
}
"""The command table of spec section 14 (``explain`` and ``strategies describe`` are optional)."""

READ_COMMANDS = {
    "doctor",
    "data check",
    "features list",
    "strategies list",
    "strategies schema",
    "config show",
    "config validate",
    "trials",
    "state show",
    "report",
}
"""Commands that only read; spec 14: ``--json`` on read commands prints machine-readable output."""


def command_paths() -> list[str]:
    """Every command and group of the CLI, as space-joined paths (``data fetch``)."""
    paths: list[str] = []

    def walk(cmd: Any, prefix: list[str]) -> None:
        for name, sub in sorted((getattr(cmd, "commands", None) or {}).items()):
            paths.append(" ".join([*prefix, name]))
            walk(sub, [*prefix, name])

    walk(typer.main.get_command(cli.app), [])
    return paths


PATHS = command_paths()
GROUPS = {"data", "features", "strategies", "config", "state"}


def test_every_spec_command_exists() -> None:
    assert set(PATHS) >= SPEC_COMMANDS, sorted(SPEC_COMMANDS - set(PATHS))
    assert set(PATHS) >= READ_COMMANDS


@pytest.mark.parametrize("path", PATHS)
def test_every_command_has_help_with_an_example(path: str) -> None:
    result = run_cli(*path.split(), "--help")
    assert result.exit_code == 0, result.output
    assert result.stdout.startswith("Usage: ")
    if path not in GROUPS:
        assert "For example:" in result.stdout, f"`kestrel {path} --help` has no example"
        assert f"kestrel {path}" in result.stdout.split("For example:", 1)[1]


@pytest.mark.parametrize("path", sorted(READ_COMMANDS))
def test_read_commands_offer_json(path: str) -> None:
    result = run_cli(*path.split(), "--help")
    assert "--json" in result.stdout


def test_root_help_lists_every_top_level_command() -> None:
    result = run_cli("--help")
    assert result.exit_code == 0
    for name in {p.split()[0] for p in PATHS}:
        assert name in result.stdout
    assert "Paper only" in result.stdout


def test_no_arguments_prints_help() -> None:
    result = run_cli()
    assert "Usage: " in result.output
    assert result.exit_code in (0, 2)  # click's no_args_is_help exit code differs by version


def test_version_works_without_a_command() -> None:
    result = run_cli("--version")
    assert result.exit_code == 0
    assert result.stdout.strip() == f"kestrel {__version__}"


def test_help_creates_nothing() -> None:
    before = sorted(os.listdir("."))
    run_cli("--help")
    run_cli("backtest", "--help")
    assert sorted(os.listdir(".")) == before


def test_ai_commands_are_absent_without_a_config_and_a_key(tmp_path: Path) -> None:
    """Spec 15: with no key every AI feature is absent from the CLI help."""
    assert cli.AI_COMMANDS is False
    assert "explain" not in PATHS and "strategies describe" not in PATHS
    assert "explain" not in run_cli("--help").stdout
    assert "describe" not in run_cli("strategies", "--help").stdout
    assert run_cli("explain", "--run-id", "x").exit_code == 2  # click: no such command
    assert cli._register_ai_commands([]) is False
    missing = tmp_path / "missing.yaml"
    assert cli._register_ai_commands(["backtest", "--config", str(missing)]) is False


def test_argv_config_reads_both_spellings() -> None:
    assert cli._argv_config(["backtest", "--config", "a.yaml"]) == "a.yaml"
    assert cli._argv_config(["--config=b.yaml", "x"]) == "b.yaml"
    assert cli._argv_config(["backtest", "--config"]) is None
    assert cli._argv_config([]) is None
