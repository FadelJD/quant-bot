"""Bar sources (``kestrel.data.fetchers``) with injected fakes: no network, no keys.

Every network source pages or retries politely, backs off on HTTP 429 and turns a location block
into ``RegionBlockedError`` and any other failure into ``DataError``.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import ccxt
import pandas as pd
import pytest
import requests
import structlog
from alpaca.common.exceptions import APIError

from kestrel.data import fetchers
from kestrel.data.calendar import nyse
from kestrel.data.fetchers import (
    ALPACA_FREE_RATE_PER_SECOND,
    DEFAULT_PAGE_LIMIT,
    AlpacaSource,
    BarSource,
    CcxtSource,
    FixtureSource,
    SyntheticSource,
    YFinanceSource,
    is_rate_limit_error,
    make_source,
    translate_error,
)
from kestrel.data.schema import OHLCV_COLUMNS, validate_ohlcv
from kestrel.data.synthetic import anchored_synthetic_ohlcv
from kestrel.errors import AdapterError, ConfigError, DataError, RegionBlockedError
from tests.helpers import FIXTURES_DIR
from tests.unit.data.fakes import FakeExchange


def d(text: str) -> datetime:
    return datetime.fromisoformat(text).replace(tzinfo=UTC)


def no_sleep(_seconds: float) -> None:
    return None


def ccxt_source(exchange: FakeExchange, **kw: Any) -> CcxtSource:
    kw.setdefault("sleep", no_sleep)
    kw.setdefault("jitter", lambda: 0.0)
    return CcxtSource("binance", exchange=exchange, **kw)


def alpaca_error(status: int, body: str) -> APIError:
    response = requests.Response()
    response.status_code = status
    response._content = body.encode()
    return APIError(body, requests.HTTPError(response=response))  # type: ignore[no-untyped-call]


# --------------------------------------------------------------------------- CCXT


def test_ccxt_pages_until_the_end_even_after_short_pages() -> None:
    exchange = FakeExchange()
    src = ccxt_source(exchange, page_limit=100)
    frame = src.fetch("BTC/USDT", "1d", d("2024-01-01"), d("2024-12-31"))
    assert len(frame) == 366
    assert [since for since, _ in exchange.requests][:2] == [
        int(d("2024-01-01").timestamp() * 1000),
        int(d("2024-04-10").timestamp() * 1000),  # the bar after the last of page one
    ]
    assert len(exchange.requests) == 4 and src.requests == 4 and src.calls == 1
    assert {limit for _, limit in exchange.requests} == {100}
    want = anchored_synthetic_ohlcv("BTC/USDT", "1d", d("2024-01-01"), d("2024-12-31"))
    pd.testing.assert_frame_equal(frame, want, check_freq=False)
    assert src.name == "ccxt:binance" and src.market == "crypto"
    validate_ohlcv(frame, timeframe="1d", market="crypto")


def test_ccxt_trims_to_the_window_and_handles_empty_and_stuck_pages() -> None:
    exchange = FakeExchange(last_bar=d("2024-01-20"))
    src = ccxt_source(exchange, page_limit=1000)
    frame = src.fetch("ETH/USDT", "1d", d("2024-01-10T12:00:00"), d("2024-03-01"))
    assert list(frame.index[[0, -1]]) == [
        pd.Timestamp("2024-01-11", tz="UTC"),
        pd.Timestamp("2024-01-20", tz="UTC"),
    ]
    empty = ccxt_source(FakeExchange(last_bar=d("2020-01-01"))).fetch(
        "ETH/USDT", "1d", d("2024-01-01"), d("2024-01-31")
    )
    assert empty.empty and list(empty.columns)[:5] == list(OHLCV_COLUMNS)
    stuck = FakeExchange(ignore_since=True)  # always serves the oldest page
    out = ccxt_source(stuck, page_limit=10).fetch(
        "ETH/USDT", "1d", d("2024-01-01"), d("2024-01-31")
    )
    assert len(stuck.requests) == 1 and out.empty  # stopped instead of looping


def test_ccxt_page_limit_from_features_or_default() -> None:
    assert ccxt_source(FakeExchange(features={"limit": 300})).page_limit == 300
    assert ccxt_source(FakeExchange(features={"limit": None})).page_limit == DEFAULT_PAGE_LIMIT
    assert ccxt_source(FakeExchange(features=None)).page_limit == DEFAULT_PAGE_LIMIT
    assert ccxt_source(FakeExchange(features={"limit": 0})).page_limit == DEFAULT_PAGE_LIMIT


def test_ccxt_page_limits_from_the_installed_sdk(network_guard: Any) -> None:
    limits = {ex: CcxtSource(ex).page_limit for ex in ("binance", "bybit", "okx", "kraken")}
    assert limits == {"binance": 1000, "bybit": 1000, "okx": 300, "kraken": 720}
    real = CcxtSource("binance")
    assert real.exchange.enableRateLimit is True
    with pytest.raises(DataError, match="unknown CCXT exchange 'nope'"):
        _ = CcxtSource("nope").exchange
    a, b = CcxtSource("binance"), CcxtSource("binance")
    assert a.bucket is not b.bucket  # one token bucket per source


def test_ccxt_rate_limit_is_retried_after_retry_after() -> None:
    exchange = FakeExchange(
        errors=[ccxt.RateLimitExceeded("binance 429 Too Many Requests")],
        headers={"Retry-After": "3"},
    )
    waits: list[float] = []
    src = ccxt_source(exchange, sleep=waits.append, page_limit=1000)
    frame = src.fetch("BTC/USDT", "1d", d("2024-01-01"), d("2024-01-31"))
    assert len(frame) == 31 and 3.0 in waits
    assert len(exchange.requests) == 2


def test_ccxt_gives_up_after_repeated_rate_limits() -> None:
    errors: list[BaseException] = [ccxt.DDoSProtection("slow down") for _ in range(5)]
    src = ccxt_source(FakeExchange(errors=errors), page_limit=1000)
    with pytest.raises(DataError, match="rate limited after 5 attempts"):
        src.fetch("BTC/USDT", "1d", d("2024-01-01"), d("2024-01-31"))


@pytest.mark.parametrize(
    ("error", "blocked"),
    [
        (
            ccxt.ExchangeNotAvailable("binance GET https://x 451 Unavailable For Legal Reasons {}"),
            True,
        ),
        (
            ccxt.ExchangeError(
                'binance {"code":0,"msg":"Service unavailable from a restricted '
                "location according to 'b. Eligibility'\"}"
            ),
            True,
        ),
        (ccxt.ExchangeNotAvailable("binance GET https://x 403 Forbidden {}"), False),
        (ccxt.NetworkError("connection reset"), False),
    ],
)
def test_ccxt_failures_are_translated(error: Exception, blocked: bool) -> None:
    src = ccxt_source(FakeExchange(errors=[error]))
    with pytest.raises((DataError, AdapterError)) as info:
        src.fetch("BTC/USDT", "1d", d("2024-01-01"), d("2024-01-31"))
    if blocked:
        assert isinstance(info.value, RegionBlockedError)
        assert "provider binance blocked from this region" in str(info.value)
    else:
        assert type(info.value) is DataError
        assert "binance fetch failed for BTC/USDT 1d" in str(info.value)
    assert info.value.__cause__ is error


# --------------------------------------------------------------------------- Alpaca


class BarsClient:
    """alpaca-py-shaped client: daily bars stamped at midnight New York, as Alpaca sends them."""

    def __init__(self, error: Exception | None = None, empty: bool = False) -> None:
        self.requests: list[Any] = []
        self.error = error
        self.empty = empty

    def _bars(self, request: Any, symbol: str, stamps: pd.DatetimeIndex) -> Any:
        self.requests.append(request)
        if self.error is not None:
            raise self.error
        frame = anchored_synthetic_ohlcv(
            "SYN1/USDT", "1d", d("2024-01-01"), d("2024-01-01") + timedelta(days=len(stamps) - 1)
        )
        frame = frame[list(OHLCV_COLUMNS)]
        frame.index = pd.MultiIndex.from_product([[symbol], stamps], names=["symbol", "timestamp"])
        if self.empty:
            frame = frame.iloc[:0]
        start = pd.Timestamp(request.start).tz_localize("UTC")
        end = pd.Timestamp(request.end).tz_localize("UTC")
        when = frame.index.get_level_values("timestamp")
        return type("BarSet", (), {"df": frame[(when >= start) & (when <= end)]})()

    def get_stock_bars(self, request: Any) -> Any:
        days = nyse().session_dates(d("2025-06-30"), d("2025-07-08"))
        stamps = days.tz_localize(None).tz_localize("America/New_York").tz_convert("UTC")
        return self._bars(request, "AAPL", pd.DatetimeIndex(stamps))

    def get_crypto_bars(self, request: Any) -> Any:
        stamps = pd.date_range("2025-07-01 05:00", periods=5, freq="1D", tz="UTC")
        return self._bars(request, "BTC/USD", stamps)


def test_alpaca_daily_bars_land_on_session_dates_and_keep_the_last() -> None:
    client = BarsClient()
    src = AlpacaSource("equities", "k", "s", client=client, sleep=no_sleep)
    bars = src.fetch("AAPL", "1d", d("2025-06-30"), d("2025-07-08"))
    assert [str(t.date()) for t in bars.index] == [
        "2025-06-30",
        "2025-07-01",
        "2025-07-02",
        "2025-07-03",
        "2025-07-07",
        "2025-07-08",
    ]
    assert all(t == t.normalize() for t in bars.index)
    request = client.requests[0]
    assert str(request.feed.value) == "iex"  # the free feed
    assert pd.Timestamp(request.end) == pd.Timestamp("2025-07-08 23:59:59.999999")
    validate_ohlcv(bars, timeframe="1d", market="equities")
    assert src.calls == 1 and src.name == "alpaca"


def test_alpaca_crypto_and_intraday_requests() -> None:
    client = BarsClient()
    src = AlpacaSource("crypto", "k", "s", client=client, sleep=no_sleep)
    bars = src.fetch("BTC/USD", "1d", d("2025-07-01"), d("2025-07-05"))
    assert [t.hour for t in bars.index] == [0] * 5  # normalised to the UTC day
    hourly = src.fetch("BTC/USD", "1h", d("2025-07-01"), d("2025-07-02"))
    assert pd.Timestamp(client.requests[-1].end) == pd.Timestamp("2025-07-02")  # no extra day
    assert len(hourly) == 1  # only the 05:00 bar of the first day is inside the window
    empty = AlpacaSource("equities", "k", "s", client=BarsClient(empty=True), sleep=no_sleep)
    assert empty.fetch("AAPL", "1d", d("2025-06-30"), d("2025-07-08")).empty


def test_alpaca_rate_is_capped_at_the_free_tier() -> None:
    assert AlpacaSource("equities", "k", "s", rate_per_second=50).bucket.rate == pytest.approx(
        ALPACA_FREE_RATE_PER_SECOND
    )
    assert AlpacaSource("equities", "k", "s", rate_per_second=1).bucket.rate == 1


def test_alpaca_clients_are_built_lazily_without_network(network_guard: Any) -> None:
    from alpaca.data.historical import CryptoHistoricalDataClient, StockHistoricalDataClient

    key = "-".join(["not", "a", "key"])
    stocks = AlpacaSource("equities", key, key)
    assert isinstance(stocks.client, StockHistoricalDataClient)
    assert stocks.client is stocks.client
    assert isinstance(AlpacaSource("crypto", key, key).client, CryptoHistoricalDataClient)


@pytest.mark.parametrize(
    ("error", "blocked"),
    [
        (alpaca_error(403, "<html>This service is not available in your region</html>"), True),
        (alpaca_error(451, '{"code": 45100000, "message": "unavailable"}'), True),
        (alpaca_error(403, '{"code": 40310000, "message": "forbidden"}'), False),
        (alpaca_error(500, "<html>Internal Server Error</html>"), False),
    ],
)
def test_alpaca_failures_are_translated(error: Exception, blocked: bool) -> None:
    src = AlpacaSource("equities", "k", "s", client=BarsClient(error=error), sleep=no_sleep)
    with pytest.raises((DataError, AdapterError)) as info:
        src.fetch("AAPL", "1d", d("2025-06-30"), d("2025-07-08"))
    assert isinstance(info.value, RegionBlockedError) is blocked
    if not blocked:
        assert type(info.value) is DataError and "alpaca fetch failed" in str(info.value)


# --------------------------------------------------------------------------- yfinance


def yf_download(seen: dict[str, Any]) -> Any:
    def download(symbol: str, **kwargs: Any) -> pd.DataFrame:
        seen.update(kwargs, symbol=symbol)
        idx = pd.DatetimeIndex(pd.date_range("2024-01-02", "2024-01-31", freq="B"), name="Date")
        frame = anchored_synthetic_ohlcv(
            "SYN1/USDT", "1d", d("2024-01-01"), d("2024-01-01") + timedelta(days=len(idx) - 1)
        )
        out = frame[list(OHLCV_COLUMNS)].rename(columns=str.title)
        out.index = idx  # yfinance: naive dates for daily bars
        out["Adj Close"] = out["Close"]
        out.columns = pd.MultiIndex.from_product([out.columns, [symbol]])
        return out

    return download


def test_yfinance_is_research_only_and_its_end_is_made_inclusive() -> None:
    seen: dict[str, Any] = {}
    with structlog.testing.capture_logs() as logs:
        src = YFinanceSource(download=yf_download(seen), sleep=no_sleep)
    assert any(e["event"] == "yfinance_research_only" for e in logs)
    assert src.research_only and src.market == "equities"
    bars = src.fetch("AAPL", "1d", d("2024-01-02"), d("2024-01-31"))
    assert seen["end"] == date(2024, 2, 1) and seen["start"] == date(2024, 1, 2)
    assert seen["auto_adjust"] is False and seen["progress"] is False
    assert bars.index[0] == pd.Timestamp("2024-01-02", tz="UTC")
    assert list(bars.columns) == [*OHLCV_COLUMNS, "symbol", "market", "timeframe"]
    assert src.bucket.rate <= 1.0
    with pytest.raises(DataError, match="daily bars only"):
        src.fetch("AAPL", "1h", d("2024-01-02"), d("2024-01-31"))


def test_yfinance_uses_the_sdk_download_when_none_is_injected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import yfinance

    seen: dict[str, Any] = {}
    monkeypatch.setattr(yfinance, "download", yf_download(seen))
    with structlog.testing.capture_logs():
        src = YFinanceSource(sleep=no_sleep)
    assert len(src.fetch("MSFT", "1d", d("2024-01-02"), d("2024-01-05"))) == 4
    assert seen["symbol"] == "MSFT"


def test_yfinance_empty_and_blocked() -> None:
    with structlog.testing.capture_logs():
        empty = YFinanceSource(download=lambda *a, **k: pd.DataFrame(), sleep=no_sleep)
        legal = requests.Response()
        legal.status_code = 451
        blocked_error = requests.HTTPError("451 Client Error", response=legal)

        def blocked_download(*_a: Any, **_k: Any) -> pd.DataFrame:
            raise blocked_error

        blocked = YFinanceSource(download=blocked_download, sleep=no_sleep)
    assert empty.fetch("AAPL", "1d", d("2024-01-02"), d("2024-01-31")).empty
    with pytest.raises(RegionBlockedError, match="provider yfinance blocked"):
        blocked.fetch("AAPL", "1d", d("2024-01-02"), d("2024-01-31"))


# --------------------------------------------------------------------------- offline sources


def test_synthetic_and_fixture_sources() -> None:
    syn = SyntheticSource(market="equities")
    eq = syn.fetch("AAPL", "1d", d("2025-06-30"), d("2025-07-08"))
    assert [str(t.date()) for t in eq.index] == [
        "2025-06-30",
        "2025-07-01",
        "2025-07-02",
        "2025-07-03",
        "2025-07-07",
        "2025-07-08",
    ]
    assert syn.calls == 1 and syn.name == "synthetic"
    fx = FixtureSource(FIXTURES_DIR, "crypto")
    assert fx.path_for("BTC/USDT", "1d") == FIXTURES_DIR / "crypto" / "BTC_USDT_1d.parquet"
    window = fx.fetch("BTC/USDT", "1d", d("2024-03-01"), d("2024-03-31"))
    assert len(window) == 31 and window["close"].dtype == "float64" and fx.calls == 1
    with pytest.raises(DataError, match="fixture not found for DOGE/USDT 1d"):
        fx.fetch("DOGE/USDT", "1d", d("2024-03-01"), d("2024-03-31"))
    sources: list[BarSource] = [syn, fx]
    assert all(hasattr(s, "market") for s in sources)


# --------------------------------------------------------------------------- helpers


class _LazyCodeError(Exception):
    """Like alpaca-py's APIError on an HTML page: reading ``code`` raises."""

    def __init__(self, message: str, status: int) -> None:
        super().__init__(message)
        self.response = type("R", (), {"status_code": status})()

    @property
    def code(self) -> int:
        raise ValueError("Expecting value")

    @property
    def status_code(self) -> int:
        raise ValueError("lazy property failed")


