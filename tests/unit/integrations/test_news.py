"""News headlines (spec section 15): one source behind a key, context only, never a signal.

``NewsApiSource`` runs over ``httpx.MockTransport``. ``DailyCache`` asks once per query per UTC day
and never more than 20 times a day; a failure is ``[]`` with one warning and is not cached.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

from kestrel.clock import SimClock
from kestrel.config import NewsConfig
from kestrel.integrations.news import (
    CACHE_KEEP_DAYS,
    MAX_REQUESTS_PER_DAY,
    MAX_TITLE_CHARS,
    NEWSAPI_URL,
    DailyCache,
    Headline,
    NewsApiSource,
    build_news_source,
    headline_from,
    headlines_for_report,
    query_for_symbols,
)
from tests.unit.integrations._doubles import events, fake_key, make_secrets, warnings_in

KEY = fake_key("news")
DAY = datetime(2026, 12, 15, 9, 0, tzinfo=UTC)


def article(title: str = "Bitcoin steadies", **kw: Any) -> dict[str, Any]:
    return {
        "title": title,
        "source": {"name": "Example Wire"},
        "url": "https://news.example.com/a",
        "publishedAt": "2026-12-15T07:30:00Z",
        **kw,
    }


def newsapi(handler: Any) -> tuple[NewsApiSource, list[httpx.Request]]:
    seen: list[httpx.Request] = []

    def record(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        result: httpx.Response = handler(request)
        return result

    http = httpx.Client(transport=httpx.MockTransport(record))
    return NewsApiSource(KEY, http=http), seen


def ok(*articles: dict[str, Any]) -> Any:
    return lambda r: httpx.Response(200, json={"status": "ok", "articles": list(articles)})


class CountingSource:
    name = "fake"

    def __init__(self, items: list[Headline] | None = None) -> None:
        self.queries: list[tuple[str, int]] = []
        self.items = items if items is not None else [Headline("t", "s", "https://x", None)]

    def headlines(self, query: str, limit: int) -> list[Headline]:
        self.queries.append((query, limit))
        return list(self.items)


# --------------------------------------------------------------------------- NewsApiSource


def test_the_key_travels_in_a_header_never_the_url() -> None:
    source, seen = newsapi(ok(article()))
    out = source.headlines("BTC OR ETH", 5)
    (req,) = seen
    assert req.headers["x-api-key"] == KEY and KEY not in str(req.url)
    assert str(req.url).startswith(NEWSAPI_URL)
    assert dict(req.url.params) == {
        "q": "BTC OR ETH",
        "pageSize": "5",
        "sortBy": "publishedAt",
        "language": "en",
    }
    assert out == [
        Headline(
            "Bitcoin steadies",
            "Example Wire",
            "https://news.example.com/a",
            datetime(2026, 12, 15, 7, 30, tzinfo=UTC),
        )
    ]
    assert KEY not in repr(source)


@pytest.mark.parametrize(("limit", "sent"), [(0, "1"), (5, "5"), (500, "20")])
def test_the_page_size_is_clamped(limit: int, sent: str) -> None:
    source, seen = newsapi(ok())
    source.headlines("q", limit)
    assert seen[0].url.params["pageSize"] == sent


@pytest.mark.parametrize(
    "handler",
    [
        lambda r: httpx.Response(429, json={"status": "error", "code": "rateLimited"}),
        lambda r: httpx.Response(200, json={"status": "error", "code": "apiKeyInvalid"}),
        lambda r: httpx.Response(200, content=b"<html>"),
        lambda r: httpx.Response(200, json=["not", "a", "dict"]),
    ],
)
def test_a_failure_is_empty_with_one_warning(handler: Any) -> None:
    source, _ = newsapi(handler)
    with events() as logs:
        assert source.headlines("q", 5) == []
    (warning,) = warnings_in(logs)
    assert warning["event"] == "news_failed" and KEY not in str(warning)


def test_a_transport_failure_is_empty_with_one_warning() -> None:
    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    source, _ = newsapi(down)
    with events() as logs:
        assert source.headlines("q", 5) == []
    assert [w["kind"] for w in warnings_in(logs)] == ["ConnectError"]


def test_articles_are_cleaned() -> None:
    source, _ = newsapi(
        ok(
            article("Line\nbreak\x00 and\ttabs", url="javascript:alert(1)"),
            article("[Removed]"),
            article(""),
            article("x" * 500, source="Plain Source", publishedAt="yesterday"),
            "not a dict",  # type: ignore[arg-type]
            article("Naive time", publishedAt="2026-12-15T07:30:00", source={}),
        )
    )
    out = source.headlines("q", 20)
    assert [h.title[:20] for h in out] == ["Line break and tabs", "x" * 20, "Naive time"]
    assert out[0].url == ""
    assert len(out[1].title) == MAX_TITLE_CHARS and out[1].title.endswith("...")
    assert out[1].source == "Plain Source" and out[1].published_at is None
    assert out[2].source == "newsapi" and out[2].published_at is None


def test_articles_missing_from_the_reply() -> None:
    source, _ = newsapi(lambda r: httpx.Response(200, json={"status": "ok", "articles": None}))
    assert source.headlines("q", 5) == []


def test_headline_from_requires_a_mapping_with_a_title() -> None:
    assert headline_from("x") is None and headline_from({"title": None}) is None
    h = headline_from({"title": "t", "url": "http://a.example/" + "p" * 600})
    assert h is not None and h.url == "" and h.source == ""


# --------------------------------------------------------------------------- the daily cache


def test_one_request_per_query_per_utc_day(tmp_path: Path) -> None:
    source = CountingSource()
    clock = SimClock(DAY)
    cache = DailyCache(source, tmp_path, clock=clock)
    assert cache.name == "fake"
    first = cache.headlines("BTC", 5)
    assert cache.headlines("BTC", 5) == first and cache.headlines("BTC", 1) == first[:1]
    assert source.queries == [("BTC", 5)]
    cache.headlines("ETH", 5)
    assert len(source.queries) == 2
    clock.advance(timedelta(hours=15))  # 00:00 UTC the next day
    cache.headlines("BTC", 5)
    assert len(source.queries) == 3
    counter = json.loads((tmp_path / "fake-2026-12-16-requests.json").read_text(encoding="utf-8"))
    assert counter == {"requests": 1}


def test_the_daily_cap(tmp_path: Path) -> None:
    assert MAX_REQUESTS_PER_DAY == 20
    source = CountingSource()
    cache = DailyCache(source, tmp_path, clock=SimClock(DAY), max_requests_per_day=3)
    with events() as logs:
        results = [cache.headlines(f"q{i}", 5) for i in range(5)]
    assert len(source.queries) == 3
    assert results[3:] == [[], []]
    assert [w["event"] for w in warnings_in(logs)] == ["news_daily_cap", "news_daily_cap"]


def test_failures_are_not_cached(tmp_path: Path) -> None:
    source = CountingSource(items=[])
    cache = DailyCache(source, tmp_path, clock=SimClock(DAY))
    assert cache.headlines("BTC", 5) == [] and cache.headlines("BTC", 5) == []
    assert len(source.queries) == 2


def test_old_cache_files_are_pruned(tmp_path: Path) -> None:
    old = (DAY - timedelta(days=CACHE_KEEP_DAYS + 1)).date().isoformat()
    kept = (DAY - timedelta(days=CACHE_KEEP_DAYS)).date().isoformat()
    for name in (f"fake-{old}-abc.json", f"fake-{kept}-abc.json", f"other-{old}-abc.json"):
        (tmp_path / name).write_text("[]", encoding="utf-8")
    DailyCache(CountingSource(), tmp_path, clock=SimClock(DAY)).headlines("BTC", 5)
    names = sorted(p.name for p in tmp_path.iterdir())
    assert f"fake-{old}-abc.json" not in names
    assert f"fake-{kept}-abc.json" in names and f"other-{old}-abc.json" in names


def test_a_damaged_cache_file_is_refetched(tmp_path: Path) -> None:
    source = CountingSource()
    cache = DailyCache(source, tmp_path, clock=SimClock(DAY))
    cache.headlines("BTC", 5)
    for f in tmp_path.glob("fake-2026-12-15-*.json"):
        f.write_text(
            "{not json" if "requests" not in f.name else '{"requests": "x"}', encoding="utf-8"
        )
    cache.headlines("BTC", 5)
    assert len(source.queries) == 2


# --------------------------------------------------------------------------- wiring


def test_build_news_source_needs_the_flag_and_the_key(tmp_path: Path) -> None:
    keyed = make_secrets("KESTREL_NEWS_API_KEY")
    on = NewsConfig(enabled=True)
    assert build_news_source(NewsConfig(), keyed, cache_dir=tmp_path) is None
    assert build_news_source(on, make_secrets(), cache_dir=tmp_path) is None
    cached = build_news_source(on, keyed, cache_dir=tmp_path / "news", clock=SimClock(DAY))
    assert isinstance(cached, DailyCache) and isinstance(cached.source, NewsApiSource)
    plain = build_news_source(on, keyed, cache_dir=None)
    assert isinstance(plain, NewsApiSource)


def test_query_for_symbols() -> None:
    assert query_for_symbols(["BTC/USDT", "ETH/USDT", "btc/usdc", "BTC-PERP"]) == "BTC OR ETH"
    assert (
        query_for_symbols(["AAPL", "BRK.B", "MSFT", "X", "Y", "Z"])
        == "AAPL OR BRK.B OR MSFT OR X OR Y"
    )
    assert query_for_symbols(["???", ""]) == ""


def test_headlines_for_report() -> None:
    source = CountingSource(items=[Headline(f"t{i}", "s", "", None) for i in range(9)])
    assert [h.title for h in headlines_for_report(source, ["BTC/USDT"], 3)] == ["t0", "t1", "t2"]
    assert source.queries == [("BTC", 3)]
    assert headlines_for_report(source, ["BTC/USDT"], 0) == []
    assert headlines_for_report(source, ["???"], 3) == []
    assert len(source.queries) == 1
