"""``kestrel.live.state``: the SQLite state store (spec 13, plan 03b item 1, D06, D22, I8)."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from kestrel.errors import ConfigError
from kestrel.live.state import (
    MIGRATIONS,
    SCHEMA_VERSION,
    CycleRecord,
    StateStore,
    dec_text,
    normalise_reason,
    text_dec,
)
from tests.unit.live.live_rig import raw

T0 = datetime(2024, 3, 4, tzinfo=UTC)
H = timedelta(hours=1)
MONEY_COLUMNS = {
    "orders": ("qty", "filled_qty", "avg_fill_price", "fee"),
    "fills": ("qty", "price", "fee"),
    "positions_snapshot": ("qty", "avg_cost", "market_value"),
    "equity": ("equity", "cash"),
}


@pytest.fixture
def store(tmp_path: Path) -> Any:
    s = StateStore.open(tmp_path / "state" / "kestrel.db")
    s.start_run("r", "sma_cross", "crypto", {"a": 1}, T0)
    yield s
    s.close()


def record(bar: datetime, **kw: Any) -> CycleRecord:
    base: dict[str, Any] = {
        "run_id": "r",
        "bar_ts": bar,
        "cycle_ts": bar + H,
        "status": "ok",
        "positions": [{"symbol": "A", "qty": Decimal("1.5"), "avg_cost": 2, "market_value": 3}],
        "equity": Decimal(100),
        "cash": Decimal(97),
    }
    base.update(kw)
    return CycleRecord(**base)


def found(row: dict[str, Any] | None) -> dict[str, Any]:
    assert row is not None
    return row


def counts(db: Path) -> dict[str, int]:
    tables = ("cycles", "orders", "fills", "equity", "positions_snapshot", "events", "signals")
    return {t: raw(db, f"SELECT COUNT(*) FROM {t}")[0][0] for t in tables}


# --------------------------------------------------------------------------- open modes (D06)


@pytest.mark.parametrize("opener", ["open_readonly", "open_existing"])
def test_d06_read_modes_never_create_a_database(tmp_path: Path, opener: str) -> None:
    missing = tmp_path / "nested" / "state" / "kestrel.db"
    with pytest.raises(ConfigError, match="nothing was created"):
        getattr(StateStore, opener)(missing)
    assert not missing.exists()
    assert not missing.parent.exists()
    assert not (tmp_path / "nested").exists()


def test_open_creates_the_file_and_its_folders_at_the_current_schema(tmp_path: Path) -> None:
    db = tmp_path / "a" / "b" / "kestrel.db"
    with StateStore.open(db) as s:
        assert db.is_file()
        assert s.schema_version == SCHEMA_VERSION == MIGRATIONS[-1].version
        assert s.lock_path == tmp_path / "a" / "b" / "kestrel.lock"
    tables = {r[0] for r in raw(db, "SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"meta", "runs", "cycles", "orders", "fills", "positions_snapshot", "equity"} <= tables
    assert {"events", "halt", "signals", "llm_usage", "reports"} <= tables
    assert raw(db, "PRAGMA journal_mode")[0][0] == "wal"


def test_plain_constructor_still_creates(tmp_path: Path) -> None:
    with StateStore(tmp_path / "s.db") as s:
        assert s.mode == "create" and not s.readonly
    assert (tmp_path / "s.db").is_file()


def test_readonly_store_reads_and_refuses_every_write(tmp_path: Path) -> None:
    db = tmp_path / "kestrel.db"
    with StateStore.open(db) as s:
        s.set_halt(True, "owner stop", T0)
    ro = StateStore.open_readonly(db)
    try:
        assert ro.readonly
        assert ro.get_halt()["reason"] == "owner stop"
        assert ro.status()["halt"]["halted"] is True
        writes: list[Callable[[], object]] = [
            lambda: ro.set_halt(False, "", None),
            lambda: ro.try_halt("x", T0),
            lambda: ro.resume("owner stop"),
            lambda: ro.start_run("r", "s", "crypto", {}, T0),
            lambda: ro.persist(record(T0)),
            lambda: ro.add_event("r", None, T0, "x", {}),
            lambda: ro.record_report("r", T0, tmp_path / "x.html"),
        ]
        for write in writes:
            with pytest.raises(ConfigError, match="read-only"):
                write()
        with pytest.raises(sqlite3.OperationalError):
            ro._conn.execute("INSERT INTO meta VALUES('x','y')")
    finally:
        ro.close()
    assert raw(db, "SELECT halted FROM halt")[0][0] == 1


def test_readonly_refuses_a_file_that_is_not_a_kestrel_database(tmp_path: Path) -> None:
    other = tmp_path / "other.db"
    conn = sqlite3.connect(other)
    conn.execute("CREATE TABLE notes (x TEXT)")
    conn.commit()
    conn.close()
    with pytest.raises(ConfigError, match="not a kestrel state database"):
        StateStore.open_readonly(other)


def test_memory_store_works_without_a_file(tmp_path: Path) -> None:
    with StateStore(":memory:") as s:
        s.start_run("r", "s", "crypto", {}, T0)
        s.persist(record(T0))
        assert s.last_snapshot("r") is not None
        assert s.lock_path == Path(":memory:").with_suffix(".lock")
    assert list(tmp_path.iterdir()) == []


# --------------------------------------------------------------------------- migrations (I8)


def legacy_file(path: Path) -> Path:
    """A database in the pre-versioning skeleton's schema (REAL money, no ``meta``)."""
    conn = sqlite3.connect(path)
    for statement in MIGRATIONS[0].statements:
        conn.execute(statement)
    b = "2024-01-01T00:00:00+00:00"
    conn.execute("INSERT INTO runs VALUES('r','s','crypto','{}','t','t')")
    conn.execute("INSERT INTO cycles VALUES('r',?,'t','ok','{}','{}')", (b,))
    conn.execute("INSERT INTO equity VALUES('r',?,1000.5,250.25)", (b,))
    conn.execute("INSERT INTO positions_snapshot VALUES('r',?,'A',0.5,1500,750.25)", (b,))
    conn.execute(
        "INSERT INTO orders VALUES('kst-s-A-20240101T000000-0','r',?,'o1','A','buy',0.5,"
        "'filled','t','t')",
        (b,),
    )
    conn.execute(
        "INSERT INTO fills(run_id,bar_ts,client_order_id,symbol,side,qty,price,fee,ts,reason) "
        "VALUES('r',?,'kst-s-A-20240101T000000-0','A','buy',0.5,1500,0.75,'t','signal')",
        (b,),
    )
    conn.execute("INSERT INTO halt VALUES('k',1,'old halt','2024-01-01T00:00:00+00:00')")
    conn.commit()
    conn.close()
    return path


