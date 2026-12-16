"""``metrics.json`` (spec 16 "JSON export"): the same numbers as the report, stable key names, a
``schema_version``, deterministic bytes, and a validation attached only to its own run."""

from __future__ import annotations

import json
import math
from datetime import UTC, date, datetime
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any

import numpy as np
import pandas as pd
import pytest

from kestrel.errors import KestrelError
from kestrel.reporting import export
from kestrel.reporting.export import (
    METRICS_SCHEMA_VERSION,
    SCHEMA_VERSION,
    as_validation_dict,
    clean_json,
    config_fingerprint_of,
    dumps_stable,
    match_validation,
    metrics_payload,
    round_sig,
    strip_wall_clock,
    write_metrics_json,
)
from tests.unit.reporting.results import small_config, small_result, validation_for

SCHEMA_KEYS = {
    "schema_version",
    "run_id",
    "strategy",
    "market",
    "timeframe",
    "params",
    "metrics",
    "banners",
    "verdict",
    "provisional",
    "validation",
    "validation_note",
    "config",
    "n_events",
    "n_trades",
    "n_round_trips",
}
"""Every key of schema 2 (``kestrel.reporting.export`` docstring), always present."""


# --------------------------------------------------------------------------- number rules


def test_round_sig_keeps_twelve_significant_digits() -> None:
    assert round_sig(0.1 + 0.2) == 0.3
    assert round_sig(1 / 3) == 0.333333333333
    assert round_sig(123456.7890123456) == 123456.789012
    assert round_sig(1.23456789, 3) == 1.23


def test_round_sig_non_finite_is_none_and_negative_zero_is_zero() -> None:
    assert round_sig(float("nan")) is None
    assert round_sig(float("inf")) is None
    assert round_sig(float("-inf")) is None
    out = round_sig(-1e-300, 2)
    assert out == 0.0 or abs(out) < 1e-299  # tiny values keep their magnitude
    zero = round_sig(-0.0)
    assert zero == 0.0 and math.copysign(1.0, zero) == 1.0


def test_clean_json_converts_every_kind_to_plain_json() -> None:
    raw: dict[Any, Any] = {
        1: np.int64(3),
        "flag": np.bool_(True),
        "plain_bool": False,
        "f": np.float64(0.1) + np.float64(0.2),
        "nan": float("nan"),
        "tuple": (1, 2.5),
        "array": np.array([1.0, np.inf]),
        "ts": pd.Timestamp("2024-01-02T03:04:05Z"),
        "dt": datetime(2024, 1, 2, tzinfo=UTC),
        "d": date(2024, 1, 2),
        "posix": PurePosixPath("a/b"),
        "windows": PureWindowsPath("C:\\data\\cache"),
        "other": complex(1, 2),
        "none": None,
        "text": "x",
    }
    out = clean_json(raw)
    assert out == {
        "1": 3,
        "flag": True,
        "plain_bool": False,
        "f": 0.3,
        "nan": None,
        "tuple": [1, 2.5],
        "array": [1.0, None],
        "ts": "2024-01-02T03:04:05+00:00",
        "dt": "2024-01-02T00:00:00+00:00",
        "d": "2024-01-02",
        "posix": "a/b",
        "windows": "C:/data/cache",
        "other": "(1+2j)",
        "none": None,
        "text": "x",
    }
    assert isinstance(out["flag"], bool) and isinstance(out["1"], int)
    json.dumps(out, allow_nan=False)  # valid JSON: no NaN or infinity left


def test_clean_json_writes_a_missing_timestamp_as_null() -> None:
    """Number rules: what is missing is ``null``; ``pd.NaT`` is pandas' missing timestamp."""
    assert clean_json({"first_mismatch_ts": pd.NaT}) == {"first_mismatch_ts": None}
    assert clean_json([pd.Timestamp("NaT")]) == [None]


def test_dumps_stable_is_sorted_ascii_with_a_trailing_newline() -> None:
    text = dumps_stable({"b": 1, "a": {"y": "ü", "x": float("nan")}})
    assert text == '{\n  "a": {\n    "x": null,\n    "y": "\\u00fc"\n  },\n  "b": 1\n}\n'
    assert text.isascii()
    assert dumps_stable({"a": {"x": 1, "y": 2}, "b": 3}) == dumps_stable(
        {"b": 3, "a": {"y": 2, "x": 1}}
    )


# --------------------------------------------------------------------------- validation helpers


def test_as_validation_dict_accepts_a_mapping_or_an_object_with_to_json() -> None:
    assert as_validation_dict(None) is None
    doc = {"verdict": "pass"}
    copied = as_validation_dict(doc)
    assert copied == doc and copied is not doc

    class Report:
        def to_json(self) -> str:
            return '{"verdict": "caution"}'

    assert as_validation_dict(Report()) == {"verdict": "caution"}


def test_as_validation_dict_refuses_anything_else() -> None:
    class ListReport:
        def to_json(self) -> str:
            return "[1, 2]"

    with pytest.raises(KestrelError, match="validation must be a dict"):
        as_validation_dict(ListReport())
    with pytest.raises(KestrelError, match="validation must be a dict"):
        as_validation_dict(42)  # type: ignore[arg-type]


