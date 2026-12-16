"""``run --rehearse``, ``halt``, ``resume``, ``state show`` and ``state export`` (spec 13 and 14,
I5, I8), and the mock paper run's price feed (D25). Every loop here runs on ``SimClock`` and
``MockAdapter``; no paper broker is ever built."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from kestrel import wiring
from kestrel.clock import SimClock
from kestrel.config import Secrets
from kestrel.execution.mock_adapter import BarPriceFeed
from kestrel.live.state import StateStore
from kestrel.notify.base import NullNotifier
from tests.helpers import scenario_path
from tests.integration.cli.cliutil import QUICKSTART, fails, jok, ok, one_document

STATE = ("--state-dir", "rehearsal/state")


@pytest.fixture
def kept_state(kestrel_project: Path) -> dict[str, Any]:
    """A one-day rehearsal whose state store is kept in ``rehearsal/``."""
    out = jok("run", "--rehearse", "1d", "--config", QUICKSTART, "--keep-state", "rehearsal",
              "--start", "2025-03-03")  # fmt: skip
    assert (kestrel_project / "rehearsal" / "state" / "kestrel.db").is_file()
    return out  # type: ignore[no-any-return]


def test_rehearsal_summary_and_kept_state(
    kestrel_project: Path, kept_state: dict[str, Any]
) -> None:
    out = kept_state
    assert out["ok"] is True and out["positions_match"] and out["orders_match"]
    assert out["start"].startswith("2025-03-03") and out["cycles"] >= 1
    assert out["verdict"] is None and out["verdict_text"] == "no verdict"
    assert out["state_dir"] == "rehearsal/state"
    assert out["summary_line"].endswith("broker, runner and store match")
    shown = jok("state", "show", *STATE)
    assert shown["status"]["run_id"] == out["run_id"]
    assert shown["db"] == "rehearsal/state/kestrel.db"
    human = ok("state", "show", *STATE).stdout
    assert "positions" in human and "equity" in human and "recent trades (UTC)" in human


def test_rehearsal_human_output_and_scenario(kestrel_project: Path) -> None:
    human = ok("run", "--rehearse", "1d", "--config", QUICKSTART, "--start", "2025-03-03",
               "--scenario", scenario_path("reject_every_2nd"))  # fmt: skip
    lines = human.stdout.splitlines()
    assert lines[0].startswith("rehearse sma_cross 1d: ") and "match" in lines[0]
    assert lines[1].startswith("window: 2025-03-03")
    assert "verdict: none (a rehearsal needs no verdict; `kestrel run` does)" in human.stdout
    assert not (kestrel_project / "state" / "kestrel.db").exists()  # temporary state only


def test_rehearsal_refuses_a_bad_duration(kestrel_project: Path) -> None:
    result = fails(1, "run", "--rehearse", "seven", "--config", QUICKSTART)
    assert "expected a length such as 7d" in result.stderr


def test_rehearsal_mismatch_exits_1(kestrel_project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    summary = {
        "summary_line": "rehearse sma_cross 1d: MISMATCH: broker holds 1.0 SYN1/USDT",
        "start": "2025-03-03",
        "end": "2025-03-04",
        "positions_match": False,
        "orders_match": True,
        "problems": ["broker holds 1.0 SYN1/USDT"],
        "verdict": None,
    }
    monkeypatch.setattr(wiring, "rehearse", lambda *a, **k: dict(summary))
    human = fails(1, "run", "--rehearse", "1d", "--config", QUICKSTART)
    assert "error: rehearsal mismatch: broker holds 1.0 SYN1/USDT" in human.stderr
    doc = one_document(fails(1, "run", "--rehearse", "1d", "--config", QUICKSTART,
                             "--json").stdout)  # fmt: skip
    assert doc["ok"] is False and doc["problems"] == ["broker holds 1.0 SYN1/USDT"]


def test_halt_resume_and_export(kestrel_project: Path, kept_state: dict[str, Any]) -> None:
    first = jok("halt", "--reason", "Manual Stop", *STATE)
    assert first["set"] is True and first["halt"]["halted"] is True
    again = ok("halt", "--reason", "other", *STATE)
    assert again.stdout.startswith("already halted: Manual Stop")
    shown = jok("state", "show", *STATE)
    assert shown["status"]["halt"]["halted"] is True
    assert "halt reason: Manual Stop" in ok("state", "show", *STATE).stdout
    wrong = fails(1, "resume", "--reason", "wrong", *STATE)
    assert "does not match" in wrong.stderr and "Manual Stop" not in wrong.stderr
    resumed = jok("resume", "--reason", "manual  stop", *STATE)  # case and spacing ignored
    assert resumed["resumed"] is True and resumed["halt"]["halted"] is False
    assert ok("resume", "--reason", "x", *STATE).stdout.strip() == "not halted"
    assert ok("halt", "--reason", "again", *STATE).stdout.strip() == "halt flag set: again"
    said = ok("resume", "--reason", "again", *STATE)
    assert said.stdout.strip() == "halt cleared; limits re-arm on the next cycle"
    fails(1, "halt", "--reason", "  ", *STATE)
    backup = jok("state", "export", "backup/state.db", *STATE)
    assert (kestrel_project / backup["exported"]).is_file()
    refused = fails(1, "state", "export", "backup/state.db", *STATE)
    assert "--overwrite" in refused.stderr
    over = ok("state", "export", "backup/state.db", "--overwrite", *STATE)
    assert over.stdout.strip() == "exported: backup/state.db"


def test_state_commands_on_a_missing_database_create_nothing(tmp_path: Path) -> None:
    """Read commands never create a state database (D06, CLI side)."""
    for args in (["state", "show"], ["state", "export", "b.db"], ["halt", "--reason", "x"],
                 ["resume", "--reason", "x"]):  # fmt: skip
        result = fails(1, *args)
        assert "no kestrel state database" in result.stderr, args
    assert not Path("state").exists() and not Path("b.db").exists()


def test_state_folder_comes_from_the_config(kestrel_project: Path) -> None:
    result = fails(1, "state", "show", "--config", "configs/paper_crypto.yaml")
    assert str(Path("state") / "kestrel.db") in result.stderr  # live.state_dir of the config


def test_d25_mock_feed_does_not_refetch(kestrel_project: Path) -> None:
    """D25: the mock paper run's price feed refetched bars on every quote."""
    cfg = wiring.resolve_config(kestrel_project / QUICKSTART)
    assert cfg.adapter.kind == "mock"
    clock = SimClock(datetime(2025, 6, 2, 0, 0, 10, tzinfo=UTC))
    secrets = Secrets(_env_file=None)  # type: ignore[call-arg]
    data = wiring.build_data_service(cfg, secrets, clock, purpose="live")
    calls: list[str] = []
    real = data.get_bars

    def counting(symbol: str, *args: Any, **kwargs: Any) -> Any:
        calls.append(symbol)
        return real(symbol, *args, **kwargs)

    data.get_bars = counting  # type: ignore[method-assign]
    store = StateStore(":memory:")
    try:
        runner = wiring.build_runner(
            cfg, secrets, clock, data=data, store=store, notifier=NullNotifier()
        )
        loaded = len(calls)
        assert sorted(calls) == sorted(runner.symbols)  # each series loaded once
        assert isinstance(runner.adapter.price_feed, BarPriceFeed)  # type: ignore[attr-defined]
        for _ in range(20):
            for symbol in runner.symbols:
                assert runner.adapter.get_quote(symbol).ask > 0
        assert len(calls) == loaded, f"{len(calls) - loaded} fetches for 100 quotes"
        cycles = runner.run_until(clock.now() + timedelta(days=1))
        assert cycles >= 1 and set(runner.statuses) <= {"ok", "stale_skipped"}
    finally:
        store.close()


def test_build_runner_uses_the_configured_store(kestrel_project: Path) -> None:
    cfg = wiring.resolve_config(kestrel_project / QUICKSTART)
    clock = SimClock(datetime(2025, 6, 2, tzinfo=UTC))
    runner = wiring.build_runner(cfg, Secrets(_env_file=None), clock, config_key="quickstart")  # type: ignore[call-arg]
    try:
        assert runner.run_id == "sma_cross-crypto-paper-mock"
        assert runner.store.path == Path("state") / "kestrel.db"
        assert runner.notifier.name == "null"
    finally:
        runner.store.close()
