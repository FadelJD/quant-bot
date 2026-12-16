"""Trial ledger and run provenance (``kestrel.ledger``, additions I1 and I7)."""

from __future__ import annotations

import hashlib
import inspect
import json
import math
import re
import shutil
import statistics
import subprocess
import typing
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path, PureWindowsPath
from typing import Any

import numpy as np
import pandas as pd
import pytest

import kestrel
from kestrel import ledger as ledger_mod
from kestrel.clock import SimClock
from kestrel.errors import DataError, KestrelError
from kestrel.ledger import (
    DEFAULT_LEDGER_PATH,
    PROVENANCE_PACKAGES,
    RunKind,
    RunLedger,
    SqliteRunLedger,
    canonical_json,
    frames_fingerprint,
    manifest_fingerprint,
    params_hash,
    provenance,
    write_run_json,
)
from tests.helpers import REPO_ROOT, synthetic_frames

T0 = datetime(2026, 12, 10, tzinfo=UTC)


@pytest.fixture
def ledger(tmp_path: Path) -> SqliteRunLedger:
    return SqliteRunLedger(tmp_path / "state" / "ledger.db", clock=SimClock(T0))


def _bare(fn: Callable[..., Any]) -> str:
    sig = inspect.signature(fn)
    params = [p.replace(annotation=inspect.Parameter.empty) for p in sig.parameters.values()]
    return str(sig.replace(parameters=params, return_annotation=inspect.Signature.empty))


# --------------------------------------------------------------------------- hashing


def test_params_hash_ignores_key_order_and_int_float() -> None:
    base = params_hash({"fast": 10, "slow": 30})
    assert re.fullmatch(r"[0-9a-f]{64}", base)
    assert params_hash({"slow": 30.0, "fast": 10}) == base
    assert params_hash({"fast": np.int64(10), "slow": np.float64(30.0)}) == base
    assert params_hash({"fast": 11, "slow": 30}) != base
    assert params_hash({"fast": 10, "slow": 30, "extra": None}) != base


def test_canonical_json_normalises_values() -> None:
    value = {
        "b": [1.0, 2.5, (3, 4)],
        "a": {"nested": np.float32(0.5), "inf": float("inf"), "nan": float("nan")},
        "flag": True,
        "text": "é",
        "path": Path("x") / "y",
        "none": None,
    }
    text = canonical_json(value)
    assert text == (
        '{"a":{"inf":"inf","nan":"nan","nested":0.5},"b":[1,2.5,[3,4]],'
        '"flag":true,"none":null,"path":"x/y","text":"\\u00e9"}'
    )
    assert text.isascii()


def test_manifest_fingerprint_ignores_layout(tmp_path: Path) -> None:
    manifest = tmp_path / "manifest.json"
    manifest.write_text('{"entries": {}, "schema_version": 2}\r\n', encoding="utf-8")
    crlf = manifest_fingerprint(manifest)
    manifest.write_text('{\n  "schema_version": 2.0,\n  "entries": {}\n}\n', encoding="utf-8")
    assert manifest_fingerprint(manifest) == crlf
    manifest.write_text('{"schema_version": 2, "entries": {"k": 1}}', encoding="utf-8")
    assert manifest_fingerprint(manifest) != crlf
    assert manifest_fingerprint(tmp_path / "missing.json") is None
    manifest.write_text("{not json", encoding="utf-8")
    with pytest.raises(DataError, match="unreadable"):
        manifest_fingerprint(manifest)


def test_frames_fingerprint_tracks_the_bars() -> None:
    frames = synthetic_frames(["SYN1/USDT", "SYN2/USDT"], n=30)
    fp = frames_fingerprint(frames)
    assert re.fullmatch(r"[0-9a-f]{64}", fp)
    assert frames_fingerprint(dict(reversed(list(frames.items())))) == fp  # symbol order
    assert frames_fingerprint(synthetic_frames(["SYN1/USDT", "SYN2/USDT"], n=30)) == fp
    changed = {k: v.copy() for k, v in frames.items()}
    one = changed["SYN1/USDT"]
    one.loc[one.index[5], "close"] = float(one["close"].iloc[5]) + 0.01
    assert frames_fingerprint(changed) != fp
    shifted = {k: v.copy() for k, v in frames.items()}
    shifted["SYN2/USDT"].index = shifted["SYN2/USDT"].index + pd.Timedelta(days=1)
    assert frames_fingerprint(shifted) != fp
    as32 = {k: v.astype({"close": "float32"}) for k, v in frames.items()}
    assert frames_fingerprint(as32) != fp  # dtypes are part of it


