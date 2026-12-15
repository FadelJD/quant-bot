"""``ValidationReport`` (schema 2, D24 determinism) and the run gate's ``latest_verdict``."""

from __future__ import annotations

import dataclasses
import inspect
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pytest
import structlog

from kestrel.errors import ConfigError
from kestrel.validation.report import (
    REPORT_FILE_NAME,
    SCHEMA_VERSION,
    WALL_CLOCK_FIELDS,
    ValidationReport,
    jsonable,
    latest_verdict,
    utc_now_iso,
)
from kestrel.validation.schema import ValidationResult
from tests.unit.validation.support import example_doc, example_report


def test_d24_payload_hash_ignores_generated_at() -> None:
    a = example_report(generated_at="2026-12-10T00:00:00+00:00")
    b = example_report(generated_at="2031-07-04T12:00:00+00:00")
    assert WALL_CLOCK_FIELDS == ("generated_at",)
    assert "generated_at" not in a.payload()
    assert a.payload() == b.payload()
    assert a.payload_json() == b.payload_json()
    assert a.payload_hash() == b.payload_hash()
    assert a.to_json() != b.to_json()  # the whole document still carries the time
    # Any other change, however small, changes the payload and its hash.
    c = example_report(generated_at="2026-12-10T00:00:00+00:00", run_id="other")
    assert c.payload_hash() != a.payload_hash()
    d = example_report()
    d.checks["sharpe"] = 0.28210
    assert d.payload_hash() != a.payload_hash()


def test_payload_json_is_canonical() -> None:
    rep = example_report()
    text = rep.payload_json()
    assert text == json.dumps(
        json.loads(text), sort_keys=True, separators=(",", ":"), ensure_ascii=True
    )
    assert text.isascii()
    assert len(rep.payload_hash()) == 64
    assert int(rep.payload_hash(), 16) >= 0


def test_fields_are_exactly_the_schema() -> None:
    names = [f.name for f in dataclasses.fields(ValidationReport)]
    assert names == list(ValidationResult.__annotations__)
    assert SCHEMA_VERSION == 2


def test_to_json_is_sorted_indented_and_round_trips() -> None:
    rep = example_report()
    text = rep.to_json()
    assert text == json.dumps(json.loads(text), indent=2, sort_keys=True)
    assert json.loads(text) == example_doc()
    assert rep.problems() == []
    assert ValidationReport.from_dict(json.loads(text)) == rep


def test_save_writes_utf8_with_unix_line_endings(tmp_path: Path) -> None:
    rep = example_report()
    out = rep.save(tmp_path / "reports" / "run-1" / REPORT_FILE_NAME)
    assert out == tmp_path / "reports" / "run-1" / "validation.json"
    raw = out.read_bytes()
    assert b"\r\n" not in raw
    assert raw.endswith(b"}\n")
    assert raw.decode("utf-8") == rep.to_json() + "\n"
    assert ValidationReport.load(out) == rep
    assert ValidationReport.load(str(out)).to_json() == rep.to_json()


def test_save_refuses_a_document_that_does_not_match_the_schema(tmp_path: Path) -> None:
    rep = example_report()
    rep.verdict = "maybe"
    with pytest.raises(ConfigError, match=r"does not match schema 2: \$\.verdict: 'maybe'"):
        rep.save(tmp_path / "validation.json")
    assert not (tmp_path / "validation.json").exists()


def test_non_finite_numbers_are_written_as_null() -> None:
    rep = example_report()
    rep.checks["sharpe"] = float("nan")
    rep.bootstrap["ci_low"] = float("inf")
    doc = rep.to_dict()
    assert doc["checks"]["sharpe"] is None
    assert doc["bootstrap"]["ci_low"] is None
    assert "NaN" not in rep.to_json() and "Infinity" not in rep.to_json()