def test_legacy_file_is_migrated_in_place_with_values_kept_and_money_as_text(
    tmp_path: Path,
) -> None:
    db = legacy_file(tmp_path / "legacy.db")
    with pytest.raises(ConfigError, match="upgrade"):
        StateStore.open_readonly(db)
    with StateStore.open(db) as s:
        assert s.schema_version == SCHEMA_VERSION
        snap = s.last_snapshot("r")
        assert snap is not None
        assert snap.positions == {"A": Decimal("0.5")}
        assert snap.equity == Decimal("1000.5") and snap.cash == Decimal("250.25")
        assert snap.market_values == {"A": Decimal("750.25")}
        assert s.fills("r")[0]["fee"] == Decimal("0.75")
        assert found(s.order("kst-s-A-20240101T000000-0"))["qty"] == Decimal("0.5")
        halt = s.get_halt()
        assert halt["halted"] and halt["reason"] == "old halt" and halt["kind"] is None
    for table, cols in MONEY_COLUMNS.items():
        types = {r[1]: r[2] for r in raw(db, f"PRAGMA table_info({table})")}
        assert all(types[c] == "TEXT" for c in cols), (table, types)
    # The second open finds nothing to migrate; read-only now works.
    with StateStore.open_readonly(db) as ro:
        assert ro.schema_version == SCHEMA_VERSION


