"""``kestrel.live.runner`` pieces that need no cycle: scheduling arithmetic, sizing, views.

The cycle itself runs in ``tests/integration/live/``.
"""

from __future__ import annotations

import json
import signal
import threading
import warnings
from collections.abc import Iterator
from contextlib import ExitStack
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path, PureWindowsPath
from typing import Any

import pytest

from kestrel.clock import RealClock, SimClock
from kestrel.config import RunConfig
from kestrel.errors import ConfigError
from kestrel.execution.mock_adapter import BarPriceFeed, MockAdapter
from kestrel.features.builder import FeatureBuilder
from kestrel.live.runner import STEPS, LiveRunner, _Cycle, summary_line
from kestrel.live.state import StateStore
from kestrel.strategies.base import build_strategy
from kestrel.types import OrderIntent
from tests.unit.live.live_rig import (
    RUN_ID,
    START,
    SYMBOLS,
    RecordingNotifier,
    Rig,
    live_config,
    live_frames,
)

D = Decimal
H = timedelta(hours=1)
S5 = timedelta(seconds=5)


_OPEN: list[StateStore] = []


@pytest.fixture(autouse=True)
def _close_stores() -> Iterator[None]:
    yield
    while _OPEN:
        _OPEN.pop().close()


def memory_store() -> StateStore:
    store = StateStore(":memory:")
    _OPEN.append(store)
    return store


def runner(
    tmp_path: Path,
    *,
    strategy: str = "sma_cross",
    timeframe: str = "1h",
    clock: Any = None,
    store: StateStore | None = None,
    **cfg_kw: Any,
) -> LiveRunner:
    cfg = live_config(tmp_path, strategy=strategy, timeframe=timeframe, **cfg_kw)
    clock = clock or SimClock(START)
    frames = live_frames("1h", history=60, days_after=1)
    adapter = MockAdapter(
        market=cfg.market,
        clock=clock if isinstance(clock, SimClock) else SimClock(START),
        price_feed=BarPriceFeed(frames),
        bars=frames,
    )
    return LiveRunner(
        cfg,
        strategy=build_strategy(strategy, timeframe=timeframe),
        adapter=adapter,
        clock=clock,
        store=store or memory_store(),
        notifier=RecordingNotifier(),
        symbols=SYMBOLS,
        run_id="unit",
    )


# --------------------------------------------------------------------------- scheduling


def test_a_cycle_starts_at_the_bar_close_plus_the_offset(tmp_path: Path) -> None:
    r = runner(tmp_path)
    assert r.cfg.live.cycle_offset_s == 5
    assert r.next_cycle_time(START - timedelta(minutes=30)) == START + S5
    assert r.next_cycle_time(START) == START + S5
    # A bar that closed less than the offset ago still gets its cycle (03b behaviour change).
    assert r.next_cycle_time(START + timedelta(seconds=2)) == START + S5
    assert r.next_cycle_time(START + S5) == START + H + S5
    assert r._bar_ts_for(START + timedelta(minutes=90)) == START
    assert r._bar_ts_for(START + H) == START


def test_cycle_times_follow_the_market_calendar(tmp_path: Path) -> None:
    r = runner(tmp_path, timeframe="1d", market="equities")
    t = datetime(2025, 7, 1, 22, 0, tzinfo=UTC)
    times = []
    for _ in range(3):
        t = r.next_cycle_time(t)
        times.append(t)
    assert times == [
        datetime(2025, 7, 2, 20, 0, 5, tzinfo=UTC),  # 16:00 New York
        datetime(2025, 7, 3, 17, 0, 5, tzinfo=UTC),  # early close before Independence Day
        datetime(2025, 7, 7, 20, 0, 5, tzinfo=UTC),  # the holiday and the weekend skipped
    ]


def test_missed_bars_are_counted_between_the_last_bar_and_the_next_cycle(tmp_path: Path) -> None:
    r = runner(tmp_path)
    last = START + 10 * H  # its cycle ran at 11:00:05
    # Back at 15:30: the next cycle (16:00:05) acts on the 15:00 bar; 11, 12, 13, 14 were missed.
    assert r._missed_between(last, START + timedelta(hours=15, minutes=30)) == 4
    assert r._missed_between(last, START + 11 * H + timedelta(seconds=20)) == 0
    assert r._missed_between(last, START + 12 * H + timedelta(seconds=20)) == 1
    eq = runner(tmp_path / "eq", timeframe="1d", market="equities")
    thursday = datetime(2025, 7, 3, tzinfo=UTC)  # the early-close session
    # Back on Tuesday morning: Monday's session closed unseen; the 4th and the weekend had none.
    assert eq._missed_between(thursday, datetime(2025, 7, 8, 12, tzinfo=UTC)) == 1


def test_history_covers_the_warm_up(tmp_path: Path) -> None:
    r = runner(tmp_path, strategy="boll_revert")
    assert r.history_bars >= r.bars_required + 100
    assert r.history_bars >= FeatureBuilder.warmup(r.requires) + 100
    assert r.history_bars >= 400


