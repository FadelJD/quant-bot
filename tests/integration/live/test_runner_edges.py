"""Edges of the cycle: never act twice on a bar, failures the loop must absorb, sizing modes."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path

from kestrel.clock import SimClock
from kestrel.config import Secrets
from kestrel.errors import AdapterError
from kestrel.execution.mock_adapter import MockAdapter
from kestrel.live.feed import CalendarPriceFeed
from kestrel.live.kill_switch import request_halt
from kestrel.live.runner import LiveRunner
from kestrel.live.state import StateStore
from kestrel.notify.bot import FakeUpdateSource
from kestrel.notify.telegram import RecordingTransport
from kestrel.strategies.base import BarContext, build_strategy
from kestrel.types import MarketMeta
from tests.unit.live.live_rig import (
    RUN_ID,
    START,
    SYMBOLS,
    RecordingNotifier,
    Rig,
    frame_data,
    live_config,
    live_frames,
)

H = timedelta(hours=1)


def test_a_bar_is_never_acted_on_twice(tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    try:
        rig.until_positions()
        n = len(rig.adapter.requests)
        rig.mock.cash += 30_000  # it would trade if it acted again
        again = rig.runner.run_cycle()  # the same bar, a second time
        assert again["status"] == "stale_skipped"
        assert rig.events("stale_data")[-1]["reason"] == "no new bar"
        assert len(rig.adapter.requests) == n
        assert rig.cycle()[0]["status"] == "ok"  # the next bar trades as usual
    finally:
        rig.close()


def test_a_flatten_that_fails_is_retried_at_the_next_cycle(tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    try:
        rig.until_positions()
        held = rig.broker()
        with rig.side_store() as other:
            request_halt(other, "stop", rig.clock.now())
        rig.mock.scenario.fail_calls = ["place_order"] * len(held)  # every sell fails once
        first = rig.cycle()[0]
        assert first["status"] == "halted" and first["adapter_error_streak"] == 1
        assert rig.broker() == held
        assert len(rig.events("flatten")[-1]["errors"]) == len(held)
        second = rig.cycle()[0]
        assert second["status"] == "halted" and rig.broker() == {}
        assert rig.runner.risk.consecutive_adapter_errors == 0
        assert rig.problems() == []
    finally:
        rig.close()


def test_a_target_the_bar_cannot_trade_is_dropped(tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    try:
        strategy = rig.runner.strategy
        original = strategy.on_bar

        def with_extra(ctx: BarContext) -> dict[str, float]:
            out = dict(original(ctx))
            missing = sorted(set(SYMBOLS) - set(ctx.features))
            if missing:
                out[missing[0]] = 0.01
            return out

        strategy.on_bar = with_extra  # type: ignore[method-assign]
        # SYN3 has no bar this hour: the strategy asks for it anyway.
        frames = live_frames()
        rig.frames = {
            s: (f.drop(index=f.index[f.index == START + H]) if s == "SYN3/USDT" else f)
            for s, f in frames.items()
        }
        rig.data = frame_data(rig.cfg, rig.frames, tmp_path / "gappy", prefill=True)
        rig.runner.data = rig.data
        rig.data.allow_gaps = True
        rig.cycle(3)
        events = rig.events("untradable_target")
        assert [e["symbols"] for e in events] == [["SYN3/USDT"]]
        signals = rig.raw("SELECT symbol FROM signals WHERE bar_ts = ?", ((START + H).isoformat(),))
        assert ("SYN3/USDT",) not in signals
    finally:
        rig.close()


def test_vol_target_sizing_runs_in_the_loop(tmp_path: Path) -> None:
    cfg = live_config(tmp_path, risk={"sizing": "vol_target", "vol_lookback": 20})
    rig = Rig(tmp_path, cfg=cfg)
    try:
        rig.until_positions()
        rig.cycle(2)
        assert "vol_20" in rig.runner.requires
        assert rig.runner.parity is not None and rig.runner.parity.drifts == 0
        assert rig.problems() == []
    finally:
        rig.close()


def test_when_every_order_of_a_cycle_fails_the_next_cycle_sends_new_ones(tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    try:
        for _ in range(48):  # find the first cycle that will trade, then make it fail
            rig.mock.scenario.fail_calls = ["place_order"] * 20
            summary = rig.cycle()[0]
            if rig.events("order_failed"):
                break
        assert summary["status"] == "adapter_error" and summary["n_orders"] == 0
        failed = {e["client_order_id"] for e in rig.events("order_failed")}
        assert rig.runner.store.orders(RUN_ID) == [] and rig.broker() == {}
        rig.mock.scenario.fail_calls = []
        assert rig.cycle()[0]["status"] == "ok"
        sent = {r.client_order_id for _, r in rig.adapter.requests}
        assert rig.broker() and failed and (sent - failed)  # new ids for the new bar
        assert rig.problems() == []
    finally:
        rig.close()


def test_a_heartbeat_that_cannot_be_written_never_stops_the_loop(tmp_path: Path) -> None:
    blocker = tmp_path / "not-a-folder"
    blocker.write_text("x", encoding="utf-8")
    cfg = live_config(tmp_path, live={"heartbeat_path": (blocker / "hb.json").as_posix()})
    rig = Rig(tmp_path, cfg=cfg)
    try:
        assert [s["status"] for s in rig.cycle(2)] == ["ok", "ok"]
        assert rig.runner.deadman.last_beat == rig.clock.now()  # the in-process watch still beats
    finally:
        rig.close()


def test_a_halt_between_bars_with_a_failing_broker_read_is_finished_by_the_cycle(
    tmp_path: Path,
) -> None:
    rig = Rig(tmp_path)
    try:
        rig.until_positions()
        with rig.side_store() as other:
            request_halt(other, "urgent", rig.clock.now())
        rig.mock.scenario.fail_calls = ["get_positions"] * 2  # flatten's read, then the re-read
        assert not rig.runner.check_halt_now()
        assert rig.runner.check_halt_now() is False  # one attempt per halt between bars
        summary = rig.cycle()[0]
        assert summary["status"] == "halted" and rig.broker() == {}
        assert rig.problems() == []
    finally:
        rig.close()


def test_missing_market_metadata_falls_back_to_the_defaults(tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    try:
        real = rig.mock.market_meta

        def meta(symbol: str) -> MarketMeta:
            if symbol == "SYN1/USDT":
                raise AdapterError("no metadata for SYN1/USDT")
            return real(symbol)

        rig.mock.market_meta = meta  # type: ignore[method-assign]
        rig.runner.start()
        rig.runner.start()  # a second start does nothing
        assert rig.runner.meta["SYN1/USDT"].min_notional == 10.0  # crypto default
        assert rig.raw("SELECT COUNT(*) FROM events")[0][0] == 0
        assert rig.runner.serve(max_cycles=1) == 1  # serve on a started runner just loops
    finally:
        rig.close()


def test_serve_on_an_in_memory_store(tmp_path: Path) -> None:
    cfg = live_config(tmp_path)
    frames = live_frames()
    clock = SimClock(START + timedelta(minutes=59))  # the daily report falls due at 01:00 UTC
    mock = MockAdapter(
        clock=clock,
        price_feed=CalendarPriceFeed(frames, "crypto", "1h"),
        initial_cash=cfg.backtest.initial_cash,
    )
    notifier = RecordingNotifier()
    store = StateStore(":memory:")
    runner = LiveRunner(
        cfg,
        strategy=build_strategy("sma_cross", timeframe="1h"),
        adapter=mock,
        clock=clock,
        store=store,
        notifier=notifier,
        symbols=SYMBOLS,
        run_id="memory",
        data=frame_data(cfg, frames, tmp_path / "cache"),
    )
    transport, updates = RecordingTransport(), FakeUpdateSource()
    try:
        n = runner.serve(
            secrets=Secrets(KESTREL_TELEGRAM_CHAT_ID="1"),
            telegram_transport=transport,
            telegram_updates=updates,
            max_cycles=2,
        )
        assert n == 2
        assert notifier.of("daily_report")  # the job used the loop's own connection
        assert runner.bot is not None and not runner.bot.running
        assert not (Path(cfg.live.state_dir) / "kestrel.lock").exists()
        assert store.last_cycle("memory") is not None
    finally:
        store.close()