def test_newer_schema_is_refused_by_every_mode(tmp_path: Path) -> None:
    db = tmp_path / "newer.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    conn.execute("INSERT INTO meta VALUES('schema_version', ?)", (str(SCHEMA_VERSION + 1),))
    conn.commit()
    conn.close()
    for opener in (StateStore.open, StateStore.open_existing, StateStore.open_readonly):
        with pytest.raises(ConfigError, match="newer"):
            opener(db)


def test_meta_without_a_version_row_counts_as_version_zero(tmp_path: Path) -> None:
    db = tmp_path / "s.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    conn.commit()
    conn.close()
    with StateStore.open(db) as s:
        assert s.schema_version == SCHEMA_VERSION


# --------------------------------------------------------------------------- money (D22)


def test_d22_money_round_trips_as_decimal_text(store: StateStore) -> None:
    tricky = Decimal("123456789.123456789123")
    store.persist(
        record(
            T0,
            positions=[
                {"symbol": "A", "qty": Decimal("0.1"), "avg_cost": tricky, "market_value": 0.3}
            ],
            equity=tricky,
            cash=Decimal("1E-7"),
            orders=[
                {
                    "client_order_id": "c1",
                    "order_id": "o1",
                    "symbol": "A",
                    "side": "buy",
                    "qty": Decimal("0.1"),
                    "filled_qty": Decimal("0.1"),
                    "avg_fill_price": tricky,
                    "fee": 0.1,
                    "status": "filled",
                }
            ],
            fills=[
                {
                    "client_order_id": "c1",
                    "symbol": "A",
                    "side": "buy",
                    "qty": Decimal("0.1"),
                    "price": tricky,
                    "fee": Decimal("0.000123"),
                }
            ],
        )
    )
    snap = store.last_snapshot("r")
    assert snap is not None
    assert snap.equity == tricky and isinstance(snap.equity, Decimal)
    assert snap.cash == Decimal("0.0000001")
    assert snap.positions == {"A": Decimal("0.1")}
    assert snap.avg_costs == {"A": tricky}
    assert snap.market_values == {"A": Decimal("0.3")}  # a float crosses through its repr
    order = store.order("c1")
    assert order is not None
    assert (order["qty"], order["avg_fill_price"], order["fee"]) == (
        Decimal("0.1"),
        tricky,
        Decimal("0.1"),
    )
    fill = store.fills("r")[0]
    assert (fill["qty"], fill["price"], fill["fee"]) == (
        Decimal("0.1"),
        tricky,
        Decimal("0.000123"),
    )
    for table, cols in MONEY_COLUMNS.items():
        for col in cols:
            kinds = {r[0] for r in raw(store.path, f"SELECT typeof({col}) FROM {table}")}
            assert kinds <= {"text", "null"}, (table, col, kinds)
    stored = raw(store.path, "SELECT cash, equity FROM equity")[0]
    assert stored == ("0.0000001", "123456789.123456789123")  # no exponent, no float noise


def test_dec_text_and_text_dec() -> None:
    assert dec_text(None) is None
    assert dec_text(0.1) == "0.1"
    assert dec_text(Decimal("1E+3")) == "1000"
    assert dec_text(5) == "5"
    assert text_dec(None) == Decimal(0)
    assert text_dec("") == Decimal(0)
    assert text_dec("2.50") == Decimal("2.50")
    assert text_dec(1500.25) == Decimal("1500.25")  # a legacy REAL
    with pytest.raises(ConfigError, match="not a stored number"):
        text_dec(b"1")


