"""Spec 9 "Determinism" and D24: the same config and data give byte-identical reports, even when
the validations behind them were generated at different wall-clock times."""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from pathlib import Path

import pytest

from kestrel import wiring
from kestrel.clock import SimClock
from tests.helpers import init_project
from tests.integration.cli.cliutil import jok, write_short_config


def validated_run(folder: Path, when: datetime, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A fresh project in ``folder``: backtest and quick validation with the clock at ``when``."""
    project = init_project(folder)
    os.chdir(project)
    short = write_short_config(project)
    monkeypatch.setattr(wiring, "build_clock", lambda: SimClock(when))
    out = jok("validate", "--config", short, "--quick")
    return project / out["out_dir"]


def test_d24_two_validated_runs_give_identical_reports(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """D24: ``generated_at`` inside the validation and the HTML made every report differ."""
    first = validated_run(tmp_path / "a", datetime(2026, 1, 5, 9, 0, tzinfo=UTC), monkeypatch)
    second = validated_run(tmp_path / "b", datetime(2027, 6, 1, 17, 30, tzinfo=UTC), monkeypatch)
    assert first.name == second.name  # same config, same run id
    stamps = [
        json.loads((run / "validation.json").read_text(encoding="utf-8"))["generated_at"]
        for run in (first, second)
    ]
    assert stamps[0].startswith("2026-01-05") and stamps[1].startswith("2027-06-01")
    for name in ("report.html", "metrics.json"):
        assert (first / name).read_bytes() == (second / name).read_bytes(), name
    page = (first / "report.html").read_text(encoding="utf-8")
    assert "2026-01-05" not in page and "2027-06-01" not in page
