"""``BacktestResult``: ``result.json``, save and load, and determinism (spec section 9: "Same
config, same data, same seed produces byte-identical reports. A test runs a backtest twice and
diffs the JSON output.")
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path, PurePosixPath, PureWindowsPath

import numpy as np
import pandas as pd
import pytest

from kestrel.backtest import Backtester, BacktestResult
from kestrel.backtest.engine import RESULT_FILES, RESULT_SCHEMA_VERSION, jsonable
from kestrel.errors import ConfigError
from kestrel.reporting.metrics import ROUND_TRIP_COLUMNS
from tests.helpers import synthetic_frames
from tests.unit.backtest.support import Scripted, bt_config, hold_or

A, B = "AAA/USDT", "BBB/USDT"


def run_once() -> BacktestResult:
    frames = synthetic_frames([A, B], n=90, start=datetime(2024, 1, 1, tzinfo=UTC))
    plan = {5: {A: 0.4, B: 0.4}, 30: {A: 0.8}, 50: {B: 0.5}, 70: {}}
    cfg = bt_config(risk={"rebalance_band": 0.02})
    return Backtester(cfg, Scripted(hold_or(plan), requires=("sma_5",)), frames, run_id="det").run()


@pytest.fixture(scope="module")
def result() -> BacktestResult:
    return run_once()


def test_determinism_two_runs_save_byte_identical_files(tmp_path: Path) -> None:
    first = run_once().save(tmp_path / "a")
    second = run_once().save(tmp_path / "b")
    names = sorted(p.name for p in first.iterdir())
    assert names == sorted([*RESULT_FILES, "regimes.parquet"])
    assert names == sorted(p.name for p in second.iterdir())
    for name in names:
        assert (first / name).read_bytes() == (second / name).read_bytes(), name


def test_result_json_has_no_wall_clock_and_only_finite_numbers(result: BacktestResult) -> None:
    text = result.to_json()
    assert text.endswith("\n")
    doc = json.loads(text)
    assert doc["schema_version"] == RESULT_SCHEMA_VERSION
    assert (doc["run_id"], doc["strategy"]) == ("det", "scripted_05c")
    assert doc["n_trades"] == len(result.trades) > 0
    assert doc["n_round_trips"] == len(result.round_trips) > 0
    assert doc["n_events"] == len(result.events)
    assert doc["metrics"] == result.metrics
    assert "generated_at" not in text and "NaN" not in text and "Infinity" not in text
    assert doc["config"]["backtest"]["start"] == "2024-01-01"


def test_save_and_load_restore_every_field_but_features(
    result: BacktestResult, tmp_path: Path
) -> None:
    back = BacktestResult.load(result.save(tmp_path / "saved"))
    for name in ("run_id", "strategy", "params", "metrics", "config", "events", "banners"):
        assert getattr(back, name) == getattr(result, name), name
    pd.testing.assert_frame_equal(back.equity_curve, result.equity_curve)
    pd.testing.assert_frame_equal(back.trades, result.trades)
    pd.testing.assert_frame_equal(back.round_trips, result.round_trips)
    assert result.regimes is not None and back.regimes is not None
    pd.testing.assert_frame_equal(back.regimes, result.regimes)
    assert back.features == {}
    assert back.to_json() == result.to_json()


def test_saving_without_regimes_removes_a_stale_regimes_file(
    result: BacktestResult, tmp_path: Path
) -> None:
    out = result.save(tmp_path / "r")
    assert (out / "regimes.parquet").is_file()
    result.regimes, kept = None, result.regimes
    try:
        result.save(out)
    finally:
        result.regimes = kept
    assert not (out / "regimes.parquet").exists()
    assert BacktestResult.load(out).regimes is None
    result.regimes = None
    try:
        result.save(tmp_path / "fresh")  # nothing to remove
    finally:
        result.regimes = kept
    assert not (tmp_path / "fresh" / "regimes.parquet").exists()


def test_load_without_round_trips_rebuilds_them_from_the_trades(
    result: BacktestResult, tmp_path: Path
) -> None:
    out = result.save(tmp_path / "old")
    (out / "round_trips.parquet").unlink()
    back = BacktestResult.load(out)
    pd.testing.assert_frame_equal(back.round_trips, result.round_trips)


@pytest.mark.parametrize("missing", [f for f in RESULT_FILES if f != "round_trips.parquet"])
def test_load_refuses_a_folder_missing_a_file(
    result: BacktestResult, tmp_path: Path, missing: str
) -> None:
    out = result.save(tmp_path / "x")
    (out / missing).unlink()
    with pytest.raises(ConfigError, match=f"missing {missing}"):
        BacktestResult.load(out)


def test_load_refuses_another_schema_version(result: BacktestResult, tmp_path: Path) -> None:
    out = result.save(tmp_path / "v")
    doc = json.loads((out / "result.json").read_text(encoding="utf-8"))
    doc["schema_version"] = 99
    (out / "result.json").write_text(json.dumps(doc), encoding="utf-8")
    with pytest.raises(ConfigError, match="schema_version 99"):
        BacktestResult.load(out)


def test_events_jsonl_is_one_compact_object_per_line(
    result: BacktestResult, tmp_path: Path
) -> None:
    out = result.save(tmp_path / "e")
    raw = (out / "events.jsonl").read_bytes()
    assert b"\r\n" not in raw
    lines = raw.decode("utf-8").splitlines()
    assert [json.loads(line) for line in lines] == result.events
    assert all(": " not in line for line in lines)


def test_returns_are_per_bar_simple_returns(result: BacktestResult) -> None:
    eq = result.equity_curve["equity"].to_numpy()
    r = result.returns
    assert len(r) == len(eq) - 1
    assert list(r) == pytest.approx(list(eq[1:] / eq[:-1] - 1), rel=1e-12)


def test_default_round_trips_are_an_empty_canonical_table() -> None:
    res = BacktestResult("r", "s", {}, pd.DataFrame(), pd.DataFrame(), {}, {})
    assert tuple(res.round_trips.columns) == ROUND_TRIP_COLUMNS
    assert res.round_trips.empty
    assert res.banners == [] and res.events == [] and res.regimes is None


@dataclass
class _Point:
    x: float
    when: date


class _Opaque:
    def __str__(self) -> str:
        return "opaque"


def test_jsonable_turns_values_into_plain_json() -> None:
    value = {
        1: (np.int64(3), np.float64(2.5), np.bool_(True), None, "s", False),
        "nan": math.nan,
        "inf": [np.float32("inf"), -math.inf],
        "ts": datetime(2024, 1, 2, 3, tzinfo=UTC),
        "day": date(2024, 1, 2),
        "paths": [PurePosixPath("a/b"), PureWindowsPath(r"c:\data\cache")],
        "point": _Point(1.5, date(2024, 1, 1)),
        "type": _Point,
        "other": _Opaque(),
    }
    assert jsonable(value) == {
        "1": [3, 2.5, True, None, "s", False],
        "nan": None,
        "inf": [None, None],
        "ts": "2024-01-02T03:00:00+00:00",
        "day": "2024-01-02",
        "paths": ["a/b", "c:/data/cache"],
        "point": {"x": 1.5, "when": "2024-01-01"},
        "type": str(_Point),
        "other": "opaque",
    }
    assert isinstance(jsonable(np.int64(3)), int)
    assert isinstance(jsonable(np.bool_(False)), bool)
    json.dumps(jsonable(value), allow_nan=False)