def test_display_reads_are_floats(store: StateStore) -> None:
    store.persist(
        record(
            T0,
            fills=[{"symbol": "A", "side": "buy", "qty": "0.5", "price": "10", "ts": T0}],
            signals={"A": 0.25},
        )
    )
    assert store.positions() == [{"symbol": "A", "qty": 1.5, "avg_cost": 2.0, "market_value": 3.0}]
    trade = store.recent_trades(5)[0]
    assert trade == {
        "symbol": "A",
        "side": "buy",
        "qty": 0.5,
        "price": 10.0,
        "fee": 0.0,
        "ts": T0.isoformat(),
        "reason": "signal",
    }
    assert store.trades_since(T0) == [trade]
    assert store.trades_since(T0 + timedelta(seconds=1)) == []
    assert store.equity_frame("r") == [(T0.isoformat(), 100.0, 97.0)]
    assert store.equity_frame() == store.equity_frame("r")
    assert store.last_signals() == {"A": 0.25}


# ------------------------------------------------------------------- one transaction per cycle


def test_a_cycle_failing_inside_its_transaction_leaves_the_previous_cycle_intact(
    store: StateStore,
) -> None:
    store.persist(
        record(
            T0,
            orders=[
                {
                    "client_order_id": "c1",
                    "symbol": "A",
                    "side": "buy",
                    "qty": 1,
                    "status": "filled",
                }
            ],
            events=[{"type": "x", "ts": T0.isoformat()}],
            signals={"A": 0.5},
        )
    )
    before = counts(store.path)
    bad = record(
        T0 + H,
        positions=[{"symbol": "A", "qty": 2, "avg_cost": 2, "market_value": 4}],
        equity=Decimal(101),
        orders=[{"client_order_id": "c2", "symbol": "A", "side": "buy", "qty": 1, "status": "new"}],
        events=[{"type": "y", "ts": T0.isoformat()}],
        signals={"A": 0.75},
        fills=[{"symbol": "A", "side": "buy", "qty": 1}],  # no price: fails mid-transaction
    )
    with pytest.raises(KeyError):
        store.persist(bad)
    assert counts(store.path) == before
    snap = store.last_snapshot("r")
    assert snap is not None and snap.bar_ts == T0 and snap.equity == Decimal(100)


def test_before_commit_hook_runs_inside_the_transaction_and_a_failure_rolls_back(
    store: StateStore,
) -> None:
    seen: list[int] = []

    def hook() -> None:
        # Inside the transaction every row is already visible to this connection.
        seen.append(store._conn.execute("SELECT COUNT(*) FROM cycles").fetchone()[0])
        raise RuntimeError("crash before commit")

    with pytest.raises(RuntimeError):
        store.persist(record(T0), before_commit=hook)
    assert seen == [1]
    assert counts(store.path)["cycles"] == 0
    store.persist(record(T0), before_commit=lambda: None)
    assert counts(store.path)["cycles"] == 1


def test_a_cycle_without_a_broker_read_keeps_the_previous_snapshot(store: StateStore) -> None:
    store.persist(record(T0))
    store.persist(record(T0 + H, status="adapter_error", positions=None, equity=None, cash=None))
    snap = store.last_snapshot("r")
    assert snap is not None and snap.bar_ts == T0 and snap.equity == Decimal(100)
    assert raw(store.path, "SELECT bar_ts, snapshot FROM cycles ORDER BY bar_ts") == [
        (T0.isoformat(), 1),
        ((T0 + H).isoformat(), 0),
    ]
    assert raw(store.path, "SELECT COUNT(*) FROM equity")[0][0] == 1
    assert found(store.last_cycle("r"))["status"] == "adapter_error"
    assert store.last_bar_ts("r") == T0 + H


def test_persisting_a_bar_again_replaces_its_rows(store: StateStore) -> None:
    store.persist(record(T0, signals={"A": 0.5, "B": 0.5}))
    store.persist(
        record(
            T0,
            positions=[{"symbol": "B", "qty": 3, "avg_cost": 1, "market_value": 3}],
            signals={"B": 1.0},
            equity=Decimal(99),
        )
    )
    assert counts(store.path)["cycles"] == 1
    snap = store.last_snapshot("r")
    assert snap is not None and snap.positions == {"B": Decimal(3)}
    assert snap.price("B") == Decimal(1) and snap.price("A") is None
    assert store.last_signals() == {"B": 1.0}
    assert raw(store.path, "SELECT equity FROM equity") == [("99",)]


