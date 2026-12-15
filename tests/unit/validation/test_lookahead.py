"""Lookahead audit (I3): targets at a bar must not change when later bars disappear."""

from __future__ import annotations

import copy
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from typing import Any

import pandas as pd
import pytest
import structlog

from kestrel.backtest.engine import Backtester
from kestrel.features.causality import Mismatch
from kestrel.strategies.base import Fill, Strategy
from kestrel.validation.lookahead import (
    AUDIT_WINDOW_BARS,
    AuditResult,
    _first_tradable,
    _RecordingStrategy,
    _targets_frame,
    audit_positions,
    lookahead_audit,
    mismatch_text,
)
from tests.unit.validation.support import (
    Alternator,
    AlternatorParams,
    CoinFlip,
    CoinFlipParams,
    CrashingPeeker,
    NoParams,
    NotCopyable,
    Peeker,
    register_peek,
    tiny_config,
    tiny_frames,
)

CALENDAR = pd.date_range("2024-01-01", periods=100, freq="1D", tz="UTC")


@pytest.fixture
def peek_feature() -> Iterator[None]:
    """The leaky ``peek`` feature, for this test only (the shared setup removes it after)."""
    register_peek()
    yield


# --------------------------------------------------------------------------- the audit


def test_leaky_strategy_is_caught_at_the_first_cut(peek_feature: None) -> None:
    cfg, frames = tiny_config("peeker"), tiny_frames(n=120)
    result = lookahead_audit(cfg, frames, lambda: Peeker(NoParams()), n_bars=3)
    assert result.section["passed"] is False
    assert result.section["n_bars_checked"] == 3
    m = result.mismatch
    assert m is not None
    assert m.key == "targets"
    assert m.mode == "truncate"
    # The leak shows at the cut bar itself: the first mismatch is the first cut.
    assert result.section["first_mismatch_ts"] == pd.Timestamp(m.cut).isoformat()
    assert pd.Timestamp(m.ts) == pd.Timestamp(m.cut)
    assert result.error == ""
    text = mismatch_text(result)
    assert text.startswith(f"target weight {m.column} at {pd.Timestamp(m.ts).isoformat()}")
    assert text.endswith(f"when the bars after {pd.Timestamp(m.cut).isoformat()} were removed")


@pytest.mark.parametrize(
    ("make", "perturb"),
    [
        (lambda: CoinFlip(CoinFlipParams(coin_seed=3, hold_bars=2)), True),
        (lambda: Alternator(AlternatorParams()), False),
    ],
    ids=["coin_flip-perturbed", "alternator-truncated"],
)
def test_causal_strategies_pass(make: Callable[[], Strategy], perturb: bool) -> None:
    cfg, frames = tiny_config(), tiny_frames(n=120)
    result = lookahead_audit(cfg, frames, make, n_bars=3, perturb=perturb)
    assert result.section == {"n_bars_checked": 3, "passed": True, "first_mismatch_ts": None}
    assert result.mismatch is None
    assert mismatch_text(result) == ""


def test_a_run_that_crashes_on_cut_bars_fails_the_audit(peek_feature: None) -> None:
    cfg, frames = tiny_config("crashing_peeker"), tiny_frames(n=120)
    result = lookahead_audit(cfg, frames, lambda: CrashingPeeker(NoParams()), n_bars=3)
    assert result.section["passed"] is False
    m = result.mismatch
    assert m is not None
    cut = pd.Timestamp(m.cut)
    assert result.section["first_mismatch_ts"] == cut.isoformat()
    assert result.error.startswith(f"the run on bars cut at {cut.isoformat()} raised: ")
    assert "no next bar" in result.error
    assert mismatch_text(result) == result.error  # the verdict quotes the crash


def test_d28_recorder_clears_on_restore() -> None:
    # The engine resets a strategy it cannot deep-copy with load_state; the recorder must then
    # forget the targets of earlier runs, or one window is compared with another (D28).
    inner = NotCopyable(AlternatorParams())
    with pytest.raises(TypeError):
        copy.deepcopy(inner)
    rec = _RecordingStrategy(inner)
    rec.records.append((datetime(2024, 1, 1, tzinfo=UTC), {"A": 1.0}))
    rec.load_state(rec.state())
    assert rec.records == []
    # Through the audit: several cuts on the same full-input backtester, reset by load_state.
    cfg, frames = tiny_config("not_copyable"), tiny_frames(n=120)
    with structlog.testing.capture_logs() as logs:
        result = lookahead_audit(
            cfg, frames, lambda: NotCopyable(AlternatorParams()), n_bars=3, perturb=False
        )
    assert any(e["event"] == "strategy_not_copyable" for e in logs)  # the fallback was taken
    assert result.section == {"n_bars_checked": 3, "passed": True, "first_mismatch_ts": None}


