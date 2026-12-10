"""Bar sources behind one protocol: CCXT public REST, Alpaca market data, yfinance, fixtures.

Real fetchers construct their SDK client lazily, on the first fetch. Every network source owns one
:class:`~kestrel.data.ratelimit.TokenBucket`, backs off on HTTP 429 (see
:func:`~kestrel.data.ratelimit.with_backoff`) and routes every failure through
:func:`kestrel.errors.raise_if_region_blocked`, so a location block surfaces as
``RegionBlockedError("provider X blocked from this region; see docs/thailand.md")`` and anything
else as :class:`~kestrel.errors.DataError`. Each source counts ``calls`` (fetches served).

Provider facts, read from the installed SDKs (ccxt 4.5.97, alpaca-py 0.45.0, yfinance 1.8.0):

- CCXT spot ``fetchOHLCV`` page limits come from ``exchange.features``: Binance 1 000,
  Bybit 1 000, OKX 300 (100 for mark and index candles), Kraken 720 (Kraken serves only the most
  recent 720 bars, so it suits a cross-check, not a backfill).
- Alpaca: the IEX feed is the free one (``DataFeed.IEX``); SIP needs a paid subscription and
  ``DELAYED_SIP`` is SIP 15 minutes late. alpaca-py pages internally (10 000 bars per page) and
  retries HTTP 429 and 504 itself (3 attempts, 3 s apart) before raising ``APIError``.
- yfinance ``download`` treats ``end`` as exclusive and returns naive dates for daily bars.
"""

from __future__ import annotations

import random
import time
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Protocol

import pandas as pd

from kestrel.clock import ensure_utc
from kestrel.config import TIMEFRAME_SECONDS
from kestrel.data.calendar import NEW_YORK
from kestrel.data.fixtures import fixture_path, read_fixture
from kestrel.data.ratelimit import (
    TokenBucket,
    retry_after_from_headers,
    retry_after_seconds,
    with_backoff,
)
from kestrel.data.schema import OHLCV_COLUMNS, attach_meta, empty_ohlcv
from kestrel.data.synthetic import anchored_synthetic_ohlcv
from kestrel.errors import ConfigError, DataError, RegionBlockedError, raise_if_region_blocked
from kestrel.logsetup import get_logger

log = get_logger(__name__)

ALPACA_FREE_RATE_PER_SECOND = 200 / 60
"""Alpaca's free market-data rate (200 requests a minute). Not in the SDK: an owner check."""
YFINANCE_RATE_PER_SECOND = 1.0
"""Self-imposed: Yahoo publishes no rate limit, so stay slow."""
DEFAULT_PAGE_LIMIT = 500
"""Page size when an exchange's ``features`` do not state its OHLCV limit."""


class BarSource(Protocol):
    """Fetch raw bars for one symbol over a half-open window."""

    name: str
    market: str

    def fetch(self, symbol: str, timeframe: str, start: datetime, end: datetime) -> pd.DataFrame:
        """Return bars with open time in ``[start, end]`` as a canonical frame (may be empty)."""
        ...


# --------------------------------------------------------------------------- error handling


def _status_of(exc: BaseException) -> int | None:
    """HTTP status from an SDK error, reading each attribute defensively."""
    for owner in (exc, _attr(exc, "response")):
        if owner is None:
            continue
        for name in ("status_code", "status", "http_status"):
            value = _attr(owner, name)
            if isinstance(value, int) and not isinstance(value, bool) and 100 <= value <= 599:
                return value
    return None


def _attr(obj: object, name: str) -> Any:
    try:
        return getattr(obj, name, None)
    except Exception:  # noqa: BLE001 - an SDK property failed while being read
        return None


class _InspectableError(Exception):
    """A provider error reduced to its message and status, safe to inspect.

    alpaca-py's ``APIError.code`` parses the body as JSON and raises on an HTML error page, which
    is what a CDN location block returns. :func:`raise_if_region_blocked` reads ``code``, so the
    data layer falls back to this view when inspecting the original fails.
    """

    def __init__(self, exc: BaseException) -> None:
        super().__init__(str(exc))
        status = _status_of(exc)
        self.status_code = status
        self.__cause__ = exc