def test_persist_cycle_keyword_form(store: StateStore) -> None:
    store.persist_cycle(
        run_id="r",
        bar_ts=T0,
        cycle_ts=T0 + H,
        status="ok",
        summary={"n": 1},
        strategy_state={"held": {"A": 2}},
        positions=[],
        equity=10,
        cash=10,
        signals={},
        orders=[],
        fills=[],
        events=[],
        risk_state={"peak_equity": 10.0},
    )
    row = store.last_cycle("r")
    assert row is not None
    assert json.loads(row["strategy_state_json"]) == {"held": {"A": 2}}
    assert json.loads(row["risk_state_json"]) == {"peak_equity": 10.0}
    assert json.loads(row["summary_json"]) == {"n": 1}
    assert [c["bar_ts"] for c in store.cycles("r")] == [T0.isoformat()]


# --------------------------------------------------------------------------- runs


def test_start_run_inserts_then_touches_on_restart(store: StateStore) -> None:
    first = store.run_info("r")
    assert first is not None and first["provenance"] is None
    assert first["started_at"] == T0.isoformat() == first["last_seen_at"]
    later = T0 + timedelta(days=1)
    store.start_run(
        "r", "sma_cross", "crypto", {"a": 2}, later, provenance={"git": "x"}, config_fingerprint="f"
    )
    store.start_run("r", "sma_cross", "crypto", {"a": 3}, later + H)
    info = store.run_info("r")
    assert info is not None
    assert info["started_at"] == T0.isoformat()
    assert info["last_seen_at"] == (later + H).isoformat()
    assert json.loads(info["config_json"]) == {"a": 3}
    assert info["provenance"] == {"git": "x"} and info["config_fingerprint"] == "f"
    assert store.run_info("nope") is None
    assert store.last_cycle("nope") is None and store.last_bar_ts("nope") is None


# --------------------------------------------------------------------------- halt flag


def test_try_halt_is_an_atomic_check_and_set(store: StateStore) -> None:
    other = StateStore.open_existing(store.path, config_key="cli")
    try:
        assert store.try_halt("first", T0, kind="drawdown")
        assert not other.try_halt("second", T0 + H)
        flag = other.get_halt()
        assert flag == {
            "halted": True,
            "reason": "first",
            "since": T0.isoformat(),
            "kind": "drawdown",
            "until_next_day": False,
            "config_key": "default",
        }
        with pytest.raises(ConfigError, match="needs a reason"):
            store.try_halt("   ", T0)
    finally:
        other.close()


def test_resume_needs_the_reason_typed_back(store: StateStore) -> None:
    assert store.resume("anything")  # not halted: nothing to do
    store.try_halt("Owner Stop", T0)
    assert not store.resume("wrong")
    assert store.get_halt()["halted"]
    assert store.resume("  owner    STOP ")
    assert store.get_halt() == {
        "halted": False,
        "reason": "",
        "since": None,
        "kind": None,
        "until_next_day": False,
        "config_key": None,
    }
    assert normalise_reason("  A   b ") == "a b"


def test_lift_halt_clears_only_a_self_lifting_halt(store: StateStore) -> None:
    store.try_halt("manual", T0)
    assert not store.lift_halt()
    assert store.get_halt()["halted"]
    store.set_halt(False, "", None)
    store.try_halt("daily loss", T0, kind="daily_loss", until_next_day=True)
    assert store.lift_halt()
    assert not store.get_halt()["halted"]


