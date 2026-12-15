"""SQLite state store for the live paper loop (WAL, versioned schema, money as text decimals).

Tables: ``meta, runs, cycles, orders, fills, positions_snapshot, equity, events, halt, signals,
llm_usage, reports``.

- **Schema versioning (I8).** ``meta(key, value)`` holds ``schema_version``. :data:`MIGRATIONS` is
  an ordered list; every migration newer than the file's version runs on open, each in its own
  transaction. A file without ``meta`` (new, or from the pre-versioning skeleton) is version 0:
  migration 1 only creates missing tables, migration 2 converts the skeleton's tables.
- **Open modes (D06).** :meth:`StateStore.open` creates the file; :meth:`StateStore.open_existing`
  (read-write) and :meth:`StateStore.open_readonly` raise a readable :class:`ConfigError` when it
  is missing and never create anything. CLI read commands use the read-only mode.
- **One transaction per cycle** keyed by ``(run_id, bar_ts)``: :meth:`StateStore.persist_cycle`
  writes the cycle row (with the risk and strategy state), its orders, fills, positions snapshot,
  equity, signals and events under one ``BEGIN IMMEDIATE``. A crash leaves the previous or the
  new state, never a mix. WAL journal, ``synchronous=NORMAL``, a 10 s busy timeout.
- **Money as text (D22).** Quantities, prices, fees, cash and equity are stored as decimal text
  and returned as :class:`~decimal.Decimal` by the runner's reads (:meth:`last_snapshot`,
  :meth:`order`, :meth:`open_orders`). The display reads that Telegram and the reports use
  (:class:`~kestrel.notify.telegram.StateReader`, :meth:`equity_frame`, :meth:`trades_since`)
  convert to ``float`` at that edge.
- **Halt flag.** One active halt per database (one running instance per database, enforced by
  the lock): :meth:`try_halt` is an atomic check-and-set, :meth:`resume` an atomic
  compare-and-clear that needs the active reason typed back.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import TracebackType
from typing import Any, Literal

from kestrel.clock import ensure_utc
from kestrel.errors import ConfigError
from kestrel.execution.money import Number, to_decimal, to_float

SCHEMA_VERSION = 2
"""Schema version this code writes (see :data:`MIGRATIONS`)."""

OpenMode = Literal["create", "existing", "readonly"]

OPEN_ORDER_STATUSES: tuple[str, ...] = ("new", "open", "partially_filled")
"""Order statuses that are not terminal."""

BUSY_TIMEOUT_MS = 10_000
"""How long a writer waits for another connection's transaction before failing."""


def normalise_reason(text: str) -> str:
    """Compare halt reasons the way ``/resume`` does: case and spacing do not matter."""
    return " ".join(str(text).split()).casefold()


def dec_text(value: Number | None) -> str | None:
    """A number as decimal text for storage (``None`` stays ``None``).

    Floats go through :func:`~kestrel.execution.money.to_decimal` (their shortest repr), so
    ``0.1`` is stored as ``"0.1"``. No exponent notation is written.
    """
    if value is None:
        return None
    return format(to_decimal(value), "f")


def text_dec(value: object) -> Decimal:
    """Stored decimal text (or a legacy REAL) back to :class:`Decimal`; ``None`` reads as 0."""
    if value is None or value == "":
        return Decimal(0)
    if isinstance(value, Decimal | int | float | str):
        return to_decimal(value)
    raise ConfigError(f"state store: {value!r} is not a stored number")


def _f(value: object) -> float:
    """Stored decimal text to ``float`` for display reads (the edge)."""
    return to_float(text_dec(value))


def _iso(ts: datetime | None) -> str | None:
    return ensure_utc(ts).isoformat() if ts is not None else None


# ----------------------------------------------------------------------------- migrations

_LEGACY_SCHEMA: tuple[str, ...] = (
    """CREATE TABLE IF NOT EXISTS runs (
  run_id TEXT PRIMARY KEY, strategy TEXT, market TEXT, config_json TEXT, started_at TEXT,
  last_seen_at TEXT)""",
    """CREATE TABLE IF NOT EXISTS cycles (
  run_id TEXT, bar_ts TEXT, cycle_ts TEXT, status TEXT, summary_json TEXT, strategy_state_json TEXT,
  PRIMARY KEY (run_id, bar_ts))""",
    """CREATE TABLE IF NOT EXISTS orders (
  client_order_id TEXT PRIMARY KEY, run_id TEXT, bar_ts TEXT, order_id TEXT, symbol TEXT, side TEXT,
  qty REAL, status TEXT, submitted_at TEXT, updated_at TEXT)""",
    """CREATE TABLE IF NOT EXISTS fills (
  id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT, bar_ts TEXT, client_order_id TEXT, symbol TEXT,
  side TEXT, qty REAL, price REAL, fee REAL, ts TEXT, reason TEXT)""",
    """CREATE TABLE IF NOT EXISTS positions_snapshot (
  run_id TEXT, bar_ts TEXT, symbol TEXT, qty REAL, avg_cost REAL, market_value REAL,
  PRIMARY KEY (run_id, bar_ts, symbol))""",
    """CREATE TABLE IF NOT EXISTS equity (
  run_id TEXT, bar_ts TEXT, equity REAL, cash REAL, PRIMARY KEY (run_id, bar_ts))""",
    """CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT, bar_ts TEXT, ts TEXT, type TEXT,
  payload_json TEXT)""",
    """CREATE TABLE IF NOT EXISTS halt (
  config_key TEXT PRIMARY KEY, halted INTEGER, reason TEXT, since TEXT)""",
    """CREATE TABLE IF NOT EXISTS signals (
  run_id TEXT, bar_ts TEXT, symbol TEXT, weight REAL, PRIMARY KEY (run_id, bar_ts, symbol))""",
    """CREATE TABLE IF NOT EXISTS llm_usage (
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, provider TEXT, model TEXT, input_tokens INTEGER,
  output_tokens INTEGER, purpose TEXT)""",
    """CREATE TABLE IF NOT EXISTS reports (
  id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT, ts TEXT, path TEXT)""",
)
"""Version 1: the schema of the pre-versioning skeleton (REAL money columns, no ``meta``)."""

