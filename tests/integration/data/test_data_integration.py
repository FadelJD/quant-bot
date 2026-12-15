"""Data layer end to end: the CLI over a project folder, and crash safety at every write.

Integration tier: a real ``kestrel init`` project and the in-process CLI, and long loops over a
multi-year partitioned cache. No network (synthetic and fixture sources only).
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pandas as pd
import pytest

from kestrel.backtest.runner import load_frames
from kestrel.config import DataConfig
from kestrel.data.cache import Manifest, ParquetCache
from kestrel.data.fetchers import SyntheticSource
from kestrel.data.schema import validate_ohlcv
from kestrel.data.service import DataService
from kestrel.ledger import frames_fingerprint, manifest_fingerprint
from tests.helpers import FIXTURES_DIR, make_run_config, run_cli

NOW = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)


def d(text: str) -> datetime:
    return datetime.fromisoformat(text).replace(tzinfo=UTC)


class _Crash(BaseException):
    """Stands in for the process dying mid-write."""


def crash_on_replace(n: int) -> Callable[[Any, Any], None]:
    real = os.replace
    calls = {"n": 0}

    def fake(src: Any, dst: Any) -> None:
        calls["n"] += 1
        if calls["n"] == n:
            raise _Crash
        real(src, dst)

    return fake


def fetch_json(*extra: str) -> dict[str, Any]:
    result = run_cli(
        "data",
        "fetch",
        "--market",
        "crypto",
        "--universe",
        "synthetic_5",
        "--from",
        "2024-01-01",
        "--to",
        "2024-12-31",
        "--source",
        "synthetic",
        "--json",
        *extra,
    )
    assert result.exit_code == 0, result.output
    data: dict[str, Any] = json.loads(result.stdout)
    return data


def test_data_fetch_twice_through_the_cli_makes_zero_source_calls(kestrel_project: Path) -> None:
    first = fetch_json()
    files = sorted((kestrel_project / "data" / "cache").rglob("*.parquet"))
    manifest = kestrel_project / "data" / "manifest.json"
    stamps = {p: (p.stat().st_ino, p.stat().st_mtime_ns) for p in files}
    manifest_bytes = manifest.read_bytes()
    second = fetch_json()
    assert first["fetches"] == 5 and second["fetches"] == 0
    assert first["series"] == second["series"]
    assert [row["bars"] for row in first["series"]] == [366] * 5
    assert len(files) == 5 and manifest.read_bytes() == manifest_bytes
    assert all((p.stat().st_ino, p.stat().st_mtime_ns) == stamps[p] for p in files)
    entries = json.loads(manifest_bytes)["entries"]
    assert sorted(entries) == [f"crypto/SYN{i}/USDT/1d" for i in range(1, 6)]
    check = run_cli("data", "check", "--json")
    assert check.exit_code == 0, check.output
    report = json.loads(check.stdout)
    assert report["ok"] is True and {r["status"] for r in report["rows"]} == {"ok"}


def test_data_check_through_the_cli_reports_a_tampered_file(kestrel_project: Path) -> None:
    fetch_json()
    target = kestrel_project / "data" / "cache" / "crypto" / "SYN3_USDT" / "1d.parquet"
    frame = pd.read_parquet(target)
    frame.iloc[:-1].to_parquet(target)  # still valid parquet, but not the bytes it was
    result = run_cli("data", "check", "--json")
    assert result.exit_code == 2, result.output
    report = json.loads(result.stdout)
    status = {r["symbol"]: r["status"] for r in report["rows"]}
    assert status["SYN3/USDT"] == "hash_mismatch" and status["SYN1/USDT"] == "ok"
    assert report["ok"] is False and report["problems"]


@pytest.mark.parametrize(
    ("year_split", "writes"), [(False, 2), (True, 3)], ids=["single-file", "yearly-files"]
)
def test_a_crash_at_any_write_loses_nothing_and_the_next_write_heals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, year_split: bool, writes: int
) -> None:
    # The tail append replaces: one file then the manifest (single file), or the 2024 and 2025
    # files then the manifest (yearly files). Kill the process at each of them in turn.
    src = SyntheticSource()
    base = src.fetch("SYN1/USDT", "1d", d("2022-01-01"), d("2024-06-30"))
    tail = src.fetch("SYN1/USDT", "1d", d("2024-07-01"), d("2025-02-28"))
    full = pd.concat([base, tail])
    mb = 0 if year_split else 50
    for n in range(1, writes + 2):
        root = tmp_path / f"crash{n}"
        cache = ParquetCache(root / "cache", Manifest(root / "m.json"), mb)
        cache.append(base, source="s", now=NOW)
        monkeypatch.setattr(os, "replace", crash_on_replace(n))
        try:
            cache.append(tail, source="s", now=NOW)
            completed = True
        except _Crash:
            completed = False
        monkeypatch.undo()
        assert completed is (n == writes + 1), n
        fresh = ParquetCache(root / "cache", Manifest(root / "m.json"), mb)  # the manifest parses
        seen = fresh.read("crypto", "SYN1/USDT", "1d")
        # The old series, plus perhaps part of the tail: no half-written file, no lost bar.
        assert seen.index.is_unique and seen.index.is_monotonic_increasing
        assert seen.index[0] == base.index[0] and len(seen) >= len(base)
        pd.testing.assert_frame_equal(
            seen[["open", "close"]], full.loc[seen.index, ["open", "close"]], check_freq=False
        )
        fresh.append(tail, source="s", now=NOW)  # the next write heals whatever was cut short
        assert len(fresh.read("crypto", "SYN1/USDT", "1d")) == len(full)
        assert fresh.verify("crypto", "SYN1/USDT", "1d")
        assert not list((root / "cache").rglob("*.tmp"))
        layout = fresh.layout("crypto", "SYN1/USDT", "1d")
        assert layout == ("partitioned" if year_split else "single")


def test_fixture_presets_feed_the_same_bars_as_the_committed_files(tmp_path: Path) -> None:
    for preset, n, market in (
        ("fixtures_crypto", 731, "crypto"),
        ("fixtures_equities", 502, "equities"),
    ):
        cfg = make_run_config(preset)
        frames = load_frames(cfg, root=tmp_path)
        assert len(frames) == (5 if market == "crypto" else 10)
        for frame in frames.values():
            assert len(frame) == n
            validate_ohlcv(frame, timeframe="1d", market=market)
        again = load_frames(cfg, root=tmp_path)  # second load: from the cache, same bars
        assert frames_fingerprint(again) == frames_fingerprint(frames)
    manifest = tmp_path / "data" / "manifest.json"
    fp = manifest_fingerprint(manifest)
    assert fp is not None and len(json.loads(manifest.read_text())["entries"]) == 15
    svc = DataService.from_config(
        DataConfig(source="fixtures", fixtures_dir=FIXTURES_DIR), "crypto", root=tmp_path
    )
    svc.get_bars("BTC/USDT", "1d", d("2024-01-01"), d("2025-12-31"), now=NOW)
    assert svc.fetch_calls == 0 and manifest_fingerprint(manifest) == fp
