"""DataService: cache-first, incremental, validated access to bars for a universe.

A request ``(symbol, timeframe, start, end)`` is served from the parquet cache. The source is
asked only for what the cache does not hold, in three explicit cases:

- **empty cache**: fetch the whole window;
- **missing head**: the window starts before the first cached bar and before anything the source
  has already been asked for; fetch up to the first cached bar;
- **missing tail**: the window ends after the last cached bar and after anything the source has
  already been asked for; fetch from the bar after the last cached one.

A bar that has not closed yet at ``now`` is never requested or cached, and the manifest records
how far the source has been asked (``covered_from`` and ``covered_to``), so a second identical
request makes zero source calls even when the provider had nothing more to give.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

import numpy as np
import pandas as pd

from kestrel.clock import ensure_utc
from kestrel.config import TIMEFRAME_SECONDS, DataConfig
from kestrel.data.cache import Manifest, ParquetCache
from kestrel.data.calendar import expected_bars, last_closed_bar, utc_grid
from kestrel.data.fetchers import BarSource, make_source
from kestrel.data.schema import (
    FILLED_COLUMN,
    attach_meta,
    check_ohlcv,
    find_gaps,
    validate_ohlcv,
)
from kestrel.errors import ConfigError, DataError
from kestrel.logsetup import get_logger

log = get_logger(__name__)

Purpose = Literal["research", "live"]
_ONE_SECOND = timedelta(seconds=1)


@dataclass(frozen=True)
class CrossCheckResult:
    """How far one source's closes stray from another's over a window (I10).

    Attributes:
        symbol: Symbol checked (in this service's format).
        timeframe: Bar size.
        source: This service's source name.
        other: The other source's name.
        compared: Bars present in both sources (filled bars excluded).
        divergent: Bars whose closes differ by more than ``tolerance``.
        fraction: ``divergent / compared`` (0.0 when nothing was compared).
        tolerance: Relative difference threshold, e.g. 0.005 for 0.5%.
        worst_ts: Bar with the largest relative difference, ISO 8601 UTC, or ``None``.
        worst_diff: That relative difference.
    """

    symbol: str
    timeframe: str
    source: str
    other: str
    compared: int
    divergent: int
    fraction: float
    tolerance: float
    worst_ts: str | None
    worst_diff: float

    def to_dict(self) -> dict[str, Any]:
        """Plain-JSON form for ``kestrel data check --json``."""
        return asdict(self)


class DataService:
    """Turn ``(market, symbol, timeframe, start, end)`` into a clean cached frame."""

    def __init__(
        self,
        source: BarSource,
        cache: ParquetCache,
        *,
        allow_gaps: bool = False,
        market: str,
        purpose: Purpose = "research",
        cross_check_tolerance: float = 0.005,
    ) -> None:
        """Create a service over one source and one cache.

        Args:
            source: Where missing bars come from.
            cache: The parquet cache and manifest.
            allow_gaps: Forward-fill gaps (marked in a ``filled`` column) instead of raising.
            market: ``crypto`` or ``equities``.
            purpose: ``research`` or ``live``. A research-only source (yfinance) refuses
                ``live``.
            cross_check_tolerance: Default tolerance of :meth:`cross_check`.

        Raises:
            ConfigError: If a research-only source is built for a live purpose.
        """
        self.source = source
        self.cache = cache
        self.allow_gaps = allow_gaps
        self.market = market
        self.purpose: Purpose = purpose
        self.cross_check_tolerance = cross_check_tolerance
        self.fetch_calls = 0
        """Source calls made by this service (a second identical request adds none)."""
        self.fetch_log: list[tuple[str, str, str]] = []
        """``(case, symbol, timeframe)`` per source call; case: ``empty``, ``head`` or ``tail``."""
        self.filled_bars: dict[str, int] = {}
        """Per series key (``market/symbol/timeframe``): bars forward-filled in the last load."""
        self.served: set[str] = set()
        """Series keys this service has returned bars for (see :meth:`fingerprint`)."""
        self._check_purpose(None)

    @classmethod
    def from_config(
        cls,
        cfg: DataConfig,
        market: str,
        *,
        root: Path | None = None,
        alpaca_key: tuple[str, str] | None = None,
        purpose: Purpose = "research",
    ) -> DataService:
        """Build a service from config, choosing the source by ``cfg.source``.

        Args:
            cfg: The ``data`` section of a run config.
            market: ``crypto`` or ``equities``.
            root: Base directory for relative cache, manifest and fixture paths (default: cwd).
            alpaca_key: ``(key id, secret)`` when the source is Alpaca.
            purpose: ``research`` or ``live``.

        Returns:
            The service.

        Raises:
            ConfigError: For a source that does not serve the market, a missing key, or
                yfinance with ``purpose="live"``.
        """
        base = root or Path.cwd()
        cache_dir = cfg.cache_dir if cfg.cache_dir.is_absolute() else base / cfg.cache_dir
        manifest_path = (
            cfg.manifest_path if cfg.manifest_path.is_absolute() else base / cfg.manifest_path
        )
        fixtures = cfg.fixtures_dir or Path("tests/fixtures")
        if cfg.source == "yfinance" and purpose == "live":
            raise ConfigError("yfinance is research-only; it never serves a live run")
        source = make_source(
            cfg.source,
            market,
            exchange=cfg.exchange,
            rate_per_second=cfg.rate_limit_per_second,
            alpaca_key=alpaca_key,
            fixtures_dir=fixtures if fixtures.is_absolute() else base / fixtures,
        )
        cache = ParquetCache(cache_dir, Manifest(manifest_path), cfg.max_partition_mb)
        return cls(
            source,
            cache,
            allow_gaps=cfg.allow_gaps,
            market=market,
            purpose=purpose,
            cross_check_tolerance=cfg.cross_check_tolerance,
        )

    # ------------------------------------------------------------------ purpose

    def _check_purpose(self, purpose: Purpose | None) -> None:
        live = "live" in (self.purpose, purpose)
        if live and getattr(self.source, "research_only", False):
            raise ConfigError(
                f"{self.source.name} is research-only; it never serves a live run "
                "(use alpaca for equities)"
            )

    # ------------------------------------------------------------------ fetching

    def _fetch(
        self, symbol: str, timeframe: str, start: datetime, end: datetime, case: str = "tail"
    ) -> pd.DataFrame:
        if end < start:
            return pd.DataFrame()
        self.fetch_calls += 1
        self.fetch_log.append((case, symbol, timeframe))
        log.info(
            "fetch",
            case=case,
            source=self.source.name,
            symbol=symbol,
            timeframe=timeframe,
            start=start.isoformat(),
            end=end.isoformat(),
        )
        return self.source.fetch(symbol, timeframe, start, end)

    def _expects_bars(self, timeframe: str, start: datetime, end: datetime) -> bool:
        """Whether the calendar expects at least one bar in ``[start, end]``."""
        if end < start:
            return False
        expected = expected_bars(self.market, timeframe, start, end)
        if expected is None:
            # Intraday equities: the calendar cannot list the bars, but intraday bars open on UTC
            # boundaries, so a window holding a boundary (a one-bar tail included) may hold one.
            return len(utc_grid(start, end, timeframe)) > 0
        return len(expected) > 0

    def _sync(
        self, symbol: str, timeframe: str, s: datetime, e: datetime, now: datetime
    ) -> pd.DataFrame:
        """Bring the cache up to date for ``[s, e]`` and return the whole cached series."""
        latest = last_closed_bar(self.market, timeframe, now).to_pydatetime()
        e_eff = min(e, latest)
        cached = self.cache.read(self.market, symbol, timeframe)
        entry = self.cache.manifest.get(self.market, symbol, timeframe)
        if e_eff < s:
            return cached
        step = timedelta(seconds=TIMEFRAME_SECONDS[timeframe])
        plans: list[tuple[str, datetime, datetime]] = []
        if cached.empty:
            plans.append(("empty", s, e_eff))
        else:
            first = pd.Timestamp(cached.index[0]).to_pydatetime()
            last = pd.Timestamp(cached.index[-1]).to_pydatetime()
            lo, hi = first, last
            if entry is not None and entry.covered_from:
                lo = min(lo, pd.Timestamp(entry.covered_from).to_pydatetime())
            if entry is not None and entry.covered_to:
                hi = max(hi, pd.Timestamp(entry.covered_to).to_pydatetime())
            if s < lo and self._expects_bars(timeframe, s, lo - _ONE_SECOND):
                plans.append(("head", s, lo - _ONE_SECOND))
            if e_eff > hi and self._expects_bars(timeframe, hi + step, e_eff):
                plans.append(("tail", hi + step, e_eff))
        if not plans:
            return cached
        fetched: list[pd.DataFrame] = []
        for case, a, b in plans:
            fetched.append(self._fetch(symbol, timeframe, a, b, case))
        new = (
            pd.concat([f for f in fetched if not f.empty])
            if any(not f.empty for f in fetched)
            else pd.DataFrame()
        )
        cov_from = min(a for _, a, _ in plans)
        cov_to = max(b for _, _, b in plans)
        if not new.empty:
            new = new[~new.index.duplicated(keep="last")].sort_index()
            idx = pd.DatetimeIndex(new.index)
            keep = idx <= pd.Timestamp(e_eff)
            if not cached.empty:
                keep &= (idx < cached.index[0]) | (idx > cached.index[-1])
            new = new[keep]
        if new.empty:
            if cached.empty:
                return cached
            self.cache.record_coverage(
                self.market, symbol, timeframe, covered_from=cov_from, covered_to=cov_to
            )
            return cached
        new = check_ohlcv(attach_meta(new, symbol, self.market, timeframe))
        self.cache.append(
            new,
            source=self.source.name,
            now=now,
            covered_from=cov_from,
            covered_to=cov_to,
        )
        merged = pd.concat([cached, new]) if not cached.empty else new
        return merged.sort_index()

    def get_bars(
        self,
        symbol: str,
        timeframe: str,
        start: datetime,
        end: datetime,
        *,
        now: datetime | None = None,
        purpose: Purpose = "research",
    ) -> pd.DataFrame:
        """Return validated bars in ``[start, end]``, fetching only what the cache lacks.

        Args:
            symbol: Symbol in the source's format.
            timeframe: Bar size.
            start: Window start (UTC).
            end: Window end (UTC, inclusive). Bars still forming at ``now`` are left out.
            now: The current time (UTC) for the manifest and the last closed bar; defaults to
                the wall clock.
            purpose: ``live`` refuses a research-only source (yfinance).

        Returns:
            A canonical, validated frame. With ``allow_gaps`` it has a boolean ``filled`` column.

        Raises:
            DataError: If no bars exist in the window, or validation fails.
            ConfigError: If a research-only source is asked to serve a live run.
        """
        self._check_purpose(purpose)
        s, e = ensure_utc(start), ensure_utc(end)
        if e < s:
            raise DataError(f"window end {e} is before start {s}")
        stamp = ensure_utc(now) if now is not None else datetime.now(tz=UTC)
        series = self._sync(symbol, timeframe, s, e, stamp)
        key = Manifest.key(self.market, symbol, timeframe)
        idx = pd.DatetimeIndex(series.index)
        window = series[(idx >= pd.Timestamp(s)) & (idx <= pd.Timestamp(e))]
        if window.empty:
            raise DataError(f"no bars for {symbol} {timeframe} between {s} and {e}")
        out = validate_ohlcv(
            window, timeframe=timeframe, market=self.market, allow_gaps=self.allow_gaps
        )
        self.served.add(key)
        self.filled_bars[key] = int(out[FILLED_COLUMN].sum()) if FILLED_COLUMN in out else 0
        return out

    def get_universe_bars(
        self,
        symbols: Sequence[str],
        timeframe: str,
        start: datetime,
        end: datetime,
        *,
        now: datetime | None = None,
        purpose: Purpose = "research",
    ) -> dict[str, pd.DataFrame]:
        """Fetch every symbol; a symbol with no data raises ``DataError`` naming it."""
        out: dict[str, pd.DataFrame] = {}
        for symbol in symbols:
            out[symbol] = self.get_bars(symbol, timeframe, start, end, now=now, purpose=purpose)
        return out

    # ------------------------------------------------------------------ provenance

    def fingerprint(self, keys: Sequence[str] | None = None) -> str:
        """SHA-256 of the cached data behind the series this service served (for ``run.json``).

        Args:
            keys: Series keys; the ones served so far when omitted.

        Returns:
            :meth:`Manifest.fingerprint` over those series.
        """
        return self.cache.manifest.fingerprint(sorted(self.served) if keys is None else keys)

    def data_manifest(self) -> list[dict[str, Any]]:
        """One row per served series for the report: source, rows, extent, hash, filled bars."""
        rows: list[dict[str, Any]] = []
        for key in sorted(self.served):
            entry = self.cache.manifest.entries.get(key)
            rows.append(
                {
                    "series": key,
                    "source": entry.source if entry else None,
                    "rows": entry.rows if entry else 0,
                    "first": entry.first_ts if entry else None,
                    "last": entry.last_ts if entry else None,
                    "sha256": entry.sha256 if entry else None,
                    "filled": self.filled_bars.get(key, 0),
                }
            )
        return rows

    # ------------------------------------------------------------------ checks

    def cross_check(
        self,
        symbol: str,
        timeframe: str,
        start: datetime,
        end: datetime,
        other: DataService | BarSource,
        *,
        tolerance: float | None = None,
        other_symbol: str | None = None,
        now: datetime | None = None,
    ) -> CrossCheckResult:
        """Compare closes against a second public source (I10). Read-only: places no orders.

        Args:
            symbol: Symbol in this service's format.
            timeframe: Bar size.
            start: Window start (UTC).
            end: Window end (UTC, inclusive).
            other: A second service (its own cache) or a bare source (not cached).
            tolerance: Relative close difference that counts as divergent; defaults to
                ``data.cross_check_tolerance`` (0.5%).
            other_symbol: The symbol in the other source's format, if different.
            now: The current time (UTC); defaults to the wall clock.

        Returns:
            A :class:`CrossCheckResult`.
        """
        tol = self.cross_check_tolerance if tolerance is None else tolerance
        mine = self.get_bars(symbol, timeframe, start, end, now=now)
        sym_b = other_symbol or symbol
        if isinstance(other, DataService):
            theirs = other.get_bars(sym_b, timeframe, start, end, now=now)
            other_name = other.source.name
        else:
            raw = other.fetch(sym_b, timeframe, ensure_utc(start), ensure_utc(end))
            theirs = check_ohlcv(raw) if not raw.empty else raw
            other_name = other.name
        a = _real_closes(mine)
        b = _real_closes(theirs)
        common = a.index.intersection(b.index)
        if len(common) == 0:
            return CrossCheckResult(
                symbol, timeframe, self.source.name, other_name, 0, 0, 0.0, tol, None, 0.0
            )
        diff = ((b.loc[common] - a.loc[common]).abs() / a.loc[common]).astype("float64")
        divergent = int((diff > tol).sum())
        worst = pd.DatetimeIndex(diff.index)[int(np.argmax(diff.to_numpy()))]
        return CrossCheckResult(
            symbol=symbol,
            timeframe=timeframe,
            source=self.source.name,
            other=other_name,
            compared=len(common),
            divergent=divergent,
            fraction=divergent / len(common),
            tolerance=tol,
            worst_ts=worst.isoformat(),
            worst_diff=float(diff.max()),
        )

    def check(self) -> list[dict[str, object]]:
        """Validate every cached series and report gaps; used by ``kestrel data check``."""
        rows: list[dict[str, object]] = []
        for market, symbol, timeframe in self.cache.series():
            try:
                frame = self.cache.read(market, symbol, timeframe)
            except (OSError, ValueError) as exc:
                # A file that no longer parses (pyarrow raises ArrowInvalid, a ValueError) is
                # reported for its own series instead of stopping the check for every series.
                first_line = (str(exc).strip().splitlines() or [type(exc).__name__])[0]
                rows.append(
                    {
                        "market": market,
                        "symbol": symbol,
                        "timeframe": timeframe,
                        "rows": 0,
                        "first": None,
                        "last": None,
                        "status": "unreadable",
                        "detail": first_line,
                    }
                )
                continue
            status = "ok"
            detail = ""
            try:
                validate_ohlcv(frame, timeframe=timeframe, market=market, allow_gaps=True)
                gaps = find_gaps(pd.DatetimeIndex(frame.index), timeframe, market)
                if gaps.has_gaps:
                    status = "gaps"
                    detail = (
                        f"{gaps.n_gaps} gap(s), {gaps.n_missing} missing bar(s), largest "
                        f"{gaps.largest_bars}, first {gaps.locations[0]}"
                    )
                entry = self.cache.manifest.get(market, symbol, timeframe)
                if (
                    entry is not None
                    and entry.files
                    and not self.cache.verify(market, symbol, timeframe)
                ):
                    status = "hash_mismatch"
                    detail = "file bytes differ from the manifest's sha256"
            except DataError as exc:
                status = "invalid"
                detail = str(exc)
            rows.append(
                {
                    "market": market,
                    "symbol": symbol,
                    "timeframe": timeframe,
                    "rows": len(frame),
                    "first": frame.index[0].isoformat() if len(frame) else None,
                    "last": frame.index[-1].isoformat() if len(frame) else None,
                    "status": status,
                    "detail": detail,
                }
            )
        return rows


def _real_closes(frame: pd.DataFrame) -> pd.Series:
    """Closes of the bars a source really returned (filled bars dropped)."""
    if frame.empty:
        return pd.Series(dtype="float64")
    closes = frame["close"].astype("float64")
    if FILLED_COLUMN in frame.columns:
        closes = closes[~frame[FILLED_COLUMN].astype(bool)]
    return closes
