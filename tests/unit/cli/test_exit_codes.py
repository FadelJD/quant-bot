"""Spec 14 exit codes (0 ok, 1 user error, 2 data error, 3 adapter error, 4 risk halt) and the
``--json`` contract: stdout holds exactly one JSON document, also on failure (D26)."""

from __future__ import annotations

import json
import math
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import pytest

from kestrel import cli, wiring
from kestrel.errors import (
    AdapterError,
    ConfigError,
    DataError,
    KestrelError,
    RegionBlockedError,
    RiskBreach,
)
from tests.helpers import run_cli

ERRORS: list[tuple[BaseException, int, str]] = [
    (ConfigError("bad field risk.max_weight"), 1, "ConfigError"),
    (DataError("BTC/USDT 1d: duplicate timestamps"), 2, "DataError"),
    (AdapterError("paper endpoint answered 500"), 3, "AdapterError"),
    (RegionBlockedError("binance: blocked from this region"), 3, "RegionBlockedError"),
    (RiskBreach("daily loss limit"), 4, "RiskBreach"),
    (KestrelError("base class"), 1, "KestrelError"),
    (RuntimeError("boom"), 1, "internal"),
    (KeyboardInterrupt(), 130, "KeyboardInterrupt"),
]


def raising(exc: BaseException) -> Any:
    def fn(*args: Any, **kwargs: Any) -> Any:
        raise exc

    return fn


def one_document(stdout: str) -> Any:
    """Parse stdout as exactly one JSON document (``json.loads`` refuses trailing data)."""
    assert stdout.strip(), "nothing on stdout"
    assert stdout.isascii()
    return json.loads(stdout)


@pytest.mark.parametrize(("exc", "code", "kind"), ERRORS, ids=[e[2] for e in ERRORS])
def test_each_error_class_has_its_exit_code_and_one_line(
    monkeypatch: pytest.MonkeyPatch, exc: BaseException, code: int, kind: str
) -> None:
    monkeypatch.setattr(wiring, "state_show", raising(exc))
    result = run_cli("state", "show")
    assert result.exit_code == code
    assert result.stdout == ""
    lines = result.stderr.strip().splitlines()
    assert len(lines) == 1 and lines[0].startswith("error: "), result.stderr
    assert "Traceback" not in result.stderr


@pytest.mark.parametrize(("exc", "code", "kind"), ERRORS, ids=[e[2] for e in ERRORS])
def test_json_failure_is_one_error_document(
    monkeypatch: pytest.MonkeyPatch, exc: BaseException, code: int, kind: str
) -> None:
    monkeypatch.setattr(wiring, "state_show", raising(exc))
    result = run_cli("state", "show", "--json")
    assert result.exit_code == code
    doc = one_document(result.stdout)
    assert doc == {
        "ok": False,
        "error": kind,
        "message": doc["message"],
        "exit_code": code,
    }
    assert doc["message"]


def test_unexpected_error_hints_at_debug_and_debug_shows_the_traceback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(wiring, "state_show", raising(RuntimeError("boom")))
    plain = run_cli("state", "show")
    assert "RuntimeError: boom" in plain.stderr and "kestrel --debug" in plain.stderr
    debug = run_cli("--debug", "state", "show")
    assert debug.exit_code == 1
    assert "Traceback" in debug.stderr and "RuntimeError: boom" in debug.stderr
    debug_kestrel = run_cli("--debug", "state", "show", "--json")
    assert debug_kestrel.exit_code == 1


def test_kestrel_error_with_debug_prints_the_traceback(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(wiring, "state_show", raising(DataError("gap at 2024-01-03")))
    result = run_cli("--debug", "state", "show")
    assert result.exit_code == 2
    assert "Traceback" in result.stderr and "gap at 2024-01-03" in result.stderr


def test_a_multi_line_message_is_folded_into_one_line(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(wiring, "state_show", raising(ConfigError("first\n  second\n\nthird")))
    result = run_cli("state", "show")
    assert result.stderr.strip() == "error: first second third"


def test_missing_config_file_is_a_user_error() -> None:
    result = run_cli("backtest", "--config", "nope.yaml", "--json")
    assert result.exit_code == 1
    doc = one_document(result.stdout)
    assert doc["error"] == "ConfigError" and "nope.yaml" in doc["message"]


def test_unknown_strategy_is_a_user_error() -> None:
    result = run_cli("strategies", "schema", "no_such_strategy")
    assert result.exit_code == 1
    assert "unknown strategy 'no_such_strategy'" in result.stderr


def test_bad_option_values_are_user_errors() -> None:
    assert run_cli("backtest", "--config", "x.yaml", "--from", "yesterday").exit_code == 1
    assert run_cli("trials", "reset", "--strategy", "sma_cross").exit_code == 1


def test_clean_makes_any_value_json_safe() -> None:
    raw = {
        1: float("nan"),
        "inf": math.inf,
        "ok": 1.5,
        "real_path": Path("a/b"),
        "when": datetime(2024, 1, 1, tzinfo=UTC),
        "day": date(2024, 1, 1),
        "items": (1, {2}),
        "obj": object.__new__(type("Thing", (), {"__str__": lambda self: "thing"})),
    }
    out = cli._clean(raw)
    assert out["1"] is None and out["inf"] is None and out["ok"] == 1.5
    assert out["real_path"] == "a/b"
    assert out["when"] == "2024-01-01T00:00:00+00:00" and out["day"] == "2024-01-01"
    assert out["items"] == [1, [2]] and out["obj"] == "thing"
    json.dumps(out, allow_nan=False)


def test_cells_print_numbers_plainly() -> None:
    assert cli._cell(None) == "-"
    assert cli._cell(float("nan")) == "n/a"
    assert cli._cell(1234.56789) == "1,234.5679"
    assert cli._cell(12_345_678.9) == "12,345,679"
    assert cli._cell({"a": 1}) == '{"a": 1}'
    assert cli._cell(7) == "7"


def test_console_level_follows_the_flags() -> None:
    assert cli._console_level(cli._Options(debug=True), "INFO") == "DEBUG"
    assert cli._console_level(cli._Options(verbose=True), "WARNING") == "INFO"
    assert cli._console_level(cli._Options(quiet=True), "INFO") == "WARNING"
    assert cli._console_level(cli._Options(), "WARNING") == "WARNING"
    assert cli._opts(object()) == cli._Options()
