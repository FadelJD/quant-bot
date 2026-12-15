"""Parquet cache and manifest (``kestrel.data.cache``), spec section 6 and D23.

D23: the cache used to rewrite the whole file on every append, and ``empty_ohlcv`` ignored its
arguments. Now an append rewrites only the partition each new bar falls in, every write goes
through a flushed temporary file and ``os.replace``, and ``empty_ohlcv()`` takes no arguments.
"""

from __future__ import annotations

import contextlib
import hashlib
import inspect
import json
import os
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pandas as pd
import pytest

from kestrel.data.cache import (
    MANIFEST_SCHEMA_VERSION,
    Manifest,
    ManifestEntry,
    ParquetCache,
    _sweep_orphans,
    atomic_write_bytes,
    atomic_write_parquet,
    sha256_file,
)
from kestrel.data.fetchers import SyntheticSource
from kestrel.data.schema import FILLED_COLUMN, META_COLUMNS, OHLCV_COLUMNS, empty_ohlcv
from kestrel.data.service import DataService
from kestrel.errors import DataError

NOW = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
SRC = SyntheticSource()


def d(text: str) -> datetime:
    return datetime.fromisoformat(text).replace(tzinfo=UTC)


def bars(symbol: str, start: str, end: str, timeframe: str = "1d") -> pd.DataFrame:
    return SRC.fetch(symbol, timeframe, d(start), d(end))


def make_cache(root: Path, mb: int = 50) -> ParquetCache:
    return ParquetCache(root / "cache", Manifest(root / "manifest.json"), max_partition_mb=mb)


class _Crash(BaseException):
    """Stands in for the process dying: not an Exception, so no handler catches it."""


def crash_on_replace(n: int) -> Callable[[Any, Any], None]:
    """An ``os.replace`` that dies on its ``n``-th call and works otherwise."""
    real = os.replace
    calls = {"n": 0}

    def fake(src: Any, dst: Any) -> None:
        calls["n"] += 1
        if calls["n"] == n:
            raise _Crash
        real(src, dst)

    return fake


def stamp(paths: list[Path]) -> dict[str, tuple[int, int, str]]:
    return {p.name: (p.stat().st_ino, p.stat().st_mtime_ns, sha256_file(p)) for p in paths}


# --------------------------------------------------------------------------- D23


def test_d23_empty_ohlcv_takes_no_arguments() -> None:
    assert not inspect.signature(empty_ohlcv).parameters
    frame = empty_ohlcv()
    assert frame.empty
    assert list(frame.columns) == [*OHLCV_COLUMNS, *META_COLUMNS]
    index = pd.DatetimeIndex(frame.index)
    assert str(index.tz) == "UTC" and index.name == "ts"
    assert all(frame[c].dtype == "float64" for c in OHLCV_COLUMNS)


