"""Re-run every "Done when" check of plan 02a (data layer).

Standard library plus kestrel (and its dependencies) only. No network: sockets are blocked where
kestrel code runs in-process, and providers are replaced by fakes that raise the SDKs' own
exception types. One line per check; exit 1 if any check fails. Run from the repo root:

    uv run python scripts/checks/02a.py           # everything (about a minute)
    uv run python scripts/checks/02a.py --fast    # skip the static checks and the smoke gate

Not checkable here, recorded in docs/handoff/02a.md: anything that needs a real provider
(history depth, Alpaca's request rate, the 15-minute rule), and the real fixture set.
"""

from __future__ import annotations

import argparse
import ast
import contextlib
import hashlib
import importlib.util
import inspect
import io
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import traceback
from collections.abc import Callable, Iterator
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import ModuleType
from typing import Any

import numpy as np
import pandas as pd
import structlog.testing

from kestrel.config import DataConfig, load_run_config, template_dir
from kestrel.data import cache as cache_mod
from kestrel.data.cache import Manifest, ParquetCache, sha256_file
from kestrel.data.calendar import CryptoCalendar, nyse, utc_grid
from kestrel.data.fetchers import (
    AlpacaSource,
    CcxtSource,
    SyntheticSource,
    YFinanceSource,
    is_rate_limit_error,
)
from kestrel.data.fixtures import (
    FIXTURE_CRYPTO,
    FIXTURE_STOCKS,
    check_market_meta,
    read_market_meta,
)
from kestrel.data.ratelimit import MAX_BACKOFF_S, with_backoff
from kestrel.data.resample import resample_ohlcv
from kestrel.data.schema import (
    FILLED_COLUMN,
    OHLCV_COLUMNS,
    empty_ohlcv,
    find_gaps,
    strip_internal,
    validate_ohlcv,
)
from kestrel.data.service import DataService
from kestrel.data.synthetic import anchored_synthetic_ohlcv
from kestrel.data.universe import load_universe
from kestrel.errors import AdapterError, ConfigError, DataError, RegionBlockedError
from kestrel.types import market_meta_from_entry

ROOT = Path(__file__).resolve().parents[2]
FIXTURES = ROOT / "tests" / "fixtures"
OWNED = [
    "src/kestrel/data",
    "scripts/fetch_fixtures.py",
    "scripts/make_fixtures.py",
    "scripts/checks/02a.py",
]
NOW = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
SCRATCH: Path


class CheckError(Exception):
    """A check failed; the message is the one-line reason."""


def ensure(condition: bool, message: str) -> None:
    """Raise :class:`CheckError` with ``message`` unless ``condition`` holds."""
    if not condition:
        raise CheckError(message)


def d(text: str) -> datetime:
    """UTC datetime from an ISO string."""
    return datetime.fromisoformat(text).replace(tzinfo=UTC)


def scratch(name: str) -> Path:
    """A fresh directory under this run's scratch folder."""
    path = SCRATCH / name
    shutil.rmtree(path, ignore_errors=True)
    path.mkdir(parents=True)
    return path


def tool(name: str) -> str:
    """Path of a console script in this interpreter's environment."""
    found = shutil.which(name, path=str(Path(sys.executable).parent))
    if found is None:
        raise CheckError(f"{name} not found next to {sys.executable}")
    return found


def run(cmd: list[str], *, cwd: Path = ROOT) -> str:
    """Run a command; raise CheckError with the output tail on a non-zero exit."""
    env = {**os.environ, "NO_COLOR": "1", "PYTHONIOENCODING": "utf-8"}
    proc = subprocess.run(
        cmd,
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=900,
        check=False,
    )
    if proc.returncode != 0:
        tail = " | ".join((proc.stdout + proc.stderr).strip().splitlines()[-4:])
        raise CheckError(
            f"`{' '.join(Path(c).name for c in cmd[:3])}` exited {proc.returncode}: {tail}"
        )
    return proc.stdout + proc.stderr