def test_from_dict_refuses_a_schema_1_document() -> None:
    with pytest.raises(ConfigError, match=r"^old\.json: not a schema 2 validation report: "):
        ValidationReport.from_dict({"schema_version": 1, "verdict": "pass"}, source="old.json")
    doc = example_doc()
    doc["schema_version"] = 1
    with pytest.raises(ConfigError, match=r"<dict>: .*expected 2, got 1"):
        ValidationReport.from_dict(doc)


def test_from_dict_lists_at_most_five_problems() -> None:
    with pytest.raises(ConfigError) as err:
        ValidationReport.from_dict({})
    assert str(err.value).count(": missing") == 5


@pytest.mark.parametrize(
    ("content", "message"),
    [
        ("{not json", "unreadable validation report"),
        (json.dumps({"schema_version": 1, "verdict": "pass"}), "not a schema 2 validation report"),
    ],
)
def test_load_refuses_unreadable_or_old_files(tmp_path: Path, content: str, message: str) -> None:
    path = tmp_path / "validation.json"
    path.write_text(content, encoding="utf-8")
    with pytest.raises(ConfigError, match=message):
        ValidationReport.load(path)


def test_load_of_a_missing_file_is_a_config_error(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="unreadable validation report"):
        ValidationReport.load(tmp_path / "nope.json")


def test_trials_text_names_the_source_and_the_variance() -> None:
    rep = example_report()
    assert rep.trials_text() == (
        "n_trials 9 (from the trial ledger; Sharpe variance 0.0412 from the ledger)"
    )
    rep.trials = {"n_trials": 12, "source": "ledger", "sharpe_variance": 0.00123456789}
    assert rep.trials_text() == (
        "n_trials 12 (from the trial ledger; Sharpe variance 0.00123457 from the ledger)"
    )
    rep.trials = {"n_trials": 1, "source": "default", "sharpe_variance": None}
    assert rep.trials_text() == "n_trials 1 (no trial count known, assumed 1)"
    rep.trials = {"n_trials": 4, "source": "odd", "sharpe_variance": None}  # type: ignore[typeddict-item]
    assert rep.trials_text() == "n_trials 4 (odd)"


def test_generated_at_defaults_to_the_wall_clock() -> None:
    fields = {k: v for k, v in example_report().__dict__.items() if k != "generated_at"}
    before = datetime.now(tz=UTC)
    rep = ValidationReport(**fields)
    stamp = datetime.fromisoformat(rep.generated_at)
    assert stamp.tzinfo is not None and stamp.utcoffset() == timedelta(0)
    assert before - timedelta(seconds=1) <= stamp <= datetime.now(tz=UTC) + timedelta(seconds=1)
    assert datetime.fromisoformat(utc_now_iso()).utcoffset() == timedelta(0)


class Odd:
    def __str__(self) -> str:
        return "odd-object"


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, None),
        (True, True),
        ("text", "text"),
        (np.bool_(False), False),
        (3, 3),
        (np.int64(4), 4),
        (2.5, 2.5),
        (np.float32(0.5), 0.5),
        (float("nan"), None),
        (float("-inf"), None),
        (np.float64("inf"), None),
        (pd.Timestamp("2024-01-02", tz="UTC"), "2024-01-02T00:00:00+00:00"),
        (datetime(2024, 1, 2, 3, tzinfo=UTC), "2024-01-02T03:00:00+00:00"),
        ({1: np.int64(2), "a": (1, 2)}, {"1": 2, "a": [1, 2]}),
        ([np.float64(1.5), [np.nan]], [1.5, [None]]),
        (np.array([1, 2]), [1, 2]),
        (Odd(), "odd-object"),
    ],
)
def test_jsonable(value: object, expected: Any) -> None:
    got = jsonable(value)
    assert got == expected
    assert type(got) is type(expected)
    json.dumps(got, allow_nan=False)


# --------------------------------------------------------------------------- latest_verdict


FP = "a" * 64
START = datetime(2026, 1, 1, tzinfo=UTC)