def test_result_carries_its_config_fingerprint() -> None:
    res = small_result()
    assert config_fingerprint_of(res) == small_config().fingerprint()
    res.config = {"market": "crypto"}  # partial: not a run config
    assert config_fingerprint_of(res) is None


def test_validation_of_the_same_run_is_attached() -> None:
    res = small_result()
    doc, note = match_validation(res, validation_for(res))
    assert doc is not None and doc["run_id"] == res.run_id and note is None
    assert match_validation(res, None) == (None, None)


def test_validation_of_the_same_config_under_another_run_id_is_attached() -> None:
    res = small_result()
    doc, note = match_validation(res, validation_for(res, run_id="renamed-run"))
    assert doc is not None and note is None


def test_validation_of_another_run_is_never_attached() -> None:
    """Spec 10: a verdict computed for other parameters must never vouch for these numbers."""
    res = small_result()
    for other in (
        validation_for(res, run_id="other-run", config_fingerprint="f" * 64),
        validation_for(res, strategy="boll_revert"),
        validation_for(res, run_id="", config_fingerprint=""),
    ):
        doc, note = match_validation(res, other)
        assert doc is None
        assert note is not None and "not to this run" in note and res.run_id in note


def test_strip_wall_clock_drops_generated_at_only() -> None:
    doc = {"generated_at": "2026-01-01T00:00:00+00:00", "verdict": "pass", "run_id": "r"}
    assert strip_wall_clock(doc) == {"verdict": "pass", "run_id": "r"}
    assert "generated_at" in doc  # the input is not changed


# --------------------------------------------------------------------------- metrics.json


def test_schema_version_is_two_and_the_old_name_is_an_alias() -> None:
    assert METRICS_SCHEMA_VERSION == 2
    assert SCHEMA_VERSION == METRICS_SCHEMA_VERSION


def test_payload_without_validation_is_provisional() -> None:
    res = small_result()
    payload = metrics_payload(res)
    assert set(payload) == SCHEMA_KEYS
    assert payload["schema_version"] == 2
    assert payload["run_id"] == res.run_id and payload["strategy"] == "sma_cross"
    assert payload["market"] == "crypto" and payload["timeframe"] == "1d"
    assert payload["verdict"] is None and payload["provisional"] is True
    assert payload["validation"] is None and payload["validation_note"] is None
    assert payload["n_trades"] == len(res.trades) > 0
    assert payload["n_round_trips"] == len(res.round_trips)
    assert payload["n_events"] == len(res.events)
    assert payload["params"] == res.params
    assert payload["metrics"]["n_trades"] == len(res.trades)
    assert payload["metrics"]["sharpe"] == round_sig(res.metrics["sharpe"])


def test_payload_with_its_validation_carries_the_verdict_without_wall_clock() -> None:
    res = small_result()
    payload = metrics_payload(res, validation_for(res, verdict="caution"))
    assert payload["verdict"] == "caution" and payload["provisional"] is False
    assert payload["validation"]["run_id"] == res.run_id
    assert "generated_at" not in payload["validation"]


def test_payload_drops_a_validation_of_another_run_with_a_note() -> None:
    res = small_result()
    other = validation_for(res, run_id="x", config_fingerprint="0" * 64, verdict="pass")
    payload = metrics_payload(res, other)
    assert payload["verdict"] is None and payload["provisional"] is True
    assert payload["validation"] is None
    assert "not attached" in payload["validation_note"]


def test_payload_with_an_unknown_verdict_is_provisional() -> None:
    res = small_result()
    payload = metrics_payload(res, validation_for(res, verdict="maybe"))
    assert payload["verdict"] is None and payload["provisional"] is True


def test_write_metrics_json_is_deterministic_ascii_with_lf(tmp_path: Path) -> None:
    res = small_result()
    first = write_metrics_json(res, tmp_path / "a" / "metrics.json", validation_for(res))
    second = write_metrics_json(res, tmp_path / "b" / "metrics.json", validation_for(res))
    data = first.read_bytes()
    assert data == second.read_bytes()
    assert data.isascii() and b"\r\n" not in data and data.endswith(b"}\n")
    assert b"NaN" not in data and b"Infinity" not in data
    doc = json.loads(data)
    assert list(doc) == sorted(doc)
    assert doc == metrics_payload(res, validation_for(res))


def test_metrics_json_ignores_the_validation_wall_clock(tmp_path: Path) -> None:
    """D24 (metrics half): validations that differ only in ``generated_at`` give one file."""
    res = small_result()
    early = validation_for(res, generated_at="2026-01-01T00:00:00+00:00")
    late = validation_for(res, generated_at="2026-12-31T23:59:59+00:00")
    a = write_metrics_json(res, tmp_path / "a.json", early).read_bytes()
    b = write_metrics_json(res, tmp_path / "b.json", late).read_bytes()
    assert a == b
    assert export.WALL_CLOCK_KEYS == ("generated_at",)
