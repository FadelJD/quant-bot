"""Trial ledger and run provenance (I1, I7).

Every backtest, sweep point and validation is recorded so the deflated Sharpe can read the real
number of variants tried instead of trusting a flag. Plan 01 fixes the :class:`RunLedger`
protocol below; plan 02g adds the SQLite implementation in this module, and plans 03a and 04a call
it. The protocol is frozen after wave 1: additive changes only (see ``docs/CONTRACTS.md``).

The ledger is its own SQLite file, ``state/ledger.db`` by default, separate from the live state
store so research and trading never contend for one database. It holds one table::

    runs(run_id, kind, strategy, params_json, params_hash, config_fingerprint,
         data_fingerprint, started_at, sharpe, sharpe_per_bar, verdict)

:func:`provenance` answers "what code, what config, what data" for ``run.json`` beside every
report (:func:`write_run_json`).
"""

from __future__ import annotations

import hashlib
import json
import math
import numbers
import os
import platform
import shutil
import sqlite3
import statistics
import subprocess
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from importlib import metadata
from pathlib import Path, PurePath
from typing import TYPE_CHECKING, Any, Literal, Protocol, get_args
from uuid import uuid4

from kestrel.clock import Clock, RealClock, ensure_utc
from kestrel.errors import DataError, KestrelError

if TYPE_CHECKING:
    import pandas as pd

RunKind = Literal["backtest", "sweep", "validation", "paper"]
"""What produced a ledger row."""


class RunLedger(Protocol):
    """Records runs and answers "how many variants of this strategy were tried?"."""

    def record_run(
        self,
        kind: RunKind,
        strategy: str,
        params: Mapping[str, Any],
        config_fingerprint: str,
        metrics: Mapping[str, Any],
        *,
        data_fingerprint: str | None = None,
        verdict: str | None = None,
    ) -> str:
        """Record one run and return its ledger run id.

        Args:
            kind: What produced the run.
            strategy: Strategy name.
            params: The strategy parameters used; hashed to count distinct trials.
            config_fingerprint: :meth:`kestrel.config.RunConfig.fingerprint` of the run config.
            metrics: Headline metrics; ``sharpe`` is read when present.
            data_fingerprint: Fingerprint of the data manifest the run used, when known.
            verdict: Validation verdict (``pass``, ``caution`` or ``fail``) for validation runs.

        Returns:
            The id of the recorded row.
        """
        ...

    def trials_for(self, strategy: str, data_fingerprint: str | None = None) -> int:
        """Number of distinct parameter sets ever run for ``strategy``.

        Args:
            strategy: Strategy name.
            data_fingerprint: Restrict the count to runs on this data, when given.

        Returns:
            The honest ``n_trials`` for the deflated Sharpe; 0 when nothing was recorded.
        """
        ...

    def sharpe_variance(self, strategy: str) -> float | None:
        """Variance of per-bar Sharpe across the recorded trials of ``strategy``.

        Returns:
            The variance, or ``None`` with fewer than two trials.
        """
        ...

    def provenance(
        self, config_fingerprint: str | None = None, data_fingerprint: str | None = None
    ) -> dict[str, Any]:
        """Run provenance for ``run.json`` (I7).

        Args:
            config_fingerprint: Included as given.
            data_fingerprint: Included as given.

        Returns:
            kestrel version, git SHA and dirty flag (``None`` outside a checkout), Python version,
            platform, ``uv.lock`` hash when present, and the two fingerprints.
        """
        ...


# =========================================================================== implementation

DEFAULT_LEDGER_PATH = Path("state") / "ledger.db"
"""Where the CLI keeps the ledger, relative to the project folder."""

LEDGER_SCHEMA_VERSION = 1
"""``PRAGMA user_version`` of a ledger file written by this module."""

RUN_JSON_SCHEMA_VERSION = 1
"""``schema_version`` of the ``run.json`` provenance document."""

RUN_JSON_NAME = "run.json"

VERDICTS: tuple[str, ...] = ("pass", "caution", "fail")

PROVENANCE_PACKAGES: tuple[str, ...] = ("numpy", "pandas", "pyarrow", "ccxt", "alpaca-py")
"""Third-party packages whose versions go into ``run.json`` (results depend on them)."""

_SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
  run_id TEXT PRIMARY KEY,
  kind TEXT NOT NULL,
  strategy TEXT NOT NULL,
  params_json TEXT NOT NULL,
  params_hash TEXT NOT NULL,
  config_fingerprint TEXT NOT NULL,
  data_fingerprint TEXT,
  started_at TEXT NOT NULL,
  sharpe REAL,
  sharpe_per_bar REAL,
  verdict TEXT
);
CREATE INDEX IF NOT EXISTS runs_by_strategy ON runs (strategy, data_fingerprint, params_hash);
"""

_COLUMNS = (
    "run_id",
    "kind",
    "strategy",
    "params_json",
    "params_hash",
    "config_fingerprint",
    "data_fingerprint",
    "started_at",
    "sharpe",
    "sharpe_per_bar",
    "verdict",
)


# --------------------------------------------------------------------------- hashing


def _normalise(value: Any) -> Any:
    """Map a parameter value to a canonical JSON value (``10.0`` and ``10`` are one trial)."""
    if value is None or isinstance(value, bool | str):
        return value
    if getattr(value, "shape", None) == () and callable(getattr(value, "item", None)):
        return _normalise(value.item())  # a numpy scalar
    if isinstance(value, numbers.Integral):
        return int(value)
    if isinstance(value, numbers.Real):
        f = float(value)
        if not math.isfinite(f):
            return str(f)
        return int(f) if f.is_integer() else f
    if isinstance(value, Mapping):
        return {str(k): _normalise(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [_normalise(v) for v in value]
    if isinstance(value, PurePath):
        return value.as_posix()  # the same text on Windows (D33)
    return str(value)


def canonical_json(value: Any) -> str:
    """Canonical JSON: normalised numbers, sorted keys, no whitespace, ASCII only.

    Args:
        value: A JSON-like value (mappings, sequences, numbers, strings).

    Returns:
        The same text for equal values on every platform.
    """
    return json.dumps(
        _normalise(value), sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False
    )


def params_hash(params: Mapping[str, Any]) -> str:
    """SHA-256 hex of the canonical JSON of strategy parameters.

    Two parameter sets that differ only in key order, or in ``10`` versus ``10.0``, hash alike;
    any other difference is a new trial.

    Args:
        params: Strategy parameters.

    Returns:
        The 64-character hex digest.
    """
    return hashlib.sha256(canonical_json(params).encode("ascii")).hexdigest()


def manifest_fingerprint(path: Path | str) -> str | None:
    """Fingerprint of a data manifest (``data/manifest.json``): SHA-256 of its canonical JSON.

    Line endings and key order do not change it; any change to an entry does.

    Args:
        path: The manifest file.

    Returns:
        The hex digest, or ``None`` when the file does not exist (synthetic data, a fresh cache).

    Raises:
        DataError: If the file is not valid JSON.
    """
    p = Path(path)
    if not p.is_file():
        return None
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise DataError(f"data manifest {p} is unreadable: {exc}") from exc
    return hashlib.sha256(canonical_json(raw).encode("ascii")).hexdigest()


def frames_fingerprint(frames: Mapping[str, pd.DataFrame]) -> str:
    """Fingerprint of the bars a run actually used, for sources without a manifest.

    Hashes each symbol's name, column names, dtypes, index and values, in symbol order.

    Args:
        frames: Bars per symbol, as passed to the backtester.

    Returns:
        A SHA-256 hex digest; equal frames give equal digests.
    """
    import pandas as pd

    digest = hashlib.sha256()
    for symbol in sorted(frames):
        frame = frames[symbol]
        header = json.dumps(
            [symbol, [str(c) for c in frame.columns], [str(t) for t in frame.dtypes]],
            separators=(",", ":"),
        )
        digest.update(header.encode("utf-8"))
        hashed = pd.util.hash_pandas_object(frame, index=True).to_numpy(dtype="<u8")
        digest.update(hashed.tobytes())
    return digest.hexdigest()


# --------------------------------------------------------------------------- provenance


def _source_root() -> Path | None:
    """The project folder when kestrel runs from a source checkout (``<root>/src/kestrel``)."""
    import kestrel

    package = Path(kestrel.__file__).resolve().parent
    root = package.parent.parent
    if package.parent.name == "src" and (root / "pyproject.toml").is_file():
        return root
    return None  # an installed wheel (site-packages) has no project folder


def _git(root: Path, *args: str) -> str | None:
    exe = shutil.which("git")
    if exe is None:
        return None
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR")
    }
    try:
        proc = subprocess.run(
            [exe, "-C", str(root), *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            check=False,
            env=env,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return proc.stdout if proc.returncode == 0 else None


def _git_state(root: Path | None) -> tuple[str | None, bool | None]:
    """``(sha, dirty)`` of the checkout that holds kestrel's source, else ``(None, None)``."""
    if root is None:
        return None, None
    top = _git(root, "rev-parse", "--show-toplevel")
    try:
        same = top is not None and os.path.samefile(top.strip(), root)
    except OSError:
        same = False
    if not same:
        return None, None  # the project folder is not itself a git checkout
    sha = _git(root, "rev-parse", "HEAD")
    if sha is None:
        return None, None
    status = _git(root, "status", "--porcelain", "--untracked-files=no")
    return sha.strip(), (bool(status.strip()) if status is not None else None)