def test_translate_error_survives_sdk_errors_that_raise_while_inspected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    blocked = _LazyCodeError("<html>not available in your region</html>", 403)
    with pytest.raises(RegionBlockedError, match="provider alpaca blocked"):
        translate_error(blocked, "alpaca", "AAPL 1d")
    plain = translate_error(_LazyCodeError("<html>Forbidden</html>", 403), "alpaca", "AAPL 1d")
    assert type(plain) is DataError and "alpaca fetch failed for AAPL 1d" in str(plain)

    def inspect_fails(exc: BaseException, provider: str) -> None:
        if not isinstance(exc, fetchers._InspectableError):
            raise ValueError("inspecting the SDK error failed")
        if exc.status_code == 451:
            raise RegionBlockedError(provider, str(exc))

    monkeypatch.setattr(fetchers, "raise_if_region_blocked", inspect_fails)
    status_451 = type("E", (Exception,), {"status_code": 451})("legal")
    with pytest.raises(RegionBlockedError):
        translate_error(status_451, "okx", "BTC/USDT 1d")
    other = translate_error(RuntimeError("boom"), "okx", "BTC/USDT 1d")
    assert isinstance(other.__cause__, RuntimeError)


def test_is_rate_limit_error() -> None:
    class _StatusError(Exception):
        def __init__(self, status: int) -> None:
            super().__init__("x")
            self.status_code = status

    assert is_rate_limit_error(_StatusError(429)) and is_rate_limit_error(_StatusError(418))
    assert not is_rate_limit_error(_StatusError(500))
    assert is_rate_limit_error(ccxt.RateLimitExceeded("x"))
    assert is_rate_limit_error(ccxt.DDoSProtection("x"))
    assert is_rate_limit_error(RuntimeError("HTTP 429 from upstream"))
    assert is_rate_limit_error(RuntimeError("Too Many Requests"))
    assert not is_rate_limit_error(RuntimeError("4290 rows"))
    response = requests.Response()
    response.status_code = 429
    assert is_rate_limit_error(requests.HTTPError(response=response))
    from yfinance.exceptions import YFRateLimitError

    assert is_rate_limit_error(YFRateLimitError())


