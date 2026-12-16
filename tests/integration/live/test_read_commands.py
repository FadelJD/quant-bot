"""D06: ``state show``, ``halt`` and ``resume`` never create a state database.

Spec 14: ``kestrel halt --reason`` / ``kestrel resume`` set or clear the halt flag through the
state store, ``kestrel state show`` prints it. The defect: each of them created an empty
database (and its folder) as a side effect when none existed.
"""

from __future__ import annotations

import hashlib
import json
from datetime import timedelta
from pathlib import Path

import pytest

from kestrel.live.state import StateStore
from tests.helpers import run_cli
from tests.unit.live.live_rig import RUN_ID, Rig

COMMANDS = {
    "state-show": ("state", "show"),
    "state-show-json": ("state", "show", "--json"),
    "halt": ("halt", "--reason", "manual stop"),
    "resume": ("resume", "--reason", "manual stop"),
}


@pytest.mark.parametrize("command", sorted(COMMANDS))
def test_d06_read_commands_never_create_a_database(tmp_path: Path, command: str) -> None:
    state = tmp_path / "nothing-here" / "state"
    result = run_cli(*COMMANDS[command], "--state-dir", state)
    assert result.exit_code == 1, result.output  # a user error (spec 14 exit codes)
    assert "no kestrel state database" in result.output
    assert "nothing was created" in result.output
    assert not (tmp_path / "nothing-here").exists()


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_the_commands_work_on_the_loops_database(tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    try:
        rig.until_positions()
        rig.runner.store.close()  # the loop is stopped; its database is complete on disk
        state = tmp_path / "state"
        before = digest(rig.db)
        shown = run_cli("state", "show", "--state-dir", state, "--json")
        assert shown.exit_code == 0, shown.output
        doc = json.loads(shown.stdout)
        assert doc["status"]["run_id"] == RUN_ID and doc["status"]["halt"]["halted"] is False
        assert {p["symbol"] for p in doc["positions"]} == set(rig.broker())
        assert digest(rig.db) == before  # a read changes nothing

        halted = run_cli("halt", "--reason", "manual stop", "--state-dir", state, "--json")
        assert halted.exit_code == 0, halted.output
        assert json.loads(halted.stdout)["set"] is True
        again = run_cli("halt", "--reason", "other", "--state-dir", state, "--json")
        assert json.loads(again.stdout)["set"] is False
        wrong = run_cli("resume", "--reason", "nope", "--state-dir", state)
        assert wrong.exit_code == 1
        with StateStore.open_readonly(rig.db) as ro:
            assert ro.get_halt()["reason"] == "manual stop"

        # The loop sees the CLI's flag at its next cycle and flattens (D13).
        rig.restart()
        rig.clock.advance(timedelta(seconds=1))
        assert rig.cycle()[0]["status"] == "halted"
        assert rig.broker() == {}
        rig.runner.store.close()
        resumed = run_cli("resume", "--reason", "MANUAL stop", "--state-dir", state, "--json")
        assert resumed.exit_code == 0 and json.loads(resumed.stdout)["resumed"] is True
    finally:
        rig.close()