def translate_error(exc: BaseException, provider: str, what: str) -> DataError:
    """Turn a provider failure into kestrel's error, raising on a location block.

    Args:
        exc: The exception caught from the SDK.
        provider: Provider name for the message, e.g. ``binance``.
        what: What was being fetched, for the message.

    Returns:
        A :class:`DataError` chained from ``exc`` for the caller to raise.

    Raises:
        RegionBlockedError: If ``exc`` is a location block (HTTP 451, a 403 with a location
            message, or Binance's "restricted location").
    """
    try:
        raise_if_region_blocked(exc, provider)
    except RegionBlockedError:
        raise
    except Exception:  # noqa: BLE001 - inspecting the SDK error failed; use a safe view of it
        raise_if_region_blocked(_InspectableError(exc), provider)
    error = DataError(f"{provider} fetch failed for {what}: {exc}")
    error.__cause__ = exc
    return error


def is_rate_limit_error(exc: BaseException) -> bool:
    """Whether ``exc`` is an HTTP 429-style rate limit (CCXT, alpaca-py, requests, httpx)."""
    status = _status_of(exc)
    if status is not None:
        return status in (418, 429)
    names = {cls.__name__ for cls in type(exc).__mro__}
    if names & {"RateLimitExceeded", "DDoSProtection"}:
        return True
    text = f" {exc} ".lower()
    return " 429 " in text or "too many requests" in text


def _session_dates(index: pd.Index) -> pd.DatetimeIndex:
    """Daily equities timestamps as the New York session date at 00:00 UTC."""
    idx = pd.DatetimeIndex(index)
    local = idx.tz_localize(None) if idx.tz is None else idx.tz_convert(NEW_YORK).tz_localize(None)
    return pd.DatetimeIndex(local.normalize().tz_localize("UTC"), name="ts")


# --------------------------------------------------------------------------- offline sources


class SyntheticSource:
    """Deterministic synthetic bars, one fixed series per symbol (no network).

    Any window reads the same bars of the symbol's series (:func:`anchored_synthetic_ohlcv`), so
    incremental fetches join without a jump.
    """

    name = "synthetic"

    def __init__(self, market: str = "crypto", drift: float = 0.05, vol: float = 0.6) -> None:
        """Create a source with the given drift and volatility."""
        self.market = market
        self.drift = drift
        self.vol = vol
        self.calls = 0

    def fetch(self, symbol: str, timeframe: str, start: datetime, end: datetime) -> pd.DataFrame:
        """Generate bars covering the window."""
        self.calls += 1
        return anchored_synthetic_ohlcv(
            symbol,
            timeframe,
            ensure_utc(start),
            ensure_utc(end),
            market=self.market,
            drift=self.drift,
            vol=self.vol,
        )


class FixtureSource:
    """Reads frozen parquet fixtures from ``<root>/<market>/<symbol>_<tf>.parquet`` (no network)."""

    name = "fixtures"

    def __init__(self, root: Path, market: str) -> None:
        """Create a fixture source rooted at ``root``."""
        self.root = Path(root)
        self.market = market
        self.calls = 0

    def path_for(self, symbol: str, timeframe: str) -> Path:
        """Fixture path for a series."""
        return fixture_path(self.root, self.market, symbol, timeframe)

    def fetch(self, symbol: str, timeframe: str, start: datetime, end: datetime) -> pd.DataFrame:
        """Read the fixture and slice it to the window."""
        self.calls += 1
        frame = read_fixture(self.root, self.market, symbol, timeframe)
        s, e = pd.Timestamp(ensure_utc(start)), pd.Timestamp(ensure_utc(end))
        idx = pd.DatetimeIndex(frame.index)
        return frame[(idx >= s) & (idx <= e)]


# --------------------------------------------------------------------------- network sources