# --------------------------------------------------------------------------- protocol


def test_protocol_is_frozen_and_implemented() -> None:
    assert set(typing.get_args(RunKind)) == {"backtest", "sweep", "validation", "paper"}
    frozen = {
        "record_run": "(self, kind, strategy, params, config_fingerprint, metrics, *, "
        "data_fingerprint=None, verdict=None)",
        "trials_for": "(self, strategy, data_fingerprint=None)",
        "sharpe_variance": "(self, strategy)",
        "provenance": "(self, config_fingerprint=None, data_fingerprint=None)",
    }
    for name, signature in frozen.items():
        assert _bare(getattr(RunLedger, name)) == signature
        assert _bare(getattr(SqliteRunLedger, name)) == signature
    assert ledger_mod._conforms(SqliteRunLedger()) is not None
    assert SqliteRunLedger().path == DEFAULT_LEDGER_PATH == Path("state") / "ledger.db"


# --------------------------------------------------------------------------- recording


def test_reads_on_a_missing_ledger_create_nothing(ledger: SqliteRunLedger) -> None:
    assert ledger.trials_for("sma_cross") == 0
    assert ledger.sharpe_variance("sma_cross") is None
    assert ledger.list_runs() == []
    assert ledger.strategies() == {}
    assert ledger.reset("sma_cross") == 0
    assert not ledger.path.exists() and not ledger.path.parent.exists()


def test_trials_count_distinct_parameter_sets(ledger: SqliteRunLedger) -> None:
    grid = [{"fast": f, "slow": s} for f in (5, 10, 15) for s in (30, 50, 100)]
    clock = ledger._clock
    assert isinstance(clock, SimClock)
    sharpe_by_grid = [0.1 * i - 0.3 for i in range(9)]
    for _ in range(2):  # re-running the sweep adds rows, never trials
        for params, sharpe in zip(grid, sharpe_by_grid, strict=True):
            ledger.record_run(
                "sweep",
                "sma_cross",
                params,
                "cfg",
                {"sharpe": sharpe, "periods_per_year": 365.0},
                data_fingerprint="data-a",
            )
            clock.advance(timedelta(seconds=1))
    assert ledger.trials_for("sma_cross") == 9
    assert len(ledger.list_runs("sma_cross")) == 18
    assert ledger.trials_for("sma_cross", data_fingerprint="data-a") == 9
    assert ledger.trials_for("sma_cross", data_fingerprint="data-b") == 0
    want = statistics.variance([s / math.sqrt(365.0) for s in sharpe_by_grid])
    variance = ledger.sharpe_variance("sma_cross")
    assert variance == pytest.approx(want, rel=1e-12)
    ledger.record_run("backtest", "sma_cross", {"slow": 30.0, "fast": 5}, "cfg", {"sharpe": 9.0})
    assert ledger.trials_for("sma_cross") == 9  # equal parameters: same trial
    ledger.record_run("validation", "sma_cross", {"fast": 6, "slow": 30}, "cfg", {}, verdict="fail")
    assert ledger.trials_for("sma_cross") == 10
    assert ledger.trials_for("boll_revert") == 0
    assert ledger.strategies() == {"sma_cross": 10}


def test_variance_uses_the_latest_run_per_trial(ledger: SqliteRunLedger) -> None:
    ledger.record_run("backtest", "s", {"p": 1}, "c", {"sharpe_per_bar": 0.10})
    ledger.record_run("backtest", "s", {"p": 2}, "c", {"sharpe_per_bar": 0.30})
    ledger.record_run("backtest", "s", {"p": 1}, "c", {"sharpe_per_bar": 0.20})  # same clock tick
    assert ledger.sharpe_variance("s") == pytest.approx(statistics.variance([0.20, 0.30]))
    ledger.record_run("backtest", "s", {"p": 3}, "c", {"sharpe": 1.0})  # per bar unknown
    assert ledger.sharpe_variance("s") == pytest.approx(statistics.variance([0.20, 0.30]))


def test_variance_needs_two_trials(ledger: SqliteRunLedger) -> None:
    ledger.record_run("backtest", "s", {"p": 1}, "c", {"sharpe_per_bar": 0.1})
    ledger.record_run("backtest", "s", {"p": 1}, "c", {"sharpe_per_bar": 0.5})
    assert ledger.sharpe_variance("s") is None


