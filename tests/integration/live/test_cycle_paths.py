"""The cycle's other paths: error policy, stale data, drift, scripted broker behaviour.

Spec 13 (cycle steps 1, 3, 5) and spec 11 (stale-data rule): reconcile and trust the broker,
notify above 1% drift; skip a stale bar and notify after three skips; poll orders to a terminal
state, then cancel and log. Error policy (plan 03b item 4): an ``AdapterError`` counts toward
the streak, a ``DataError`` skips the bar, anything else is notified and re-raised.
"""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pandas as pd
import pytest

from kestrel.data.cache import Manifest, ParquetCache
from kestrel.data.service import DataService
from kestrel.execution.protocol import OrderRequest
from kestrel.execution.safety import client_order_id
from kestrel.live.feed import FrameSource
from kestrel.live.kill_switch import request_halt
from kestrel.strategies.base import BarContext
from tests.helpers import load_scenario
from tests.unit.live.live_rig import RUN_ID, START, SYMBOLS, Rig, live_frames, store_vs_broker

H = timedelta(hours=1)


def test_a_data_error_skips_the_bar_and_the_next_one_trades(tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    try:
        good = rig.runner.data
        rig.runner.data = DataService(
            FrameSource({}, "crypto"),
            ParquetCache(tmp_path / "empty", Manifest(tmp_path / "empty" / "m.json")),
            market="crypto",
            purpose="live",
        )
        summary = rig.cycle()[0]
        assert summary["status"] == "data_error"
        assert [e["symbols"] for e in rig.events("bars_unavailable")] == [list(SYMBOLS)]
        assert "no bars for any symbol" in rig.events("data_error")[0]["error"]
        assert rig.mock.calls.count("place_order") == 0
        row = rig.runner.store.last_cycle(RUN_ID)
        assert row is not None and row["status"] == "data_error"
        assert rig.runner.store.last_snapshot(RUN_ID) is not None  # it had read the broker
        rig.runner.data = good
        assert rig.cycle()[0]["status"] == "ok"
    finally:
        rig.close()


def test_a_data_error_after_adapter_errors_counts_toward_the_streak(tmp_path: Path) -> None:
    rig = Rig(tmp_path, scenario=load_scenario("default", timeout_symbols=["SYN4/USDT"]))
    try:
        rig.cycle()
        # A kestrel order the store never saw (sent just before a crash) that will not cancel...
        cid = client_order_id("sma_cross", "SYN4/USDT", START - 5 * H, 0)
        rig.mock.place_order(OrderRequest("SYN4/USDT", "buy", Decimal(1), cid))
        rig.mock.scenario.fail_calls = ["cancel_order"]
        # ...and a data layer with no bars at all.
        rig.runner._windows.clear()
        rig.runner.data = DataService(
            FrameSource({}, "crypto"),
            ParquetCache(tmp_path / "empty", Manifest(tmp_path / "empty" / "m.json")),
            market="crypto",
            purpose="live",
        )
        summary = rig.cycle()[0]
        assert summary["status"] == "data_error"
        assert summary["adapter_error_streak"] == 1  # the failed cancel still counts
        (failed,) = rig.events("orphan_order_failed")
        assert failed["client_order_id"] == cid
    finally:
        rig.close()


def test_any_other_exception_is_notified_and_re_raised(tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    try:
        rig.cycle()

        def explode(ctx: BarContext) -> dict[str, float]:
            raise ZeroDivisionError("strategy bug")

        rig.runner.strategy.on_bar = explode  # type: ignore[method-assign]
        rig.clock.sleep_until(rig.runner.next_cycle_time(rig.clock.now()))
        bar = rig.runner._bar_ts_for(rig.clock.now())
        with pytest.raises(ZeroDivisionError, match="strategy bug"):
            rig.runner.run_cycle()
        (alert,) = rig.notifier.titled("kestrel cycle crashed")
        assert alert.level == "critical"
        assert alert.body.startswith("ZeroDivisionError: strategy bug")
        assert "supervisor restarts it" in alert.body
        assert rig.runner.store.last_bar_ts(RUN_ID) == bar - H  # nothing of it persisted
    finally:
        rig.close()


def test_no_new_bar_is_skipped_counted_and_notified_after_three(tmp_path: Path) -> None:
    frames = {s: f[f.index < pd.Timestamp(START)] for s, f in live_frames().items()}
    rig = Rig(tmp_path, frames=frames)
    try:
        statuses = [s["status"] for s in rig.cycle(7)]
        assert statuses == ["ok"] + ["stale_skipped"] * 6
        assert len(rig.notifier.of("stale_data")) == 2  # after 3 and after 6 skips
        streaks = [e["streak"] for e in rig.events("stale_data")]
        assert streaks == [1, 2, 3, 4, 5, 6]
        reasons = {e["reason"] for e in rig.events("stale_data")}
        assert reasons == {"no new bar", "stale"}  # the 23:00 bar repeats, then ages
        assert rig.runner.risk.stale_skips == 6
        assert rig.mock.calls.count("place_order") == len(rig.mock._orders)
    finally:
        rig.close()


class FilledLast:
    """A data layer whose bars for one symbol end in a forward-filled (made-up) bar."""

    def __init__(self, inner: DataService, symbol: str) -> None:
        self.inner = inner
        self.source = inner.source
        self.symbol = symbol

    def get_bars(self, symbol: str, *args: Any, **kwargs: Any) -> pd.DataFrame:
        out = self.inner.get_bars(symbol, *args, **kwargs).copy()
        out["filled"] = False
        if symbol == self.symbol:
            out.loc[out.index[-1], "filled"] = True
        return out


def test_a_filled_last_bar_makes_its_symbol_sit_the_bar_out(tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    try:
        rig.runner.data = FilledLast(rig.data, "SYN2/USDT")  # type: ignore[assignment]
        rig.cycle(3)
        flagged = [e for e in rig.events("stale_data") if e.get("symbols")]
        assert flagged and all(e["symbols"] == ["SYN2/USDT"] for e in flagged)
        assert all(s != "SYN2/USDT" for s, _ in rig.raw("SELECT symbol, weight FROM signals"))
        assert rig.runner.last_summary["n_tradable"] == len(SYMBOLS) - 1
        # Every symbol filled: nothing to act on.
        rig.runner.data = FilledLast(rig.data, "ALL")  # type: ignore[assignment]

        class AllFilled(FilledLast):
            def get_bars(self, symbol: str, *args: Any, **kwargs: Any) -> pd.DataFrame:
                out = self.inner.get_bars(symbol, *args, **kwargs).copy()
                out["filled"] = [False] * (len(out) - 1) + [True]
                return out

        rig.runner.data = AllFilled(rig.data, "ALL")  # type: ignore[assignment]
        rig.runner._windows.clear()
        summary = rig.cycle()[0]
        assert summary["status"] == "stale_skipped"
        assert rig.events("stale_data")[-1]["reason"] == "all filled"
    finally:
        rig.close()


def test_drift_above_one_percent_is_alerted_and_the_broker_wins(tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    try:
        rig.until_positions()
        sym = sorted(rig.broker())[0]
        rig.mock.drift(sym, rig.broker()[sym] * Decimal("0.5"))
        rig.cycle()
        drift = rig.events("reconcile_drift")[-1]
        assert drift["drift_fraction"] > 0.01
        (alert,) = rig.notifier.of("reconcile_drift")
        assert "the broker's numbers were adopted" in alert.body and sym in alert.body
        # Small drift: recorded, not alerted.
        rig.mock.drift(sym, Decimal("0.0001"))
        rig.cycle()
        assert rig.events("reconcile_drift")[-1]["drift_fraction"] < 0.01
        assert len(rig.notifier.of("reconcile_drift")) == 1
        assert rig.runner.book == rig.broker()
        assert rig.problems() == []
    finally:
        rig.close()


def test_only_universe_symbols_are_reconciled_and_flattened(tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    try:
        rig.mock.set_position("JUNK/USDT", 3, 1)
        feed = rig.mock.price_feed
        rig.mock.price_feed = lambda sym, ts: 1.0 if sym == "JUNK/USDT" else feed(sym, ts)
        rig.until_positions()
        assert "JUNK/USDT" not in rig.runner.book
        with rig.side_store() as other:
            request_halt(other, "stop", rig.clock.now())
        rig.cycle()
        assert rig.broker() == {"JUNK/USDT": Decimal(3)}
        assert [e["symbol"] for e in rig.events("flatten_skipped")] == ["JUNK/USDT"]
    finally:
        rig.close()


@pytest.mark.parametrize("scenario", ["reject_every_2nd", "partial_fill", "latency"])
def test_scripted_broker_behaviour_keeps_store_and_broker_in_step(
    tmp_path: Path, scenario: str
) -> None:
    rig = Rig(tmp_path, scenario=load_scenario(scenario))
    try:
        rig.until_positions()
        rig.cycle(6)
        assert rig.problems() == []
        assert store_vs_broker(rig.runner.store, RUN_ID, rig.mock) == []
        statuses = {r[0] for r in rig.raw("SELECT status FROM orders")}
        if scenario == "reject_every_2nd":
            assert "rejected" in statuses and rig.events("order_rejected")
        if scenario == "partial_fill":
            # Half filled, then cancelled at the order timeout: the half is recorded.
            assert statuses == {"cancelled"} and rig.events("order_timeout")
            for _, filled, qty in rig.raw("SELECT client_order_id, filled_qty, qty FROM orders"):
                assert Decimal(filled) * 2 == Decimal(qty)
        if scenario == "latency":
            assert statuses == {"filled"}
            fills = rig.runner.store.fills(RUN_ID)
            assert fills and all(
                f["ts"] > f["bar_ts"] for f in fills
            )  # filled 30 s after it was sent
    finally:
        rig.close()