class CcxtSource:
    """Public OHLCV history through CCXT; no key needed. Paginates ``fetch_ohlcv``."""

    market = "crypto"

    def __init__(
        self,
        exchange_id: str = "binance",
        *,
        rate_per_second: float = 5.0,
        sleep: Callable[[float], None] | None = None,
        exchange: Any | None = None,
        page_limit: int | None = None,
        jitter: Callable[[], float] | None = None,
    ) -> None:
        """Create a source for ``exchange_id``.

        Args:
            exchange_id: CCXT exchange id, e.g. ``binance``, ``bybit``, ``okx``, ``kraken``.
            rate_per_second: Our own request rate, on top of CCXT's ``enableRateLimit``.
            sleep: Injectable sleep (tests).
            exchange: Injectable exchange object (tests); built on first use otherwise.
            page_limit: Bars per request; the exchange's documented maximum when omitted.
            jitter: Injectable jitter for the 429 backoff (tests).
        """
        self.exchange_id = exchange_id
        self._page_limit = page_limit
        self._sleep = sleep or time.sleep
        self._jitter = jitter or random.random
        self.bucket = TokenBucket(
            rate=rate_per_second, capacity=max(rate_per_second, 1.0), sleep=self._sleep
        )
        self._exchange = exchange
        self.name = f"ccxt:{exchange_id}"
        self.calls = 0
        self.requests = 0

    @property
    def exchange(self) -> Any:
        """The CCXT exchange instance (constructed on first use; no network until a request)."""
        if self._exchange is None:
            import ccxt

            if self.exchange_id not in ccxt.exchanges:
                raise DataError(f"unknown CCXT exchange {self.exchange_id!r}")
            self._exchange = getattr(ccxt, self.exchange_id)({"enableRateLimit": True})
        return self._exchange

    @property
    def page_limit(self) -> int:
        """Bars per request: the injected value, else the exchange's spot OHLCV limit."""
        if self._page_limit is not None:
            return self._page_limit
        limit = None
        lookup = _attr(self.exchange, "feature_value_by_type")
        if callable(lookup):
            try:
                limit = lookup("spot", None, "fetchOHLCV", "limit", None)
            except Exception:  # noqa: BLE001 - feature table missing or shaped differently
                limit = None
        self._page_limit = (
            int(limit) if isinstance(limit, int | float) and limit > 0 else (DEFAULT_PAGE_LIMIT)
        )
        return self._page_limit

    def _retry_after(self, exc: BaseException) -> float | None:
        hinted = retry_after_seconds(exc)
        if hinted is not None:
            return hinted
        return retry_after_from_headers(_attr(self._exchange, "last_response_headers"))

    def fetch(self, symbol: str, timeframe: str, start: datetime, end: datetime) -> pd.DataFrame:
        """Page through ``fetch_ohlcv`` from ``start`` until ``end``."""
        self.calls += 1
        s, e = ensure_utc(start), ensure_utc(end)
        since = int(s.timestamp() * 1000)
        end_ms = int(e.timestamp() * 1000)
        step_ms = TIMEFRAME_SECONDS[timeframe] * 1000
        rows: list[list[float]] = []
        try:
            limit = self.page_limit
            while since <= end_ms:
                self.bucket.acquire()
                self.requests += 1

                def _page(since_ms: int = since) -> object:
                    return self.exchange.fetch_ohlcv(symbol, timeframe, since=since_ms, limit=limit)

                page = with_backoff(
                    _page,
                    is_rate_limited=is_rate_limit_error,
                    sleep=self._sleep,
                    retry_after=self._retry_after,
                    jitter=self._jitter,
                )
                if not isinstance(page, list) or not page:
                    break
                rows.extend(page)
                last = int(page[-1][0])
                if last < since:
                    break  # the exchange ignored ``since``; stop rather than loop
                since = last + step_ms
        except (DataError, RegionBlockedError):
            raise
        except Exception as exc:
            raise translate_error(exc, self.exchange_id, f"{symbol} {timeframe}") from exc
        if not rows:
            return empty_ohlcv()
        frame = pd.DataFrame(rows, columns=["ms", *OHLCV_COLUMNS])
        frame["ts"] = pd.to_datetime(frame["ms"], unit="ms", utc=True)
        frame = frame.drop(columns="ms").drop_duplicates("ts", keep="last").set_index("ts")
        frame = frame.sort_index()
        frame = frame[(frame.index >= pd.Timestamp(s)) & (frame.index <= pd.Timestamp(e))]
        return attach_meta(frame, symbol, self.market, timeframe)


