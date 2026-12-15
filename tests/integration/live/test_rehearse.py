"""``LiveRunner.rehearse`` (I5, ``kestrel run --rehearse``): the paper loop on ``SimClock`` and
``MockAdapter`` only, whatever adapter the config names (plan 03b hard rule)."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pandas as pd
import pytest

import kestrel.execution.alpaca_adapter as alpaca_mod
import kestrel.execution.ccxt_adapter as ccxt_mod
import kestrel.execution.factory as factory_mod
import kestrel.notify.telegram as telegram_mod
from kestrel.config import load_run_config, template_dir
from kestrel.data.calendar import expected_bars
from kestrel.live.runner import LiveRunner, summary_line
from kestrel.live.state import StateStore
from tests.helpers import scenario_path, synthetic_ohlcv
from tests.unit.live.live_rig import (
    START,
    RecordingNotifier,
    live_config,
    live_frames,
    store_vs_broker,
)

KEYS = {
    "run_id",
    "strategy",
    "timeframe",
    "start",
    "end",
    "cycles",
    "statuses",
    "orders",
    "fills",
    "halts",
    "drift_events",
    "parity_drifts",
    "missed_bars",
    "final_equity",
    "positions",
    "positions_match",
    "orders_match",
    "problems",
}


@pytest.fixture
def no_real_adapter(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Every real adapter, the adapter factory and the Telegram transport refuse to be built."""
    touched: list[str] = []

    def refuse(what: str) -> Callable[..., Any]:
        def boom(*_a: Any, **_k: Any) -> Any:
            touched.append(what)
            raise AssertionError(f"the rehearsal reached {what}")

        return boom

    monkeypatch.setattr(ccxt_mod.CcxtAdapter, "__init__", refuse("CcxtAdapter"))
    monkeypatch.setattr(alpaca_mod.AlpacaAdapter, "__init__", refuse("AlpacaAdapter"))
    monkeypatch.setattr(factory_mod, "build_adapter", refuse("build_adapter"))
    monkeypatch.setattr(telegram_mod.PtbTransport, "__init__", refuse("PtbTransport"))
    return touched


def test_a_paper_config_rehearses_on_the_mock_only(
    tmp_path: Path, no_real_adapter: list[str]
) -> None:
    cfg = load_run_config(template_dir() / "paper_crypto.yaml")
    assert cfg.adapter.kind == "ccxt" and cfg.data.source == "ccxt"  # names a real testnet
    cfg.timeframe = "4h"  # type: ignore[assignment]  # validated on assignment
    workdir = tmp_path / "rehearsal"
    summary = LiveRunner.rehearse(
        cfg,
        start=START,
        duration=timedelta(days=2),
        frames=live_frames("4h", history=420),
        scenario=scenario_path("partial_fill"),
        notifier=RecordingNotifier(),
        workdir=workdir,
    )
    assert no_real_adapter == []
    assert set(summary) == KEYS
    assert summary["cycles"] == 12 and summary["statuses"] == {"ok": 12}
    assert summary["positions_match"] and summary["orders_match"] and summary["problems"] == []
    assert summary["orders"] > 0 and summary["parity_drifts"] == 0
    assert summary["start"] == START.isoformat()
    assert summary["end"] == (START + timedelta(days=2)).isoformat()
    assert summary_line(summary).endswith("broker, runner and store match")
    # The state lives in the work folder; the partial fills were recorded as the broker had them.
    with StateStore.open_readonly(workdir / "state" / "kestrel.db") as store:
        rows = store.orders(summary["run_id"])
        assert len(rows) == summary["orders"]
        assert {r["status"] for r in rows} == {"cancelled"}
        assert all(r["filled_qty"] * 2 == r["qty"] for r in rows)
    assert (workdir / "state" / "heartbeat.json").is_file()


def test_a_rehearsal_without_a_work_folder_leaves_nothing_behind(
    tmp_path: Path, no_real_adapter: list[str]
) -> None:
    cfg = live_config(tmp_path, timeframe="4h")
    summary = LiveRunner.rehearse(
        cfg,
        start=START,
        duration=timedelta(days=1),
        frames=live_frames("4h", history=420),
        prefill_cache=False,  # every cycle fetches its tail from the in-memory source
        parity=False,
    )
    assert summary["cycles"] == 6 and summary["positions_match"] and summary["orders_match"]
    assert list(Path.cwd().iterdir()) == []  # store, cache, heartbeat: all in a temporary folder
    assert not (tmp_path / "state").exists()
    assert no_real_adapter == []


def test_the_rehearsal_store_matches_the_broker_order_by_order(tmp_path: Path) -> None:
    """The summary's own check, repeated independently on the kept store."""
    seen: dict[str, Any] = {}
    real_summary = LiveRunner.rehearsal_summary

    def keep(self: LiveRunner, start: Any, end: Any) -> dict[str, Any]:
        seen["problems"] = store_vs_broker(self.store, self.run_id, self.adapter)  # type: ignore[arg-type]
        return real_summary(self, start, end)

    cfg = live_config(tmp_path, timeframe="4h")
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(LiveRunner, "rehearsal_summary", keep)
        summary = LiveRunner.rehearse(
            cfg, start=START, duration=timedelta(days=2), frames=live_frames("4h", history=420)
        )
    assert summary["orders"] > 0
    assert seen["problems"] == []


def test_daily_equities_follow_the_nyse_calendar(
    tmp_path: Path, no_real_adapter: list[str]
) -> None:
    start = datetime(2025, 6, 30, tzinfo=UTC)  # a Monday; 3 July closes early, 4 July is shut
    sessions = expected_bars(
        "equities", "1d", start - timedelta(days=900), start + timedelta(days=20)
    )
    assert sessions is not None
    frames = {}
    for i, sym in enumerate(("AAA", "BBB", "CCC", "DDD")):
        frame = synthetic_ohlcv(
            11 + i, n=len(sessions), timeframe="1d", market="equities", symbol=sym
        )
        frame.index = pd.DatetimeIndex(sessions, name="ts")
        frames[sym] = frame
    cfg = live_config(tmp_path, timeframe="1d", market="equities")
    workdir = tmp_path / "eq"
    summary = LiveRunner.rehearse(
        cfg, start=start, duration=timedelta(days=14), frames=frames, workdir=workdir
    )
    assert summary["cycles"] == 9 and summary["statuses"] == {"ok": 9}
    assert summary["positions_match"] and summary["orders_match"]
    with StateStore.open_readonly(workdir / "state" / "kestrel.db") as store:
        cycles = store.cycles(summary["run_id"])
    assert [c["cycle_ts"][:19] for c in cycles] == [
        "2025-06-30T20:00:05",
        "2025-07-01T20:00:05",
        "2025-07-02T20:00:05",
        "2025-07-03T17:00:05",  # the early close
        "2025-07-07T20:00:05",  # the holiday and the weekend: no cycle
        "2025-07-08T20:00:05",
        "2025-07-09T20:00:05",
        "2025-07-10T20:00:05",
        "2025-07-11T20:00:05",
    ]
    assert [c["bar_ts"][:10] for c in cycles] == [c["cycle_ts"][:10] for c in cycles]