def _file_sha256(path: Path) -> str | None:
    """SHA-256 of a text file with line endings normalised, ``None`` when it is missing."""
    if not path.is_file():
        return None
    return hashlib.sha256(path.read_bytes().replace(b"\r\n", b"\n")).hexdigest()


def _package_versions() -> dict[str, str | None]:
    versions: dict[str, str | None] = {}
    for name in PROVENANCE_PACKAGES:
        try:
            versions[name] = metadata.version(name)
        except metadata.PackageNotFoundError:
            versions[name] = None
    return versions


def provenance(
    config_fingerprint: str | None = None, data_fingerprint: str | None = None
) -> dict[str, Any]:
    """Run provenance for ``run.json`` (I7): what code, what config, what data.

    Works from a source checkout and from an installed wheel; fields that do not apply are
    ``None``. Holds no wall-clock time, so the same code, config and data give the same document.

    Args:
        config_fingerprint: :meth:`kestrel.config.RunConfig.fingerprint` of the run config.
        data_fingerprint: :func:`manifest_fingerprint` or :func:`frames_fingerprint` of the data.

    Returns:
        ``schema_version``, ``kestrel_version``, ``git_sha`` and ``git_dirty`` (``None``
        outside a checkout), ``python_version``, ``platform``, ``uv_lock_sha256`` (``None``
        without a ``uv.lock``), ``config_fingerprint``, ``data_fingerprint`` and ``packages``
        (versions of the numeric and market libraries).
    """
    import kestrel

    root = _source_root()
    sha, dirty = _git_state(root)
    return {
        "schema_version": RUN_JSON_SCHEMA_VERSION,
        "kestrel_version": kestrel.__version__,
        "git_sha": sha,
        "git_dirty": dirty,
        "python_version": platform.python_version(),
        "platform": platform.platform(),
        "uv_lock_sha256": _file_sha256(root / "uv.lock") if root is not None else None,
        "config_fingerprint": config_fingerprint,
        "data_fingerprint": data_fingerprint,
        "packages": _package_versions(),
    }