class AlpacaSource:
    """Daily and intraday bars from Alpaca Market Data (free tier, IEX feed). Needs a paper key.

    Daily equities bars are stamped with the New York session date at 00:00 UTC.
    """

    name = "alpaca"

    def __init__(
        self,
        market: str,
        key_id: str,
        secret: str,
        *,
        client: Any | None = None,
        rate_per_second: float = ALPACA_FREE_RATE_PER_SECOND,
        sleep: Callable[[float], None] | None = None,
        jitter: Callable[[], float] | None = None,
    ) -> None:
        """Create a source; ``client`` can be injected for tests."""
        self.market = market
        self._key_id = key_id
        self._secret = secret
        self._client = client
        self._sleep = sleep or time.sleep
        self._jitter = jitter or random.random
        rate = min(rate_per_second, ALPACA_FREE_RATE_PER_SECOND)
        self.bucket = TokenBucket(rate=rate, capacity=max(rate, 1.0), sleep=self._sleep)
        self.calls = 0

    @property
    def client(self) -> Any:
        """The historical data client (constructed on first use)."""
        if self._client is None:
            if self.market == "equities":
                from alpaca.data.historical import StockHistoricalDataClient

                self._client = StockHistoricalDataClient(self._key_id, self._secret)
            else:
                from alpaca.data.historical import CryptoHistoricalDataClient

                self._client = CryptoHistoricalDataClient(self._key_id, self._secret)
        return self._client

    def _request(self, symbol: str, timeframe: str, s: datetime, e: datetime) -> Any:
        from alpaca.data.enums import DataFeed
        from alpaca.data.requests import CryptoBarsRequest, StockBarsRequest
        from alpaca.data.timeframe import TimeFrame, TimeFrameUnit

        unit_map = {
            "1m": TimeFrame(1, TimeFrameUnit.Minute),
            "5m": TimeFrame(5, TimeFrameUnit.Minute),
            "15m": TimeFrame(15, TimeFrameUnit.Minute),
            "1h": TimeFrame(1, TimeFrameUnit.Hour),
            "4h": TimeFrame(4, TimeFrameUnit.Hour),
            "1d": TimeFrame(1, TimeFrameUnit.Day),
        }
        if self.market == "equities":
            stock_req = StockBarsRequest(
                symbol_or_symbols=symbol,
                timeframe=unit_map[timeframe],
                start=s,
                end=e,
                feed=DataFeed.IEX,
            )
            return self.client.get_stock_bars(stock_req)
        crypto_req = CryptoBarsRequest(
            symbol_or_symbols=symbol, timeframe=unit_map[timeframe], start=s, end=e
        )
        return self.client.get_crypto_bars(crypto_req)

    def fetch(self, symbol: str, timeframe: str, start: datetime, end: datetime) -> pd.DataFrame:
        """Request bars and convert to the canonical frame.

        Alpaca stamps a daily bar at midnight New York (04:00 or 05:00 UTC), so a daily request
        runs to the end of the last UTC day asked for and is then cut on the session date.
        """
        self.calls += 1
        s, e = ensure_utc(start), ensure_utc(end)
        req_end = e + timedelta(days=1) - timedelta(microseconds=1) if timeframe == "1d" else e
        try:
            self.bucket.acquire()
            bars = with_backoff(
                lambda: self._request(symbol, timeframe, s, req_end),
                is_rate_limited=is_rate_limit_error,
                sleep=self._sleep,
                jitter=self._jitter,
            )
        except (DataError, RegionBlockedError):
            raise
        except Exception as exc:
            raise translate_error(exc, "alpaca", f"{symbol} {timeframe}") from exc
        df = _attr(bars, "df")
        if not isinstance(df, pd.DataFrame) or df.empty:
            return empty_ohlcv()
        if isinstance(df.index, pd.MultiIndex):
            df = df.xs(symbol, level="symbol")
        df = df[list(OHLCV_COLUMNS)].copy()
        df.index = pd.DatetimeIndex(df.index).tz_convert("UTC")
        df.index.name = "ts"
        if timeframe == "1d":
            df.index = (
                _session_dates(df.index) if self.market == "equities" else df.index.normalize()
            )
        df = df[(df.index >= pd.Timestamp(s)) & (df.index <= pd.Timestamp(e))]
        return attach_meta(df, symbol, self.market, timeframe)