def write(folder: Path, name: str, *, days: float, **changes: Any) -> Path:
    doc = example_doc()
    doc["generated_at"] = (START + timedelta(days=days)).isoformat()
    doc.update({"strategy": "sma_cross", "market": "crypto", "config_fingerprint": FP, **changes})
    path = folder / name / "validation.json"
    ValidationReport.from_dict(doc).save(path)
    return path


def test_newest_report_with_the_same_strategy_market_and_config(tmp_path: Path) -> None:
    write(tmp_path, "a-old-pass", days=0, verdict="pass")
    write(tmp_path, "b-new-fail", days=5, verdict="fail")
    write(
        tmp_path, "c-newer-pass-other-config", days=9, verdict="pass", config_fingerprint="0" * 64
    )
    write(tmp_path, "d-newest-other-strategy", days=12, verdict="pass", strategy="boll_revert")
    write(tmp_path, "e-newest-other-market", days=12, verdict="pass", market="equities")
    got = latest_verdict("sma_cross", "crypto", tmp_path, FP)
    assert got is not None
    assert got.verdict == "fail"
    assert got.generated_at.startswith("2026-01-06")
    write(tmp_path, "nested/deeper/f-newest-pass", days=20, verdict="pass")
    newest = latest_verdict("sma_cross", "crypto", tmp_path, FP)
    assert newest is not None and newest.verdict == "pass"


def test_unreadable_and_schema_1_files_are_skipped_with_a_warning(tmp_path: Path) -> None:
    write(tmp_path, "a", days=1, verdict="caution")
    (tmp_path / "b").mkdir()
    (tmp_path / "b" / "validation.json").write_text("{not json", encoding="utf-8")
    (tmp_path / "c").mkdir()
    (tmp_path / "c" / "validation.json").write_text(
        json.dumps({"schema_version": 1, "verdict": "pass", "strategy": "sma_cross"}),
        encoding="utf-8",
    )
    with structlog.testing.capture_logs() as logs:
        got = latest_verdict("sma_cross", "crypto", tmp_path, FP)
    assert got is not None and got.verdict == "caution"
    skipped = [e for e in logs if e["event"] == "validation_report_skipped"]
    assert len(skipped) == 2
    assert all(e["log_level"] == "warning" for e in skipped)


def test_no_match_or_no_folder_gives_none(tmp_path: Path) -> None:
    assert latest_verdict("sma_cross", "crypto", tmp_path / "missing", FP) is None
    assert latest_verdict("sma_cross", "crypto", tmp_path, FP) is None  # empty folder
    write(tmp_path, "a", days=1)
    assert latest_verdict("sma_cross", "crypto", tmp_path, "f" * 64) is None
    file_not_folder = tmp_path / "a" / "validation.json"
    assert latest_verdict("sma_cross", "crypto", file_not_folder, FP) is None


def test_a_tie_goes_to_the_path_that_sorts_last(tmp_path: Path) -> None:
    write(tmp_path, "b", days=3, verdict="caution")
    write(tmp_path, "a", days=3, verdict="pass")
    write(tmp_path, "c", days=3, verdict="fail")
    got = latest_verdict("sma_cross", "crypto", tmp_path, FP)
    assert got is not None and got.verdict == "fail"


def test_unparsable_or_naive_stamps(tmp_path: Path) -> None:
    write(tmp_path, "z-garbled", days=0, verdict="pass", generated_at="yesterday")
    path = write(tmp_path, "a-naive", days=0, verdict="caution")
    doc = json.loads(path.read_text(encoding="utf-8"))
    doc["generated_at"] = "2026-01-01T06:00:00"  # naive: read as UTC
    path.write_text(json.dumps(doc), encoding="utf-8")
    write(tmp_path, "m-aware", days=0.125, verdict="fail")  # 03:00 UTC, before the naive 06:00
    got = latest_verdict("sma_cross", "crypto", tmp_path, FP)
    assert got is not None and got.verdict == "caution"  # the garbled stamp sorts first


def test_signature_is_frozen() -> None:
    assert list(inspect.signature(latest_verdict).parameters) == [
        "strategy",
        "market",
        "reports_dir",
        "config_fingerprint",
    ]