def test_escalate_turns_a_daily_loss_halt_into_one_that_needs_a_resume(store: StateStore) -> None:
    assert not store.escalate_halt("drawdown", T0, kind="drawdown")
    store.try_halt("daily loss", T0, kind="daily_loss", until_next_day=True)
    assert store.escalate_halt("drawdown 15%", T0 + H, kind="drawdown")
    flag = store.get_halt()
    assert flag["reason"] == "drawdown 15%" and flag["kind"] == "drawdown"
    assert not flag["until_next_day"]
    assert not store.lift_halt()


def test_any_halted_row_counts_whichever_config_wrote_it(store: StateStore) -> None:
    cli = StateStore.open_existing(store.path, config_key="cli")
    try:
        cli.set_halt(True, "from the cli", T0, kind="manual")
        assert store.get_halt()["reason"] == "from the cli"
        assert store.get_halt()["config_key"] == "cli"
        store.set_halt(True, "newer", T0 + H, until_next_day=True)
        assert cli.get_halt()["reason"] == "newer"  # newest first
        store.set_halt(False, "", None)  # clears every row
        assert not cli.get_halt()["halted"]
    finally:
        cli.close()


# --------------------------------------------------------------------------- orders and events


def order(cid: str, status: str, **kw: Any) -> dict[str, Any]:
    return {
        "client_order_id": cid,
        "order_id": kw.pop("order_id", f"o-{cid}"),
        "symbol": "A",
        "side": "buy",
        "qty": Decimal(2),
        "status": status,
        **kw,
    }


def test_open_orders_orders_and_update(store: StateStore) -> None:
    store.start_run("r2", "x", "crypto", {}, T0)
    store.record_execution(
        "r",
        orders=[
            order("c-new", "new", bar_ts=(T0 + H).isoformat()),
            order("c-open", "open", bar_ts=T0.isoformat()),
            order("c-part", "partially_filled", filled_qty=Decimal(1), avg_fill_price="5"),
            order("c-done", "filled"),
        ],
        bar_ts=T0,
    )
    store.record_execution("r2", orders=[order("c-other", "open")])
    assert [o["client_order_id"] for o in store.open_orders("r")] == ["c-open", "c-part", "c-new"]
    assert {o["client_order_id"] for o in store.open_orders()} == {
        "c-new",
        "c-open",
        "c-part",
        "c-other",
    }
    part = store.order("c-part")
    assert part is not None
    assert part["filled_qty"] == Decimal(1) and part["avg_fill_price"] == Decimal(5)
    assert found(store.order("c-new"))["avg_fill_price"] is None
    assert store.order("missing") is None
    assert len(store.orders("r")) == 4 and len(store.orders()) == 5
    store.update_order("c-open", "cancelled", None, T0 + H)
    cancelled = store.order("c-open")
    assert cancelled is not None
    assert cancelled["status"] == "cancelled" and cancelled["order_id"] == "o-c-open"
    assert cancelled["updated_at"] == (T0 + H).isoformat()
    # An upsert without an order id keeps the known one; fill state and status move on.
    store.record_execution(
        "r", orders=[order("c-new", "filled", order_id=None, filled_qty=Decimal(2), fee="0.01")]
    )
    row = store.order("c-new")
    assert row is not None
    assert row["order_id"] == "o-c-new" and row["status"] == "filled"
    assert row["filled_qty"] == Decimal(2) and row["fee"] == Decimal("0.01")
    assert row["bar_ts"] == (T0 + H).isoformat()  # the first write's bar stays


def test_events_and_reports(store: StateStore) -> None:
    store.persist(record(T0, events=[{"type": "stale_data", "ts": T0.isoformat(), "n": 1}]))
    store.add_event("r", None, T0 + H, "missed_bars", {"n": 3})
    store.add_event("other", T0, T0 + H, "missed_bars", {"n": 9})
    events = store.events("r")
    assert [(e["type"], e["bar_ts"]) for e in events] == [
        ("stale_data", T0.isoformat()),
        ("missed_bars", None),
    ]
    assert events[1]["n"] == 3 and events[1]["ts"] == (T0 + H).isoformat()
    assert [e["type"] for e in store.events("r", ("missed_bars",))] == ["missed_bars"]
    newest = store.recent_events(1)
    assert len(newest) == 1 and json.loads(newest[0]["payload_json"])["n"] == 9
    assert len(store.recent_events(10, ("missed_bars",))) == 2
    assert len(store.recent_events(10, ("missed_bars",), run_id="r")) == 1
    assert store.latest_report() is None
    store.record_report("r", T0, Path("a.html"))
    store.record_report("r", T0 + H, Path("b.html"))
    assert store.latest_report() == Path("b.html")