class YFinanceSource:
    """Research-only fallback for US equities. Never used for live decisions.

    :class:`~kestrel.data.service.DataService` refuses to serve it to a ``live`` purpose.
    """

    name = "yfinance"
    market = "equities"
    research_only = True

    def __init__(
        self,
        *,
        download: Callable[..., pd.DataFrame] | None = None,
        rate_per_second: float = YFINANCE_RATE_PER_SECOND,
        sleep: Callable[[float], None] | None = None,
        jitter: Callable[[], float] | None = None,
    ) -> None:
        """Create a source; ``download`` can be injected for tests."""
        self._download = download
        self._sleep = sleep or time.sleep
        self._jitter = jitter or random.random
        self.bucket = TokenBucket(
            rate=rate_per_second, capacity=max(rate_per_second, 1.0), sleep=self._sleep
        )
        self.calls = 0
        log.warning(
            "yfinance_research_only",
            detail="yfinance data is for research only; kestrel never uses it for live decisions",
        )

    def fetch(self, symbol: str, timeframe: str, start: datetime, end: datetime) -> pd.DataFrame:
        """Download daily bars via ``yfinance`` (its ``end`` is exclusive, so ask one day more)."""
        if timeframe != "1d":
            raise DataError("yfinance source supports daily bars only")
        self.calls += 1
        if self._download is None:
            import yfinance as yf

            self._download = yf.download
        download = self._download
        s, e = ensure_utc(start), ensure_utc(end)
        try:
            self.bucket.acquire()
            df = with_backoff(
                lambda: download(
                    symbol,
                    start=s.date(),
                    end=e.date() + timedelta(days=1),
                    auto_adjust=False,
                    progress=False,
                ),
                is_rate_limited=is_rate_limit_error,
                sleep=self._sleep,
                jitter=self._jitter,
            )
        except (DataError, RegionBlockedError):
            raise
        except Exception as exc:
            raise translate_error(exc, "yfinance", f"{symbol} {timeframe}") from exc
        if not isinstance(df, pd.DataFrame) or df.empty:
            return empty_ohlcv()
        if isinstance(df.columns, pd.MultiIndex):
            df.columns = df.columns.get_level_values(0)
        df = df.rename(columns=str.lower)[list(OHLCV_COLUMNS)]
        df.index = _session_dates(df.index)
        df = df[(df.index >= pd.Timestamp(s)) & (df.index <= pd.Timestamp(e))]
        return attach_meta(df, symbol, self.market, timeframe)


# --------------------------------------------------------------------------- factory


def make_source(
    name: str,
    market: str,
    *,
    exchange: str = "binance",
    rate_per_second: float = 5.0,
    alpaca_key: tuple[str, str] | None = None,
    fixtures_dir: Path | None = None,
) -> BarSource:
    """Build a bar source by name.

    Args:
        name: ``synthetic``, ``fixtures``, ``ccxt`` (uses ``exchange``), ``alpaca``,
            ``yfinance``, or any CCXT exchange id such as ``kraken`` (for the cross-check).
        market: ``crypto`` or ``equities``.
        exchange: CCXT exchange id when ``name`` is ``ccxt``.
        rate_per_second: Request rate for network sources.
        alpaca_key: ``(key id, secret)`` for Alpaca.
        fixtures_dir: Fixtures root for ``fixtures`` (default ``tests/fixtures``).

    Returns:
        The source.

    Raises:
        ConfigError: If the source does not serve the market or needs a missing key.
    """
    if name == "synthetic":
        return SyntheticSource(market=market)
    if name == "fixtures":
        return FixtureSource(fixtures_dir or Path("tests/fixtures"), market)
    if name == "alpaca":
        if alpaca_key is None:
            raise ConfigError("data.source alpaca needs APCA_API_KEY_ID and APCA_API_SECRET_KEY")
        return AlpacaSource(market, *alpaca_key, rate_per_second=rate_per_second)
    if name == "yfinance":
        if market != "equities":
            raise ConfigError("data.source yfinance only serves the equities market")
        return YFinanceSource()
    exchange_id = exchange if name == "ccxt" else name
    if market != "crypto":
        raise ConfigError(f"data.source {name} (CCXT) only serves the crypto market")
    import ccxt

    if exchange_id not in ccxt.exchanges:
        raise ConfigError(f"unknown data source or CCXT exchange {exchange_id!r}")
    return CcxtSource(exchange_id, rate_per_second=rate_per_second)