# --------------------------------------------------------------------------- views and defaults


def test_views_before_the_first_reconcile(tmp_path: Path) -> None:
    r = runner(tmp_path)
    assert r.local_positions == {} and r.book == {} and r.local_cash is None
    r._book = {"B": D("0.5"), "A": D(0), "C": D(2)}
    r._cash = D("10.25")
    assert r.local_positions == {"B": 0.5, "C": 2.0}
    assert r.book == {"B": D("0.5"), "C": D(2)}
    assert r.local_cash == 10.25


def test_the_halt_flag_is_watched_between_bars_only_on_the_wall_clock(tmp_path: Path) -> None:
    assert runner(tmp_path / "a").halt_watch_s is None
    assert runner(tmp_path / "b", clock=RealClock()).halt_watch_s == 30.0
    r = LiveRunner(
        live_config(tmp_path / "c"),
        strategy=build_strategy("sma_cross"),
        adapter=runner(tmp_path / "d").adapter,
        clock=SimClock(START),
        store=memory_store(),
        notifier=RecordingNotifier(),
        symbols=SYMBOLS,
        run_id="x",
        halt_watch_s=600.0,
    )
    assert r.halt_watch_s == 600.0


def test_the_lock_sits_beside_the_database(tmp_path: Path) -> None:
    file_store = StateStore.open(tmp_path / "state" / "kestrel.db")
    try:
        assert runner(tmp_path, store=file_store)._default_lock_path() == (
            tmp_path / "state" / "kestrel.lock"
        )
    finally:
        file_store.close()
    memory = runner(tmp_path)
    assert memory._default_lock_path() == Path(memory.cfg.live.state_dir) / "kestrel.lock"
    assert memory._side_store() is memory.store


def test_ours_recognises_canonical_and_venue_shortened_ids(tmp_path: Path) -> None:
    r = runner(tmp_path)
    assert r._ours("kst-sma_cross-SYN1-USDT-20240304T000000-0")
    assert r._ours("kst-sma_cross-SYN1--0123456789abcdef")  # pragma: allowlist secret
    assert not r._ours("kst-boll_revert-SYN1-USDT-20240304T000000-0")
    assert not r._ours("manual-1")
    r.strategy.name = "a_strategy_with_a_long_name"  # type: ignore[misc]
    # The id keeps the first 15 characters of the strategy name.
    assert r._ours("kst-a_strategy_with-0123456789abcdef")  # pragma: allowlist secret


def test_rehearse_needs_frames(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="at least one symbol"):
        LiveRunner.rehearse(
            live_config(tmp_path), start=START, duration=timedelta(days=1), frames={}
        )


def test_steps_are_the_seven_of_the_spec() -> None:
    assert STEPS == ("reconcile", "halt", "bars", "decide", "execute", "persist", "summary")


# --------------------------------------------------------------------------- sizing at the boundary


def intent(side: str, qty: float, price: float = 100.0, symbol: str = "SYN1/USDT") -> OrderIntent:
    return OrderIntent(symbol, side, qty, price)  # type: ignore[arg-type]


def test_order_quantities_are_decimals_on_the_lot_grid(tmp_path: Path) -> None:
    r = runner(tmp_path)  # default crypto meta: lot step 1e-5
    assert r._order_qty(intent("buy", 0.123456789)) == D("0.12345")
    r._book = {"SYN1/USDT": D("0.987654321")}
    # A full exit sells exactly what is held, even off the grid and with float noise.
    assert r._order_qty(intent("sell", 0.987654321)) == D("0.987654321")
    assert r._order_qty(intent("sell", 0.9876543205)) == D("0.987654321")  # within 1e-9 relative
    assert r._order_qty(intent("sell", 0.9876543)) == D("0.98765")  # a real partial sell
    assert r._order_qty(intent("sell", 0.5)) == D("0.5")
    assert r._order_qty(intent("sell", 0.123456789)) == D("0.12345")
    assert r._order_qty(intent("sell", 5, symbol="SYN2/USDT")) == 0  # nothing held


def test_buys_are_trimmed_to_the_cash_left(tmp_path: Path) -> None:
    r = runner(tmp_path)
    cyc = _Cycle(now=START, bar_ts=START)
    factor = D(1) + D("0.001") + D("0.002")  # taker fee plus the buffer
    assert r._affordable(cyc, intent("buy", 2), D(2), D(1000)) == D(2)
    trimmed = r._affordable(cyc, intent("buy", 2), D(2), D(150))
    assert trimmed == (D(150) / (D(100) * factor)).quantize(D("0.00001"), rounding="ROUND_DOWN")
    assert trimmed * D(100) * factor <= D(150)
    assert r._affordable(cyc, intent("buy", 2), D(2), D(5)) == 0  # below the 10 minimum
    assert r._affordable(cyc, intent("buy", 2), D(2), D(-3)) == 0
    assert r._affordable(cyc, intent("buy", 2, price=0.0), D(2), D(1)) == D(2)
    assert [e["type"] for e in cyc.events] == ["order_resized", "order_dropped", "order_dropped"]


