"""Build the feature frame for every symbol, once per run, with an in-memory cache.

Cache key: ``(symbol, timeframe, spec hash, n_rows, last_ts)``, plus the first timestamp and a
digest of the index and numeric columns, so a revised bar never returns stale features. The cache
is capped (least recently used entries go first) and can be emptied with
:meth:`FeatureBuilder.clear`.

Incremental append (the live loop): when a symbol's frame is a previously built frame plus one or a
few new bars at the end (the start may have moved forward, as with a sliding window), only the last
``lookback + k`` rows are recomputed and the ``k`` new rows are appended. This applies when:

- every feature in the list is a window feature: a list with a recursive smoother (EMA, MACD, ADX,
  RSI) is always recomputed in full, because a recursion restarted on a short tail does not
  reproduce the full-history value;
- the numeric values of the rows the two frames share are identical (no revised bar);
- the recomputed tail is at most half the frame; otherwise a full build costs about the same.

Rows a fresh computation would leave NaN (inside each feature's lookback from the frame's start)
are NaN in the appended result too, so both paths return the same frame (to floating-point
rounding of the rolling sums).
"""

from __future__ import annotations

import hashlib
from collections import OrderedDict
from collections.abc import Mapping

import numpy as np
import pandas as pd

from kestrel.data.schema import strip_internal
from kestrel.errors import DataError
from kestrel.features import indicators  # noqa: F401 - registers the families
from kestrel.features.cross_sectional import add_cross_sectional
from kestrel.features.registry import (
    is_recursive,
    lookback_of,
    parse_feature_name,
    resolve,
)

CacheKey = tuple[str, str, str, int, int, int, str]
"""``(symbol, timeframe, spec hash, n_rows, last_ts ns, first_ts ns, content digest)``."""

DEFAULT_MAX_ENTRIES = 256


def spec_hash(names: list[str] | tuple[str, ...]) -> str:
    """Stable short hash of a resolved feature list."""
    joined = "|".join(resolve(names))
    return hashlib.sha256(joined.encode()).hexdigest()[:12]


def build_features(
    frame: pd.DataFrame,
    requires: list[str] | tuple[str, ...],
    *,
    per_year: float = 365.0,
) -> pd.DataFrame:
    """Compute every required feature (and its dependencies) on a copy of ``frame``.

    Args:
        frame: Canonical OHLCV frame, index ascending and unique.
        requires: Feature names such as ``["sma_20", "rsi_14"]``.
        per_year: Bars per year for annualised features (``vol``, ``vol_regime``). Pass the
            market's factor, ``RunConfig.annualisation`` (365 for daily crypto, 252 for daily
            equities); the default is only a fallback.

    Returns:
        A new frame with the feature columns appended. Rows inside a feature's lookback are NaN.

    Raises:
        ConfigError: An unknown or malformed feature name.
        DataError: The index is not ascending and unique, or a needed input column is missing.
    """
    names = resolve(requires)
    _check_frame(frame, names)
    # The data layer's internal ``filled`` flag never reaches strategies (plan 02a item 3).
    out = strip_internal(frame).copy()
    for name in names:
        spec, params = parse_feature_name(name)
        out = spec.fn(out, params, float(per_year))
    return out


def _check_frame(frame: pd.DataFrame, names: list[str]) -> None:
    if not frame.index.is_monotonic_increasing or not frame.index.is_unique:
        raise DataError("feature input index must be ascending and unique")
    needed: list[str] = []
    for name in names:
        spec, _ = parse_feature_name(name)
        needed.extend(c for c in spec.inputs if c not in needed)
    missing = [c for c in needed if c not in frame.columns]
    if missing:
        raise DataError(f"feature input frame lacks columns {missing} needed by {names}")


def _numeric_columns(frame: pd.DataFrame) -> list[str]:
    return [str(c) for c, dtype in frame.dtypes.items() if dtype.kind in "fiub"]


def _index_bytes(index: pd.Index) -> bytes:
    if isinstance(index, pd.DatetimeIndex):
        return bytes(index.asi8.tobytes())
    return bytes(pd.util.hash_pandas_object(index).to_numpy().tobytes())


def _digest(frame: pd.DataFrame) -> str:
    """Digest of the index, the numeric column names and their values."""
    numeric = _numeric_columns(frame)
    h = hashlib.sha256(_index_bytes(frame.index))
    h.update("|".join(map(str, numeric)).encode())
    if numeric:
        values = np.ascontiguousarray(frame[numeric].to_numpy(dtype=float))
        h.update(values.tobytes())
    return h.hexdigest()[:16]


def _key(symbol: str, timeframe: str, shash: str, frame: pd.DataFrame) -> CacheKey:
    n = len(frame)
    last = int(pd.Timestamp(frame.index[-1]).value) if n else 0
    first = int(pd.Timestamp(frame.index[0]).value) if n else 0
    return (symbol, timeframe, shash, n, last, first, _digest(frame))