def test_cuts_start_after_the_first_tradable_bar() -> None:
    cfg, frames = tiny_config(), tiny_frames()
    seen: list[tuple[datetime | None, datetime | None]] = []
    original = Backtester.run

    def spy(self: Backtester, start: Any = None, end: Any = None) -> Any:
        seen.append((start, end))
        return original(self, start, end)

    late = pd.Timestamp("2022-05-01", tz="UTC")
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(Backtester, "run", spy)
        result = lookahead_audit(
            cfg, frames, lambda: Alternator(AlternatorParams()), n_bars=2, first_bar=late
        )
    assert result.section["n_bars_checked"] == 2
    starts = {pd.Timestamp(s) for s, _ in seen}
    assert min(starts) == late  # each run starts at most 30 bars back, never before first_bar
    ends = sorted({pd.Timestamp(e) for _, e in seen})
    assert ends[0] >= late + pd.Timedelta(days=AUDIT_WINDOW_BARS)
    assert ends[-1] == pd.Timestamp(frames["SYN1/USDT"].index[-2])  # the last bar is never a cut


def test_a_period_too_short_checks_no_bar() -> None:
    cfg = tiny_config(backtest={"start": "2022-07-19", "end": "2022-07-20"})  # one bar left
    result = lookahead_audit(cfg, tiny_frames(), lambda: Alternator(AlternatorParams()))
    assert result.section == {"n_bars_checked": 0, "passed": True, "first_mismatch_ts": None}


def test_cut_count_follows_n_bars() -> None:
    cfg, frames = tiny_config(), tiny_frames(n=120)
    result = lookahead_audit(cfg, frames, lambda: Alternator(AlternatorParams()), n_bars=1)
    assert result.section["n_bars_checked"] == 1
    none = lookahead_audit(cfg, frames, lambda: Alternator(AlternatorParams()), n_bars=0)
    assert none.section == {"n_bars_checked": 0, "passed": True, "first_mismatch_ts": None}


# --------------------------------------------------------------------------- pieces


@pytest.mark.parametrize(
    ("first", "last", "n_bars", "window", "expected"),
    [
        (10, 99, 5, 30, [40, 54, 69, 84, 98]),  # window bars in, last bar excluded
        (10, 99, 1, 30, [40]),
        (10, 99, 0, 30, []),
        (90, 99, 5, 30, [98]),  # the window does not fit: cut as late as possible
        (99, 99, 5, 30, []),  # one bar: nothing after it to remove
        (95, 99, 10, 0, [95, 96, 97, 98]),  # fewer bars than cuts: each bar once
        (0, 99, 3, 200, [98]),
    ],
)
def test_audit_positions(
    first: int, last: int, n_bars: int, window: int, expected: list[int]
) -> None:
    assert audit_positions(CALENDAR, CALENDAR[first], CALENDAR[last], n_bars, window) == expected


def test_audit_positions_between_bars() -> None:
    # Bounds that fall between bars snap inward: first to the next bar, last to the one before.
    first = CALENDAR[10] - pd.Timedelta(hours=1)
    last = CALENDAR[50] + pd.Timedelta(hours=1)
    assert audit_positions(CALENDAR, first, last, 2, 5) == [15, 49]


def test_first_tradable_follows_the_engine_warm_up_rule() -> None:
    frames = tiny_frames(n=40)
    bt = Backtester(tiny_config(), Alternator(AlternatorParams()), frames)
    need = bt.bars_required()
    assert _first_tradable(frames, bt) == frames["SYN1/USDT"].index[need]
    short = {s: f.iloc[:need] for s, f in frames.items()}
    assert _first_tradable(short, bt) == pd.Timestamp.max.tz_localize("UTC")