# --------------------------------------------------------------------------- summary line


def test_summary_line() -> None:
    summary = {
        "strategy": "sma_cross",
        "timeframe": "4h",
        "cycles": 42,
        "statuses": {"ok": 41, "stale_skipped": 1},
        "orders": 3,
        "fills": 3,
        "halts": 0,
        "drift_events": 0,
        "parity_drifts": 0,
        "final_equity": 100123.456,
        "positions_match": True,
        "orders_match": True,
        "problems": [],
    }
    assert summary_line(summary) == (
        "rehearse sma_cross 4h: 42 cycles (ok 41, stale_skipped 1), 3 orders, 3 fills, 0 halts, "
        "0 drift events, 0 parity drifts, final equity 100,123.46; broker, runner and store match"
    )
    bad = {**summary, "statuses": {}, "orders_match": False, "problems": ["a", "b"]}
    assert summary_line(bad).endswith(
        "(none), 3 orders, 3 fills, 0 halts, 0 drift events, "
        "0 parity drifts, final equity 100,123.46; MISMATCH: a; b"
    )


# --------------------------------------------------------------------------- SIGTERM


def test_sigterm_becomes_system_exit_and_the_old_handler_comes_back() -> None:
    assert threading.current_thread() is threading.main_thread()  # pytest and xdist run here
    before = signal.getsignal(signal.SIGTERM)
    with ExitStack() as stack:
        LiveRunner._install_sigterm(stack)
        handler = signal.getsignal(signal.SIGTERM)
        assert callable(handler) and handler is not before
        with pytest.raises(SystemExit) as info:
            handler(signal.SIGTERM, None)
        assert info.value.code == 128 + signal.SIGTERM
    assert signal.getsignal(signal.SIGTERM) == before


def test_sigterm_is_left_alone_off_the_main_thread() -> None:
    before = signal.getsignal(signal.SIGTERM)
    seen: list[object] = []

    def install() -> None:
        with ExitStack() as stack:
            LiveRunner._install_sigterm(stack)
            seen.append(signal.getsignal(signal.SIGTERM))

    t = threading.Thread(target=install)
    t.start()
    t.join(5)
    assert seen == [before]


# --------------------------------------------------------------------------- D29, live half


def windows_style(cfg: RunConfig) -> RunConfig:
    """A copy of ``cfg`` whose path fields hold Windows-style paths, as a Windows load gives."""
    return cfg.model_copy(
        update={
            "data": cfg.data.model_copy(
                update={
                    "cache_dir": PureWindowsPath("data\\cache"),
                    "manifest_path": PureWindowsPath("data\\cache\\manifest.json"),
                }
            ),
            "universe_dir": PureWindowsPath("configs\\universes"),
            "reports_dir": PureWindowsPath("out\\reports"),
        }
    )


def test_d29_live_store_config_row_is_portable(tmp_path: Path) -> None:
    posix = live_config(tmp_path).model_copy(
        update={
            "data": live_config(tmp_path).data.model_copy(
                update={
                    "cache_dir": Path("data/cache"),
                    "manifest_path": Path("data/cache/manifest.json"),
                }
            ),
            "universe_dir": Path("configs/universes"),
            "reports_dir": Path("out/reports"),
        }
    )
    windows = windows_style(posix)
    rows: dict[str, dict[str, Any]] = {}
    with warnings.catch_warnings():
        # pydantic's python-mode serializer notes the PureWindowsPath values it passes through.
        warnings.filterwarnings("ignore", "Pydantic serializer warnings", UserWarning)
        expected = {name: c.portable_dump() for name, c in (("posix", posix), ("windows", windows))}
        assert windows.fingerprint() == posix.fingerprint()  # same config, any platform
        for name, cfg in (("posix", posix), ("windows", windows)):
            rig = Rig(tmp_path / name, cfg=cfg, prefill=False)
            try:
                rig.runner.start()
                info = rig.runner.store.run_info(RUN_ID)
                assert info is not None
                rows[name] = json.loads(info["config_json"])
                assert rows[name] == expected[name]
                assert "\\" not in info["config_json"]
                assert info["config_fingerprint"] == cfg.fingerprint()
                rig.restart()  # a restart refreshes the row with the same portable dump
                again = rig.runner.store.run_info(RUN_ID)
                assert again is not None and json.loads(again["config_json"]) == expected[name]
            finally:
                rig.close()
    assert rows["windows"]["data"]["cache_dir"] == "data/cache"
    assert rows["windows"]["data"]["manifest_path"] == "data/cache/manifest.json"
    assert rows["windows"]["reports_dir"] == "out/reports"
    assert rows["windows"]["universe_dir"] == "configs/universes"
    # The live state dir differs per rig folder; everything else is the same config.
    for row in rows.values():
        row["live"].pop("state_dir")
    assert rows["windows"] == rows["posix"]