_V2: tuple[str, ...] = (
    # runs: provenance (02g request, I7) and the config fingerprint.
    "ALTER TABLE runs ADD COLUMN provenance_json TEXT",
    "ALTER TABLE runs ADD COLUMN config_fingerprint TEXT",
    # cycles: risk state beside the strategy state, and whether the cycle wrote a snapshot.
    "ALTER TABLE cycles ADD COLUMN risk_state_json TEXT",
    "ALTER TABLE cycles ADD COLUMN snapshot INTEGER NOT NULL DEFAULT 0",
    """UPDATE cycles SET snapshot = 1 WHERE EXISTS (
  SELECT 1 FROM equity e WHERE e.run_id = cycles.run_id AND e.bar_ts = cycles.bar_ts)""",
    # orders: money as text, fill state and the order reason.
    "ALTER TABLE orders RENAME TO orders_v1",
    """CREATE TABLE orders (
  client_order_id TEXT PRIMARY KEY, run_id TEXT, bar_ts TEXT, order_id TEXT, symbol TEXT, side TEXT,
  qty TEXT, filled_qty TEXT, avg_fill_price TEXT, fee TEXT, status TEXT, reason TEXT,
  submitted_at TEXT, updated_at TEXT)""",
    """INSERT INTO orders (client_order_id, run_id, bar_ts, order_id, symbol, side, qty, status,
  submitted_at, updated_at)
SELECT client_order_id, run_id, bar_ts, order_id, symbol, side, CAST(qty AS TEXT), status,
  submitted_at, updated_at FROM orders_v1""",
    "DROP TABLE orders_v1",
    # fills: money as text.
    "ALTER TABLE fills RENAME TO fills_v1",
    """CREATE TABLE fills (
  id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT, bar_ts TEXT, client_order_id TEXT, symbol TEXT,
  side TEXT, qty TEXT, price TEXT, fee TEXT, ts TEXT, reason TEXT)""",
    """INSERT INTO fills (id, run_id, bar_ts, client_order_id, symbol, side, qty, price, fee, ts,
  reason)
SELECT id, run_id, bar_ts, client_order_id, symbol, side, CAST(qty AS TEXT), CAST(price AS TEXT),
  CAST(fee AS TEXT), ts, reason FROM fills_v1""",
    "DROP TABLE fills_v1",
    # positions_snapshot: money as text.
    "ALTER TABLE positions_snapshot RENAME TO positions_snapshot_v1",
    """CREATE TABLE positions_snapshot (
  run_id TEXT, bar_ts TEXT, symbol TEXT, qty TEXT, avg_cost TEXT, market_value TEXT,
  PRIMARY KEY (run_id, bar_ts, symbol))""",
    """INSERT INTO positions_snapshot
SELECT run_id, bar_ts, symbol, CAST(qty AS TEXT), CAST(avg_cost AS TEXT),
  CAST(market_value AS TEXT) FROM positions_snapshot_v1""",
    "DROP TABLE positions_snapshot_v1",
    # equity: money as text.
    "ALTER TABLE equity RENAME TO equity_v1",
    """CREATE TABLE equity (
  run_id TEXT, bar_ts TEXT, equity TEXT, cash TEXT, PRIMARY KEY (run_id, bar_ts))""",
    """INSERT INTO equity
SELECT run_id, bar_ts, CAST(equity AS TEXT), CAST(cash AS TEXT) FROM equity_v1""",
    "DROP TABLE equity_v1",
    # halt: the breach kind and whether it lifts by itself at the next day.
    "ALTER TABLE halt ADD COLUMN kind TEXT",
    "ALTER TABLE halt ADD COLUMN until_next_day INTEGER NOT NULL DEFAULT 0",
    # indexes for the reads.
    "CREATE INDEX IF NOT EXISTS orders_status ON orders (status)",
    "CREATE INDEX IF NOT EXISTS orders_run ON orders (run_id, bar_ts)",
    "CREATE INDEX IF NOT EXISTS fills_ts ON fills (ts)",
    "CREATE INDEX IF NOT EXISTS events_type ON events (type)",
    "CREATE INDEX IF NOT EXISTS cycles_snapshot ON cycles (run_id, snapshot, bar_ts)",
)
"""Version 2: money as text decimals (D22), risk state and snapshot flag on cycles, provenance on
runs (I7), breach kind on the halt flag, fill state on orders, indexes."""


@dataclass(frozen=True)
class Migration:
    """One schema step: ``statements`` run in one transaction, then ``schema_version`` is set."""

    version: int
    description: str
    statements: tuple[str, ...]


MIGRATIONS: tuple[Migration, ...] = (
    Migration(1, "pre-versioning skeleton schema", _LEGACY_SCHEMA),
    Migration(2, "money as text decimals, risk state, provenance, halt kind (D22, I7, I8)", _V2),
)
"""Ordered schema migrations; the last one's version is :data:`SCHEMA_VERSION`."""


# ----------------------------------------------------------------------------- value types


@dataclass(frozen=True)
class Snapshot:
    """The book as persisted by the latest cycle that wrote one (money as ``Decimal``)."""

    run_id: str
    bar_ts: datetime
    positions: dict[str, Decimal]
    avg_costs: dict[str, Decimal]
    market_values: dict[str, Decimal]
    cash: Decimal | None
    equity: Decimal | None

    def price(self, symbol: str) -> Decimal | None:
        """Mark price implied by the snapshot (market value / quantity), or None."""
        qty = self.positions.get(symbol)
        mv = self.market_values.get(symbol)
        if qty is None or mv is None or qty <= 0:
            return None
        return mv / qty


