"""``DataService``: cache first, incremental, validated (``kestrel.data.service``), spec section 6.

Incremental fetch asks the source only for what the cache lacks (the whole window, the head or
the tail); a second identical request makes zero source calls; a bar still forming is never
requested or cached.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
import structlog

from kestrel.config import DataConfig
from kestrel.data.cache import Manifest, ParquetCache
from kestrel.data.fetchers import FixtureSource, SyntheticSource, YFinanceSource
from kestrel.data.schema import FILLED_COLUMN
from kestrel.data.service import CrossCheckResult, DataService
from kestrel.errors import ConfigError, DataError
from tests.helpers import FIXTURES_DIR
from tests.unit.data.fakes import (
    DroppingSource,
    EmptySource,
    RecordingSource,
    ScaledSource,
    WideSource,
)

NOW = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
SYM = "SYN1/USDT"


def d(text: str) -> datetime:
    value = datetime.fromisoformat(text)
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def make_cache(root: Path) -> ParquetCache:
    return ParquetCache(root / "cache", Manifest(root / "manifest.json"))


def service(root: Path, source: object | None = None, **kw: object) -> DataService:
    src = source if source is not None else SyntheticSource(market=str(kw.get("market", "crypto")))
    kw.setdefault("market", "crypto")
    return DataService(src, make_cache(root), **kw)  # type: ignore[arg-type]


# --------------------------------------------------------------------------- incremental fetch


def test_fetches_only_what_the_cache_lacks(tmp_path: Path) -> None:
    src = RecordingSource()
    svc = service(tmp_path, src)
    svc.get_bars(SYM, "1d", d("2023-01-01"), d("2023-12-31"), now=NOW)
    svc.get_bars(SYM, "1d", d("2022-06-01"), d("2023-12-31"), now=NOW)
    full = svc.get_bars(SYM, "1d", d("2022-06-01"), d("2024-06-30"), now=NOW)
    assert [case for case, _, _ in svc.fetch_log] == ["empty", "head", "tail"]
    assert src.windows == [
        (d("2023-01-01"), d("2023-12-31")),
        (d("2022-06-01"), d("2022-12-31T23:59:59")),  # up to the first cached bar
        (d("2024-01-01"), d("2024-06-30")),  # from the bar after the last
    ]
    assert len(full) == 761 and full.index[0] == pd.Timestamp("2022-06-01", tz="UTC")
    # Repeat, inner and second-process requests make zero source calls.
    again = svc.get_bars(SYM, "1d", d("2022-06-01"), d("2024-06-30"), now=NOW)
    inside = svc.get_bars(SYM, "1d", d("2023-02-01"), d("2023-03-01"), now=NOW)
    assert svc.fetch_calls == 3 and src.calls == 3
    assert again.equals(full) and len(inside) == 29
    other_src = RecordingSource()
    other = service(tmp_path, other_src)
    other.get_bars(SYM, "1d", d("2022-06-01"), d("2024-06-30"), now=NOW)
    assert other.fetch_calls == 0 and other_src.calls == 0
    # The cache assembled from three fetches equals one fetch of the whole window.
    one_shot = SyntheticSource().fetch(SYM, "1d", d("2022-06-01"), d("2024-06-30"))
    np.testing.assert_array_equal(one_shot["close"].to_numpy(), full["close"].to_numpy())


def test_head_and_tail_in_one_request(tmp_path: Path) -> None:
    svc = service(tmp_path)
    svc.get_bars(SYM, "1d", d("2023-03-01"), d("2023-03-31"), now=NOW)
    out = svc.get_bars(SYM, "1d", d("2023-02-01"), d("2023-04-30"), now=NOW)
    assert [case for case, _, _ in svc.fetch_log] == ["empty", "head", "tail"]
    assert len(out) == 89


def test_a_forming_bar_is_never_served_or_cached(tmp_path: Path) -> None:
    svc = service(tmp_path)
    out = svc.get_bars(SYM, "1d", d("2026-12-01"), d("2027-01-31"), now=NOW)
    assert out.index[-1] == pd.Timestamp("2026-12-09", tz="UTC")  # the 10th is still forming
    calls = svc.fetch_calls
    svc.get_bars(SYM, "1d", d("2026-12-01"), d("2027-01-31"), now=NOW)
    assert svc.fetch_calls == calls
    later = svc.get_bars(SYM, "1d", d("2026-12-01"), d("2027-01-31"), now=NOW + timedelta(days=2))
    assert later.index[-1] == pd.Timestamp("2026-12-11", tz="UTC")
    assert svc.fetch_log[-1][0] == "tail"
    with pytest.raises(DataError, match="no bars for SYN1/USDT 1d"):
        svc.get_bars(SYM, "1d", d("2026-12-20"), d("2026-12-31"), now=NOW)


def test_weekend_and_holiday_windows_never_fetch_for_equities(tmp_path: Path) -> None:
    svc = service(tmp_path, market="equities")
    svc.get_bars("AAPL", "1d", d("2025-01-21"), d("2025-06-06"), now=NOW)  # Tue to Fri
    svc.get_bars("AAPL", "1d", d("2025-01-18"), d("2025-06-08"), now=NOW)  # Sat to Sun
    # Saturday, Sunday and Martin Luther King Day (Monday 20 January) hold no session.
    assert svc.fetch_calls == 1
    svc.get_bars("AAPL", "1d", d("2025-01-17"), d("2025-06-10"), now=NOW)  # a real head and tail
    assert [case for case, _, _ in svc.fetch_log] == ["empty", "head", "tail"]


def test_intraday_equities_one_bar_tail_is_fetched(tmp_path: Path) -> None:
    # Intraday bars sit on UTC boundaries (kestrel.data.calendar); the calendar cannot list
    # intraday equities bars, but a window holding one bar open time still needs a request.
    src = RecordingSource("equities")
    svc = service(tmp_path, src, market="equities")
    first = svc.get_bars("AAPL", "1h", d("2025-07-02T14:00:00"), d("2025-07-02T18:00:00"), now=NOW)
    assert len(first) == 5
    tail = svc.get_bars("AAPL", "1h", d("2025-07-02T14:00:00"), d("2025-07-02T19:00:00"), now=NOW)
    assert src.calls == 2 and src.windows[-1] == (
        d("2025-07-02T19:00:00"),
        d("2025-07-02T19:00:00"),
    )
    assert len(tail) == 6 and tail.index[-1] == pd.Timestamp("2025-07-02 19:00", tz="UTC")
    # Half a bar more holds no new bar open time: no request.
    svc.get_bars("AAPL", "1h", d("2025-07-02T14:00:00"), d("2025-07-02T19:30:00"), now=NOW)
    assert src.calls == 2
    head = svc.get_bars("AAPL", "1h", d("2025-07-02T13:00:00"), d("2025-07-02T19:30:00"), now=NOW)
    assert src.calls == 3 and len(head) == 7


def test_an_empty_head_is_remembered(tmp_path: Path) -> None:
    src = RecordingSource()
    svc = service(tmp_path, src)
    svc.get_bars(SYM, "1d", d("2024-01-01"), d("2024-01-31"), now=NOW)
    entry = svc.cache.manifest.get("crypto", SYM, "1d")
    assert entry is not None and entry.covered_from == "2024-01-01T00:00:00+00:00"
    # A provider with nothing before the cache: the head is asked once, then remembered.
    empty_head = DataService(EmptySource(), svc.cache, market="crypto")
    empty_head.get_bars(SYM, "1d", d("2023-12-01"), d("2024-01-31"), now=NOW)
    empty_head.get_bars(SYM, "1d", d("2023-12-01"), d("2024-01-31"), now=NOW)
    assert empty_head.fetch_calls == 1
    entry = svc.cache.manifest.get("crypto", SYM, "1d")
    assert entry is not None and entry.covered_from == "2023-12-01T00:00:00+00:00"
    assert entry.first_ts == "2024-01-01T00:00:00+00:00"  # nothing exists before it


def test_an_empty_provider_on_an_empty_cache_raises(tmp_path: Path) -> None:
    svc = service(tmp_path, EmptySource())
    with pytest.raises(DataError, match="no bars for"):
        svc.get_bars(SYM, "1d", d("2024-01-01"), d("2024-01-31"), now=NOW)
    assert not (tmp_path / "manifest.json").exists()


def test_bars_outside_the_plan_are_filtered(tmp_path: Path) -> None:
    svc = service(tmp_path, WideSource())
    svc.get_bars(SYM, "1d", d("2024-01-10"), d("2024-01-20"), now=NOW)
    cached = svc.cache.read("crypto", SYM, "1d")
    # The week before is kept (the head is real data); nothing past the window's end is cached.
    assert cached.index[0] == pd.Timestamp("2024-01-03", tz="UTC")
    assert cached.index[-1] == pd.Timestamp("2024-01-20", tz="UTC")
    svc.get_bars(SYM, "1d", d("2024-01-10"), d("2024-01-25"), now=NOW)
    cached = svc.cache.read("crypto", SYM, "1d")
    assert cached.index[-1] == pd.Timestamp("2024-01-25", tz="UTC")
    assert cached.index.is_unique and len(cached) == 23


def test_provider_pages_out_of_order_are_cached_in_order(tmp_path: Path) -> None:
    # Ordering a provider's own pages is normalisation; serving bars out of order is not allowed.
    svc = service(tmp_path, RecordingSource(reverse=True))
    out = svc.get_bars(SYM, "1d", d("2024-01-01"), d("2024-01-31"), now=NOW)
    assert out.index.is_monotonic_increasing and len(out) == 31
    out = svc.get_bars(SYM, "1d", d("2023-12-01"), d("2024-02-29"), now=NOW)
    assert out.index.is_monotonic_increasing and len(out) == 91
    assert svc.cache.read("crypto", SYM, "1d").index.is_monotonic_increasing


def test_bad_windows(tmp_path: Path) -> None:
    svc = service(tmp_path)
    with pytest.raises(DataError, match="before start"):
        svc.get_bars(SYM, "1d", d("2024-02-01"), d("2024-01-01"), now=NOW)
    with pytest.raises(ConfigError):
        svc.get_bars(SYM, "1d", datetime(2024, 1, 1), d("2024-01-31"), now=NOW)
    out = svc.get_bars(SYM, "1d", d("2024-01-01"), d("2024-01-02"))  # now: the wall clock
    assert len(out) == 2


# ------------------------------------------------------------------------ gaps through the service


def test_gaps_raise_unless_allowed_and_filled_bars_are_never_cached(tmp_path: Path) -> None:
    drop = {pd.Timestamp("2024-03-05", tz="UTC"), pd.Timestamp("2024-03-06", tz="UTC")}
    strict = service(tmp_path / "strict", DroppingSource("crypto", drop))
    with pytest.raises(DataError, match=r"1 gap.*2 missing.*Set data\.allow_gaps: true"):
        strict.get_bars(SYM, "1d", d("2024-03-01"), d("2024-03-31"), now=NOW)
    svc = service(tmp_path / "lenient", DroppingSource("crypto", drop), allow_gaps=True)
    with structlog.testing.capture_logs():
        got = svc.get_bars(SYM, "1d", d("2024-03-01"), d("2024-03-31"), now=NOW)
    key = "crypto/SYN1/USDT/1d"
    assert len(got) == 31 and int(got[FILLED_COLUMN].sum()) == 2
    assert svc.filled_bars[key] == 2
    stored = pd.read_parquet(tmp_path / "lenient" / "cache" / "crypto" / "SYN1_USDT" / "1d.parquet")
    assert FILLED_COLUMN not in stored.columns and len(stored) == 29
    (row,) = svc.data_manifest()
    assert row["series"] == key and row["filled"] == 2 and row["rows"] == 29
    assert row["source"] == "synthetic-holes"
    clean = svc.get_bars("SYN2/USDT", "1d", d("2024-03-10"), d("2024-03-20"), now=NOW)
    assert not clean[FILLED_COLUMN].any() and svc.filled_bars["crypto/SYN2/USDT/1d"] == 0


# --------------------------------------------------------------------------- purpose and config


def test_research_only_source_never_serves_live(tmp_path: Path) -> None:
    with structlog.testing.capture_logs():
        yf = YFinanceSource(download=lambda *a, **k: pd.DataFrame())
    svc = DataService(yf, make_cache(tmp_path), market="equities")
    with pytest.raises(ConfigError, match="research-only"):
        svc.get_bars("AAPL", "1d", d("2024-01-02"), d("2024-01-31"), purpose="live")
    with pytest.raises(ConfigError, match="research-only"):
        svc.get_universe_bars(["AAPL"], "1d", d("2024-01-02"), d("2024-01-31"), purpose="live")
    with pytest.raises(ConfigError, match="research-only"):
        DataService(yf, make_cache(tmp_path), market="equities", purpose="live")
    with pytest.raises(ConfigError, match="research-only"):
        DataService.from_config(
            DataConfig(source="yfinance"), "equities", root=tmp_path, purpose="live"
        )
    live = service(tmp_path / "live", purpose="live")  # synthetic may serve live
    assert live.purpose == "live"


def test_from_config_builds_paths_relative_to_root(tmp_path: Path) -> None:
    svc = DataService.from_config(
        DataConfig(source="synthetic", allow_gaps=True), "crypto", root=tmp_path
    )
    assert svc.cache.root == tmp_path / "data" / "cache"
    assert svc.cache.manifest.path == tmp_path / "data" / "manifest.json"
    assert svc.allow_gaps and svc.market == "crypto" and svc.cross_check_tolerance == 0.005
    assert svc.cache.max_partition_bytes == 50 * 1024 * 1024
    absolute = DataConfig(
        source="fixtures",
        cache_dir=tmp_path / "abs_cache",
        manifest_path=tmp_path / "abs.json",
        fixtures_dir=FIXTURES_DIR,
        max_partition_mb=7,
    )
    fx = DataService.from_config(absolute, "equities", root=tmp_path / "elsewhere")
    assert fx.cache.root == tmp_path / "abs_cache" and fx.cache.max_partition_bytes == 7 << 20
    assert isinstance(fx.source, FixtureSource) and fx.source.root == FIXTURES_DIR
    frame = fx.get_bars("AAPL", "1d", d("2024-01-01"), d("2024-01-31"), now=NOW)
    assert len(frame) == 21  # January 2024 NYSE sessions
    relative = DataService.from_config(DataConfig(source="fixtures"), "crypto", root=tmp_path)
    assert isinstance(relative.source, FixtureSource)
    assert relative.source.root == tmp_path / "tests" / "fixtures"
    cwd = DataService.from_config(DataConfig(source="synthetic"), "crypto")
    assert cwd.cache.root == Path.cwd() / "data" / "cache"


def test_universe_bars_name_the_failing_symbol(tmp_path: Path) -> None:
    svc = DataService.from_config(
        DataConfig(source="fixtures", fixtures_dir=FIXTURES_DIR), "crypto", root=tmp_path
    )
    out = svc.get_universe_bars(
        ["BTC/USDT", "ETH/USDT"], "1d", d("2024-01-01"), d("2024-01-31"), now=NOW
    )
    assert list(out) == ["BTC/USDT", "ETH/USDT"] and all(len(f) == 31 for f in out.values())
    with pytest.raises(DataError, match="DOGE/USDT"):
        svc.get_universe_bars(
            ["BTC/USDT", "DOGE/USDT"], "1d", d("2024-01-01"), d("2024-01-31"), now=NOW
        )


# --------------------------------------------------------------------------- provenance


def test_fingerprint_and_data_manifest_cover_what_was_served(tmp_path: Path) -> None:
    a, b = service(tmp_path / "a"), service(tmp_path / "b")
    a.get_universe_bars([SYM, "SYN2/USDT"], "1d", d("2024-01-01"), d("2024-12-31"), now=NOW)
    b.get_universe_bars(
        [SYM, "SYN2/USDT"], "1d", d("2024-01-01"), d("2024-12-31"), now=NOW + timedelta(hours=3)
    )
    assert a.fingerprint() == b.fingerprint() == a.cache.manifest.fingerprint()
    assert a.fingerprint(["crypto/SYN1/USDT/1d"]) != a.fingerprint()
    rows = a.data_manifest()
    assert [r["series"] for r in rows] == ["crypto/SYN1/USDT/1d", "crypto/SYN2/USDT/1d"]
    entry = a.cache.manifest.get("crypto", SYM, "1d")
    assert entry is not None
    assert rows[0] == {
        "series": "crypto/SYN1/USDT/1d",
        "source": "synthetic",
        "rows": 366,
        "first": "2024-01-01T00:00:00+00:00",
        "last": "2024-12-31T00:00:00+00:00",
        "sha256": entry.sha256,
        "filled": 0,
    }
    a.served.add("crypto/GHOST/USDT/1d")
    ghost = a.data_manifest()[0]
    assert ghost == {
        "series": "crypto/GHOST/USDT/1d",
        "source": None,
        "rows": 0,
        "first": None,
        "last": None,
        "sha256": None,
        "filled": 0,
    }


# --------------------------------------------------------------------------- cross-check (I10)


def test_cross_check_counts_divergent_closes(tmp_path: Path) -> None:
    a, b = service(tmp_path / "a"), service(tmp_path / "b")
    same = a.cross_check(SYM, "1d", d("2024-01-01"), d("2024-04-09"), b, now=NOW)
    assert (same.compared, same.divergent, same.fraction, same.worst_diff) == (100, 0, 0.0, 0.0)
    assert same.tolerance == DataConfig().cross_check_tolerance == 0.005
    assert (same.source, same.other) == ("synthetic", "synthetic")
    bare_root = tmp_path / "bare"
    bare_root.mkdir()
    diff = a.cross_check(
        SYM, "1d", d("2024-01-01"), d("2024-04-09"), ScaledSource(1.01, 10), now=NOW
    )
    assert diff.divergent == 10 and diff.fraction == pytest.approx(0.1)
    assert diff.worst_diff == pytest.approx(0.01) and diff.worst_ts is not None
    assert pd.Timestamp(diff.worst_ts).day in (1, 11, 21, 31, 10, 20, 30, 9, 19, 29)
    within = a.cross_check(
        SYM, "1d", d("2024-01-01"), d("2024-04-09"), ScaledSource(1.004, 10), now=NOW
    )
    assert within.divergent == 0
    strict = a.cross_check(
        SYM,
        "1d",
        d("2024-01-01"),
        d("2024-04-09"),
        ScaledSource(1.004, 10),
        tolerance=0.001,
        now=NOW,
    )
    assert strict.divergent == 10 and strict.tolerance == 0.001
    assert not any(bare_root.iterdir())  # a bare source is never cached
    data = diff.to_dict()
    assert set(data) == set(CrossCheckResult.__dataclass_fields__)
    assert data["other"] == "synthetic-scaled"


def test_cross_check_with_nothing_in_common(tmp_path: Path) -> None:
    a = service(tmp_path)
    none = a.cross_check(
        SYM, "1d", d("2024-01-01"), d("2024-01-31"), EmptySource(), other_symbol="XBT/USD", now=NOW
    )
    assert (none.compared, none.divergent, none.fraction, none.worst_ts) == (0, 0, 0.0, None)
    assert none.symbol == SYM and none.other == "empty"


def test_cross_check_ignores_filled_bars(tmp_path: Path) -> None:
    drop = {pd.Timestamp("2024-01-05", tz="UTC")}
    holes = service(tmp_path / "h", DroppingSource("crypto", drop), allow_gaps=True)
    other = service(tmp_path / "o")
    with structlog.testing.capture_logs():
        result = holes.cross_check(SYM, "1d", d("2024-01-01"), d("2024-01-10"), other, now=NOW)
    assert result.compared == 9 and result.divergent == 0


# --------------------------------------------------------------------------- data check


def test_check_reports_each_series(tmp_path: Path) -> None:
    drop = {pd.Timestamp("2024-01-05", tz="UTC")}
    cache = make_cache(tmp_path)
    ok = DataService(SyntheticSource(), cache, market="crypto")
    ok.get_bars("SYN1/USDT", "1d", d("2024-01-01"), d("2024-01-10"), now=NOW)
    holes = DataService(DroppingSource("crypto", drop), cache, market="crypto", allow_gaps=True)
    with structlog.testing.capture_logs():
        holes.get_bars("SYN2/USDT", "1d", d("2024-01-01"), d("2024-01-10"), now=NOW)
    ok.get_bars("SYN3/USDT", "1d", d("2024-01-01"), d("2024-01-10"), now=NOW)
    ok.get_bars("SYN4/USDT", "1d", d("2024-01-01"), d("2024-01-10"), now=NOW)
    ok.get_bars("SYN5/USDT", "1d", d("2024-01-01"), d("2024-01-10"), now=NOW)
    base = tmp_path / "cache" / "crypto"
    # Tampered bytes (still valid parquet), an unreadable file and an invalid series.
    good = ok.cache.read("crypto", "SYN3/USDT", "1d")
    good.iloc[:-1].to_parquet(base / "SYN3_USDT" / "1d.parquet")
    (base / "SYN4_USDT" / "1d.parquet").write_bytes(b"not a parquet file")
    bad = ok.cache.read("crypto", "SYN5/USDT", "1d")
    bad.loc[bad.index[3], "close"] = -1.0
    bad.to_parquet(base / "SYN5_USDT" / "1d.parquet")
    with structlog.testing.capture_logs():
        rows = {r["symbol"]: r for r in ok.check()}
    assert rows["SYN1/USDT"]["status"] == "ok" and rows["SYN1/USDT"]["rows"] == 10
    assert rows["SYN1/USDT"]["first"] == "2024-01-01T00:00:00+00:00"
    assert rows["SYN2/USDT"]["status"] == "gaps"
    assert str(rows["SYN2/USDT"]["detail"]).startswith("1 gap(s), 1 missing bar(s), largest 1")
    assert rows["SYN3/USDT"]["status"] == "hash_mismatch"
    assert rows["SYN4/USDT"]["status"] == "unreadable" and rows["SYN4/USDT"]["rows"] == 0
    assert rows["SYN4/USDT"]["detail"]
    assert rows["SYN5/USDT"]["status"] == "invalid"
    assert "non-positive price" in str(rows["SYN5/USDT"]["detail"])
    assert (
        DataService(SyntheticSource(), make_cache(tmp_path / "none"), market="crypto").check() == []
    )
