"""Parquet cache with a manifest: ``data/cache/{market}/{symbol}/{timeframe}.parquet``.

Layout and write rules (D23):

- One file per series, ``{timeframe}.parquet``, until it grows past ``max_partition_mb``; then
  one file per calendar year, ``{timeframe}/{year}.parquet``. A series never goes back to a
  single file.
- :meth:`ParquetCache.append` merges new bars into the cache and rewrites only the partition
  each new bar belongs to. Untouched years are never rewritten.
- Every file is written to a temporary sibling, flushed to disk, then moved over the target with
  :func:`os.replace` (atomic on POSIX and Windows). A crash leaves either the old file or the new
  one, never half a parquet; an orphaned ``.tmp`` file is ignored by readers and removed by the
  next write of that file.
- The manifest records per series: source, fetch time, rows, first and last bar, path, the
  SHA-256 of the parquet bytes, and how far the source has been asked (``covered_from`` and
  ``covered_to``), so a repeated request makes no source call. It is written atomically too.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import uuid
from collections.abc import Iterable
from dataclasses import asdict, dataclass, field, fields
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

import pandas as pd

from kestrel.data.schema import META_COLUMNS, OHLCV_COLUMNS, empty_ohlcv
from kestrel.errors import DataError

MANIFEST_SCHEMA_VERSION = 2
"""Version 2 adds ``sha256``, ``files``, ``covered_from`` and ``covered_to``; version 1 loads."""

Layout = Literal["none", "single", "partitioned", "interrupted"]


def _safe(symbol: str) -> str:
    return symbol.replace("/", "_").replace(":", "_")


def sha256_file(path: Path) -> str:
    """SHA-256 of a file's bytes as lowercase hex."""
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _tmp_sibling(path: Path) -> Path:
    return path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")


def _sweep_orphans(path: Path) -> None:
    """Remove temporary files a crashed writer left next to ``path``."""
    if not path.parent.is_dir():
        return
    for orphan in path.parent.glob(f".{path.name}.*.tmp"):
        with contextlib.suppress(OSError):
            orphan.unlink()


