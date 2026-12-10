"""Fixture layout shared by :class:`~kestrel.data.fetchers.FixtureSource` and the fixture scripts.

Layout under the fixtures root (``tests/fixtures/`` in the repo)::

    crypto/BTC_USDT_1d.parquet     index ts (UTC bar open), float32 open high low close volume
    equities/AAPL_1d.parquet       daily equities: ts is the session date at 00:00 UTC
    market_meta.json               per-symbol trading rules (format frozen in kestrel.types)

``scripts/make_fixtures.py`` writes the deterministic synthetic set from
:func:`synthetic_fixtures`; ``scripts/fetch_fixtures.py`` writes the real-data set in the same
layout on the owner's machine.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pandas as pd

from kestrel.data.cache import atomic_write_bytes, atomic_write_parquet
from kestrel.data.calendar import nyse
from kestrel.data.schema import OHLCV_COLUMNS, attach_meta
from kestrel.data.synthetic import make_synthetic_ohlcv
from kestrel.errors import DataError
from kestrel.types import MARKET_META_SCHEMA_VERSION, MarketMetaEntry, MarketMetaFile

FIXTURE_CRYPTO: tuple[str, ...] = ("BTC/USDT", "ETH/USDT", "SOL/USDT", "BNB/USDT", "XRP/USDT")
FIXTURE_STOCKS: tuple[str, ...] = (
    "AAPL",
    "MSFT",
    "NVDA",
    "AMZN",
    "GOOGL",
    "META",
    "JPM",
    "XOM",
    "PG",
    "KO",
)
FIXTURE_TIMEFRAME = "1d"
FIXTURE_START = datetime(2024, 1, 1, tzinfo=UTC)
FIXTURE_END = datetime(2025, 12, 31, tzinfo=UTC)
MARKET_META_FILE = "market_meta.json"
SYNTHETIC_AS_OF = "2026-12-10"
"""Date stamped into the synthetic ``market_meta.json``; frozen so the file is reproducible."""

# Synthetic trading rules, shaped like real ones (a coarse lot on the cheap coin, a fine one on
# BTC). They are not any exchange's current filters; fetch_fixtures.py records the real ones.
_SYNTHETIC_CRYPTO_RULES: dict[str, tuple[float, float]] = {
    "BTC/USDT": (1e-5, 0.01),
    "ETH/USDT": (1e-4, 0.01),
    "SOL/USDT": (1e-3, 0.01),
    "BNB/USDT": (1e-3, 0.01),
    "XRP/USDT": (0.1, 0.0001),
}


def fixture_path(root: Path, market: str, symbol: str, timeframe: str) -> Path:
    """Path of one fixture series under ``root``."""
    safe = symbol.replace("/", "_").replace(":", "_")
    return Path(root) / market / f"{safe}_{timeframe}.parquet"


def write_fixture(
    frame: pd.DataFrame, root: Path, market: str, symbol: str, timeframe: str
) -> Path:
    """Write OHLCV as float32 parquet in the fixture layout (atomically).

    Args:
        frame: Canonical frame; only the OHLCV columns are kept.
        root: Fixtures root.
        market: ``crypto`` or ``equities``.
        symbol: Symbol in the market's format.
        timeframe: Bar size.

    Returns:
        The file written.
    """
    out = frame[list(OHLCV_COLUMNS)].astype("float32")
    out.index = pd.DatetimeIndex(out.index).tz_convert("UTC")
    out.index.name = "ts"
    path = fixture_path(root, market, symbol, timeframe)
    atomic_write_parquet(out, path)
    return path


def read_fixture(root: Path, market: str, symbol: str, timeframe: str) -> pd.DataFrame:
    """Read one fixture as a canonical frame (float64, meta columns attached).

    Raises:
        DataError: If the fixture does not exist.
    """
    path = fixture_path(root, market, symbol, timeframe)
    if not path.exists():
        raise DataError(f"fixture not found for {symbol} {timeframe}: {path}")
    frame = pd.read_parquet(path)
    frame.index = pd.DatetimeIndex(frame.index).tz_convert("UTC")
    frame.index.name = "ts"
    frame = frame[list(OHLCV_COLUMNS)].astype("float64")
    return attach_meta(frame, symbol, market, timeframe)


def market_meta_json(meta: MarketMetaFile) -> str:
    """Canonical text of a ``market_meta.json``: sorted keys, two-space indent, final newline."""
    return json.dumps(meta, indent=2, sort_keys=True) + "\n"


def write_market_meta(root: Path, meta: MarketMetaFile) -> Path:
    """Write ``market_meta.json`` under ``root`` atomically."""
    problems = check_market_meta(meta)
    if problems:
        raise DataError("market_meta.json: " + "; ".join(problems))
    path = Path(root) / MARKET_META_FILE
    atomic_write_bytes(path, market_meta_json(meta).encode("utf-8"))
    return path


def check_market_meta(obj: object) -> list[str]:
    """Problems with a ``market_meta.json`` document; empty means it matches the frozen shape."""
    if not isinstance(obj, dict):
        return ["not an object"]
    problems: list[str] = []
    expected = {"schema_version", "as_of", "source", "symbols"}
    if set(obj) != expected:
        problems.append(f"keys {sorted(obj)} != {sorted(expected)}")
    if obj.get("schema_version") != MARKET_META_SCHEMA_VERSION:
        problems.append(f"schema_version is not {MARKET_META_SCHEMA_VERSION}")
    for key in ("as_of", "source"):
        if not isinstance(obj.get(key), str) or not obj.get(key):
            problems.append(f"{key} must be a non-empty string")
    symbols = obj.get("symbols")
    if not isinstance(symbols, dict) or not symbols:
        return [*problems, "symbols must be a non-empty object"]
    entry_keys = {"market", "min_notional", "lot_step", "tick_size", "taker_fee"}
    for sym, entry in symbols.items():
        if not isinstance(entry, dict) or set(entry) != entry_keys:
            problems.append(f"{sym}: keys must be {sorted(entry_keys)}")
            continue
        if entry["market"] not in ("crypto", "equities"):
            problems.append(f"{sym}: market must be crypto or equities")
        for num in ("min_notional", "lot_step", "tick_size", "taker_fee"):
            value = entry[num]
            if isinstance(value, bool) or not isinstance(value, int | float) or value < 0:
                problems.append(f"{sym}: {num} must be a non-negative number")
        if not isinstance(entry["lot_step"], bool) and entry["lot_step"] == 0:
            problems.append(f"{sym}: lot_step must be positive")
    return problems


def read_market_meta(path: Path) -> MarketMetaFile:
    """Load and check a ``market_meta.json``.

    Raises:
        DataError: If the file is missing or does not match the frozen shape.
    """
    if not Path(path).exists():
        raise DataError(f"market meta not found: {path}")
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    problems = check_market_meta(raw)
    if problems:
        raise DataError(f"{path}: " + "; ".join(problems))
    meta: MarketMetaFile = raw
    return meta


def synthetic_market_meta() -> MarketMetaFile:
    """The frozen synthetic ``market_meta.json`` for the fixture symbols."""
    symbols: dict[str, MarketMetaEntry] = {}
    for sym in FIXTURE_CRYPTO:
        lot, tick = _SYNTHETIC_CRYPTO_RULES[sym]
        symbols[sym] = {
            "market": "crypto",
            "min_notional": 5.0,
            "lot_step": lot,
            "tick_size": tick,
            "taker_fee": 0.001,
        }
    for sym in FIXTURE_STOCKS:
        symbols[sym] = {
            "market": "equities",
            "min_notional": 1.0,
            "lot_step": 1e-6,
            "tick_size": 0.01,
            "taker_fee": 0.0,
        }
    return {
        "schema_version": MARKET_META_SCHEMA_VERSION,
        "as_of": SYNTHETIC_AS_OF,
        "source": "synthetic",
        "symbols": dict(sorted(symbols.items())),
    }


def synthetic_fixtures() -> dict[tuple[str, str], pd.DataFrame]:
    """The deterministic synthetic fixture set: 5 crypto pairs and 10 stocks, two years daily.

    Crypto bars cover every UTC day from :data:`FIXTURE_START` to :data:`FIXTURE_END`; equities
    bars cover the NYSE sessions in the same window, stamped with the session date at 00:00 UTC.

    Returns:
        ``{(market, symbol): frame}`` in float64; :func:`write_fixture` stores float32.
    """
    out: dict[tuple[str, str], pd.DataFrame] = {}
    days = int((FIXTURE_END - FIXTURE_START).days) + 1
    for i, sym in enumerate(FIXTURE_CRYPTO):
        out[("crypto", sym)] = make_synthetic_ohlcv(
            100 + i, 0.2, 0.6, days, start=FIXTURE_START, symbol=sym, regime_length=90
        )
    sessions = nyse().session_dates(FIXTURE_START, FIXTURE_END)
    for i, sym in enumerate(FIXTURE_STOCKS):
        frame = make_synthetic_ohlcv(
            200 + i,
            0.1,
            0.25,
            len(sessions),
            start=FIXTURE_START,
            symbol=sym,
            market="equities",
            regime_length=120,
        )
        frame.index = sessions
        out[("equities", sym)] = frame
    return out