def test_d23_tail_append_rewrites_only_the_affected_partition(tmp_path: Path) -> None:
    svc = DataService(SRC, make_cache(tmp_path, mb=0), market="crypto")  # 0 MB: split by year
    svc.get_bars("SYN2/USDT", "1d", d("2022-01-01"), d("2024-06-30"), now=NOW)
    parts = tmp_path / "cache" / "crypto" / "SYN2_USDT" / "1d"
    assert sorted(p.name for p in parts.iterdir()) == [
        "2022.parquet",
        "2023.parquet",
        "2024.parquet",
    ]
    assert not (parts.parent / "1d.parquet").exists()
    assert svc.cache.layout("crypto", "SYN2/USDT", "1d") == "partitioned"
    before = stamp(sorted(parts.glob("*.parquet")))
    svc.cache.writes.clear()
    svc.get_bars("SYN2/USDT", "1d", d("2022-01-01"), d("2024-09-30"), now=NOW)
    after = stamp(sorted(parts.glob("*.parquet")))
    assert [p.name for p in svc.cache.writes] == ["2024.parquet"]
    assert sorted(k for k in after if before[k] != after[k]) == ["2024.parquet"]
    # A repeated request writes nothing and fetches nothing.
    svc.cache.writes.clear()
    calls = svc.fetch_calls
    manifest_bytes = (tmp_path / "manifest.json").read_bytes()
    svc.get_bars("SYN2/USDT", "1d", d("2022-01-01"), d("2024-09-30"), now=NOW)
    assert svc.cache.writes == [] and svc.fetch_calls == calls
    assert (tmp_path / "manifest.json").read_bytes() == manifest_bytes
    assert svc.cache.verify("crypto", "SYN2/USDT", "1d")
    # Appending into a year that does not exist yet writes just that year.
    svc.cache.writes.clear()
    svc.get_bars("SYN2/USDT", "1d", d("2022-01-01"), d("2025-01-15"), now=NOW)
    assert [p.name for p in svc.cache.writes] == ["2024.parquet", "2025.parquet"]
    entry = svc.cache.manifest.get("crypto", "SYN2/USDT", "1d")
    assert entry is not None and entry.path == "crypto/SYN2_USDT/1d"
    assert sorted(entry.files) == [f"crypto/SYN2_USDT/1d/{y}.parquet" for y in range(2022, 2026)]
    lines = "".join(f"{Path(rel).name}:{h}\n" for rel, h in sorted(entry.files.items())).encode()
    assert entry.sha256 == hashlib.sha256(lines).hexdigest()
    assert entry.rows == 365 + 365 + 366 + 15