@dataclass
class CycleRecord:
    """Everything one cycle persists, written by :meth:`StateStore.persist_cycle` at once.

    ``positions``, ``equity`` and ``cash`` are ``None`` when the cycle could not read the broker
    (the previous snapshot then stays the latest).
    """

    run_id: str
    bar_ts: datetime
    cycle_ts: datetime
    status: str
    summary: dict[str, Any] = field(default_factory=dict)
    strategy_state_json: str = "{}"
    risk_state: dict[str, Any] | None = None
    positions: list[dict[str, Any]] | None = None
    equity: Number | None = None
    cash: Number | None = None
    signals: dict[str, float] = field(default_factory=dict)
    orders: list[dict[str, Any]] = field(default_factory=list)
    fills: list[dict[str, Any]] = field(default_factory=list)
    events: list[dict[str, Any]] = field(default_factory=list)


# ----------------------------------------------------------------------------- the store


class StateStore:
    """Thin, transactional wrapper over one ``sqlite3`` connection.

    One instance is one connection. Give every thread that writes (the loop, the Telegram bot,
    the report scheduler) its own instance on the same file; WAL lets them read concurrently and
    the busy timeout serialises their writes. Calls on one instance are serialised by a lock.

    ``StateStore(path)`` creates the file (as :meth:`open` does), so existing callers keep
    working; pass ``mode="existing"`` or ``mode="readonly"`` (or use the class methods) for a
    store that must already exist.
    """

    def __init__(
        self, path: Path | str, *, config_key: str = "default", mode: OpenMode = "create"
    ) -> None:
        """Open the database at ``path`` and bring its schema up to date.

        Args:
            path: Database file, or ``":memory:"``.
            config_key: Identifies the run config that writes the halt flag.
            mode: ``create`` (create parents and the file), ``existing`` (read-write, must
                exist) or ``readonly`` (must exist; never written, never migrated).

        Raises:
            ConfigError: The file is missing in ``existing`` or ``readonly`` mode, is not a
                kestrel state database, or has a schema this version cannot use.
        """
        self.path = Path(path)
        self.config_key = config_key
        self.mode: OpenMode = mode
        self.readonly = mode == "readonly"
        self._lock = threading.RLock()
        memory = str(path) == ":memory:"
        if not memory and mode != "create" and not self.path.is_file():
            raise ConfigError(
                f"no kestrel state database at {self.path}; it is created by the first "
                "`kestrel run` (nothing was created now)"
            )
        if self.readonly and not memory:
            uri = f"file:{self.path.resolve().as_posix()}?mode=ro"
            self._conn = sqlite3.connect(
                uri, uri=True, isolation_level=None, check_same_thread=False
            )
        else:
            if not memory:
                self.path.parent.mkdir(parents=True, exist_ok=True)
            self._conn = sqlite3.connect(str(path), isolation_level=None, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS}")
        try:
            if not self.readonly:
                self._conn.execute("PRAGMA journal_mode=WAL")
                self._conn.execute("PRAGMA synchronous=NORMAL")
            self._prepare_schema()
        except BaseException:
            self._conn.close()
            raise

    # ------------------------------------------------------------------ open modes

    @classmethod
    def open(cls, path: Path | str, *, config_key: str = "default") -> StateStore:
        """Open read-write, creating the file and its parent folders when missing."""
        return cls(path, config_key=config_key, mode="create")

    @classmethod
    def open_existing(cls, path: Path | str, *, config_key: str = "default") -> StateStore:
        """Open read-write; a missing file is a readable :class:`ConfigError` (D06)."""
        return cls(path, config_key=config_key, mode="existing")

    @classmethod
    def open_readonly(cls, path: Path | str, *, config_key: str = "default") -> StateStore:
        """Open read-only; a missing file is a readable :class:`ConfigError` (D06).

        Nothing is created or migrated. ``kestrel state show`` and other read commands use it.
        """
        return cls(path, config_key=config_key, mode="readonly")

    def close(self) -> None:
        """Close the connection."""
        with self._lock:
            self._conn.close()

    def __enter__(self) -> StateStore:
        """Use as a context manager that closes the connection."""
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        """Close."""
        self.close()

    @property
    def lock_path(self) -> Path:
        """The instance lock beside the database (``kestrel.db`` -> ``kestrel.lock``)."""
        return self.path.with_suffix(".lock")

    # ------------------------------------------------------------------ schema

    def _tables(self) -> set[str]:
        rows = self._conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        return {str(r["name"]) for r in rows}

    def _version(self) -> int:
        """``meta.schema_version``; 0 without ``meta`` (a new file or a pre-versioning one).

        Migration 1 only creates missing tables, so it is safe on a pre-versioning file too.
        """
        if "meta" not in self._tables():
            return 0
        row = self._conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
        return int(row["value"]) if row else 0

    @property
    def schema_version(self) -> int:
        """The file's schema version (``meta.schema_version``)."""
        with self._lock:
            return self._version()

    def _prepare_schema(self) -> None:
        current = self._version()
        if current > SCHEMA_VERSION:
            raise ConfigError(
                f"{self.path}: state schema version {current} is newer than this kestrel "
                f"understands ({SCHEMA_VERSION}); upgrade kestrel"
            )
        if self.readonly:
            if current == 0 and "runs" not in self._tables():
                raise ConfigError(f"{self.path} is not a kestrel state database")
            if current < SCHEMA_VERSION:
                raise ConfigError(
                    f"{self.path}: state schema version {current} needs an upgrade to "
                    f"{SCHEMA_VERSION}; it is upgraded the next time `kestrel run` opens it"
                )
            return
        for migration in MIGRATIONS:
            if migration.version > current:
                self._apply(migration)

    def _apply(self, migration: Migration) -> None:
        with self.transaction() as c:
            for statement in migration.statements:
                c.execute(statement)
            c.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            c.execute(
                "INSERT OR REPLACE INTO meta(key, value) VALUES('schema_version', ?)",
                (str(migration.version),),
            )

    # ------------------------------------------------------------------ transactions

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """``BEGIN IMMEDIATE`` ... ``COMMIT``, or ``ROLLBACK`` on any exception (re-raised).

        Raises:
            ConfigError: On a read-only store.
        """
        if self.readonly:
            raise ConfigError(f"{self.path} is open read-only")
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield self._conn
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise
            else:
                self._conn.execute("COMMIT")

    def _rows(self, sql: str, params: Sequence[object] = ()) -> list[sqlite3.Row]:
        with self._lock:
            return list(self._conn.execute(sql, tuple(params)).fetchall())

    def _row(self, sql: str, params: Sequence[object] = ()) -> sqlite3.Row | None:
        with self._lock:
            row: sqlite3.Row | None = self._conn.execute(sql, tuple(params)).fetchone()
            return row

    def export(self, dest: Path | str, *, overwrite: bool = False) -> Path:
        """Write a consistent copy of the database with SQLite's backup API (I8).

        The copy is a single self-contained file (rollback journal, not WAL), taken while other
        connections may be writing.

        Args:
            dest: Target file.
            overwrite: Replace an existing file.

        Returns:
            The target path.

        Raises:
            ConfigError: ``dest`` exists and ``overwrite`` is false, or is the database itself.
        """
        target = Path(dest)
        if target.exists():
            if not overwrite:
                raise ConfigError(f"{target} exists; pass overwrite to replace it")
            if str(self.path) != ":memory:" and target.resolve() == self.path.resolve():
                raise ConfigError("cannot export the state database onto itself")
            target.unlink()
        target.parent.mkdir(parents=True, exist_ok=True)
        dst = sqlite3.connect(str(target))
        try:
            with self._lock:
                self._conn.backup(dst)
            dst.execute("PRAGMA journal_mode=DELETE")
        finally:
            dst.close()
        return target

    # ------------------------------------------------------------------ runs

    def start_run(
        self,
        run_id: str,
        strategy: str,
        market: str,
        config: dict[str, Any],
        now: datetime,
        *,
        provenance: Mapping[str, Any] | None = None,
        config_fingerprint: str | None = None,
    ) -> None:
        """Insert a run row, or touch it (and refresh config and provenance) on a restart."""
        stamp = ensure_utc(now).isoformat()
        prov = json.dumps(dict(provenance), sort_keys=True, default=str) if provenance else None
        with self.transaction() as c:
            c.execute(
                "INSERT INTO runs(run_id, strategy, market, config_json, started_at, last_seen_at, "
                "provenance_json, config_fingerprint) VALUES(?,?,?,?,?,?,?,?) "
                "ON CONFLICT(run_id) DO UPDATE SET last_seen_at=excluded.last_seen_at, "
                "config_json=excluded.config_json, "
                "provenance_json=COALESCE(excluded.provenance_json, runs.provenance_json), "
                "config_fingerprint=COALESCE(excluded.config_fingerprint, runs.config_fingerprint)",
                (
                    run_id,
                    strategy,
                    market,
                    json.dumps(config, sort_keys=True, default=str),
                    stamp,
                    stamp,
                    prov,
                    config_fingerprint,
                ),
            )

    def run_info(self, run_id: str) -> dict[str, Any] | None:
        """The run row with ``provenance`` decoded, or None."""
        row = self._row("SELECT * FROM runs WHERE run_id=?", (run_id,))
        if row is None:
            return None
        out = dict(row)
        prov = out.pop("provenance_json", None)
        out["provenance"] = json.loads(prov) if prov else None
        return out

    def last_cycle(self, run_id: str) -> dict[str, Any] | None:
        """Most recent persisted cycle for the run."""
        row = self._row(
            "SELECT * FROM cycles WHERE run_id=? ORDER BY bar_ts DESC LIMIT 1", (run_id,)
        )
        return dict(row) if row else None

    def last_bar_ts(self, run_id: str) -> datetime | None:
        """Timestamp of the last persisted bar."""
        row = self.last_cycle(run_id)
        return datetime.fromisoformat(row["bar_ts"]) if row else None

    def cycles(self, run_id: str) -> list[dict[str, Any]]:
        """Every cycle row of a run, oldest first."""
        return [
            dict(r)
            for r in self._rows("SELECT * FROM cycles WHERE run_id=? ORDER BY bar_ts", (run_id,))
        ]

    # ------------------------------------------------------------------ cycle persistence

    def persist(
        self, record: CycleRecord, *, before_commit: Callable[[], None] | None = None
    ) -> None:
        """Write everything from one cycle in a single transaction keyed by ``(run_id, bar_ts)``.

        Args:
            record: The cycle.
            before_commit: Called inside the transaction after every row is written and before
                the commit (the crash-injection hook uses it to prove the rollback).
        """
        b = ensure_utc(record.bar_ts).isoformat()
        run_id = record.run_id
        snapshot = record.positions is not None
        with self.transaction() as c:
            c.execute(
                "INSERT OR REPLACE INTO cycles(run_id, bar_ts, cycle_ts, status, summary_json, "
                "strategy_state_json, risk_state_json, snapshot) VALUES(?,?,?,?,?,?,?,?)",
                (
                    run_id,
                    b,
                    ensure_utc(record.cycle_ts).isoformat(),
                    record.status,
                    json.dumps(record.summary, sort_keys=True, default=str),
                    record.strategy_state_json,
                    json.dumps(record.risk_state, sort_keys=True, default=str)
                    if record.risk_state is not None
                    else None,
                    int(snapshot),
                ),
            )
            if snapshot:
                c.execute("DELETE FROM positions_snapshot WHERE run_id=? AND bar_ts=?", (run_id, b))
                for p in record.positions or []:
                    c.execute(
                        "INSERT INTO positions_snapshot VALUES(?,?,?,?,?,?)",
                        (
                            run_id,
                            b,
                            str(p["symbol"]),
                            dec_text(p["qty"]),
                            dec_text(p.get("avg_cost", 0)),
                            dec_text(p.get("market_value", 0)),
                        ),
                    )
            if record.equity is not None:
                c.execute(
                    "INSERT OR REPLACE INTO equity VALUES(?,?,?,?)",
                    (run_id, b, dec_text(record.equity), dec_text(record.cash)),
                )
            c.execute("DELETE FROM signals WHERE run_id=? AND bar_ts=?", (run_id, b))
            for s, w in sorted(record.signals.items()):
                c.execute("INSERT INTO signals VALUES(?,?,?,?)", (run_id, b, s, float(w)))
            self._write_orders(c, run_id, b, record.orders)
            self._write_fills(c, run_id, b, record.fills)
            self._write_events(c, run_id, b, record.events)
            c.execute(
                "UPDATE runs SET last_seen_at=? WHERE run_id=?",
                (ensure_utc(record.cycle_ts).isoformat(), run_id),
            )
            if before_commit is not None:
                before_commit()

    def persist_cycle(
        self,
        *,
        run_id: str,
        bar_ts: datetime,
        cycle_ts: datetime,
        status: str,
        summary: dict[str, Any],
        strategy_state: dict[str, Any],
        positions: list[dict[str, Any]],
        equity: Number,
        cash: Number,
        signals: dict[str, float],
        orders: list[dict[str, Any]],
        fills: list[dict[str, Any]],
        events: list[dict[str, Any]],
        risk_state: dict[str, Any] | None = None,
    ) -> None:
        """Keyword form of :meth:`persist` (kept from the skeleton's signature)."""
        self.persist(
            CycleRecord(
                run_id=run_id,
                bar_ts=bar_ts,
                cycle_ts=cycle_ts,
                status=status,
                summary=summary,
                strategy_state_json=json.dumps(strategy_state, sort_keys=True, default=str),
                risk_state=risk_state,
                positions=positions,
                equity=equity,
                cash=cash,
                signals=signals,
                orders=orders,
                fills=fills,
                events=events,
            )
        )

    @staticmethod
    def _write_orders(
        c: sqlite3.Connection, run_id: str, bar_ts: str, orders: Sequence[Mapping[str, Any]]
    ) -> None:
        for o in orders:
            c.execute(
                "INSERT INTO orders(client_order_id, run_id, bar_ts, order_id, symbol, side, qty, "
                "filled_qty, avg_fill_price, fee, status, reason, submitted_at, updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(client_order_id) DO UPDATE SET order_id=COALESCE(excluded.order_id, "
                "orders.order_id), filled_qty=excluded.filled_qty, "
                "avg_fill_price=excluded.avg_fill_price, fee=excluded.fee, status=excluded.status, "
                "updated_at=excluded.updated_at",
                (
                    str(o["client_order_id"]),
                    str(o.get("run_id") or run_id),
                    str(o.get("bar_ts") or bar_ts),
                    o.get("order_id"),
                    str(o["symbol"]),
                    str(o["side"]),
                    dec_text(o["qty"]),
                    dec_text(o.get("filled_qty", 0)),
                    dec_text(o.get("avg_fill_price")),
                    dec_text(o.get("fee", 0)),
                    str(o["status"]),
                    o.get("reason"),
                    _str_ts(o.get("submitted_at")),
                    _str_ts(o.get("updated_at")),
                ),
            )

    @staticmethod
    def _write_fills(
        c: sqlite3.Connection, run_id: str, bar_ts: str, fills: Sequence[Mapping[str, Any]]
    ) -> None:
        for f in fills:
            c.execute(
                "INSERT INTO fills(run_id, bar_ts, client_order_id, symbol, side, qty, price, "
                "fee, ts, reason) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (
                    run_id,
                    str(f.get("bar_ts") or bar_ts),
                    f.get("client_order_id"),
                    str(f["symbol"]),
                    str(f["side"]),
                    dec_text(f["qty"]),
                    dec_text(f["price"]),
                    dec_text(f.get("fee", 0)),
                    _str_ts(f.get("ts")),
                    str(f.get("reason", "signal")),
                ),
            )

    @staticmethod
    def _write_events(
        c: sqlite3.Connection, run_id: str, bar_ts: str | None, events: Sequence[Mapping[str, Any]]
    ) -> None:
        for e in events:
            c.execute(
                "INSERT INTO events(run_id, bar_ts, ts, type, payload_json) VALUES(?,?,?,?,?)",
                (
                    run_id,
                    bar_ts,
                    _str_ts(e.get("ts")),
                    str(e["type"]),
                    json.dumps(dict(e), sort_keys=True, default=str),
                ),
            )

    def record_execution(
        self,
        run_id: str,
        *,
        orders: Sequence[Mapping[str, Any]] = (),
        fills: Sequence[Mapping[str, Any]] = (),
        events: Sequence[Mapping[str, Any]] = (),
        bar_ts: datetime | None = None,
    ) -> None:
        """Write orders, fills and events outside a cycle in one transaction.

        Used for start-up recovery and a halt between bars. Rows keep their own ``bar_ts`` when
        they carry one.
        """
        b = _iso(bar_ts)
        with self.transaction() as c:
            self._write_orders(c, run_id, b or "", orders)
            self._write_fills(c, run_id, b or "", fills)
            self._write_events(c, run_id, b, events)

    def add_event(
        self,
        run_id: str,
        bar_ts: datetime | None,
        ts: datetime,
        type_: str,
        payload: dict[str, Any],
    ) -> None:
        """Append one event outside a cycle."""
        event = {"ts": ensure_utc(ts).isoformat(), "type": type_, **payload}
        with self.transaction() as c:
            self._write_events(c, run_id, _iso(bar_ts), [event])

    # ------------------------------------------------------------------ book (Decimal)

    def last_snapshot(self, run_id: str | None = None) -> Snapshot | None:
        """The latest positions snapshot, cash and equity of a run (the latest run by default)."""
        rid = run_id or self._latest_run()
        if rid is None:
            return None
        row = self._row(
            "SELECT bar_ts FROM cycles WHERE run_id=? AND snapshot=1 ORDER BY bar_ts DESC LIMIT 1",
            (rid,),
        )
        if row is None:
            return None
        b = str(row["bar_ts"])
        pos = self._rows(
            "SELECT symbol, qty, avg_cost, market_value FROM positions_snapshot "
            "WHERE run_id=? AND bar_ts=? ORDER BY symbol",
            (rid, b),
        )
        eq = self._row("SELECT equity, cash FROM equity WHERE run_id=? AND bar_ts=?", (rid, b))
        return Snapshot(
            run_id=rid,
            bar_ts=datetime.fromisoformat(b),
            positions={str(r["symbol"]): text_dec(r["qty"]) for r in pos},
            avg_costs={str(r["symbol"]): text_dec(r["avg_cost"]) for r in pos},
            market_values={str(r["symbol"]): text_dec(r["market_value"]) for r in pos},
            cash=text_dec(eq["cash"]) if eq is not None and eq["cash"] is not None else None,
            equity=text_dec(eq["equity"]) if eq is not None and eq["equity"] is not None else None,
        )

    # ------------------------------------------------------------------ halt

    def _halt_rows(self) -> list[sqlite3.Row]:
        return self._rows("SELECT * FROM halt WHERE halted=1 ORDER BY since DESC, config_key")

    @staticmethod
    def _halt_dict(row: sqlite3.Row | None) -> dict[str, Any]:
        if row is None:
            return {
                "halted": False,
                "reason": "",
                "since": None,
                "kind": None,
                "until_next_day": False,
                "config_key": None,
            }
        return {
            "halted": bool(row["halted"]),
            "reason": str(row["reason"] or ""),
            "since": row["since"],
            "kind": row["kind"],
            "until_next_day": bool(row["until_next_day"]),
            "config_key": row["config_key"],
        }

    def get_halt(self) -> dict[str, Any]:
        """The active halt: ``halted``, ``reason``, ``since`` (ISO), ``kind``, ``until_next_day``.

        Any halted row counts, whichever config key wrote it, so a ``kestrel halt`` without
        ``--config`` still stops the loop (fail toward halting).
        """
        rows = self._halt_rows()
        return self._halt_dict(rows[0] if rows else None)

    def set_halt(
        self,
        halted: bool,
        reason: str,
        since: datetime | None,
        *,
        kind: str | None = None,
        until_next_day: bool = False,
    ) -> None:
        """Write the flag unconditionally (``halted=False`` clears every row).

        Prefer :meth:`try_halt` and :meth:`resume`, which are atomic and check the current state.
        """
        with self.transaction() as c:
            if halted:
                c.execute(
                    "INSERT OR REPLACE INTO halt(config_key, halted, reason, since, kind, "
                    "until_next_day) VALUES(?,?,?,?,?,?)",
                    (
                        self.config_key,
                        1,
                        reason,
                        _iso(since),
                        kind or "manual",
                        int(until_next_day),
                    ),
                )
            else:
                c.execute("UPDATE halt SET halted=0, until_next_day=0")

    def try_halt(
        self,
        reason: str,
        since: datetime,
        *,
        kind: str = "manual",
        until_next_day: bool = False,
    ) -> bool:
        """Set the flag unless a halt is already active (atomic across processes).

        Returns:
            True when this call set the flag; False when a halt was already active (its reason
            is kept).
        """
        if not reason.strip():
            raise ConfigError("a halt needs a reason")
        with self.transaction() as c:
            active = c.execute("SELECT 1 FROM halt WHERE halted=1 LIMIT 1").fetchone()
            if active is not None:
                return False
            c.execute(
                "INSERT OR REPLACE INTO halt(config_key, halted, reason, since, kind, "
                "until_next_day) VALUES(?,?,?,?,?,?)",
                (self.config_key, 1, reason, _iso(since), kind, int(until_next_day)),
            )
            return True

    def escalate_halt(self, reason: str, since: datetime, *, kind: str) -> bool:
        """Turn an active self-lifting (daily-loss) halt into one that needs a resume.

        Returns:
            True when an active ``until_next_day`` halt was replaced.
        """
        with self.transaction() as c:
            rows = c.execute(
                "SELECT config_key FROM halt WHERE halted=1 AND until_next_day=1"
            ).fetchall()
            if not rows:
                return False
            c.execute("UPDATE halt SET halted=0 WHERE halted=1")
            c.execute(
                "INSERT OR REPLACE INTO halt(config_key, halted, reason, since, kind, "
                "until_next_day) VALUES(?,?,?,?,?,0)",
                (self.config_key, 1, reason, _iso(since), kind),
            )
            return True

    def resume(self, confirmation: str) -> bool:
        """Clear the halt only if ``confirmation`` matches the active reason (atomic).

        Case and spacing do not matter. Not halted: nothing to do, returns True.

        Returns:
            Whether the store is now not halted.
        """
        with self.transaction() as c:
            rows = c.execute(
                "SELECT reason FROM halt WHERE halted=1 ORDER BY since DESC"
            ).fetchall()
            if not rows:
                return True
            if normalise_reason(confirmation) != normalise_reason(str(rows[0]["reason"] or "")):
                return False
            c.execute("UPDATE halt SET halted=0, until_next_day=0")
            return True

    def lift_halt(self) -> bool:
        """Clear a self-lifting (daily-loss) halt at the day rollover; others stay.

        Returns:
            True when a halt was lifted.
        """
        with self.transaction() as c:
            cur = c.execute("UPDATE halt SET halted=0, until_next_day=0 WHERE until_next_day=1")
            return cur.rowcount > 0

    # ------------------------------------------------------------------ orders

    @staticmethod
    def _order_dict(row: sqlite3.Row) -> dict[str, Any]:
        out = dict(row)
        for key in ("qty", "filled_qty", "fee"):
            out[key] = text_dec(out.get(key))
        price = out.get("avg_fill_price")
        out["avg_fill_price"] = text_dec(price) if price not in (None, "") else None
        return out

    def open_orders(self, run_id: str | None = None) -> list[dict[str, Any]]:
        """Orders not in a terminal state (optionally for one run); money as ``Decimal``."""
        marks = ",".join("?" * len(OPEN_ORDER_STATUSES))
        # Only "?" placeholders are interpolated; the values are bound parameters.
        sql = f"SELECT * FROM orders WHERE status IN ({marks})"
        params: list[object] = list(OPEN_ORDER_STATUSES)
        if run_id:
            sql += " AND run_id=?"
            params.append(run_id)
        return [self._order_dict(r) for r in self._rows(sql + " ORDER BY bar_ts", params)]

    def order(self, client_order_id: str) -> dict[str, Any] | None:
        """One stored order by canonical client id; money as ``Decimal``."""
        row = self._row("SELECT * FROM orders WHERE client_order_id=?", (client_order_id,))
        return self._order_dict(row) if row is not None else None

    def orders(self, run_id: str | None = None) -> list[dict[str, Any]]:
        """Every stored order (optionally of one run), oldest bar first."""
        if run_id:
            rows = self._rows(
                "SELECT * FROM orders WHERE run_id=? ORDER BY bar_ts, client_order_id", (run_id,)
            )
        else:
            rows = self._rows("SELECT * FROM orders ORDER BY bar_ts, client_order_id")
        return [self._order_dict(r) for r in rows]

    def update_order(
        self, client_order_id: str, status: str, order_id: str | None, updated_at: datetime
    ) -> None:
        """Update an order's status."""
        with self.transaction() as c:
            c.execute(
                "UPDATE orders SET status=?, order_id=COALESCE(?, order_id), updated_at=? "
                "WHERE client_order_id=?",
                (status, order_id, ensure_utc(updated_at).isoformat(), client_order_id),
            )

    # ------------------------------------------------------------------ reads for Telegram and CLI

    def _latest_run(self) -> str | None:
        row = self._row("SELECT run_id FROM runs ORDER BY last_seen_at DESC LIMIT 1")
        return str(row["run_id"]) if row else None

    def status(self) -> dict[str, Any]:
        """Run id, strategy, last cycle, halt."""
        run_id = self._latest_run()
        out: dict[str, Any] = {"run_id": run_id, "halt": self.get_halt()}
        if run_id:
            r = self._row("SELECT * FROM runs WHERE run_id=?", (run_id,))
            if r is not None:
                out.update(
                    {
                        "strategy": r["strategy"],
                        "market": r["market"],
                        "started_at": r["started_at"],
                    }
                )
            c = self.last_cycle(run_id)
            if c:
                out.update(
                    {
                        "last_cycle_ts": c["cycle_ts"],
                        "last_bar_ts": c["bar_ts"],
                        "last_status": c["status"],
                    }
                )
        return out

    def _equity_rows(self, run_id: str) -> list[tuple[str, Decimal, Decimal]]:
        rows = self._rows(
            "SELECT bar_ts, equity, cash FROM equity WHERE run_id=? ORDER BY bar_ts", (run_id,)
        )
        return [(str(r["bar_ts"]), text_dec(r["equity"]), text_dec(r["cash"])) for r in rows]

    def equity_summary(self) -> dict[str, Any]:
        """Equity, cash, day and week PnL, drawdown from peak (floats, for display)."""
        run_id = self._latest_run()
        if not run_id:
            return {}
        rows = self._equity_rows(run_id)
        if not rows:
            return {}
        last_ts, last_eq, last_cash = rows[-1]
        last_dt = datetime.fromisoformat(last_ts)
        peak = max(eq for _, eq, _ in rows)

        def at(delta: timedelta) -> Decimal:
            cutoff = (last_dt - delta).isoformat()
            prior = [eq for ts, eq, _ in rows if ts <= cutoff]
            return prior[-1] if prior else rows[0][1]

        return {
            "equity": to_float(last_eq),
            "cash": to_float(last_cash),
            "day_pnl": to_float(last_eq - at(timedelta(days=1))),
            "week_pnl": to_float(last_eq - at(timedelta(days=7))),
            "drawdown": to_float(last_eq / peak - 1) if peak > 0 else 0.0,
            "peak": to_float(peak),
            "as_of": last_ts,
        }

    def positions(self) -> list[dict[str, Any]]:
        """Latest snapshot of the latest run (floats, for display)."""
        snap = self.last_snapshot()
        if snap is None:
            return []
        return [
            {
                "symbol": s,
                "qty": to_float(q),
                "avg_cost": to_float(snap.avg_costs.get(s, Decimal(0))),
                "market_value": to_float(snap.market_values.get(s, Decimal(0))),
            }
            for s, q in sorted(snap.positions.items())
        ]

    @staticmethod
    def _fill_dict(r: sqlite3.Row) -> dict[str, Any]:
        return {
            "symbol": r["symbol"],
            "side": r["side"],
            "qty": _f(r["qty"]),
            "price": _f(r["price"]),
            "fee": _f(r["fee"]),
            "ts": r["ts"],
            "reason": r["reason"],
        }

    def recent_trades(self, n: int = 10) -> list[dict[str, Any]]:
        """Last ``n`` fills, newest first (floats, for display)."""
        rows = self._rows(
            "SELECT symbol, side, qty, price, fee, ts, reason FROM fills ORDER BY id DESC LIMIT ?",
            (n,),
        )
        return [self._fill_dict(r) for r in rows]

    def trades_since(self, since: datetime) -> list[dict[str, Any]]:
        """Fills with ``ts >= since``, oldest first (floats, for display)."""
        rows = self._rows(
            "SELECT symbol, side, qty, price, fee, ts, reason FROM fills WHERE ts >= ? ORDER BY id",
            (ensure_utc(since).isoformat(),),
        )
        return [self._fill_dict(r) for r in rows]

    def fills(self, run_id: str) -> list[dict[str, Any]]:
        """Every fill of a run, oldest first, money as ``Decimal``."""
        rows = self._rows("SELECT * FROM fills WHERE run_id=? ORDER BY id", (run_id,))
        out = []
        for r in rows:
            d = dict(r)
            for key in ("qty", "price", "fee"):
                d[key] = text_dec(d[key])
            out.append(d)
        return out

    def last_signals(self) -> dict[str, float]:
        """Target weights from the last cycle."""
        run_id = self._latest_run()
        if not run_id:
            return {}
        c = self.last_cycle(run_id)
        if not c:
            return {}
        rows = self._rows(
            "SELECT symbol, weight FROM signals WHERE run_id=? AND bar_ts=?", (run_id, c["bar_ts"])
        )
        return {str(r["symbol"]): float(r["weight"]) for r in rows}

    def recent_events(
        self, n: int = 20, types: tuple[str, ...] | None = None, *, run_id: str | None = None
    ) -> list[dict[str, Any]]:
        """Last ``n`` events, newest first, optionally filtered by type and run."""
        sql = "SELECT * FROM events"
        where: list[str] = []
        params: list[object] = []
        if types:
            where.append(f"type IN ({','.join('?' * len(types))})")
            params.extend(types)
        if run_id:
            where.append("run_id=?")
            params.append(run_id)
        if where:
            sql += " WHERE " + " AND ".join(where)
        rows = self._rows(sql + " ORDER BY id DESC LIMIT ?", [*params, n])
        return [dict(r) for r in rows]

    def events(self, run_id: str, types: tuple[str, ...] | None = None) -> list[dict[str, Any]]:
        """Every event of a run, oldest first, with the payload decoded."""
        rows = self.recent_events(1_000_000, types, run_id=run_id)
        out = []
        for r in reversed(rows):
            payload = json.loads(r.get("payload_json") or "{}")
            out.append({**payload, "id": r["id"], "type": r["type"], "bar_ts": r["bar_ts"]})
        return out

    def record_report(self, run_id: str, ts: datetime, path: Path) -> None:
        """Remember a generated report path."""
        with self.transaction() as c:
            c.execute(
                "INSERT INTO reports(run_id, ts, path) VALUES(?,?,?)",
                (run_id, ensure_utc(ts).isoformat(), str(path)),
            )

    def latest_report(self) -> Path | None:
        """Most recent report path."""
        row = self._row("SELECT path FROM reports ORDER BY id DESC LIMIT 1")
        return Path(row["path"]) if row else None

    def equity_frame(self, run_id: str | None = None) -> list[tuple[str, float, float]]:
        """``(bar_ts, equity, cash)`` rows for the run (floats, for the report)."""
        rid = run_id or self._latest_run()
        if not rid:
            return []
        return [(ts, to_float(eq), to_float(cash)) for ts, eq, cash in self._equity_rows(rid)]

    # ------------------------------------------------------------------ llm usage

    def add_llm_usage(
        self,
        ts: datetime,
        provider: str,
        model: str,
        input_tokens: int,
        output_tokens: int,
        purpose: str,
    ) -> None:
        """Record one model call."""
        with self.transaction() as c:
            c.execute(
                "INSERT INTO llm_usage(ts, provider, model, input_tokens, output_tokens, purpose) "
                "VALUES(?,?,?,?,?,?)",
                (ensure_utc(ts).isoformat(), provider, model, input_tokens, output_tokens, purpose),
            )

    def llm_tokens_since(self, since: datetime) -> int:
        """Total tokens used since ``since``."""
        row = self._row(
            "SELECT COALESCE(SUM(input_tokens + output_tokens), 0) AS n FROM llm_usage "
            "WHERE ts >= ?",
            (ensure_utc(since).isoformat(),),
        )
        return int(row["n"]) if row is not None else 0

    def llm_usage_by_model_since(self, since: datetime) -> dict[str, tuple[int, int]]:
        """Tokens per model since ``since``: ``model -> (input_tokens, output_tokens)``.

        Read-only (03e request); ``kestrel doctor`` estimates spend per model from it.
        """
        rows = self._rows(
            "SELECT model, COALESCE(SUM(input_tokens), 0) AS i, "
            "COALESCE(SUM(output_tokens), 0) AS o FROM llm_usage WHERE ts >= ? "
            "GROUP BY model ORDER BY model",
            (ensure_utc(since).isoformat(),),
        )
        return {str(r["model"]): (int(r["i"]), int(r["o"])) for r in rows}


def _str_ts(value: object) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return ensure_utc(value).isoformat()
    return str(value)