def test_status_and_equity_summary_worked_numbers(store: StateStore) -> None:
    assert store.equity_summary() == {}
    # 100 -> 120 (peak) -> 90 over 8 days of daily rows.
    values = [100, 110, 120, 115, 105, 100, 95, 92, 90]
    for i, v in enumerate(values):
        store.persist(record(T0 + timedelta(days=i), equity=Decimal(v), cash=Decimal(v) / 2))
    summary = store.equity_summary()
    assert summary == {
        "equity": 90.0,
        "cash": 45.0,
        "day_pnl": -2.0,  # vs 92 a day earlier
        "week_pnl": -20.0,  # vs 110 seven days earlier
        "drawdown": pytest.approx(90 / 120 - 1),
        "peak": 120.0,
        "as_of": (T0 + timedelta(days=8)).isoformat(),
    }
    status = store.status()
    assert status["run_id"] == "r" and status["strategy"] == "sma_cross"
    assert status["last_bar_ts"] == (T0 + timedelta(days=8)).isoformat()
    assert status["last_status"] == "ok" and status["halt"]["halted"] is False


def test_empty_store_reads(tmp_path: Path) -> None:
    with StateStore.open(tmp_path / "e.db") as s:
        assert s.status() == {"run_id": None, "halt": s.get_halt()}
        assert s.equity_summary() == {}
        assert s.positions() == []
        assert s.last_signals() == {}
        assert s.last_snapshot() is None
        assert s.equity_frame() == []
        s.start_run("r", "s", "crypto", {}, T0)
        assert s.last_signals() == {}
        assert s.equity_summary() == {}
        assert s.last_snapshot("r") is None
        assert s.status()["run_id"] == "r" and "last_bar_ts" not in s.status()


# --------------------------------------------------------------------------- export and usage


def test_export_writes_a_consistent_single_file_copy(store: StateStore, tmp_path: Path) -> None:
    store.persist(record(T0))
    writer = StateStore.open_existing(store.path)
    writer.start_run("r2", "s", "crypto", {}, T0)
    out = store.export(tmp_path / "backup" / "copy.db")
    writer.close()
    assert raw(out, "PRAGMA integrity_check")[0][0] == "ok"
    assert raw(out, "PRAGMA journal_mode")[0][0] == "delete"
    assert raw(out, "SELECT COUNT(*) FROM runs")[0][0] == 2
    with pytest.raises(ConfigError, match="exists"):
        store.export(out)
    store.persist(record(T0 + H))
    assert store.export(out, overwrite=True) == out
    assert raw(out, "SELECT COUNT(*) FROM cycles")[0][0] == 2
    with pytest.raises(ConfigError, match="onto itself"):
        store.export(store.path, overwrite=True)


def test_llm_usage(store: StateStore) -> None:
    store.add_llm_usage(T0, "anthropic", "m1", 100, 20, "narrative")
    store.add_llm_usage(T0 + timedelta(days=2), "anthropic", "m1", 10, 2, "narrative")
    store.add_llm_usage(T0 + timedelta(days=2), "openai", "m2", 5, 1, "narrative")
    assert store.llm_tokens_since(T0) == 138
    assert store.llm_tokens_since(T0 + timedelta(days=3)) == 0
    assert store.llm_usage_by_model_since(T0 + timedelta(days=1)) == {
        "m1": (10, 2),
        "m2": (5, 1),
    }