def test_make_source(tmp_path: Path, network_guard: Any) -> None:
    assert isinstance(make_source("synthetic", "equities"), SyntheticSource)
    fx = make_source("fixtures", "crypto", fixtures_dir=tmp_path)
    assert isinstance(fx, FixtureSource) and fx.root == tmp_path
    default_fx = make_source("fixtures", "crypto")
    assert isinstance(default_fx, FixtureSource) and default_fx.root == Path("tests/fixtures")
    with pytest.raises(ConfigError, match="APCA_API_KEY_ID"):
        make_source("alpaca", "equities")
    alp = make_source("alpaca", "equities", alpaca_key=("k", "s"), rate_per_second=1.0)
    assert isinstance(alp, AlpacaSource) and alp.bucket.rate == 1.0
    with structlog.testing.capture_logs():
        assert isinstance(make_source("yfinance", "equities"), YFinanceSource)
    with pytest.raises(ConfigError, match="only serves the equities market"):
        make_source("yfinance", "crypto")
    ccxt_src = make_source("ccxt", "crypto", exchange="bybit", rate_per_second=2.0)
    assert isinstance(ccxt_src, CcxtSource) and ccxt_src.exchange_id == "bybit"
    assert ccxt_src.bucket.rate == 2.0
    kraken = make_source("kraken", "crypto")
    assert isinstance(kraken, CcxtSource) and kraken.name == "ccxt:kraken"
    with pytest.raises(ConfigError, match="only serves the crypto market"):
        make_source("ccxt", "equities")
    with pytest.raises(ConfigError, match="unknown data source or CCXT exchange 'nope'"):
        make_source("nope", "crypto")