def test_targets_frame_fills_missing_symbols_with_zero() -> None:
    ts = [datetime(2024, 1, d, tzinfo=UTC) for d in (1, 2)]
    frame = _targets_frame([(ts[0], {"A": 0.5}), (ts[1], {"B": 0.25, "C": 1.0})], ("A", "B"))
    assert list(frame.columns) == ["A", "B"]
    assert isinstance(frame.index, pd.DatetimeIndex) and frame.index.tz is not None
    assert frame.to_numpy().tolist() == [[0.5, 0.0], [0.0, 0.25]]


class Recorded(Alternator):
    """Records what the wrapper forwards."""

    name = "recorded"
    cross_sectional = ("ret_1",)

    def __init__(self, params: AlternatorParams) -> None:
        super().__init__(params, timeframe="4h", universe="u5")
        self.fills: list[Fill] = []
        self.restored: list[dict[str, Any]] = []

    def warmup_bars(self) -> int:
        return 7

    def on_fill(self, fill: Fill) -> None:
        self.fills.append(fill)

    def state(self) -> dict[str, Any]:
        return {"fills": len(self.fills)}

    def load_state(self, s: dict[str, Any]) -> None:
        self.restored.append(s)


def test_recording_strategy_delegates_everything() -> None:
    inner = Recorded(AlternatorParams(hold_bars=4))
    rec = _RecordingStrategy(inner)
    assert isinstance(rec, Strategy)
    assert rec.name == "recorded"
    assert rec.cross_sectional == ("ret_1",)
    assert rec.requires == ["ret_1"]
    assert rec.warmup_bars() == 7
    assert rec.params is inner.params
    assert (rec.timeframe, rec.universe) == ("4h", "u5")
    fill = Fill(datetime(2024, 1, 1, tzinfo=UTC), "A", "buy", 1.0, 10.0, 0.01, "rebalance")
    rec.on_fill(fill)
    assert inner.fills == [fill]
    assert rec.state() == {"fills": 1}
    rec.load_state({"fills": 0})
    assert inner.restored == [{"fills": 0}]


def test_recording_strategy_records_targets_as_floats() -> None:
    frames = tiny_frames(n=40)
    rec = _RecordingStrategy(Alternator(AlternatorParams(weight=0.5)))
    bt = Backtester(tiny_config(), rec, frames)
    bt.run()
    assert rec.records
    ts, targets = rec.records[0]
    assert isinstance(ts, datetime)
    assert all(isinstance(v, float) for _, t in rec.records for v in t.values())
    assert {round(sum(t.values()), 12) for _, t in rec.records} <= {0.0, 0.5}
    assert targets in ({}, {"SYN1/USDT": 0.25, "SYN2/USDT": 0.25})


def mismatch(key: str, column: str, mode: str) -> AuditResult:
    m = Mismatch(
        pd.Timestamp("2022-03-01", tz="UTC"),
        pd.Timestamp("2022-03-01", tz="UTC"),
        key,
        column,
        0.5,
        0.0,
        mode,  # type: ignore[arg-type]
    )
    return AuditResult({"n_bars_checked": 3, "passed": False, "first_mismatch_ts": None}, m)


@pytest.mark.parametrize(
    ("key", "column", "mode", "text"),
    [
        (
            "targets",
            "BTC/USDT",
            "truncate",
            "target weight BTC/USDT at 2022-03-01T00:00:00+00:00 changed from 0.5 to 0.0 when "
            "the bars after 2022-03-01T00:00:00+00:00 were removed",
        ),
        (
            "equity",
            "equity",
            "perturb",
            "equity curve equity at 2022-03-01T00:00:00+00:00 changed from 0.5 to 0.0 when the "
            "bars after 2022-03-01T00:00:00+00:00 were altered",
        ),
        (
            "equity",
            "",
            "truncate",
            "equity curve at 2022-03-01T00:00:00+00:00 changed from 0.5 to 0.0 when the bars "
            "after 2022-03-01T00:00:00+00:00 were removed",
        ),
    ],
)
def test_mismatch_text(key: str, column: str, mode: str, text: str) -> None:
    assert mismatch_text(mismatch(key, column, mode)) == text


def test_mismatch_text_without_a_mismatch() -> None:
    assert (
        mismatch_text(
            AuditResult({"n_bars_checked": 0, "passed": True, "first_mismatch_ts": None}, None)
        )
        == ""
    )
