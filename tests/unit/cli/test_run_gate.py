"""``kestrel run`` refuses without a validation verdict and with a ``fail`` one (spec 10 and 14;
decision B07: stricter than the spec, a missing verdict and a quick-only verdict are refused too).

Verdicts are written as schema-2 ``validation.json`` files keyed to the exact config fingerprint,
as ``kestrel validate`` writes them. ``wiring.build_runner`` is replaced by a fake in every test,
so nothing here can start a paper loop even if the gate wrongly opened.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from structlog.testing import capture_logs

from kestrel import wiring
from kestrel.config import RunConfig, template_dir
from kestrel.errors import ConfigError
from kestrel.validation.report import ValidationReport
from tests.helpers import run_cli, write_run_config

EXAMPLE = template_dir() / "examples" / "validation_example.json"
CONFIG = Path("configs") / "gate.yaml"


def write_verdict(
    cfg: RunConfig,
    *,
    verdict: str,
    quick: bool,
    generated_at: str,
    folder: str | None = None,
    fingerprint: str | None = None,
) -> Path:
    """A schema-2 ``validation.json`` for ``cfg`` under its reports folder."""
    doc: dict[str, Any] = json.loads(EXAMPLE.read_text(encoding="utf-8"))
    run_id = folder or f"{cfg.strategy.name}-{verdict}-{'quick' if quick else 'full'}"
    doc.update(
        run_id=run_id,
        strategy=cfg.strategy.name,
        market=cfg.market,
        config_fingerprint=fingerprint or cfg.fingerprint(),
        params=dict(cfg.strategy.params),
        verdict=verdict,
        quick=quick,
        generated_at=generated_at,
        reasons=[] if verdict == "pass" else [f"{verdict}: planted reason"],
    )
    path = Path(cfg.reports_dir) / run_id / "validation.json"
    return ValidationReport.from_dict(doc).save(path)


class FakeRunner:
    """Stands in for the paper loop: records that it was started, then stops at once."""

    started: list[str] = []

    def __init__(self, cfg: RunConfig) -> None:
        self.run_id = wiring.paper_run_id(cfg)
        self.adapter = type("A", (), {"name": "mock"})()
        self.notifier = type("N", (), {"name": "null"})()

    def run_forever(self, *, secrets: Any) -> None:
        FakeRunner.started.append(self.run_id)
        raise KeyboardInterrupt


@pytest.fixture
def gate_config(monkeypatch: pytest.MonkeyPatch) -> RunConfig:
    """A synthetic quickstart-like config on disk, and a fake runner in place of the real one."""
    write_run_config(CONFIG, "synthetic")
    FakeRunner.started = []

    def fake_build_runner(cfg: RunConfig, *args: Any, **kwargs: Any) -> FakeRunner:
        return FakeRunner(cfg)

    monkeypatch.setattr(wiring, "build_runner", fake_build_runner)
    return wiring.resolve_config(CONFIG)


def test_run_refuses_without_a_verdict(gate_config: RunConfig) -> None:
    result = run_cli("run", "--config", CONFIG)
    assert result.exit_code == 1
    assert "refusing to start: no validation verdict" in result.stderr
    assert f"kestrel validate --config {CONFIG.as_posix()} --strategy sma_cross" in result.stderr
    assert FakeRunner.started == []


def test_run_refuses_a_fail_verdict(gate_config: RunConfig) -> None:
    write_verdict(
        gate_config, verdict="fail", quick=False, generated_at="2026-12-01T00:00:00+00:00"
    )
    result = run_cli("run", "--config", CONFIG)
    assert result.exit_code == 1
    assert "verdict for this config is FAIL" in result.stderr
    assert "fail: planted reason" in result.stderr
    assert "--i-understand-this-is-overfit" in result.stderr
    assert FakeRunner.started == []


def test_run_refuses_when_only_a_quick_verdict_exists(gate_config: RunConfig) -> None:
    write_verdict(gate_config, verdict="pass", quick=True, generated_at="2026-12-01T00:00:00+00:00")
    result = run_cli("run", "--config", CONFIG)
    assert result.exit_code == 1
    assert "only a quick validation (pass) exists" in result.stderr
    override = run_cli("run", "--config", CONFIG, "--i-understand-this-is-overfit")
    assert override.exit_code == 1, "the override never covers a quick-only verdict"
    assert FakeRunner.started == []


def test_a_later_quick_fail_refuses_even_after_a_full_pass(gate_config: RunConfig) -> None:
    write_verdict(
        gate_config, verdict="pass", quick=False, generated_at="2026-12-01T00:00:00+00:00"
    )
    write_verdict(gate_config, verdict="fail", quick=True, generated_at="2026-12-02T00:00:00+00:00")
    result = run_cli("run", "--config", CONFIG)
    assert result.exit_code == 1 and "quick validation verdict for this config is FAIL" in (
        result.stderr
    )


def test_a_full_pass_for_this_exact_config_opens_the_gate(gate_config: RunConfig) -> None:
    write_verdict(
        gate_config, verdict="pass", quick=False, generated_at="2026-12-01T00:00:00+00:00"
    )
    gate = wiring.run_gate(gate_config, override=False)
    assert (gate.verdict, gate.overridden, gate.run_id) == ("pass", False, "sma_cross-pass-full")
    result = run_cli("run", "--config", CONFIG)
    assert result.exit_code == 0, result.output
    assert "verdict pass (sma_cross-pass-full)" in result.stdout and "stopped" in result.stdout
    assert FakeRunner.started == ["sma_cross-crypto-paper-mock"]


def test_a_pass_for_another_config_does_not_open_the_gate(gate_config: RunConfig) -> None:
    write_verdict(
        gate_config,
        verdict="pass",
        quick=False,
        generated_at="2026-12-01T00:00:00+00:00",
        fingerprint="0" * 64,
    )
    with pytest.raises(ConfigError, match="no validation verdict"):
        wiring.run_gate(gate_config, override=False)
    other = gate_config.with_strategy("boll_revert")
    write_verdict(other, verdict="pass", quick=False, generated_at="2026-12-01T00:00:00+00:00")
    with pytest.raises(ConfigError, match="no validation verdict"):
        wiring.run_gate(gate_config, override=False)


def test_the_override_starts_a_fail_verdict_and_logs_it_critical(gate_config: RunConfig) -> None:
    write_verdict(
        gate_config, verdict="fail", quick=False, generated_at="2026-12-01T00:00:00+00:00"
    )
    with capture_logs() as logs:
        gate = wiring.run_gate(gate_config, override=True)
    assert gate.overridden and gate.verdict == "fail" and gate.reasons == ["fail: planted reason"]
    events = [e for e in logs if e.get("event") == "overfit_override"]
    assert len(events) == 1 and events[0]["log_level"] == "critical"
    assert events[0]["config_fingerprint"] == gate_config.fingerprint()
    result = run_cli("run", "--config", CONFIG, "--i-understand-this-is-overfit")
    assert result.exit_code == 0
    assert "WARNING: starting sma_cross although its validation verdict is FAIL" in result.stderr
    assert FakeRunner.started == ["sma_cross-crypto-paper-mock"]


def test_unreadable_validation_files_are_skipped(gate_config: RunConfig) -> None:
    bad = Path(gate_config.reports_dir) / "broken" / "validation.json"
    bad.parent.mkdir(parents=True)
    bad.write_text("{ not json", encoding="utf-8")
    write_verdict(
        gate_config, verdict="pass", quick=False, generated_at="2026-12-01T00:00:00+00:00"
    )
    assert wiring.run_gate(gate_config, override=False).verdict == "pass"


def test_verdict_status_summarises_the_latest_verdict(gate_config: RunConfig) -> None:
    assert wiring.verdict_status(gate_config) == {
        "verdict": None,
        "quick": None,
        "run_id": None,
        "text": "no verdict",
    }
    write_verdict(gate_config, verdict="caution", quick=True, generated_at="2026-12-01T00:00:00Z")
    status = wiring.verdict_status(gate_config)
    assert status["verdict"] == "caution" and status["quick"] is True
    assert status["text"] == "caution (quick validation, sma_cross-caution-quick)"


def test_run_only_flags_need_rehearse(gate_config: RunConfig) -> None:
    for extra in (["--keep-state", "x"], ["--start", "2025-01-01"], ["--json"]):
        result = run_cli("run", "--config", CONFIG, *extra)
        assert result.exit_code == 1
        assert "need --rehearse" in result.stderr
    assert FakeRunner.started == []
