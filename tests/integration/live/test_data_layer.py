"""D21: the live loop reads bars through the data layer, never from the adapter.

Spec 13, step 3: fetch the latest bars incrementally through the data layer (the cached,
validated path the backtester uses), and verify the newest bar is the expected one.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any

import pandas as pd
import pytest

from kestrel.data.cache import Manifest, ParquetCache
from kestrel.data.calendar import last_closed_bar
from kestrel.data.service import DataService
from kestrel.errors import AdapterError, ConfigError
from kestrel.live.feed import FrameSource
from kestrel.live.runner import LiveRunner
from tests.unit.live.live_rig import RUN_ID, SYMBOLS, Rig, frame_data


class WatchedSource(FrameSource):
    """A ``FrameSource`` that records each request with the simulated time it was made at."""

    def __init__(self, frames: dict[str, pd.DataFrame], market: str, clock: Any) -> None:
        super().__init__(frames, market)
        self.clock = clock
        self.requests: list[tuple[str, datetime, datetime, pd.Timestamp | None]] = []

    def fetch(self, symbol: str, timeframe: str, start: datetime, end: datetime) -> pd.DataFrame:
        out = super().fetch(symbol, timeframe, start, end)
        newest = pd.Timestamp(out.index[-1]) if len(out) else None
        self.requests.append((symbol, self.clock.now(), end, newest))
        return out


def data_of(runner: LiveRunner) -> DataService | None:
    return runner.data


def test_d21_live_bars_come_through_the_data_layer(tmp_path: Path) -> None:
    rig = Rig(tmp_path, prefill=False)
    try:
        source = WatchedSource(rig.frames, "crypto", rig.clock)
        rig.data = frame_data(
            rig.cfg, rig.frames, tmp_path / "cache2", prefill=False, source=source
        )
        rig.runner.data = rig.data

        def no_bars(*_a: Any, **_k: Any) -> pd.DataFrame:
            raise AdapterError("the live loop must not read bars from the broker")

        rig.mock.get_bars = no_bars  # type: ignore[method-assign]
        summaries = rig.cycle(6)

        assert [s["status"] for s in summaries] == ["ok"] * 6
        assert "get_bars" not in rig.mock.calls
        assert rig.data.purpose == "live"
        # One full window per symbol, then only the new tail, cycle after cycle.
        cases = [case for case, _, _ in rig.data.fetch_log]
        assert cases == ["empty"] * len(SYMBOLS) + ["tail"] * len(SYMBOLS) * 5
        assert source.calls == len(SYMBOLS) * 6
        # Never a bar that had not closed at the simulated time (the frames run days ahead).
        for _symbol, now, _end, newest in source.requests:
            assert newest is not None and newest <= last_closed_bar("crypto", "1h", now)
        # Each cycle acted on the bar that had just closed.
        for s in summaries:
            assert s["acted_bar_ts"] == s["bar_ts"] == s["data_bar_ts"]
        cached = rig.data.cache.read("crypto", SYMBOLS[0], "1h")
        assert pd.Timestamp(cached.index[-1]).to_pydatetime() == rig.runner._last_acted_bar
    finally:
        rig.close()


def test_a_research_only_source_never_serves_a_live_run(tmp_path: Path) -> None:
    class ResearchOnly(FrameSource):
        name = "yfinance-like"
        research_only = True

    rig = Rig(tmp_path)
    try:
        cache = ParquetCache(tmp_path / "c", Manifest(tmp_path / "c" / "m.json"))
        with pytest.raises(ConfigError, match="research-only"):
            DataService(ResearchOnly({}, "crypto"), cache, market="crypto", purpose="live")
        rig.runner.data = DataService(ResearchOnly({}, "crypto"), cache, market="crypto")
        with pytest.raises(ConfigError, match="research-only; it never serves a live run"):
            rig.runner.start()
        assert rig.raw("SELECT COUNT(*) FROM runs")[0][0] == 0  # refused before anything
        assert rig.mock.calls == []
        cfg = rig.cfg.model_copy(deep=True)
        cfg.data.source = "yfinance"
        with pytest.raises(ConfigError, match="research-only"):
            DataService.from_config(cfg.data, "equities", root=tmp_path, purpose="live")
    finally:
        rig.close()


def test_by_default_the_runner_builds_the_configured_data_layer_for_live(tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    try:
        rig.runner.data = None
        rig.cfg.data.cache_dir = tmp_path / "default-cache"
        rig.cfg.data.manifest_path = tmp_path / "default-cache" / "manifest.json"
        summary = rig.cycle()[0]
        data = data_of(rig.runner)
        assert data is not None and data.purpose == "live"
        assert data.source.name == "synthetic"  # the config's source (preset "synthetic")
        assert summary["status"] == "ok" and "get_bars" not in rig.mock.calls
        assert (tmp_path / "default-cache" / "manifest.json").is_file()
        assert rig.runner.store.last_cycle(RUN_ID) is not None
    finally:
        rig.close()