def write_run_json(out_dir: Path | str, provenance_doc: Mapping[str, Any]) -> Path:
    """Write ``run.json`` into a report folder.

    Args:
        out_dir: The run's report folder; created when missing.
        provenance_doc: Usually :func:`provenance` output; callers may add ``run_id`` and the
            like.

    Returns:
        The path written: ``<out_dir>/run.json`` (sorted keys, two-space indent, LF endings).
    """
    folder = Path(out_dir)
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / RUN_JSON_NAME
    text = json.dumps(dict(provenance_doc), indent=2, sort_keys=True, default=str) + "\n"
    with path.open("w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)
    return path


# --------------------------------------------------------------------------- SQLite ledger


def _finite(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


class SqliteRunLedger:
    """:class:`RunLedger` on a small SQLite file (``state/ledger.db`` by default).

    Each call opens and closes its own connection, so no file handle outlives a call (a folder
    holding the ledger can be deleted on Windows) and several processes can record at once.
    Reading a ledger that does not exist returns empty answers and creates nothing.
    """

    def __init__(
        self, path: Path | str = DEFAULT_LEDGER_PATH, *, clock: Clock | None = None
    ) -> None:
        """Point the ledger at ``path``; nothing is created until the first record.

        Args:
            path: The SQLite file; its folder is created on the first write.
            clock: Source of ``started_at``; defaults to the wall clock.
        """
        self.path = Path(path)
        self._clock: Clock = clock or RealClock()

    # ------------------------------------------------------------------ connections

    @contextmanager
    def _connect(self, *, create: bool) -> Iterator[sqlite3.Connection | None]:
        if not create and not self.path.is_file():
            yield None
            return
        if create:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            conn = sqlite3.connect(str(self.path), timeout=30.0)
        except sqlite3.Error as exc:
            raise KestrelError(f"trial ledger {self.path}: {exc}") from exc
        try:
            conn.row_factory = sqlite3.Row
            if conn.execute("PRAGMA user_version").fetchone()[0] < LEDGER_SCHEMA_VERSION:
                with conn:
                    conn.executescript(_SCHEMA)
                    conn.execute(f"PRAGMA user_version = {LEDGER_SCHEMA_VERSION}")
            with conn:
                yield conn
        except sqlite3.Error as exc:
            raise KestrelError(f"trial ledger {self.path}: {exc}") from exc
        finally:
            conn.close()

    # ------------------------------------------------------------------ RunLedger

    def record_run(
        self,
        kind: RunKind,
        strategy: str,
        params: Mapping[str, Any],
        config_fingerprint: str,
        metrics: Mapping[str, Any],
        *,
        data_fingerprint: str | None = None,
        verdict: str | None = None,
    ) -> str:
        """Record one run and return its ledger run id.

        ``metrics["sharpe"]`` is stored as given (the annualised headline). The per-bar Sharpe
        that :meth:`sharpe_variance` needs is ``metrics["sharpe_per_bar"]`` when present, else
        ``sharpe / sqrt(metrics["periods_per_year"])`` when both are present, else unknown.
        Non-finite values are stored as unknown.

        Args:
            kind: What produced the run: ``backtest``, ``sweep``, ``validation`` or ``paper``.
            strategy: Strategy name.
            params: The strategy parameters used; hashed to count distinct trials.
            config_fingerprint: :meth:`kestrel.config.RunConfig.fingerprint` of the run config.
            metrics: Headline metrics (see above).
            data_fingerprint: Fingerprint of the data the run used, when known.
            verdict: ``pass``, ``caution`` or ``fail`` for validation runs.

        Returns:
            The ledger id of the new row, ``<kind>-<UTC time>-<8 hex>``.

        Raises:
            ValueError: If ``kind`` or ``verdict`` is not one of the allowed values, or
                ``strategy`` is empty.
            KestrelError: If the ledger file cannot be written.
        """
        if kind not in get_args(RunKind):
            raise ValueError(f"unknown run kind {kind!r}; expected one of {get_args(RunKind)}")
        if verdict is not None and verdict not in VERDICTS:
            raise ValueError(f"unknown verdict {verdict!r}; expected one of {VERDICTS}")
        if not strategy:
            raise ValueError("strategy must not be empty")
        sharpe = _finite(metrics.get("sharpe"))
        per_bar = _finite(metrics.get("sharpe_per_bar"))
        if per_bar is None and sharpe is not None:
            periods = _finite(metrics.get("periods_per_year"))
            if periods is not None and periods > 0:
                per_bar = sharpe / math.sqrt(periods)
        started = ensure_utc(self._clock.now())
        run_id = f"{kind}-{started:%Y%m%dT%H%M%S%f}Z-{uuid4().hex[:8]}"
        row = (
            run_id,
            kind,
            strategy,
            canonical_json(params),
            params_hash(params),
            config_fingerprint,
            data_fingerprint,
            started.isoformat(),
            sharpe,
            per_bar,
            verdict,
        )
        placeholders = ",".join("?" for _ in _COLUMNS)
        with self._connect(create=True) as conn:
            assert conn is not None
            conn.execute(f"INSERT INTO runs ({','.join(_COLUMNS)}) VALUES ({placeholders})", row)
        return run_id

    def trials_for(self, strategy: str, data_fingerprint: str | None = None) -> int:
        """Number of distinct parameter sets ever run for ``strategy``.

        Re-running a parameter set adds a row but not a trial. Every kind of run counts.

        Args:
            strategy: Strategy name.
            data_fingerprint: Restrict the count to runs recorded with this data fingerprint.

        Returns:
            The honest ``n_trials`` for the deflated Sharpe; 0 when nothing was recorded.
        """
        sql = "SELECT COUNT(DISTINCT params_hash) FROM runs WHERE strategy = ?"
        args: tuple[str, ...] = (strategy,)
        if data_fingerprint is not None:
            sql += " AND data_fingerprint = ?"
            args += (data_fingerprint,)
        with self._connect(create=False) as conn:
            if conn is None:
                return 0
            return int(conn.execute(sql, args).fetchone()[0])

    def sharpe_variance(self, strategy: str) -> float | None:
        """Variance of per-bar Sharpe across the recorded trials of ``strategy``.

        One value per distinct parameter set (its most recent run with a known per-bar Sharpe),
        so re-running a trial does not shrink the variance. Sample variance (``n - 1``).

        Args:
            strategy: Strategy name.

        Returns:
            The variance (the ``V`` term of the deflated Sharpe), or ``None`` with fewer than two
            trials that have a per-bar Sharpe.
        """
        sql = (
            "SELECT params_hash, sharpe_per_bar FROM runs "
            "WHERE strategy = ? AND sharpe_per_bar IS NOT NULL ORDER BY started_at, rowid"
        )
        with self._connect(create=False) as conn:
            if conn is None:
                return None
            latest = {str(r[0]): float(r[1]) for r in conn.execute(sql, (strategy,))}
        if len(latest) < 2:
            return None
        return float(statistics.variance(latest.values()))

    def provenance(
        self, config_fingerprint: str | None = None, data_fingerprint: str | None = None
    ) -> dict[str, Any]:
        """Run provenance for ``run.json`` (I7); see :func:`provenance`.

        Args:
            config_fingerprint: Included as given.
            data_fingerprint: Included as given.

        Returns:
            The provenance document.
        """
        return provenance(config_fingerprint, data_fingerprint)

    # ------------------------------------------------------------------ extras (04a's CLI)

    def list_runs(
        self, strategy: str | None = None, limit: int | None = None
    ) -> list[dict[str, Any]]:
        """Recorded runs, newest first, for ``kestrel trials``.

        Args:
            strategy: Only this strategy's runs, when given.
            limit: At most this many rows, when given.

        Returns:
            One dictionary per row with the table's columns; ``params`` holds the decoded
            ``params_json``.
        """
        sql = f"SELECT {','.join(_COLUMNS)} FROM runs"
        args: list[Any] = []
        if strategy is not None:
            sql += " WHERE strategy = ?"
            args.append(strategy)
        sql += " ORDER BY started_at DESC, rowid DESC"
        if limit is not None:
            sql += " LIMIT ?"
            args.append(int(limit))
        with self._connect(create=False) as conn:
            if conn is None:
                return []
            rows = [dict(r) for r in conn.execute(sql, args)]
        for row in rows:
            row["params"] = json.loads(row["params_json"])
        return rows

    def strategies(self) -> dict[str, int]:
        """Trials per strategy, for ``kestrel trials``.

        Returns:
            ``{strategy: distinct parameter sets}``, sorted by strategy name.
        """
        sql = (
            "SELECT strategy, COUNT(DISTINCT params_hash) FROM runs "
            "GROUP BY strategy ORDER BY strategy"
        )
        with self._connect(create=False) as conn:
            if conn is None:
                return {}
            return {str(r[0]): int(r[1]) for r in conn.execute(sql)}

    def reset(self, strategy: str) -> int:
        """Delete every recorded run of ``strategy`` (``kestrel trials reset --strategy X``).

        The trial count starts again from zero, which makes the deflated Sharpe less strict; the
        CLI should say so and log it.

        Args:
            strategy: Strategy name.

        Returns:
            How many rows were deleted.
        """
        with self._connect(create=False) as conn:
            if conn is None:
                return 0
            return int(conn.execute("DELETE FROM runs WHERE strategy = ?", (strategy,)).rowcount)


def _conforms(ledger: SqliteRunLedger) -> RunLedger:
    """Static proof for mypy that :class:`SqliteRunLedger` implements :class:`RunLedger`."""
    return ledger