def atomic_write_bytes(path: Path, data: bytes) -> None:
    """Write ``data`` to ``path`` through a flushed temporary file and :func:`os.replace`."""
    path.parent.mkdir(parents=True, exist_ok=True)
    _sweep_orphans(path)
    tmp = _tmp_sibling(path)
    try:
        with tmp.open("wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise


def atomic_write_parquet(frame: pd.DataFrame, path: Path) -> None:
    """Write ``frame`` as parquet (index kept) to ``path`` atomically."""
    path.parent.mkdir(parents=True, exist_ok=True)
    _sweep_orphans(path)
    tmp = _tmp_sibling(path)
    try:
        with tmp.open("wb") as fh:
            frame.to_parquet(fh, index=True)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise


def _read_parquet(path: Path) -> pd.DataFrame:
    frame = pd.read_parquet(path)
    frame.index = pd.DatetimeIndex(frame.index).tz_convert("UTC")
    frame.index.name = "ts"
    return frame


def _merge(old: pd.DataFrame | None, new: pd.DataFrame) -> pd.DataFrame:
    merged = new if old is None or old.empty else pd.concat([old, new])
    merged = merged[~merged.index.duplicated(keep="last")].sort_index()
    merged.index.name = "ts"
    return merged


@dataclass
class ManifestEntry:
    """One cached series' provenance."""

    market: str
    symbol: str
    timeframe: str
    source: str
    fetched_at: str
    rows: int
    first_ts: str | None
    last_ts: str | None
    path: str
    """POSIX path relative to the cache root: the file, or the directory of yearly files."""
    sha256: str = ""
    """SHA-256 of the parquet bytes; for yearly files, of the sorted ``name:sha256`` lines."""
    files: dict[str, str] = field(default_factory=dict)
    """Per file: POSIX path relative to the cache root -> SHA-256 of its bytes."""
    covered_from: str | None = None
    """Earliest instant the source has been asked for; nothing exists before ``first_ts``."""
    covered_to: str | None = None
    """Latest bar open the source has been asked for; nothing exists after ``last_ts``."""


_ENTRY_FIELDS = frozenset(f.name for f in fields(ManifestEntry))


class Manifest:
    """JSON manifest of every cached series, keyed by ``market/symbol/timeframe``."""

    def __init__(self, path: Path) -> None:
        """Load the manifest at ``path`` if it exists.

        Raises:
            DataError: If the file exists but is not a readable manifest.
        """
        self.path = Path(path)
        self.entries: dict[str, ManifestEntry] = {}
        if self.path.exists():
            try:
                raw = json.loads(self.path.read_text(encoding="utf-8"))
                for key, val in raw.get("entries", {}).items():
                    known = {k: v for k, v in val.items() if k in _ENTRY_FIELDS}
                    self.entries[key] = ManifestEntry(**known)
            except (ValueError, TypeError, AttributeError) as exc:
                raise DataError(f"unreadable data manifest {self.path}: {exc}") from exc

    @staticmethod
    def key(market: str, symbol: str, timeframe: str) -> str:
        """Manifest key for a series."""
        return f"{market}/{symbol}/{timeframe}"

    def get(self, market: str, symbol: str, timeframe: str) -> ManifestEntry | None:
        """The entry for a series, or ``None``."""
        return self.entries.get(self.key(market, symbol, timeframe))

    def record(self, entry: ManifestEntry) -> None:
        """Insert or replace an entry and write the file."""
        self.entries[self.key(entry.market, entry.symbol, entry.timeframe)] = entry
        self.save()

    def save(self) -> None:
        """Write the manifest atomically as pretty JSON with stable key order."""
        payload = {
            "schema_version": MANIFEST_SCHEMA_VERSION,
            "entries": {k: asdict(v) for k, v in sorted(self.entries.items())},
        }
        text = json.dumps(payload, indent=2, sort_keys=True) + "\n"
        atomic_write_bytes(self.path, text.encode("utf-8"))

    def fingerprint(self, keys: Iterable[str] | None = None) -> str:
        """SHA-256 identifying exactly which data a run used.

        Covers, per series, the key, source, row count, first and last bar and the content hash.
        Fetch times and paths are left out, so re-fetching identical bars on another machine
        gives the same fingerprint. A requested key with no entry still changes the result.

        Args:
            keys: Series keys (see :meth:`key`); every entry when omitted.

        Returns:
            Lowercase hex digest.
        """
        wanted = sorted(self.entries) if keys is None else sorted(set(keys))
        rows: list[list[Any]] = []
        for key in wanted:
            e = self.entries.get(key)
            if e is None:
                rows.append([key, None])
            else:
                rows.append([key, e.source, e.rows, e.first_ts, e.last_ts, e.sha256])
        blob = json.dumps(rows, separators=(",", ":"), sort_keys=True).encode("utf-8")
        return hashlib.sha256(blob).hexdigest()


class ParquetCache:
    """Read and write canonical OHLCV frames as parquet."""

    def __init__(self, root: Path, manifest: Manifest, max_partition_mb: int = 50) -> None:
        """Create a cache rooted at ``root``."""
        self.root = Path(root)
        self.manifest = manifest
        self.max_partition_bytes = max_partition_mb * 1024 * 1024
        self.writes: list[Path] = []
        """Every parquet file this instance wrote, in order (for audits and checks)."""

    def dir_for(self, market: str, symbol: str) -> Path:
        """Directory holding one symbol's files."""
        return self.root / market / _safe(symbol)

    def _single_path(self, market: str, symbol: str, timeframe: str) -> Path:
        return self.dir_for(market, symbol) / f"{timeframe}.parquet"

    def _partition_dir(self, market: str, symbol: str, timeframe: str) -> Path:
        return self.dir_for(market, symbol) / timeframe

    def _parts(self, market: str, symbol: str, timeframe: str) -> list[Path]:
        parts = self._partition_dir(market, symbol, timeframe)
        return sorted(parts.glob("*.parquet")) if parts.is_dir() else []

    def layout(self, market: str, symbol: str, timeframe: str) -> Layout:
        """How a series is stored: not at all, one file, yearly files, or a split cut short."""
        single = self._single_path(market, symbol, timeframe).exists()
        parts = bool(self._parts(market, symbol, timeframe))
        if single and parts:
            return "interrupted"
        if parts:
            return "partitioned"
        return "single" if single else "none"

    def files_for(self, market: str, symbol: str, timeframe: str) -> list[Path]:
        """Every parquet file holding the series, single file first."""
        single = self._single_path(market, symbol, timeframe)
        return ([single] if single.exists() else []) + self._parts(market, symbol, timeframe)

    def read(self, market: str, symbol: str, timeframe: str) -> pd.DataFrame:
        """Read the cached frame for a series, or an empty canonical frame if none."""
        frames = [_read_parquet(p) for p in self.files_for(market, symbol, timeframe)]
        if not frames:
            return empty_ohlcv()
        out = pd.concat(frames) if len(frames) > 1 else frames[0]
        out = out[~out.index.duplicated(keep="last")].sort_index()
        out.index.name = "ts"
        return out

    def _write(self, frame: pd.DataFrame, path: Path) -> None:
        atomic_write_parquet(frame, path)
        self.writes.append(path)

    def _split(self, market: str, symbol: str, timeframe: str, frame: pd.DataFrame) -> list[Path]:
        """Write ``frame`` as yearly files, then drop the single file and stale years."""
        parts = self._partition_dir(market, symbol, timeframe)
        written: list[Path] = []
        for year, chunk in frame.groupby(pd.DatetimeIndex(frame.index).year):
            path = parts / f"{year}.parquet"
            self._write(chunk, path)
            written.append(path)
        for stale in set(self._parts(market, symbol, timeframe)) - set(written):
            stale.unlink()
        self._single_path(market, symbol, timeframe).unlink(missing_ok=True)
        return written

    def _canonical(self, frame: pd.DataFrame) -> tuple[str, str, str, pd.DataFrame]:
        if frame.empty:
            raise ValueError("refusing to write an empty frame")
        market = str(frame["market"].iloc[0])
        symbol = str(frame["symbol"].iloc[0])
        timeframe = str(frame["timeframe"].iloc[0])
        out = frame[[*OHLCV_COLUMNS, *META_COLUMNS]].sort_index()
        out = out[~out.index.duplicated(keep="last")]
        out.index.name = "ts"
        return market, symbol, timeframe, out

    def append(
        self,
        frame: pd.DataFrame,
        *,
        source: str,
        now: datetime | None = None,
        covered_from: datetime | None = None,
        covered_to: datetime | None = None,
    ) -> list[Path]:
        """Merge new bars into a series, rewriting only the partitions they fall in.

        A bar already cached at the same timestamp is replaced. Columns other than the canonical
        ones (``filled``) are never written.

        Args:
            frame: Canonical OHLCV frame with ``symbol``, ``market`` and ``timeframe`` columns.
            source: Name of the source that produced it.
            now: Fetch time (UTC); defaults to the wall clock.
            covered_from: Earliest instant the source was asked for, if earlier than recorded.
            covered_to: Latest bar open the source was asked for, if later than recorded.

        Returns:
            The parquet files written.
        """
        market, symbol, timeframe, new = self._canonical(frame)
        layout = self.layout(market, symbol, timeframe)
        if layout == "interrupted":
            # A split was cut short: the single file still holds everything. Finish it first.
            self._split(market, symbol, timeframe, self.read(market, symbol, timeframe))
            layout = "partitioned"
        written: list[Path] = []
        if layout == "partitioned":
            parts = self._partition_dir(market, symbol, timeframe)
            for year, chunk in new.groupby(pd.DatetimeIndex(new.index).year):
                path = parts / f"{year}.parquet"
                old = _read_parquet(path) if path.exists() else None
                self._write(_merge(old, chunk), path)
                written.append(path)
        else:
            single = self._single_path(market, symbol, timeframe)
            old = _read_parquet(single) if single.exists() else None
            merged = _merge(old, new)
            self._write(merged, single)
            written.append(single)
            if single.stat().st_size > self.max_partition_bytes:
                written = self._split(market, symbol, timeframe, merged)
        self._record(market, symbol, timeframe, source, now, written, covered_from, covered_to)
        return written

    def write(self, frame: pd.DataFrame, *, source: str, now: datetime | None = None) -> Path:
        """Replace a whole series with ``frame``, partitioning by year if it exceeds the cap.

        Prefer :meth:`append`, which rewrites only what changed.

        Args:
            frame: Canonical OHLCV frame with ``symbol``, ``market`` and ``timeframe`` columns.
            source: Name of the source that produced it.
            now: Fetch time (UTC); defaults to the wall clock.

        Returns:
            The file or directory written.
        """
        market, symbol, timeframe, out = self._canonical(frame)
        single = self._single_path(market, symbol, timeframe)
        self._write(out, single)
        written = [single]
        target: Path = single
        if single.stat().st_size > self.max_partition_bytes:
            written = self._split(market, symbol, timeframe, out)
            target = self._partition_dir(market, symbol, timeframe)
        else:
            for stale in self._parts(market, symbol, timeframe):
                stale.unlink()
            with contextlib.suppress(OSError):
                self._partition_dir(market, symbol, timeframe).rmdir()
        start = pd.Timestamp(out.index[0]).to_pydatetime()
        end = pd.Timestamp(out.index[-1]).to_pydatetime()
        self._record(market, symbol, timeframe, source, now, written, start, end, replace=True)
        return target

    def record_coverage(
        self,
        market: str,
        symbol: str,
        timeframe: str,
        *,
        covered_from: datetime | None = None,
        covered_to: datetime | None = None,
    ) -> None:
        """Widen a series' recorded coverage without writing any parquet (an empty fetch)."""
        entry = self.manifest.get(market, symbol, timeframe)
        if entry is None:
            return
        entry.covered_from = _min_iso(entry.covered_from, covered_from)
        entry.covered_to = _max_iso(entry.covered_to, covered_to)
        self.manifest.record(entry)

    def _record(
        self,
        market: str,
        symbol: str,
        timeframe: str,
        source: str,
        now: datetime | None,
        written: list[Path],
        covered_from: datetime | None,
        covered_to: datetime | None,
        *,
        replace: bool = False,
    ) -> None:
        prev = None if replace else self.manifest.get(market, symbol, timeframe)
        current = self.files_for(market, symbol, timeframe)
        rels = {p: p.relative_to(self.root).as_posix() for p in current}
        known = prev.files if prev is not None else {}
        hashes: dict[str, str] = {}
        for path in current:
            rel = rels[path]
            hashes[rel] = known[rel] if rel in known and path not in written else sha256_file(path)
        if len(hashes) == 1:
            digest = next(iter(hashes.values()))
        else:
            lines = "".join(f"{Path(rel).name}:{h}\n" for rel, h in sorted(hashes.items()))
            digest = hashlib.sha256(lines.encode("utf-8")).hexdigest()
        rows, first, last = self._extent(current)
        single = self._single_path(market, symbol, timeframe)
        path = single if single in current else self._partition_dir(market, symbol, timeframe)
        stamp = (now or datetime.now(tz=UTC)).isoformat()
        self.manifest.record(
            ManifestEntry(
                market=market,
                symbol=symbol,
                timeframe=timeframe,
                source=source,
                fetched_at=stamp,
                rows=rows,
                first_ts=first,
                last_ts=last,
                path=path.relative_to(self.root).as_posix(),
                sha256=digest,
                files=dict(sorted(hashes.items())),
                covered_from=_min_iso(prev.covered_from if prev else None, covered_from),
                covered_to=_max_iso(prev.covered_to if prev else None, covered_to),
            )
        )

    @staticmethod
    def _extent(files: list[Path]) -> tuple[int, str | None, str | None]:
        """Rows and first and last bar across files, reading only the index column."""
        rows = 0
        first: pd.Timestamp | None = None
        last: pd.Timestamp | None = None
        for path in files:
            idx = pd.DatetimeIndex(pd.read_parquet(path, columns=[]).index)
            if len(idx) == 0:
                continue
            rows += len(idx)
            lo, hi = pd.Timestamp(idx.min()), pd.Timestamp(idx.max())
            first = lo if first is None or lo < first else first
            last = hi if last is None or hi > last else last
        return (
            rows,
            first.tz_convert("UTC").isoformat() if first is not None else None,
            last.tz_convert("UTC").isoformat() if last is not None else None,
        )

    def verify(self, market: str, symbol: str, timeframe: str) -> bool:
        """Whether every file of a series still matches the SHA-256 in the manifest."""
        entry = self.manifest.get(market, symbol, timeframe)
        if entry is None or not entry.files:
            return False
        current = {
            p.relative_to(self.root).as_posix(): p
            for p in self.files_for(market, symbol, timeframe)
        }
        if set(current) != set(entry.files):
            return False
        return all(sha256_file(current[rel]) == h for rel, h in entry.files.items())

    def size_bytes(self) -> int:
        """Total bytes of parquet under the cache root."""
        if not self.root.exists():
            return 0
        return sum(p.stat().st_size for p in self.root.rglob("*.parquet"))

    def series(self) -> list[tuple[str, str, str]]:
        """List ``(market, symbol, timeframe)`` for every cached series."""
        return [(e.market, e.symbol, e.timeframe) for e in self.manifest.entries.values()]


def _iso(value: datetime | None) -> str | None:
    return None if value is None else pd.Timestamp(value).tz_convert("UTC").isoformat()


def _min_iso(recorded: str | None, new: datetime | None) -> str | None:
    if new is None:
        return recorded
    if recorded is None:
        return _iso(new)
    return _iso(min(pd.Timestamp(recorded), pd.Timestamp(new)).to_pydatetime())


def _max_iso(recorded: str | None, new: datetime | None) -> str | None:
    if new is None:
        return recorded
    if recorded is None:
        return _iso(new)
    return _iso(max(pd.Timestamp(recorded), pd.Timestamp(new)).to_pydatetime())