def test_d23_crash_between_write_and_rename_keeps_old_file_and_manifest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache = make_cache(tmp_path)
    cache.append(bars("SYN1/USDT", "2024-01-01", "2024-06-30"), source="s", now=NOW)
    target = tmp_path / "cache" / "crypto" / "SYN1_USDT" / "1d.parquet"
    good_bytes = target.read_bytes()
    good_manifest = (tmp_path / "manifest.json").read_bytes()
    tail = bars("SYN1/USDT", "2024-07-01", "2024-07-31")
    monkeypatch.setattr(os, "replace", crash_on_replace(1))
    with contextlib.suppress(_Crash):
        cache.append(tail, source="s", now=NOW)
    monkeypatch.undo()
    assert target.read_bytes() == good_bytes
    assert (tmp_path / "manifest.json").read_bytes() == good_manifest
    assert not list(target.parent.glob("*.tmp"))  # the dying writer removed its temp file
    fresh = make_cache(tmp_path)
    assert len(fresh.read("crypto", "SYN1/USDT", "1d")) == 182
    assert fresh.verify("crypto", "SYN1/USDT", "1d")
    # A half-written temp file from a killed process is ignored, then swept by the next write.
    orphan = target.with_name(".1d.parquet.999.deadbeef.tmp")
    orphan.write_bytes(good_bytes[: len(good_bytes) // 2])
    assert len(fresh.read("crypto", "SYN1/USDT", "1d")) == 182
    # Dying while the manifest is renamed: the data is in place, the manifest still parses.
    monkeypatch.setattr(os, "replace", crash_on_replace(2))
    with contextlib.suppress(_Crash):
        fresh.append(tail, source="s", now=NOW)
    monkeypatch.undo()
    assert not orphan.exists()
    Manifest(tmp_path / "manifest.json")  # raises if half-written
    healed = make_cache(tmp_path)
    assert len(healed.read("crypto", "SYN1/USDT", "1d")) == 213
    assert not healed.verify("crypto", "SYN1/USDT", "1d")  # the manifest is one write behind
    healed.append(tail, source="s", now=NOW)
    assert healed.verify("crypto", "SYN1/USDT", "1d")


def test_d23_interrupted_year_split_loses_nothing_and_heals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache = make_cache(tmp_path, mb=0)
    single = tmp_path / "cache" / "crypto" / "SYN1_USDT" / "1d.parquet"
    atomic_write_parquet(bars("SYN1/USDT", "2022-01-01", "2023-12-31"), single)
    tail = bars("SYN1/USDT", "2024-01-01", "2024-01-31")
    monkeypatch.setattr(os, "replace", crash_on_replace(3))  # 1 single, 2 2022, 3 2023
    with contextlib.suppress(_Crash):
        cache.append(tail, source="s", now=NOW)
    monkeypatch.undo()
    assert cache.layout("crypto", "SYN1/USDT", "1d") == "interrupted"
    assert len(cache.read("crypto", "SYN1/USDT", "1d")) == 730 + 31
    cache.append(tail, source="s", now=NOW)
    assert cache.layout("crypto", "SYN1/USDT", "1d") == "partitioned"
    assert len(cache.read("crypto", "SYN1/USDT", "1d")) == 761
    assert not single.exists()
    assert cache.verify("crypto", "SYN1/USDT", "1d")


# --------------------------------------------------------------------------- appends and writes


def test_append_merges_replaces_and_never_stores_filled(tmp_path: Path) -> None:
    cache = make_cache(tmp_path)
    assert cache.layout("crypto", "SYN1/USDT", "1d") == "none"
    assert cache.read("crypto", "SYN1/USDT", "1d").empty
    first = bars("SYN1/USDT", "2024-01-01", "2024-01-10")
    first[FILLED_COLUMN] = False
    cache.append(first, source="s", now=NOW)
    stored = pd.read_parquet(tmp_path / "cache" / "crypto" / "SYN1_USDT" / "1d.parquet")
    assert list(stored.columns) == [*OHLCV_COLUMNS, *META_COLUMNS]
    corrected = bars("SYN1/USDT", "2024-01-05", "2024-01-15")
    corrected.loc[corrected.index[0], "close"] = corrected["close"].iloc[0] * 1.001
    cache.append(corrected, source="s2", now=NOW)
    out = cache.read("crypto", "SYN1/USDT", "1d")
    assert len(out) == 15 and out.index.is_monotonic_increasing
    assert out.loc[pd.Timestamp("2024-01-05", tz="UTC"), "close"] == corrected["close"].iloc[0]
    entry = cache.manifest.get("crypto", "SYN1/USDT", "1d")
    assert entry is not None and entry.source == "s2" and entry.rows == 15
    assert cache.series() == [("crypto", "SYN1/USDT", "1d")]
    assert cache.size_bytes() > 0
    with pytest.raises(ValueError, match="empty frame"):
        cache.append(empty_ohlcv(), source="s")


def test_append_splits_a_single_file_once_it_grows_past_the_cap(tmp_path: Path) -> None:
    cache = make_cache(tmp_path)
    cache.append(bars("SYN1/USDT", "2022-01-01", "2022-12-31"), source="s", now=NOW)
    assert cache.layout("crypto", "SYN1/USDT", "1d") == "single"
    cache.max_partition_bytes = 1  # the next write exceeds the cap
    written = cache.append(bars("SYN1/USDT", "2023-01-01", "2023-03-31"), source="s", now=NOW)
    assert [p.name for p in written] == ["2022.parquet", "2023.parquet"]
    assert cache.layout("crypto", "SYN1/USDT", "1d") == "partitioned"
    cache.max_partition_bytes = 50 * 1024 * 1024  # never goes back to a single file
    cache.append(bars("SYN1/USDT", "2023-04-01", "2023-04-30"), source="s", now=NOW)
    assert cache.layout("crypto", "SYN1/USDT", "1d") == "partitioned"
    assert len(cache.read("crypto", "SYN1/USDT", "1d")) == 365 + 120


def test_write_replaces_a_series_and_records_its_extent(tmp_path: Path) -> None:
    cache = make_cache(tmp_path, mb=0)
    target = cache.write(bars("SYN3/USDT", "2022-06-01", "2023-06-30"), source="s", now=NOW)
    assert target == tmp_path / "cache" / "crypto" / "SYN3_USDT" / "1d"
    assert sorted(p.name for p in target.iterdir()) == ["2022.parquet", "2023.parquet"]
    cache.max_partition_bytes = 50 * 1024 * 1024
    small = bars("SYN3/USDT", "2024-01-01", "2024-01-31")
    target = cache.write(small, source="s", now=NOW)
    assert target.name == "1d.parquet" and not (target.parent / "1d").exists()
    entry = cache.manifest.get("crypto", "SYN3/USDT", "1d")
    assert entry is not None
    assert (entry.rows, entry.first_ts, entry.last_ts) == (
        31,
        "2024-01-01T00:00:00+00:00",
        "2024-01-31T00:00:00+00:00",
    )
    assert (entry.covered_from, entry.covered_to) == (entry.first_ts, entry.last_ts)
    assert entry.sha256 == sha256_file(target) and entry.path == "crypto/SYN3_USDT/1d.parquet"
    assert cache.verify("crypto", "SYN3/USDT", "1d")


def test_verify_detects_tampering_and_missing_entries(tmp_path: Path) -> None:
    cache = make_cache(tmp_path)
    assert not cache.verify("crypto", "SYN1/USDT", "1d")  # no entry
    cache.append(bars("SYN1/USDT", "2024-01-01", "2024-01-31"), source="s", now=NOW)
    path = tmp_path / "cache" / "crypto" / "SYN1_USDT" / "1d.parquet"
    assert cache.verify("crypto", "SYN1/USDT", "1d")
    extra = path.parent / "1d" / "2030.parquet"
    atomic_write_parquet(bars("SYN1/USDT", "2024-02-01", "2024-02-02"), extra)
    assert not cache.verify("crypto", "SYN1/USDT", "1d")  # a file the manifest never saw
    extra.unlink()
    atomic_write_parquet(bars("SYN1/USDT", "2024-01-01", "2024-01-30"), path)
    assert not cache.verify("crypto", "SYN1/USDT", "1d")  # bytes differ from the hash
    entry = cache.manifest.get("crypto", "SYN1/USDT", "1d")
    assert entry is not None
    entry.files = {}
    assert not cache.verify("crypto", "SYN1/USDT", "1d")


def test_record_coverage_only_widens(tmp_path: Path) -> None:
    cache = make_cache(tmp_path)
    cache.record_coverage("crypto", "NONE/USDT", "1d", covered_to=NOW)  # no entry: no-op
    assert cache.manifest.entries == {}
    cache.append(
        bars("SYN1/USDT", "2024-01-10", "2024-01-20"),
        source="s",
        now=NOW,
        covered_from=d("2024-01-10"),
        covered_to=d("2024-01-20"),
    )
    cache.record_coverage(
        "crypto", "SYN1/USDT", "1d", covered_from=d("2024-01-01"), covered_to=d("2024-01-15")
    )
    entry = cache.manifest.get("crypto", "SYN1/USDT", "1d")
    assert entry is not None
    assert (entry.covered_from, entry.covered_to) == (
        "2024-01-01T00:00:00+00:00",
        "2024-01-20T00:00:00+00:00",
    )
    cache.record_coverage("crypto", "SYN1/USDT", "1d", covered_to=d("2024-02-01"))
    assert entry.covered_to == "2024-02-01T00:00:00+00:00"
    assert entry.covered_from == "2024-01-01T00:00:00+00:00"


# --------------------------------------------------------------------------- manifest


def test_manifest_is_pretty_stable_json(tmp_path: Path) -> None:
    cache = make_cache(tmp_path)
    cache.append(bars("SYN2/USDT", "2024-01-01", "2024-12-31"), source="synthetic", now=NOW)
    cache.append(bars("SYN1/USDT", "2024-01-01", "2024-01-02"), source="synthetic", now=NOW)
    raw = json.loads((tmp_path / "manifest.json").read_text(encoding="utf-8"))
    assert raw["schema_version"] == MANIFEST_SCHEMA_VERSION == 2
    assert list(raw["entries"]) == ["crypto/SYN1/USDT/1d", "crypto/SYN2/USDT/1d"]
    entry = raw["entries"]["crypto/SYN2/USDT/1d"]
    path = tmp_path / "cache" / entry["path"]
    assert entry["path"] == "crypto/SYN2_USDT/1d.parquet"
    assert entry["sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()
    assert entry["files"] == {entry["path"]: entry["sha256"]}
    assert (entry["source"], entry["fetched_at"], entry["rows"]) == (
        "synthetic",
        NOW.isoformat(),
        366,
    )
    assert entry["first_ts"] == "2024-01-01T00:00:00+00:00"
    assert entry["last_ts"] == "2024-12-31T00:00:00+00:00"
    assert (tmp_path / "manifest.json").read_text(encoding="utf-8").endswith("}\n")


def test_manifest_loads_version_1_and_ignores_unknown_keys(tmp_path: Path) -> None:
    path = tmp_path / "manifest.json"
    v1 = {
        "schema_version": 1,
        "entries": {
            "crypto/BTC/USDT/1d": {
                "market": "crypto",
                "symbol": "BTC/USDT",
                "timeframe": "1d",
                "source": "ccxt",
                "fetched_at": "2026-01-01T00:00:00+00:00",
                "rows": 10,
                "first_ts": "2025-12-01T00:00:00+00:00",
                "last_ts": "2025-12-10T00:00:00+00:00",
                "path": "crypto/BTC_USDT/1d.parquet",
                "future_field": "ignored",
            }
        },
    }
    path.write_text(json.dumps(v1), encoding="utf-8")
    entry = Manifest(path).get("crypto", "BTC/USDT", "1d")
    assert entry is not None and entry.rows == 10
    assert (entry.sha256, entry.files, entry.covered_from) == ("", {}, None)


@pytest.mark.parametrize("text", ["{not json", "[]", '{"entries": {"k": {"rows": 1}}}'])
def test_unreadable_manifest_is_a_data_error(tmp_path: Path, text: str) -> None:
    path = tmp_path / "manifest.json"
    path.write_text(text, encoding="utf-8")
    with pytest.raises(DataError, match="unreadable data manifest"):
        Manifest(path)


def test_manifest_fingerprint_is_content_only(tmp_path: Path) -> None:
    a, b = make_cache(tmp_path / "a"), make_cache(tmp_path / "b")
    for cache, when in ((a, NOW), (b, datetime(2027, 1, 1, tzinfo=UTC))):
        for sym in ("SYN1/USDT", "SYN2/USDT"):
            cache.append(bars(sym, "2024-01-01", "2024-03-31"), source="synthetic", now=when)
    fa, fb = a.manifest.fingerprint(), b.manifest.fingerprint()
    assert len(fa) == 64 and fa == fb  # other folder, other fetch time: same data, same print
    key = Manifest.key("crypto", "SYN1/USDT", "1d")
    assert key == "crypto/SYN1/USDT/1d"
    assert a.manifest.fingerprint([key]) != fa
    assert a.manifest.fingerprint([key, key]) == a.manifest.fingerprint([key])
    assert a.manifest.fingerprint([key, "crypto/NOPE/USDT/1d"]) != a.manifest.fingerprint([key])
    b.append(bars("SYN1/USDT", "2024-04-01", "2024-04-02"), source="synthetic", now=NOW)
    assert b.manifest.fingerprint() != fa


def test_manifest_entry_defaults() -> None:
    entry = ManifestEntry("crypto", "X/USDT", "1d", "s", "t", 0, None, None, "p")
    assert (entry.sha256, entry.files, entry.covered_from, entry.covered_to) == ("", {}, None, None)


# --------------------------------------------------------------------------- atomic writes


def test_atomic_write_cleans_up_after_a_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "deep" / "file.bin"
    atomic_write_bytes(target, b"old")
    monkeypatch.setattr(os, "replace", crash_on_replace(1))
    with pytest.raises(_Crash):
        atomic_write_bytes(target, b"new")
    monkeypatch.setattr(os, "replace", crash_on_replace(1))
    with pytest.raises(_Crash):
        atomic_write_parquet(
            bars("SYN1/USDT", "2024-01-01", "2024-01-02"), tmp_path / "deep" / "x.parquet"
        )
    monkeypatch.undo()
    assert target.read_bytes() == b"old"
    assert sorted(p.name for p in target.parent.iterdir()) == ["file.bin"]
    assert sha256_file(target) == hashlib.sha256(b"old").hexdigest()
    _sweep_orphans(tmp_path / "nowhere" / "file.bin")  # missing folder: no error
