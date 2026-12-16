"""Download the real-data fixture set: 2 years of daily bars for 5 crypto pairs and 10 stocks.

Same layout and symbols as scripts/make_fixtures.py (see ``kestrel.data.fixtures``), plus a
market_meta.json with each pair's lot step, tick size, minimum notional and taker fee read from
the exchange. The owner runs it once on a machine with network access; tests never do.

Usage (identical in PowerShell and bash):

    uv run python scripts/fetch_fixtures.py                          # binance + alpaca
    uv run python scripts/fetch_fixtures.py --equities-source yfinance
    uv run python scripts/fetch_fixtures.py --out DIR

Equities through Alpaca need APCA_API_KEY_ID and APCA_API_SECRET_KEY in the environment (a free
paper account's keys). yfinance needs no key but is research-only. Bars are validated with
gaps refused, so a fixture never hides a hole. Target: under 2 MB total.
"""

from __future__ import annotations

import argparse
import os
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pandas as pd

from kestrel.data.fetchers import AlpacaSource, BarSource, CcxtSource, YFinanceSource
from kestrel.data.fixtures import (
    FIXTURE_CRYPTO,
    FIXTURE_END,
    FIXTURE_START,
    FIXTURE_STOCKS,
    FIXTURE_TIMEFRAME,
    write_fixture,
    write_market_meta,
)
from kestrel.data.schema import validate_ohlcv
from kestrel.types import MARKET_META_SCHEMA_VERSION, MarketMetaEntry, MarketMetaFile, default_meta

ROOT = Path(__file__).resolve().parents[1] / "tests" / "fixtures"
TICK_SIZE_MODE = 4  # ccxt.TICK_SIZE: precision values are step sizes, not decimal places


def _step(value: Any, mode: int, fallback: float) -> float:
    if value is None:
        return fallback
    number = float(value)
    return number if mode == TICK_SIZE_MODE else 10.0 ** (-number)


def crypto_meta(exchange: Any, symbols: tuple[str, ...]) -> dict[str, MarketMetaEntry]:
    """Trading rules per pair from ``load_markets`` (precision, cost limit, taker fee)."""
    exchange.load_markets()
    mode = int(getattr(exchange, "precisionMode", TICK_SIZE_MODE))
    out: dict[str, MarketMetaEntry] = {}
    for sym in symbols:
        market = exchange.market(sym)
        fallback = default_meta(sym, "crypto")
        precision = market.get("precision") or {}
        cost = (market.get("limits") or {}).get("cost") or {}
        out[sym] = {
            "market": "crypto",
            "min_notional": float(cost.get("min") or fallback.min_notional),
            "lot_step": _step(precision.get("amount"), mode, fallback.lot_step),
            "tick_size": _step(precision.get("price"), mode, fallback.tick_size),
            "taker_fee": float(market.get("taker") or fallback.taker_fee),
        }
    return out


def equities_meta(symbols: tuple[str, ...]) -> dict[str, MarketMetaEntry]:
    """Alpaca-style rules: kestrel's equities defaults ($1 minimum notional, cent ticks)."""
    out: dict[str, MarketMetaEntry] = {}
    for sym in symbols:
        m = default_meta(sym, "equities")
        out[sym] = {
            "market": "equities",
            "min_notional": m.min_notional,
            "lot_step": m.lot_step,
            "tick_size": m.tick_size,
            "taker_fee": m.taker_fee,
        }
    return out


def fetch_set(
    out: Path, market: str, source: BarSource, symbols: tuple[str, ...]
) -> dict[str, pd.DataFrame]:
    """Fetch, validate (gaps refused) and write one market's fixtures."""
    frames: dict[str, pd.DataFrame] = {}
    end = FIXTURE_END.replace(hour=23, minute=59, second=59)
    for sym in symbols:
        raw = source.fetch(sym, FIXTURE_TIMEFRAME, FIXTURE_START, end)
        frame = validate_ohlcv(raw, timeframe=FIXTURE_TIMEFRAME, market=market, allow_gaps=False)
        path = write_fixture(frame, out, market, sym, FIXTURE_TIMEFRAME)
        frames[sym] = frame
        print(f"{market:9} {sym:10} {len(frame):4} bars  {path.stat().st_size:7} B")
    return frames


def run(
    out: Path,
    *,
    crypto: CcxtSource,
    equities: BarSource | None,
    as_of: str,
) -> MarketMetaFile:
    """Write both sets and market_meta.json; return the meta written."""
    fetch_set(out, "crypto", crypto, FIXTURE_CRYPTO)
    symbols = crypto_meta(crypto.exchange, FIXTURE_CRYPTO)
    label = crypto.name
    if equities is not None:
        fetch_set(out, "equities", equities, FIXTURE_STOCKS)
        symbols |= equities_meta(FIXTURE_STOCKS)
        label += f"+{equities.name}"
    meta: MarketMetaFile = {
        "schema_version": MARKET_META_SCHEMA_VERSION,
        "as_of": as_of,
        "source": label,
        "symbols": dict(sorted(symbols.items())),
    }
    write_market_meta(out, meta)
    return meta


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out", type=Path, default=ROOT, help="fixtures root")
    parser.add_argument("--exchange", default="binance", help="CCXT exchange id for crypto")
    parser.add_argument(
        "--equities-source", choices=("alpaca", "yfinance", "skip"), default="alpaca"
    )
    args = parser.parse_args()
    equities: BarSource | None = None
    if args.equities_source == "alpaca":
        key, secret = os.environ.get("APCA_API_KEY_ID"), os.environ.get("APCA_API_SECRET_KEY")
        if not (key and secret):
            print("APCA_API_KEY_ID / APCA_API_SECRET_KEY not set: use --equities-source yfinance")
            return 1
        equities = AlpacaSource("equities", key, secret)
    elif args.equities_source == "yfinance":
        equities = YFinanceSource()
    as_of = datetime.now(tz=UTC).date().isoformat()
    meta = run(args.out, crypto=CcxtSource(args.exchange), equities=equities, as_of=as_of)
    print(
        f"fixtures written to {args.out} ({len(meta['symbols'])} symbols, source {meta['source']})"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