def test_row_contents_and_unknown_metrics(ledger: SqliteRunLedger) -> None:
    run_id = ledger.record_run(
        "paper",
        "boll_revert",
        {"window": 20, "k": 2.0},
        "cfg-fp",
        {"sharpe": float("nan"), "periods_per_year": 252},
        data_fingerprint="d",
    )
    assert re.fullmatch(r"paper-20261210T000000000000Z-[0-9a-f]{8}", run_id)
    other = ledger.record_run("backtest", "boll_revert", {}, "c", {"sharpe": "n/a"})
    ledger.record_run("backtest", "boll_revert", {}, "c", {"sharpe": True})
    ledger.record_run("backtest", "boll_revert", {}, "c", {"sharpe": 1.2, "periods_per_year": 0})
    ledger.record_run("backtest", "boll_revert", {}, "c", {"sharpe": None})
    rows = {r["run_id"]: r for r in ledger.list_runs()}
    row = rows[run_id]
    assert row["kind"] == "paper" and row["strategy"] == "boll_revert"
    assert row["params"] == {"k": 2, "window": 20}
    assert row["params_json"] == '{"k":2,"window":20}'
    assert row["params_hash"] == params_hash({"window": 20, "k": 2.0})
    assert (row["config_fingerprint"], row["data_fingerprint"]) == ("cfg-fp", "d")
    assert row["started_at"] == T0.isoformat()
    assert row["sharpe"] is None and row["sharpe_per_bar"] is None and row["verdict"] is None
    assert rows[other]["sharpe"] is None
    per_bar = [r["sharpe_per_bar"] for r in ledger.list_runs()]
    assert per_bar == [None] * 5  # bool, zero periods and None give no per-bar value either
    assert len(ledger.list_runs(limit=2)) == 2


def test_list_runs_is_newest_first(ledger: SqliteRunLedger) -> None:
    clock = ledger._clock
    assert isinstance(clock, SimClock)
    ids = []
    for i in range(3):
        ids.append(ledger.record_run("backtest", "s", {"i": i}, "c", {}))
        clock.advance(timedelta(minutes=1))
    ids.append(ledger.record_run("backtest", "t", {}, "c", {}))
    assert [r["run_id"] for r in ledger.list_runs()] == list(reversed(ids))
    assert [r["run_id"] for r in ledger.list_runs("s")] == list(reversed(ids[:3]))


