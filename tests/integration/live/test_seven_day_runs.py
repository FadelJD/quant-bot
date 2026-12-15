"""A full simulated week of the paper loop per reference strategy (spec 13 and 17, plan 03b I5).

Spec 17: "Paper loop against MockAdapter for 7 simulated days per reference strategy"; the run
must end with zero unhandled exceptions and every local order matching the mock broker's record.
Each run goes through ``LiveRunner.serve`` (what ``kestrel run`` calls) on ``SimClock`` with 4-hour
bars, so a week is 42 cycles and the three strategies together stay well inside the integration
budget. The strategies' parameters are set so each one trades during the week.
"""

from __future__ import annotations

from collections import Counter
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from kestrel.live.heartbeat import read_heartbeat
from tests.unit.live.live_rig import RUN_ID, START, Rig, live_frames, store_vs_broker

BAR = timedelta(hours=4)
WEEK = timedelta(days=7)
STRATEGIES: dict[str, dict[str, Any]] = {
    "sma_cross": {},
    "boll_revert": {"k": 1.0, "rsi_entry": 45.0, "disable_in_high_vol": False},
    "xs_rank": {
        "horizon": 5,
        "retrain_every": 10,
        "rebalance_every": 2,
        "n_estimators": 30,
        "min_train_bars": 100,
        "top_k": 2,
    },
}


def stub_renderer(rendered: list[Path]) -> Any:
    def render(store: Any, run_id: str, out_path: Path, display_tz: str) -> Path:
        out_path.write_text(f"<html>{run_id}</html>", encoding="utf-8")
        rendered.append(out_path)
        return out_path

    return render


@pytest.mark.parametrize("strategy", sorted(STRATEGIES))
def test_a_simulated_week_ends_clean_and_matches_the_broker(tmp_path: Path, strategy: str) -> None:
    rendered: list[Path] = []
    rig = Rig(
        tmp_path,
        strategy=strategy,
        timeframe="4h",
        params=STRATEGIES[strategy],
        frames=live_frames("4h", history=420),
        report_renderer=stub_renderer(rendered),
    )
    try:
        n = rig.runner.serve(until=START + WEEK)

        # Every bar of the week got exactly one cycle, each on the bar that had just closed.
        assert n == rig.runner.cycles_run == 42
        rows = rig.raw("SELECT bar_ts, cycle_ts, status FROM cycles ORDER BY bar_ts")
        bars = [START - BAR + k * BAR for k in range(42)]
        assert [r[0] for r in rows] == [b.isoformat() for b in bars]
        due = [(b + BAR + timedelta(seconds=5)).isoformat() for b in bars]
        assert [r[1] for r in rows] == due

        # Zero unhandled exceptions, and nothing went wrong that the loop had to absorb.
        assert Counter(r[2] for r in rows) == {"ok": 42}
        assert rig.notifier.titled("kestrel cycle crashed") == []
        for bad in ("adapter_error", "data_error", "order_failed", "reconcile_drift"):
            assert bad not in rig.event_types(), bad

        # It traded, and every local order matches the mock broker's record (both directions).
        assert len(rig.mock._orders) >= 3
        assert store_vs_broker(rig.runner.store, RUN_ID, rig.mock) == []
        assert rig.problems() == []
        snap = rig.runner.store.last_snapshot(RUN_ID)
        assert snap is not None and snap.cash == rig.mock.cash
        assert snap.positions == rig.broker() == rig.runner.book
        fills = rig.runner.store.fills(RUN_ID)
        assert sum(f["fee"] for f in fills) == sum(o.fee for o in rig.mock._orders.values())
        assert all(isinstance(f["qty"], Decimal) for f in fills)

        # The backtest path agreed with the live path on every bar (I4).
        assert rig.runner.parity is not None and rig.runner.parity.checks >= 30
        assert rig.runner.parity.drifts == 0 and "parity_drift" not in rig.event_types()

        # The reports and the heartbeat ran on the same simulated clock.
        assert len(rig.notifier.of("daily_report")) == 7
        assert len(rig.notifier.of("weekly_report")) == 1 and len(rendered) == 1
        beat = read_heartbeat(rig.cfg.live.heartbeat_file)
        assert beat is not None and beat["cycles"] == 42
        assert beat["last_bar_ts"] == bars[-1].isoformat() and beat["status"] == "ok"
        assert not rig.runner.store.lock_path.exists()
        assert rig.notifier.closed == 1
        if strategy == "xs_rank":
            boosters = sorted((Path("artifacts") / "models" / RUN_ID).glob("fold_*.txt"))
            assert len(boosters) >= 3  # retrained live, every 10 decision bars
    finally:
        rig.close()