def load_script(path: Path) -> ModuleType:
    """Import a script by path (scripts/ is not a package)."""
    spec = importlib.util.spec_from_file_location(f"_check_{path.stem}", path)
    if spec is None or spec.loader is None:
        raise CheckError(f"cannot import {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@contextlib.contextmanager
def no_network() -> Iterator[list[str]]:
    """Block outbound connections and name lookups; yield the list of attempts."""
    attempts: list[str] = []

    def refuse(*args: Any, **_: Any) -> Any:
        attempts.append(repr(args[:2]))
        raise OSError("network blocked by scripts/checks/02a.py")

    saved = (
        socket.socket.connect,
        socket.socket.connect_ex,
        socket.create_connection,
        socket.getaddrinfo,
    )
    socket.socket.connect = refuse  # type: ignore[method-assign]
    socket.socket.connect_ex = refuse  # type: ignore[method-assign]
    socket.create_connection = refuse
    socket.getaddrinfo = refuse
    try:
        yield attempts
    finally:
        (
            socket.socket.connect,  # type: ignore[method-assign]
            socket.socket.connect_ex,  # type: ignore[method-assign]
            socket.create_connection,
            socket.getaddrinfo,
        ) = saved


def synthetic_service(root: Path, market: str = "crypto", **kwargs: Any) -> DataService:
    """A DataService over the synthetic source and a cache under ``root``."""
    cache = ParquetCache(root / "cache", Manifest(root / "manifest.json"), kwargs.pop("mb", 50))
    return DataService(SyntheticSource(market=market), cache, market=market, **kwargs)


def ohlcv_frame(index: pd.DatetimeIndex, symbol: str, market: str, timeframe: str) -> pd.DataFrame:
    """A valid OHLCV frame on ``index`` (values from the anchored synthetic series)."""
    base = anchored_synthetic_ohlcv("SYN1/USDT", "1d", d("2022-01-01"), d("2022-01-01"))
    price = float(base["close"].iloc[0])
    n = len(index)
    close = price * np.exp(np.cumsum(np.full(n, 0.001)))
    frame = pd.DataFrame(
        {
            "open": close * 0.999,
            "high": close * 1.01,
            "low": close * 0.99,
            "close": close,
            "volume": np.full(n, 1000.0),
        },
        index=index,
    )
    frame["symbol"], frame["market"], frame["timeframe"] = symbol, market, timeframe
    return frame


class DroppingSource:
    """Synthetic bars with some timestamps removed (a provider outage)."""

    name = "synthetic-holes"

    def __init__(self, market: str, drop: set[pd.Timestamp]) -> None:
        self.market = market
        self.drop = drop
        self.inner = SyntheticSource(market=market)
        self.calls = 0

    def fetch(self, symbol: str, timeframe: str, start: datetime, end: datetime) -> pd.DataFrame:
        self.calls += 1
        frame = self.inner.fetch(symbol, timeframe, start, end)
        return frame[~frame.index.isin(list(self.drop))]


class ScaledSource:
    """Synthetic bars with every ``every``-th bar's prices scaled (a diverging provider)."""

    def __init__(self, factor: float, every: int) -> None:
        self.name = "synthetic-scaled"
        self.market = "crypto"
        self.factor = factor
        self.every = every
        self.inner = SyntheticSource()

    def fetch(self, symbol: str, timeframe: str, start: datetime, end: datetime) -> pd.DataFrame:
        frame = self.inner.fetch(symbol, timeframe, start, end).copy()
        epoch_days = (pd.DatetimeIndex(frame.index) - pd.Timestamp("2022-01-01", tz="UTC")).days
        hit = np.asarray(epoch_days % self.every == 0)
        for col in ("open", "high", "low", "close"):
            frame.loc[hit, col] = frame.loc[hit, col] * self.factor
        return frame


class FakeExchange:
    """A CCXT-shaped exchange serving the anchored synthetic series, or raising on demand."""

    precisionMode = 4  # noqa: N815 - ccxt's attribute name
    enableRateLimit = True  # noqa: N815 - ccxt's attribute name

    def __init__(self, errors: list[BaseException] | None = None, headers: Any = None) -> None:
        self.errors = list(errors or [])
        self.last_response_headers = headers
        self.requests = 0

    def fetch_ohlcv(
        self, symbol: str, timeframe: str, since: int | None = None, limit: int | None = None
    ) -> list[list[float]]:
        self.requests += 1
        if self.errors:
            raise self.errors.pop(0)
        start = datetime.fromtimestamp((since or 0) / 1000, tz=UTC)
        step = timedelta(seconds={"1d": 86_400, "1h": 3_600}[timeframe])
        end = min(start + step * ((limit or 500) - 1), d("2026-12-09"))
        frame = anchored_synthetic_ohlcv(symbol, timeframe, start, end)
        ms = (pd.DatetimeIndex(frame.index).as_unit("ms").asi8).tolist()
        values = frame[list(OHLCV_COLUMNS)].to_numpy().tolist()
        return [[float(t), *v] for t, v in zip(ms, values, strict=True)]

    def load_markets(self) -> dict[str, Any]:
        return {}

    def market(self, symbol: str) -> dict[str, Any]:
        return {
            "precision": {"amount": 1e-5, "price": 0.01},
            "limits": {"cost": {"min": 5.0}},
            "taker": 0.001,
        }


# --------------------------------------------------------------------------- static checks


def check_ruff() -> str:
    run([tool("ruff"), "check", *OWNED])
    return "ruff check clean on " + ", ".join(OWNED)


def check_format() -> str:
    run([tool("ruff"), "format", "--check", *OWNED])
    return "ruff format --check clean on the owned files"


def check_mypy() -> str:
    out = run([tool("mypy"), "--strict"])
    return out.strip().splitlines()[-1]


def check_imports() -> str:
    out = run([tool("lint-imports")])
    kept = re.search(r"Contracts: .*", out)
    return f"lint-imports: {kept.group(0) if kept else 'ok'}"


def check_smoke() -> str:
    out = run([sys.executable, "scripts/smoke.py"])
    return out.strip().splitlines()[-1]


# --------------------------------------------------------------------------- cache (D23)


def check_empty_ohlcv() -> str:
    params = inspect.signature(empty_ohlcv).parameters
    ensure(not params, f"empty_ohlcv still takes arguments: {list(params)} (D23)")
    frame = empty_ohlcv()
    ensure(frame.empty and list(frame.columns[:5]) == list(OHLCV_COLUMNS), "not canonical")
    index = pd.DatetimeIndex(frame.index)
    ensure(str(index.tz) == "UTC" and index.name == "ts", "index is not a UTC ts index")
    return "D23: empty_ohlcv() takes no arguments and returns the canonical empty frame"


def check_partition_rewrite() -> str:
    root = scratch("partition")
    svc = synthetic_service(root, mb=0)
    svc.get_bars("SYN2/USDT", "1d", d("2022-01-01"), d("2024-06-30"), now=NOW)
    parts = root / "cache" / "crypto" / "SYN2_USDT" / "1d"
    names = sorted(p.name for p in parts.iterdir())
    ensure(names == ["2022.parquet", "2023.parquet", "2024.parquet"], f"partitions {names}")
    ensure(not (parts.parent / "1d.parquet").exists(), "single file left beside the partitions")

    def snapshot() -> dict[str, tuple[int, int, str]]:
        return {
            p.name: (p.stat().st_ino, p.stat().st_mtime_ns, sha256_file(p))
            for p in parts.glob("*.parquet")
        }

    before = snapshot()
    svc.cache.writes.clear()
    svc.get_bars("SYN2/USDT", "1d", d("2022-01-01"), d("2024-09-30"), now=NOW)
    after = snapshot()
    written = [p.name for p in svc.cache.writes]
    changed = sorted(k for k in after if before.get(k) != after[k])
    ensure(written == ["2024.parquet"], f"tail append wrote {written}, expected only 2024 (D23)")
    ensure(changed == ["2024.parquet"], f"files changed on disk: {changed} (D23)")
    svc.cache.writes.clear()
    calls = svc.fetch_calls
    svc.get_bars("SYN2/USDT", "1d", d("2022-01-01"), d("2024-09-30"), now=NOW)
    ensure(svc.cache.writes == [] and svc.fetch_calls == calls, "repeat request wrote or fetched")
    ensure(svc.cache.verify("crypto", "SYN2/USDT", "1d"), "manifest hashes do not match files")
    single = synthetic_service(scratch("single"))
    single.get_bars("SYN3/USDT", "1d", d("2022-01-01"), d("2024-06-30"), now=NOW)
    ensure(single.cache.layout("crypto", "SYN3/USDT", "1d") == "single", "small series split")
    return (
        "D23: tail append rewrote only 2024.parquet of 3 yearly files; repeat request wrote "
        "nothing; a series under max_partition_mb stays one file"
    )


class _Crash(BaseException):
    """Stands in for the process dying (not an Exception, so no handler catches it)."""


def check_crash_safety() -> str:
    root = scratch("crash")
    cache = ParquetCache(root / "cache", Manifest(root / "manifest.json"))
    src = SyntheticSource()
    cache.append(src.fetch("SYN1/USDT", "1d", d("2024-01-01"), d("2024-06-30")), source="s")
    target = root / "cache" / "crypto" / "SYN1_USDT" / "1d.parquet"
    good_bytes = target.read_bytes()
    good_manifest = (root / "manifest.json").read_bytes()
    real_replace = os.replace

    def crash_on(n: int) -> Callable[..., None]:
        count = {"calls": 0}

        def fake(a: Any, b: Any) -> None:
            count["calls"] += 1
            if count["calls"] == n:
                raise _Crash
            real_replace(a, b)

        return fake

    tail = src.fetch("SYN1/USDT", "1d", d("2024-07-01"), d("2024-07-31"))
    cache_mod.os.replace = crash_on(1)  # type: ignore[assignment]
    try:
        with contextlib.suppress(_Crash):
            cache.append(tail, source="s")
    finally:
        cache_mod.os.replace = real_replace
    ensure(target.read_bytes() == good_bytes, "parquet changed by a write that never renamed")
    ensure((root / "manifest.json").read_bytes() == good_manifest, "manifest changed")
    fresh = ParquetCache(root / "cache", Manifest(root / "manifest.json"))
    ensure(len(fresh.read("crypto", "SYN1/USDT", "1d")) == 182, "old data not readable")
    ensure(fresh.verify("crypto", "SYN1/USDT", "1d"), "old file no longer matches its hash")
    orphan = target.with_name(".1d.parquet.999.deadbeef.tmp")
    orphan.write_bytes(good_bytes[: len(good_bytes) // 2])  # a half-written temp file
    ensure(len(fresh.read("crypto", "SYN1/USDT", "1d")) == 182, "reader tripped on a .tmp file")
    # Crash while writing the manifest: data is already safe, the manifest stays parseable.
    cache_mod.os.replace = crash_on(2)  # type: ignore[assignment]
    try:
        with contextlib.suppress(_Crash):
            fresh.append(tail, source="s")
    finally:
        cache_mod.os.replace = real_replace
    ensure(not orphan.exists(), "orphaned .tmp not swept by the next write")
    Manifest(root / "manifest.json")  # raises if half-written
    after = ParquetCache(root / "cache", Manifest(root / "manifest.json"))
    ensure(len(after.read("crypto", "SYN1/USDT", "1d")) == 213, "renamed data lost")
    # Crash in the middle of a split into yearly files: nothing is lost, the next write heals.
    big = src.fetch("SYN1/USDT", "1d", d("2022-01-01"), d("2023-12-31"))
    cache2 = ParquetCache(root / "c2", Manifest(root / "m2.json"), max_partition_mb=0)
    single = root / "c2" / "crypto" / "SYN1_USDT" / "1d.parquet"
    cache_mod.atomic_write_parquet(big, single)
    cache_mod.os.replace = crash_on(3)  # 1: single file, 2: 2022, 3: 2023 dies
    try:
        with contextlib.suppress(_Crash):
            cache2.append(tail, source="s")
    finally:
        cache_mod.os.replace = real_replace
    ensure(cache2.layout("crypto", "SYN1/USDT", "1d") == "interrupted", "split not interrupted")
    ensure(len(cache2.read("crypto", "SYN1/USDT", "1d")) == 730 + 31, "rows lost mid-split")
    cache2.append(tail, source="s")
    ensure(cache2.layout("crypto", "SYN1/USDT", "1d") == "partitioned", "split not finished")
    ensure(len(cache2.read("crypto", "SYN1/USDT", "1d")) == 761, "rows lost after healing")
    return (
        "crash between temp write and rename leaves the old parquet and manifest intact; "
        "orphaned .tmp ignored then swept; an interrupted year split loses nothing and heals"
    )


# --------------------------------------------------------------------------- incremental fetch


def check_incremental() -> str:
    root = scratch("incremental")
    svc = synthetic_service(root)
    sym = "SYN1/USDT"
    svc.get_bars(sym, "1d", d("2023-01-01"), d("2023-12-31"), now=NOW)
    svc.get_bars(sym, "1d", d("2022-06-01"), d("2023-12-31"), now=NOW)
    full = svc.get_bars(sym, "1d", d("2022-06-01"), d("2024-06-30"), now=NOW)
    cases = [case for case, _, _ in svc.fetch_log]
    ensure(cases == ["empty", "head", "tail"], f"fetch cases {cases}")
    again = svc.get_bars(sym, "1d", d("2022-06-01"), d("2024-06-30"), now=NOW)
    inside = svc.get_bars(sym, "1d", d("2023-02-01"), d("2023-03-01"), now=NOW)
    ensure(svc.fetch_calls == 3, f"repeat or inner request fetched ({svc.fetch_calls} calls)")
    ensure(again.equals(full) and len(inside) == 29, "repeat request returned different bars")
    other = synthetic_service(root)  # a second process reading the same cache
    other.get_bars(sym, "1d", d("2022-06-01"), d("2024-06-30"), now=NOW)
    ensure(other.fetch_calls == 0 and other.source.calls == 0, "second process fetched")  # type: ignore[attr-defined]
    one_shot = SyntheticSource().fetch(sym, "1d", d("2022-06-01"), d("2024-06-30"))
    ensure(
        np.array_equal(one_shot["close"].to_numpy(), full["close"].to_numpy()),
        "cache assembled from three fetches differs from a one-shot fetch",
    )
    future = svc.get_bars(sym, "1d", d("2026-12-01"), d("2027-01-31"), now=NOW)
    ensure(future.index[-1] == pd.Timestamp("2026-12-09", tz="UTC"), "a forming bar was served")
    calls = svc.fetch_calls
    svc.get_bars(sym, "1d", d("2026-12-01"), d("2027-01-31"), now=NOW)
    ensure(svc.fetch_calls == calls, "repeat request up to a forming bar fetched again")
    eq = synthetic_service(scratch("incremental_eq"), market="equities")
    eq.get_bars("AAPL", "1d", d("2025-01-06"), d("2025-06-06"), now=NOW)  # Mon to Fri
    eq.get_bars("AAPL", "1d", d("2025-01-04"), d("2025-06-08"), now=NOW)  # Sat to Sun
    ensure(eq.fetch_calls == 1, "a weekend-only head or tail triggered a fetch")
    return (
        "empty, head and tail fetched once each; repeat, inner and second-process requests made "
        "0 source calls; result equals a one-shot fetch; forming bar never cached"
    )


def check_cli_fetch_twice() -> str:
    work = scratch("cli")
    (work / "configs" / "universes").mkdir(parents=True)
    shutil.copy(template_dir() / "universes" / "synthetic_5.yaml", work / "configs" / "universes")
    cmd = [
        sys.executable,
        "-c",
        "from kestrel.cli import app; app()",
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
    ]
    bars = re.compile(r"^\S+: \d+ bars .*$", re.MULTILINE)
    fetch_line = re.compile(r"\bfetch\b")
    first = run(cmd, cwd=work)
    files = sorted((work / "data" / "cache").rglob("*.parquet"))
    stamp = {p: (p.stat().st_ino, p.stat().st_mtime_ns) for p in files}
    manifest = (work / "data" / "manifest.json").read_bytes()
    second = run(cmd, cwd=work)
    rows1, rows2 = bars.findall(first), bars.findall(second)
    n1 = sum(1 for line in first.splitlines() if fetch_line.search(line))
    n2 = sum(1 for line in second.splitlines() if fetch_line.search(line))
    ensure(len(rows1) == 5 and rows1 == rows2, f"rows differ: {rows1} vs {rows2}")
    ensure(n1 == 5, f"first run logged {n1} fetches, expected 5")
    ensure(n2 == 0, f"second run logged {n2} fetches, expected 0")
    ensure((work / "data" / "manifest.json").read_bytes() == manifest, "manifest rewritten")
    ensure(
        all((p.stat().st_ino, p.stat().st_mtime_ns) == stamp[p] for p in files),
        "cache files rewritten",
    )
    return f"`kestrel data fetch` twice: same {len(rows1)} rows; fetches 5 then 0; no file touched"


# --------------------------------------------------------------------------- gaps (D20)


def check_gaps_d20() -> str:
    sessions = nyse().session_dates(d("2024-01-01"), d("2024-12-31"))
    ensure(len(sessions) == 252, f"{len(sessions)} NYSE sessions in 2024, expected 252")
    frame = ohlcv_frame(sessions, "AAPL", "equities", "1d")
    ensure(not find_gaps(sessions, "1d", "equities").has_gaps, "holidays or weekends flagged")
    for holiday in ("2024-03-29", "2024-07-04", "2024-11-28", "2024-12-25"):
        ensure(pd.Timestamp(holiday, tz="UTC") not in sessions, f"{holiday} is a session")
    monday = pd.Timestamp("2024-06-10", tz="UTC")
    gaps = find_gaps(sessions.drop(monday), "1d", "equities")
    ensure(gaps.n_gaps == 1 and gaps.locations == [monday], f"missing Monday not found: {gaps}")
    mid = [pd.Timestamp(x, tz="UTC") for x in ("2024-09-10", "2024-09-11", "2024-09-12")]
    gaps = find_gaps(sessions.drop(mid), "1d", "equities")
    ensure(gaps.n_gaps == 1 and gaps.largest_bars == 3, f"3-session gap misread: {gaps}")
    try:
        validate_ohlcv(frame.drop(index=monday), timeframe="1d", market="equities")
        raise CheckError("a missing session did not raise DataError")
    except DataError as exc:
        ensure("2024-06-10" in str(exc), f"error does not name the gap: {exc}")
    with structlog.testing.capture_logs() as logs:
        extra = pd.concat(
            [
                frame,
                ohlcv_frame(
                    pd.DatetimeIndex([d("2024-07-04")], tz="UTC"), "AAPL", "equities", "1d"
                ),
            ]
        ).sort_index()
        validate_ohlcv(extra, timeframe="1d", market="equities")
    ensure(any(e["event"] == "bars_on_closed_days" for e in logs), "holiday bar not reported")
    with contextlib.suppress(DataError):
        validate_ohlcv(
            ohlcv_frame(sessions + pd.Timedelta(hours=14), "AAPL", "equities", "1d"),
            timeframe="1d",
            market="equities",
        )
        raise CheckError("daily equities bars not at 00:00 UTC were accepted")
    hourly = utc_grid(d("2024-01-01"), d("2024-01-03"), "1h")
    gaps = find_gaps(hourly.drop(hourly[5]), "1h", "crypto")
    ensure(gaps.n_gaps == 1 and gaps.locations == [hourly[5]], "missing crypto hour not found")
    with contextlib.suppress(DataError):
        validate_ohlcv(
            ohlcv_frame(hourly + pd.Timedelta(minutes=7), "X/USDT", "crypto", "1h"),
            timeframe="1h",
            market="crypto",
        )
        raise CheckError("crypto bars off the UTC grid were accepted")
    schema_src = (ROOT / "src" / "kestrel" / "data" / "schema.py").read_text(encoding="utf-8")
    ensure("dayofweek" not in schema_src, "weekend heuristic still in schema.py (D20)")
    return (
        "D20: daily equities gaps diffed against NyseCalendar sessions (252 in 2024, holidays "
        "and weekends clean, a missing Monday found); crypto steps > 1 bar are gaps"
    )


def check_allow_gaps() -> str:
    hourly = utc_grid(d("2024-01-01"), d("2024-01-02T23:00:00"), "1h")
    holes = [hourly[5], hourly[20], hourly[21], hourly[22]]
    frame = ohlcv_frame(hourly.drop(holes), "X/USDT", "crypto", "1h")
    with structlog.testing.capture_logs() as logs:
        out = validate_ohlcv(frame, timeframe="1h", market="crypto", allow_gaps=True)
    filled = out[FILLED_COLUMN]
    ensure(filled.dtype == bool and int(filled.sum()) == 4, f"filled column wrong: {filled.sum()}")
    ensure(pd.DatetimeIndex(out.index).equals(hourly), "filled frame is not the full grid")
    row = out.loc[hourly[5]]
    prev = out.loc[hourly[4], "close"]
    ensure(
        row["open"] == row["high"] == row["low"] == row["close"] == prev and row["volume"] == 0,
        "a filled bar is not a flat candle at the previous close with zero volume",
    )
    gap_lines = [e for e in logs if e["event"] == "gap_filled"]
    ensure(len(gap_lines) == 2, f"{len(gap_lines)} gap log lines for 2 gaps")
    clean = validate_ohlcv(
        ohlcv_frame(hourly, "X/USDT", "crypto", "1h"),
        timeframe="1h",
        market="crypto",
        allow_gaps=True,
    )
    ensure(not clean[FILLED_COLUMN].any(), "filled set without a gap")
    ensure(FILLED_COLUMN not in strip_internal(clean).columns, "strip_internal kept filled")
    sessions = nyse().session_dates(d("2024-06-03"), d("2024-06-28"))
    eq = validate_ohlcv(
        ohlcv_frame(sessions.drop(sessions[5]), "AAPL", "equities", "1d"),
        timeframe="1d",
        market="equities",
        allow_gaps=True,
    )
    ensure(pd.DatetimeIndex(eq.index).equals(sessions), "equities fill not on session dates")
    root = scratch("allow_gaps")
    drop = {pd.Timestamp("2024-03-05", tz="UTC"), pd.Timestamp("2024-03-06", tz="UTC")}
    cache = ParquetCache(root / "cache", Manifest(root / "m.json"))
    svc = DataService(DroppingSource("crypto", drop), cache, market="crypto", allow_gaps=True)
    with structlog.testing.capture_logs():
        got = svc.get_bars("SYN1/USDT", "1d", d("2024-03-01"), d("2024-03-31"), now=NOW)
    key = "crypto/SYN1/USDT/1d"
    ensure(svc.filled_bars[key] == 2 and int(got[FILLED_COLUMN].sum()) == 2, "fill count wrong")
    ensure(svc.data_manifest()[0]["filled"] == 2, "data_manifest does not list the fill count")
    stored = pd.read_parquet(root / "cache" / "crypto" / "SYN1_USDT" / "1d.parquet")
    ensure(FILLED_COLUMN not in stored.columns and len(stored) == 29, "filled bars were cached")
    strict = DataService(
        DroppingSource("crypto", drop),
        ParquetCache(root / "c2", Manifest(root / "m2.json")),
        market="crypto",
    )
    with contextlib.suppress(DataError):
        strict.get_bars("SYN1/USDT", "1d", d("2024-03-01"), d("2024-03-31"), now=NOW)
        raise CheckError("a gap without allow_gaps did not raise")
    return (
        "allow_gaps: flat forward-fill, boolean `filled` (4 bars), one log line per gap (2); "
        "fill count in data_manifest; filled bars never cached; no allow_gaps -> DataError"
    )


# --------------------------------------------------------------------------- manifest


def check_manifest() -> str:
    a = synthetic_service(scratch("manifest_a"))
    b = synthetic_service(scratch("manifest_b"))
    a.get_universe_bars(["SYN1/USDT", "SYN2/USDT"], "1d", d("2024-01-01"), d("2024-12-31"), now=NOW)
    b.get_universe_bars(
        ["SYN1/USDT", "SYN2/USDT"],
        "1d",
        d("2024-01-01"),
        d("2024-12-31"),
        now=NOW + timedelta(hours=3),
    )
    entry = a.cache.manifest.get("crypto", "SYN1/USDT", "1d")
    ensure(entry is not None, "no manifest entry")
    assert entry is not None
    path = a.cache.root / entry.path
    ensure(entry.path == "crypto/SYN1_USDT/1d.parquet", f"path not POSIX-relative: {entry.path}")
    ensure(entry.sha256 == hashlib.sha256(path.read_bytes()).hexdigest(), "sha256 is not of bytes")
    ensure(entry.source == "synthetic" and entry.fetched_at == NOW.isoformat(), "provenance")
    ensure(entry.rows == 366 and entry.first_ts == "2024-01-01T00:00:00+00:00", "rows/first")
    ensure(entry.last_ts == "2024-12-31T00:00:00+00:00", f"last {entry.last_ts}")
    fa, fb = a.cache.manifest.fingerprint(), b.cache.manifest.fingerprint()
    ensure(re.fullmatch(r"[0-9a-f]{64}", fa) is not None, "fingerprint is not sha256 hex")
    ensure(fa == fb, "same data fetched at another time gives another fingerprint")
    ensure(a.fingerprint() == fa, "service fingerprint differs from the manifest's")
    ensure(a.cache.manifest.fingerprint(["crypto/SYN1/USDT/1d"]) != fa, "subset not distinct")
    b.get_bars("SYN1/USDT", "1d", d("2024-01-01"), d("2025-01-31"), now=NOW)
    ensure(b.cache.manifest.fingerprint() != fa, "more data, same fingerprint")
    return "manifest: source, fetch time, rows, first/last, POSIX path, sha256 of bytes; " + (
        "fingerprint() stable across machines and fetch times, changes with the data"
    )


# --------------------------------------------------------------------------- sources


class _Http429Error(Exception):
    def __init__(self, headers: dict[str, str] | None = None) -> None:
        super().__init__("429 Too Many Requests")
        self.status_code = 429
        self.response = type("R", (), {"headers": headers or {}, "status_code": 429})()


def check_rate_limit() -> str:
    slept: list[float] = []
    attempts = {"n": 0}

    def flaky() -> str:
        attempts["n"] += 1
        if attempts["n"] < 5:
            raise _Http429Error()
        return "ok"

    result = with_backoff(
        flaky,
        is_rate_limited=lambda e: isinstance(e, _Http429Error),
        sleep=slept.append,
        max_attempts=5,
        base_delay=20.0,
        jitter=lambda: 0.999999,
    )
    ensure(result == "ok" and len(slept) == 4, f"retries {slept}")
    ensure(max(slept) <= MAX_BACKOFF_S and slept[-1] > 59, f"delays not capped at 60 s: {slept}")
    low: list[float] = []
    attempts["n"] = 0
    with_backoff(
        flaky,
        is_rate_limited=lambda e: isinstance(e, _Http429Error),
        sleep=low.append,
        base_delay=1.0,
        jitter=lambda: 0.0,
    )
    ensure(low == [0.5, 1.0, 2.0, 4.0], f"jitter floor wrong: {low}")
    hinted: list[float] = []
    calls = {"n": 0}

    def hinted_fn() -> str:
        calls["n"] += 1
        if calls["n"] == 1:
            raise _Http429Error({"Retry-After": "42"})
        return "ok"

    with_backoff(
        hinted_fn,
        is_rate_limited=lambda e: isinstance(e, _Http429Error),
        sleep=hinted.append,
        jitter=lambda: 0.0,
    )
    ensure(hinted == [42.0], f"Retry-After not honoured: {hinted}")
    try:
        with_backoff(
            lambda: (_ for _ in ()).throw(_Http429Error({"retry-after": "900"})),
            is_rate_limited=lambda e: isinstance(e, _Http429Error),
            sleep=lambda s: None,
        )
        raise CheckError("a 900 s Retry-After was waited out")
    except DataError:
        pass
    import ccxt

    fake = FakeExchange(
        errors=[ccxt.RateLimitExceeded("binance 429 Too Many Requests")],
        headers={"Retry-After": "3"},
    )
    waits: list[float] = []
    src = CcxtSource(
        "binance", exchange=fake, sleep=waits.append, page_limit=1000, jitter=lambda: 0.0
    )
    frame = src.fetch("BTC/USDT", "1d", d("2024-01-01"), d("2024-01-31"))
    ensure(len(frame) == 31 and 3.0 in waits, f"ccxt 429 not retried after Retry-After: {waits}")
    a, b = CcxtSource("binance"), CcxtSource("binance")
    ensure(a.bucket is not b.bucket, "sources share a token bucket")
    alp = AlpacaSource("equities", "k", "s", rate_per_second=50)
    ensure(alp.bucket.rate <= 200 / 60 + 1e-9, "Alpaca bucket above the free-tier rate")
    with structlog.testing.capture_logs():
        ensure(YFinanceSource(download=lambda *a, **k: pd.DataFrame()).bucket.rate <= 1.0, "yf")
    with no_network():
        ensure(a.exchange.enableRateLimit is True, "CCXT built without enableRateLimit")
    return (
        "one TokenBucket per source; 429 backoff with jitter capped at 60 s; Retry-After "
        "honoured (header 42 s, ccxt headers 3 s), > 300 s fails; ccxt enableRateLimit=True"
    )


def _alpaca_error(status: int, body: str) -> Exception:
    import requests
    from alpaca.common.exceptions import APIError

    response = requests.Response()
    response.status_code = status
    response._content = body.encode()
    return APIError(body, requests.HTTPError(response=response))


class _FailingAlpaca:
    def __init__(self, exc: Exception) -> None:
        self.exc = exc

    def get_stock_bars(self, request: Any) -> Any:
        raise self.exc


def check_region_blocks() -> str:
    import ccxt

    def ccxt_outcome(exc: Exception) -> BaseException:
        src = CcxtSource("binance", exchange=FakeExchange(errors=[exc]), sleep=lambda s: None)
        try:
            src.fetch("BTC/USDT", "1d", d("2024-01-01"), d("2024-01-31"))
        except (DataError, AdapterError) as err:
            return err
        raise CheckError(f"{exc!r} did not raise")

    blocked = ccxt_outcome(
        ccxt.ExchangeNotAvailable(
            "binance GET https://api.binance.com/api/v3/klines 451 Unavailable For Legal Reasons {}"
        )
    )
    ensure(isinstance(blocked, RegionBlockedError), f"HTTP 451 gave {type(blocked).__name__}")
    ensure("provider binance blocked from this region" in str(blocked), str(blocked))
    ensure(isinstance(blocked, AdapterError), "RegionBlockedError is not an AdapterError")
    text = ccxt_outcome(
        ccxt.ExchangeError(
            'binance {"code":0,"msg":"Service unavailable from a restricted location according to '
            "'b. Eligibility' in https://www.binance.com/en/terms.\"}"
        )
    )
    ensure(isinstance(text, RegionBlockedError), "Binance 'restricted location' not a block")
    plain = ccxt_outcome(ccxt.ExchangeNotAvailable("binance GET https://x 403 Forbidden {}"))
    ensure(type(plain) is DataError, f"a plain 403 became {type(plain).__name__}")
    for exc in (
        _alpaca_error(403, "<html>This service is not available in your region</html>"),
        _alpaca_error(451, '{"code": 45100000, "message": "unavailable"}'),
    ):
        src = AlpacaSource("equities", "k", "s", client=_FailingAlpaca(exc), sleep=lambda s: None)
        try:
            src.fetch("AAPL", "1d", d("2024-01-01"), d("2024-01-31"))
            raise CheckError("alpaca error did not raise")
        except RegionBlockedError as err:
            ensure("provider alpaca blocked" in str(err), str(err))
    forbidden = AlpacaSource(
        "equities",
        "k",
        "s",
        client=_FailingAlpaca(_alpaca_error(403, '{"code": 40310000, "message": "forbidden"}')),
        sleep=lambda s: None,
    )
    with contextlib.suppress(DataError):
        forbidden.fetch("AAPL", "1d", d("2024-01-01"), d("2024-01-31"))
    import requests
    from yfinance.exceptions import YFRateLimitError

    legal = requests.Response()
    legal.status_code = 451
    http_451 = requests.HTTPError("451 Client Error: Unavailable For Legal Reasons", response=legal)
    with structlog.testing.capture_logs():
        yf = YFinanceSource(
            download=lambda *a, **k: (_ for _ in ()).throw(http_451), sleep=lambda s: None
        )
    try:
        yf.fetch("AAPL", "1d", d("2024-01-01"), d("2024-01-31"))
        raise CheckError("yfinance 451 did not raise")
    except RegionBlockedError:
        pass
    ensure(is_rate_limit_error(YFRateLimitError()), "yfinance rate limit not recognised")
    fetchers_src = (ROOT / "src" / "kestrel" / "data" / "fetchers.py").read_text(encoding="utf-8")
    ensure('restricted location" in' not in fetchers_src, "inline region check still present")
    ensure(fetchers_src.count("translate_error(exc,") == 3, "a network source bypasses the helper")
    return (
        "every source routes through raise_if_region_blocked: ccxt 451 and Binance 'restricted "
        "location', Alpaca 403-with-location (HTML body) and 451, yfinance 451 -> "
        "RegionBlockedError; plain 403 -> DataError"
    )


class _BarsClient:
    """alpaca-py-shaped client: daily bars stamped at midnight New York, as Alpaca sends them."""

    def __init__(self) -> None:
        self.requests: list[Any] = []

    def get_stock_bars(self, request: Any) -> Any:
        self.requests.append(request)
        days = nyse().session_dates(d("2025-06-30"), d("2025-07-08"))
        stamps = days.tz_localize(None).tz_localize("America/New_York").tz_convert("UTC")
        frame = ohlcv_frame(pd.DatetimeIndex(stamps, name="timestamp"), "AAPL", "equities", "1d")
        frame = frame[list(OHLCV_COLUMNS)]
        frame.index = pd.MultiIndex.from_product([["AAPL"], stamps], names=["symbol", "timestamp"])
        start = pd.Timestamp(request.start).tz_localize("UTC")
        end = pd.Timestamp(request.end).tz_localize("UTC")
        when = frame.index.get_level_values("timestamp")
        return type("BarSet", (), {"df": frame[(when >= start) & (when <= end)]})()


def check_alpaca_daily() -> str:
    client = _BarsClient()
    src = AlpacaSource("equities", "k", "s", client=client, sleep=lambda s: None)
    bars = src.fetch("AAPL", "1d", d("2025-06-30"), d("2025-07-08"))
    days = [str(t.date()) for t in bars.index]
    want = ["2025-06-30", "2025-07-01", "2025-07-02", "2025-07-03", "2025-07-07", "2025-07-08"]
    ensure(days == want, f"Alpaca daily bars {days}; the last session must not be dropped")
    ensure(all(t == t.normalize() for t in bars.index), "Alpaca daily bars not at 00:00 UTC")
    ensure(str(client.requests[0].feed.value) == "iex", "Alpaca request not on the IEX feed")
    return "Alpaca daily bars (stamped 04:00 UTC) land on session dates, last session kept; IEX"


def check_yfinance_research_only() -> str:
    seen: dict[str, Any] = {}

    def download(symbol: str, **kwargs: Any) -> pd.DataFrame:
        seen.update(kwargs)
        idx = pd.DatetimeIndex(pd.date_range("2024-01-02", "2024-01-31", freq="B"), name="Date")
        frame = ohlcv_frame(idx.tz_localize("UTC"), symbol, "equities", "1d")
        frame.index = idx  # yfinance: naive dates for daily bars
        out = frame[list(OHLCV_COLUMNS)].rename(columns=str.title)
        out["Adj Close"] = out["Close"]
        return out

    with structlog.testing.capture_logs() as logs:
        src = YFinanceSource(download=download)
    ensure(any(e["event"] == "yfinance_research_only" for e in logs), "no research-only warning")
    root = scratch("yfinance")
    cache = ParquetCache(root / "cache", Manifest(root / "m.json"))
    svc = DataService(src, cache, market="equities", allow_gaps=True)
    with structlog.testing.capture_logs():
        bars = svc.get_bars("AAPL", "1d", d("2024-01-02"), d("2024-01-31"), now=NOW)
    ensure(seen.get("end") == date(2024, 2, 1), f"yfinance end not made inclusive: {seen}")
    ensure(bars.index[0] == pd.Timestamp("2024-01-02", tz="UTC"), "not session dates at 00:00")
    for attempt in (
        lambda: svc.get_bars("AAPL", "1d", d("2024-01-02"), d("2024-01-31"), purpose="live"),
        lambda: DataService(src, cache, market="equities", purpose="live"),
        lambda: DataService.from_config(
            DataConfig(source="yfinance"), "equities", root=root, purpose="live"
        ),
    ):
        try:
            attempt()
            raise CheckError("yfinance served a live purpose")
        except ConfigError as exc:
            ensure("research-only" in str(exc), str(exc))
    return "yfinance warns research-only, serves research, refuses purpose='live' 3 ways"


def check_provider_facts() -> str:
    limits = {}
    with no_network() as attempts:
        for ex in ("binance", "bybit", "okx", "kraken"):
            limits[ex] = CcxtSource(ex).page_limit
    ensure(not attempts, "reading page limits touched the network")
    expected = {"binance": 1000, "bybit": 1000, "okx": 300, "kraken": 720}
    ensure(limits == expected, f"page limits {limits} != {expected}")
    from alpaca.common import constants
    from alpaca.data.enums import DataFeed

    ensure(DataFeed.IEX.value == "iex", "alpaca IEX feed enum changed")
    ensure("15 minute delay" in (DataFeed.__doc__ or ""), "alpaca DELAYED_SIP doc changed")
    ensure(constants.DEFAULT_RETRY_EXCEPTION_CODES == [429, 504], "alpaca retry codes changed")
    import yfinance.multi

    ensure("exclusive" in (yfinance.multi.download.__doc__ or ""), "yfinance end semantics")
    return (
        "from installed SDKs: ccxt OHLCV page limits binance 1000, bybit 1000, okx 300, "
        "kraken 720; alpaca IEX free feed, retries 429/504; yfinance end exclusive"
    )


# --------------------------------------------------------------------------- calendar


def check_calendar() -> str:
    cal = nyse()
    closes = {
        "2025-07-03": "2025-07-03T17:00:00+00:00",
        "2025-11-28": "2025-11-28T18:00:00+00:00",
        "2025-12-24": "2025-12-24T18:00:00+00:00",
        "2025-07-02": "2025-07-02T20:00:00+00:00",
    }
    for day, want in closes.items():
        got = cal.next_bar_close(d(day), "1d")
        ensure(got.isoformat() == want, f"next_bar_close({day} bar) = {got}, want {want}")
        ensure(cal.bar_close(d(day), "1d").isoformat() == want, f"bar_close({day})")
    ensure(cal.session_close(d("2025-07-04")) is None, "Independence Day is a session")
    year_end = cal.next_bar_close(datetime(2026, 1, 1, 2, tzinfo=UTC), "1d")
    ensure(year_end.isoformat() == "2026-01-02T21:00:00+00:00", f"year boundary: {year_end}")
    crypto = CryptoCalendar().next_bar_close(datetime(2025, 7, 3, 13, 37, tzinfo=UTC), "4h")
    ensure(crypto.isoformat() == "2025-07-03T16:00:00+00:00", f"crypto 4h close {crypto}")
    eq = SyntheticSource("equities").fetch("AAPL", "1d", d("2025-06-30"), d("2025-07-08"))
    want_days = ["2025-06-30", "2025-07-01", "2025-07-02", "2025-07-03", "2025-07-07", "2025-07-08"]
    ensure([str(t.date()) for t in eq.index] == want_days, "equities bars not on sessions")
    ensure(all(t == t.normalize() for t in eq.index), "daily equities ts not 00:00 UTC")
    tree = ast.parse((ROOT / "src" / "kestrel" / "data" / "calendar.py").read_text("utf-8"))
    for cls in (n for n in ast.walk(tree) if isinstance(n, ast.ClassDef)):
        for fn in (n for n in cls.body if isinstance(n, ast.FunctionDef)):
            names = {ast.unparse(dec) for dec in fn.decorator_list}
            ensure(not any("cache" in n for n in names), f"cache decorator on {fn.name} (B019)")
    return (
        "daily equities ts = session date 00:00 UTC; next_bar_close gives real closes incl. "
        "early closes (Jul 3, Nov 28, Dec 24); crypto bars on UTC boundaries; no B019"
    )


# --------------------------------------------------------------------------- universes


def check_universes() -> str:
    udir = template_dir() / "universes"
    names = sorted(p.stem for p in udir.glob("*.yaml"))
    for keep in ("crypto_top20", "us_large_cap_30", "synthetic_5"):
        ensure(keep in names, f"universe {keep} missing")
    for name in names:
        uni = load_universe(name, udir)
        date.fromisoformat(uni.as_of)
        ensure(uni.market in ("crypto", "equities") and uni.symbols, f"{name} malformed")
    bad = scratch("universes")
    cases = {
        "lower": "market: crypto\nas_of: '2026-01-01'\nnote: ''\nsymbols: [btcusdt]\n",
        "pair_in_equities": (
            "market: equities\nas_of: '2026-01-01'\nnote: ''\nsymbols: [BTC/USDT]\n"
        ),
        "no_as_of": "market: crypto\nnote: ''\nsymbols: [BTC/USDT]\n",
        "bad_as_of": "market: crypto\nas_of: soon\nnote: ''\nsymbols: [BTC/USDT]\n",
        "no_note": "market: crypto\nas_of: '2026-01-01'\nsymbols: [BTC/USDT]\n",
    }
    for name, text in cases.items():
        (bad / f"{name}.yaml").write_text(text, encoding="utf-8")
        try:
            load_universe(name, bad)
            raise CheckError(f"universe {name} accepted")
        except ConfigError:
            pass
    return (
        f"{len(names)} packaged universes load (market, as_of, note, symbols); 5 bad files refused"
    )


# --------------------------------------------------------------------------- I10 and resample


def check_cross_check() -> str:
    a = synthetic_service(scratch("xcheck_a"))
    b = synthetic_service(scratch("xcheck_b"))
    same = a.cross_check("SYN1/USDT", "1d", d("2024-01-01"), d("2024-04-09"), b, now=NOW)
    ensure(same.compared == 100 and same.divergent == 0 and same.fraction == 0.0, str(same))
    ensure(same.tolerance == DataConfig().cross_check_tolerance == 0.005, "default tolerance")
    other_root = scratch("xcheck_c")
    diff = a.cross_check(
        "SYN1/USDT", "1d", d("2024-01-01"), d("2024-04-09"), ScaledSource(1.01, 10), now=NOW
    )
    ensure(diff.divergent == 10 and abs(diff.fraction - 0.1) < 1e-12, f"divergence {diff}")
    ensure(diff.worst_ts is not None and abs(diff.worst_diff - 0.01) < 1e-9, f"worst {diff}")
    within = a.cross_check(
        "SYN1/USDT", "1d", d("2024-01-01"), d("2024-04-09"), ScaledSource(1.004, 10), now=NOW
    )
    ensure(within.divergent == 0, "0.4% counted as divergent at 0.5% tolerance")
    ensure(not any(other_root.iterdir()), "cross-check wrote a cache for the bare source")
    ensure(set(diff.to_dict()) >= {"fraction", "worst_ts"}, "to_dict misses fields")
    return "I10 cross_check: identical sources 0/100; 1% on every 10th bar -> 0.10, worst 1%"


def check_resample() -> str:
    hourly = SyntheticSource().fetch("SYN1/USDT", "1h", d("2024-01-01"), d("2024-01-03T23:00:00"))
    before = hourly.copy()
    four = resample_ohlcv(hourly, "4h")
    daily = resample_ohlcv(hourly, "1d")
    ensure(hourly.equals(before), "resample modified its input")
    ensure(len(four) == 18 and len(daily) == 3, f"bucket counts {len(four)}, {len(daily)}")
    chunk = hourly.iloc[4:8]
    row = four.iloc[1]
    ensure(
        row["open"] == chunk["open"].iloc[0]
        and row["high"] == chunk["high"].max()
        and row["low"] == chunk["low"].min()
        and row["close"] == chunk["close"].iloc[-1]
        and abs(row["volume"] - chunk["volume"].sum()) < 1e-6,
        "4h bucket does not aggregate its hours",
    )
    ensure(str(four["timeframe"].iloc[0]) == "4h" and four.index[1] == hourly.index[4], "labels")
    holed = resample_ohlcv(hourly.drop(hourly.index[5]), "4h")
    ensure(len(holed) == 17 and hourly.index[4] not in holed.index, "partial bucket kept")
    validate_ohlcv(four, timeframe="4h", market="crypto")
    try:
        resample_ohlcv(daily, "4h")
        raise CheckError("resampled 1d to 4h")
    except DataError:
        pass
    eq_hours = pd.DatetimeIndex(
        [d("2024-06-03T14:00:00"), d("2024-06-03T19:00:00"), d("2024-06-04T15:00:00")],
        tz="UTC",
    )
    eq_daily = resample_ohlcv(ohlcv_frame(eq_hours, "AAPL", "equities", "1h"), "1d")
    ensure(
        [str(t) for t in eq_daily.index]
        == ["2024-06-03 00:00:00+00:00", "2024-06-04 00:00:00+00:00"],
        "equities labels",
    )
    return "resample_ohlcv: 1h -> 4h (18) and 1d (3), pure, partial crypto buckets dropped"


# --------------------------------------------------------------------------- fixtures


def check_fixtures() -> str:
    make = load_script(ROOT / "scripts" / "make_fixtures.py")
    problems = make.check(FIXTURES)
    ensure(not problems, "; ".join(problems[:3]))
    crypto = sorted((FIXTURES / "crypto").glob("*_1d.parquet"))
    stocks = sorted((FIXTURES / "equities").glob("*_1d.parquet"))
    ensure(len(crypto) == 5 and len(stocks) == 10, f"{len(crypto)} crypto, {len(stocks)} stocks")
    meta_path = FIXTURES / "market_meta.json"
    total = sum(p.stat().st_size for p in [*crypto, *stocks, meta_path])
    ensure(total < 2_000_000, f"fixtures are {total} bytes, over 2 MB")
    for path in [*crypto, *stocks]:
        frame = pd.read_parquet(path)
        ensure(all(str(frame[c].dtype) == "float32" for c in OHLCV_COLUMNS), f"{path.name} dtype")
    first = pd.read_parquet(crypto[0])
    ensure(len(first) == 731 and str(first.index[0].date()) == "2024-01-01", "crypto span")
    ensure(len(pd.read_parquet(stocks[0])) == 502, "equities are not the 502 sessions")
    meta = read_market_meta(meta_path)
    ensure(set(meta["symbols"]) == {*FIXTURE_CRYPTO, *FIXTURE_STOCKS}, "meta symbols")
    for sym, entry in meta["symbols"].items():
        market_meta_from_entry(sym, entry)
    example = template_dir() / "examples" / "market_meta_example.json"
    ensure(not check_market_meta(read_market_meta(example)), "example no longer matches")
    return f"5 crypto + 10 stock fixtures, float32, 2 years daily, {total} bytes; meta valid"


def check_fetch_fixtures_layout() -> str:
    fetch = load_script(ROOT / "scripts" / "fetch_fixtures.py")
    out = scratch("fetch_fixtures")
    printed = io.StringIO()
    with no_network() as attempts, contextlib.redirect_stdout(printed):
        meta = fetch.run(
            out,
            crypto=CcxtSource("binance", exchange=FakeExchange(), page_limit=1000),
            equities=SyntheticSource("equities"),
            as_of="2026-12-10",
        )
    ensure(not attempts, "fetch_fixtures touched the network with fakes injected")
    ensure(printed.getvalue().count(" bars ") == 15, "fetch_fixtures did not report 15 series")

    def layout(root: Path) -> list[str]:
        # Only what fetch_fixtures writes: wave 5 keeps golden files under tests/fixtures/golden/.
        return sorted(
            p.relative_to(root).as_posix()
            for p in root.rglob("*")
            if p.suffix in (".parquet", ".json") and p.relative_to(root).parts[0] != "golden"
        )

    ensure(layout(out) == layout(FIXTURES), f"layout differs: {layout(out)[:3]}")
    ensure(not check_market_meta(meta), "fetched meta does not match the frozen shape")
    ensure(meta["symbols"]["BTC/USDT"]["lot_step"] == 1e-5, "precision not read as a step")
    return "fetch_fixtures.py writes the same layout and meta shape (fakes, no network)"


def check_offline_quickstart() -> str:
    lengths: list[int] = []
    with no_network() as attempts, structlog.testing.capture_logs():
        from kestrel.backtest.runner import run_backtest

        cfg = load_run_config(template_dir() / "quickstart_synthetic.yaml")
        cfg.universe_dir = template_dir() / "universes"
        res = run_backtest(cfg, root=scratch("qs_synthetic"))
        lengths.append(len(res.equity_curve))
        for market, universe, n in (
            ("crypto", "fixtures_crypto_5", 731),
            ("equities", "fixtures_equities_10", 502),
        ):
            fcfg = load_run_config(template_dir() / "quickstart_synthetic.yaml")
            fcfg.market = market  # type: ignore[assignment]
            fcfg.universe = universe
            fcfg.universe_dir = template_dir() / "universes"
            fcfg.data.source = "fixtures"
            fcfg.data.fixtures_dir = FIXTURES
            fcfg.backtest.start = date(2024, 1, 1)
            fcfg.backtest.end = date(2025, 12, 31)
            res = run_backtest(fcfg, root=scratch(f"qs_{universe}"))
            ensure(len(res.equity_curve) == n, f"{universe}: {len(res.equity_curve)} bars")
            lengths.append(len(res.equity_curve))
    ensure(not attempts, f"network attempted: {attempts[:2]}")
    return (
        f"quickstart backtest offline: synthetic ({lengths[0]} bars), fixtures crypto "
        f"({lengths[1]}) and equities ({lengths[2]}); 0 network attempts"
    )


CHECKS: list[tuple[str, Callable[[], str], bool]] = [
    ("ruff", check_ruff, True),
    ("format", check_format, True),
    ("mypy", check_mypy, True),
    ("lint-imports", check_imports, True),
    ("empty-ohlcv", check_empty_ohlcv, False),
    ("partition-rewrite", check_partition_rewrite, False),
    ("crash-safety", check_crash_safety, False),
    ("incremental", check_incremental, False),
    ("cli-fetch-twice", check_cli_fetch_twice, False),
    ("gaps-d20", check_gaps_d20, False),
    ("allow-gaps", check_allow_gaps, False),
    ("manifest", check_manifest, False),
    ("rate-limit", check_rate_limit, False),
    ("region-blocks", check_region_blocks, False),
    ("alpaca-daily", check_alpaca_daily, False),
    ("yfinance-research-only", check_yfinance_research_only, False),
    ("provider-facts", check_provider_facts, False),
    ("calendar", check_calendar, False),
    ("universes", check_universes, False),
    ("cross-check", check_cross_check, False),
    ("resample", check_resample, False),
    ("fixtures", check_fixtures, False),
    ("fetch-fixtures-layout", check_fetch_fixtures_layout, False),
    ("offline-quickstart", check_offline_quickstart, False),
    ("smoke", check_smoke, True),
]


def main() -> int:
    global SCRATCH
    parser = argparse.ArgumentParser(description="plan 02a done-when checks")
    parser.add_argument("--fast", action="store_true", help="skip static checks and smoke")
    args = parser.parse_args()
    failures = 0
    ran = 0
    with tempfile.TemporaryDirectory(prefix="kestrel-02a-") as tmp:
        SCRATCH = Path(tmp)
        for name, fn, slow in CHECKS:
            if slow and args.fast:
                print(f"SKIP  {name} (--fast)")
                continue
            ran += 1
            started = time.perf_counter()
            try:
                with structlog.testing.capture_logs():
                    detail = fn()
                print(f"PASS  {name}: {detail} [{time.perf_counter() - started:.1f}s]")
            except CheckError as exc:
                failures += 1
                print(f"FAIL  {name}: {exc}")
            except Exception as exc:  # noqa: BLE001 - report any crash as a failed check
                failures += 1
                where = traceback.extract_tb(exc.__traceback__)[-1]
                print(f"FAIL  {name}: {type(exc).__name__}: {exc} (line {where.lineno})")
            sys.stdout.flush()
    skipped = len(CHECKS) - ran
    tail = f" ({skipped} skipped by --fast)" if skipped else ""
    if failures:
        print(f"02a: {failures} of {ran} check(s) failed{tail}")
    else:
        print(f"02a: all {ran} checks passed{tail}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