class FeatureBuilder:
    """Per-run cache of feature frames.

    Returned frames are shared with the cache: treat them as read-only.
    """

    def __init__(self, per_year: float = 365.0, *, max_entries: int = DEFAULT_MAX_ENTRIES) -> None:
        """Create an empty cache.

        Args:
            per_year: Bars per year passed to every feature (``RunConfig.annualisation``).
            max_entries: Cap on cached per-symbol frames (and, separately, on cached
                cross-sectional universes); the least recently used go first.

        Raises:
            ValueError: ``max_entries`` below 1.
        """
        if max_entries < 1:
            raise ValueError(f"max_entries must be at least 1, got {max_entries}")
        self.per_year = float(per_year)
        self.max_entries = max_entries
        self._cache: OrderedDict[CacheKey, pd.DataFrame] = OrderedDict()
        self._latest: dict[tuple[str, str, str], CacheKey] = {}
        self._xs_cache: OrderedDict[
            tuple[tuple[CacheKey, ...], tuple[str, ...]], dict[str, pd.DataFrame]
        ] = OrderedDict()
        self.hits = 0
        self.misses = 0
        self.incremental = 0
        self.evictions = 0

    # ------------------------------------------------------------------ public API

    def build(
        self,
        frames: Mapping[str, pd.DataFrame],
        requires: list[str] | tuple[str, ...],
        *,
        timeframe: str,
        cross_sectional: list[str] | None = None,
    ) -> dict[str, pd.DataFrame]:
        """Build (or fetch from cache) the feature frames for a universe.

        Args:
            frames: Per-symbol OHLCV frames.
            requires: Feature names.
            timeframe: Bar size (part of the cache key).
            cross_sectional: Columns to rank across the universe after per-symbol features
                (adds ``xs_rank_<col>`` and ``xs_z_<col>``).

        Returns:
            Per-symbol feature frames (read-only).
        """
        names = resolve(requires)
        shash = spec_hash(names)
        keys: dict[str, CacheKey] = {}
        out: dict[str, pd.DataFrame] = {}
        for sym, frame in frames.items():
            key = _key(sym, timeframe, shash, frame)
            keys[sym] = key
            cached = self._cache.get(key)
            if cached is not None:
                self.hits += 1
                self._cache.move_to_end(key)
                out[sym] = cached
                continue
            appended = self._try_append(sym, timeframe, shash, frame, names)
            if appended is not None:
                self.incremental += 1
                built = appended
            else:
                self.misses += 1
                built = build_features(frame, names, per_year=self.per_year)
            self._store(key, built)
            out[sym] = built
        if not cross_sectional:
            return out
        xs_key = (tuple(keys[s] for s in sorted(keys)), tuple(cross_sectional))
        cached_xs = self._xs_cache.get(xs_key)
        if cached_xs is not None:
            self._xs_cache.move_to_end(xs_key)
            return dict(cached_xs)
        with_xs = {s: f.copy() for s, f in out.items()}
        add_cross_sectional(with_xs, list(cross_sectional))
        self._xs_cache[xs_key] = with_xs
        while len(self._xs_cache) > self.max_entries:
            self._xs_cache.popitem(last=False)
            self.evictions += 1
        return dict(with_xs)

    @staticmethod
    def warmup(requires: list[str] | tuple[str, ...]) -> int:
        """Bars needed before every required feature is valid (see ``FeatureSpec.lookback``)."""
        return lookback_of(requires)

    def clear(self) -> None:
        """Empty the cache (counters are kept)."""
        self._cache.clear()
        self._latest.clear()
        self._xs_cache.clear()

    def __len__(self) -> int:
        """Number of cached per-symbol frames."""
        return len(self._cache)

    @property
    def stats(self) -> dict[str, int]:
        """Counters: hits, misses (full builds), incremental appends, evictions, entries."""
        return {
            "hits": self.hits,
            "misses": self.misses,
            "incremental": self.incremental,
            "evictions": self.evictions,
            "entries": len(self._cache),
        }

    # ------------------------------------------------------------------ internals

    def _store(self, key: CacheKey, built: pd.DataFrame) -> None:
        self._cache[key] = built
        self._cache.move_to_end(key)
        self._latest[key[:3]] = key
        while len(self._cache) > self.max_entries:
            old, _ = self._cache.popitem(last=False)
            if self._latest.get(old[:3]) == old:
                del self._latest[old[:3]]
            self.evictions += 1

    def _try_append(
        self, sym: str, timeframe: str, shash: str, frame: pd.DataFrame, names: list[str]
    ) -> pd.DataFrame | None:
        """Append the new rows to the latest cached frame for this symbol, or ``None``."""
        prev_key = self._latest.get((sym, timeframe, shash))
        if prev_key is None or len(frame) < 2 or is_recursive(names):
            return None
        prev = self._cache.get(prev_key)
        if prev is None or len(prev) == 0:
            return None
        pos = int(frame.index.searchsorted(prev.index[-1], side="left"))
        if pos >= len(frame) - 1 or frame.index[pos] != prev.index[-1] or pos + 1 > len(prev):
            return None
        k = len(frame) - 1 - pos  # new rows
        tail_len = lookback_of(names) + k
        if 2 * tail_len > len(frame):
            return None
        carried = prev.iloc[len(prev) - (pos + 1) :]
        if not carried.index.equals(frame.index[: pos + 1]):
            return None
        # The cached frame never has the data layer's ``filled`` column (build_features strips
        # it), so compare the stripped input or a gap-filled frame never appends (D32).
        numeric = _numeric_columns(strip_internal(frame))
        if any(c not in carried.columns for c in numeric):
            return None
        old = frame[numeric].iloc[: pos + 1].to_numpy(dtype=float)
        if not np.array_equal(old, carried[numeric].to_numpy(dtype=float), equal_nan=True):
            return None
        tail = build_features(frame.iloc[-tail_len:], names, per_year=self.per_year)
        appended = pd.concat([carried, tail.iloc[-k:]])
        # Match a fresh computation: rows inside each feature's lookback from the frame's start.
        row = np.arange(len(appended))
        for name in names:
            spec, params = parse_feature_name(name)
            blank = spec.lookback_for(params) - 1
            if blank > 0:
                for col in spec.outputs_for(params):
                    appended[col] = appended[col].where(row >= blank)
        self._cache.pop(prev_key, None)
        return appended