@pytest.mark.parametrize(
    ("kind", "strategy", "verdict", "message"),
    [
        ("live", "s", None, "unknown run kind 'live'"),
        ("backtest", "s", "maybe", "unknown verdict 'maybe'"),
        ("backtest", "", None, "strategy must not be empty"),
    ],
)
def test_invalid_rows_are_refused(
    ledger: SqliteRunLedger, kind: str, strategy: str, verdict: str | None, message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        ledger.record_run(kind, strategy, {}, "c", {}, verdict=verdict)  # type: ignore[arg-type]
    assert not ledger.path.exists()


def test_reset_clears_one_strategy_and_no_handle_outlives_a_call(
    ledger: SqliteRunLedger,
) -> None:
    for i in range(3):
        ledger.record_run("sweep", "sma_cross", {"fast": i}, "c", {})
    ledger.record_run("sweep", "boll_revert", {"window": 1}, "c", {})
    assert ledger.reset("sma_cross") == 3
    assert ledger.trials_for("sma_cross") == 0 and ledger.trials_for("boll_revert") == 1
    ledger.path.unlink()  # nothing holds the file open (Windows can delete the folder)
    assert not ledger.path.exists()


def test_two_ledgers_on_one_file_see_each_other(tmp_path: Path) -> None:
    a = SqliteRunLedger(tmp_path / "l.db", clock=SimClock(T0))
    b = SqliteRunLedger(tmp_path / "l.db", clock=SimClock(T0))
    a.record_run("backtest", "s", {"p": 1}, "c", {})
    b.record_run("backtest", "s", {"p": 2}, "c", {})
    assert a.trials_for("s") == b.trials_for("s") == 2


def test_a_file_that_is_not_a_ledger_is_a_kestrel_error(tmp_path: Path) -> None:
    path = tmp_path / "ledger.db"
    path.write_bytes(b"this is not an sqlite database, just some bytes" * 20)
    broken = SqliteRunLedger(path)
    with pytest.raises(KestrelError, match="trial ledger"):
        broken.trials_for("s")
    with pytest.raises(KestrelError, match="trial ledger"):
        broken.record_run("backtest", "s", {}, "c", {})


def test_a_ledger_path_that_cannot_be_opened_is_a_kestrel_error(tmp_path: Path) -> None:
    folder = tmp_path / "is_a_dir.db"
    folder.mkdir()
    with pytest.raises(KestrelError, match="trial ledger"):
        SqliteRunLedger(folder).record_run("backtest", "s", {}, "c", {})


# --------------------------------------------------------------------------- provenance (I7)


PROVENANCE_KEYS = {
    "schema_version",
    "kestrel_version",
    "git_sha",
    "git_dirty",
    "python_version",
    "platform",
    "uv_lock_sha256",
    "config_fingerprint",
    "data_fingerprint",
    "packages",
}


def test_provenance_from_the_checkout() -> None:
    doc = SqliteRunLedger().provenance("cfg", "data")
    assert set(doc) == PROVENANCE_KEYS
    assert doc["schema_version"] == 1
    assert doc["kestrel_version"] == kestrel.__version__
    assert (doc["config_fingerprint"], doc["data_fingerprint"]) == ("cfg", "data")
    assert set(doc["packages"]) == set(PROVENANCE_PACKAGES)
    assert doc["packages"]["pandas"] == pd.__version__
    lock = (REPO_ROOT / "uv.lock").read_bytes().replace(b"\r\n", b"\n")
    assert doc["uv_lock_sha256"] == hashlib.sha256(lock).hexdigest()
    if doc["git_sha"] is not None:  # a source checkout; an exported tarball has no .git
        assert re.fullmatch(r"[0-9a-f]{40}", doc["git_sha"])
        assert isinstance(doc["git_dirty"], bool)
    assert provenance("cfg", "data") == doc  # no wall-clock value: deterministic
    assert not Path("state").exists()  # provenance never creates a ledger


def test_provenance_outside_a_checkout_is_null(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ledger_mod, "_source_root", lambda: None)
    doc = provenance(None, None)
    assert (doc["git_sha"], doc["git_dirty"], doc["uv_lock_sha256"]) == (None, None, None)
    assert doc["kestrel_version"] == kestrel.__version__


def test_git_state_without_git_or_in_a_plain_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert ledger_mod._git_state(tmp_path) == (None, None)  # not the top of a checkout
    monkeypatch.setattr(shutil, "which", lambda name: None)
    assert ledger_mod._git(REPO_ROOT, "rev-parse", "HEAD") is None
    assert ledger_mod._git_state(REPO_ROOT) == (None, None)


def test_git_failures_are_none(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*args: Any, **kwargs: Any) -> Any:
        raise OSError("git vanished")

    monkeypatch.setattr(subprocess, "run", boom)
    assert ledger_mod._git(REPO_ROOT, "status") is None


def test_package_versions_report_missing_packages(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ledger_mod, "PROVENANCE_PACKAGES", ("pandas", "no-such-package-xyz"))
    versions = ledger_mod._package_versions()
    assert versions == {"pandas": pd.__version__, "no-such-package-xyz": None}


def test_write_run_json(tmp_path: Path) -> None:
    out = tmp_path / "reports" / "run-1"
    doc = {"run_id": "run-1", "b": Path("x"), **provenance("cfg", None)}
    path = write_run_json(out, doc)
    assert path == out / "run.json"
    raw = path.read_bytes()
    assert raw.endswith(b"}\n") and b"\r\n" not in raw
    data = json.loads(raw)
    assert data["run_id"] == "run-1" and data["b"] == "x"
    assert list(data) == sorted(data)
    assert raw.decode("utf-8").startswith('{\n  "b": "x",')


def test_file_sha256_normalises_line_endings(tmp_path: Path) -> None:
    a, b = tmp_path / "a.txt", tmp_path / "b.txt"
    a.write_bytes(b"line one\r\nline two\r\n")
    b.write_bytes(b"line one\nline two\n")
    assert ledger_mod._file_sha256(a) == ledger_mod._file_sha256(b)
    assert ledger_mod._file_sha256(tmp_path / "missing") is None


def test_d33_canonical_json_writes_windows_paths_with_slashes() -> None:
    # "The same text for equal values on every platform": a Windows path renders as on POSIX.
    win = PureWindowsPath("data") / "cache"
    assert str(win) == "data\\cache"
    assert canonical_json({"path": win}) == canonical_json({"path": Path("data") / "cache"})
    assert canonical_json({"path": win}) == '{"path":"data/cache"}'
