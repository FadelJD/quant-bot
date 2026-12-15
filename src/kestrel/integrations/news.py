"""Optional news headlines for the daily report. Context only, never a signal in v1.

``import-linter`` forbids ``strategies``, ``risk``, ``backtest`` and ``live.runner`` from importing
this package, and headlines never enter the AI payload allowlist.

One implementation, :class:`NewsApiSource` (newsapi.org ``/v2/everything``, key in
``KESTREL_NEWS_API_KEY``), wrapped in :class:`DailyCache`: one request per query per UTC day, and
never more than :data:`MAX_REQUESTS_PER_DAY` a day in total, well under the free tier. Recorded
2026-12-15 from the skeleton and general knowledge, **not** verified (the provider's site is
blocked from the build environment; owner check in ``docs/handoff/03e.md``): free "Developer"
plan, 100 requests a day, articles delayed by about a day, terms limited to development use.

To add a source: implement :class:`NewsSource` (``name`` plus ``headlines(query, limit)``, returning
``[]`` with one warning on failure) and return it from :func:`build_news_source`.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

from kestrel.clock import Clock, RealClock
from kestrel.config import NewsConfig, Secrets
from kestrel.logsetup import get_logger

if TYPE_CHECKING:
    import httpx

log = get_logger(__name__)

NEWSAPI_URL = "https://newsapi.org/v2/everything"
DEFAULT_CACHE_DIR = Path("data/cache/news")
MAX_REQUESTS_PER_DAY = 20
"""Hard daily cap on requests to the news provider (its free tier allows 100)."""
CACHE_KEEP_DAYS = 7
TIMEOUT_S = 30.0
MAX_TITLE_CHARS = 200
MAX_SOURCE_CHARS = 80
MAX_URL_CHARS = 500

_CONTROL = re.compile(r"[\x00-\x1f\x7f]")


@dataclass(frozen=True)
class Headline:
    """One headline: plain text and an http(s) link, already cleaned.

    Attributes:
        title: Headline text.
        source: Publisher name.
        url: Link (``""`` when the provider's was not a plain http(s) URL).
        published_at: Publication time in UTC, when known.
    """

    title: str
    source: str
    url: str
    published_at: datetime | None = None


class NewsSource(Protocol):
    """Fetch recent headlines for a query."""

    name: str

    def headlines(self, query: str, limit: int) -> list[Headline]:
        """Return up to ``limit`` headlines; ``[]`` with one warning on failure."""
        ...


def _clean(value: object, limit: int) -> str:
    text = " ".join(_CONTROL.sub(" ", value).split()) if isinstance(value, str) else ""
    return text if len(text) <= limit else text[: limit - 3].rstrip() + "..."


def _url(value: object) -> str:
    if not isinstance(value, str) or len(value) > MAX_URL_CHARS:
        return ""
    if not re.match(r"^https?://[^\s\"'<>]+$", value):
        return ""
    return value


def _when(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        ts = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return ts.astimezone(UTC) if ts.tzinfo is not None else None


def headline_from(raw: Any, default_source: str = "") -> Headline | None:
    """Build a cleaned :class:`Headline` from one provider article, or ``None`` without a title.

    Args:
        raw: One article mapping (``title``, ``source.name``, ``url``, ``publishedAt``).
        default_source: Source name when the article has none.

    Returns:
        The headline, or ``None``.
    """
    if not isinstance(raw, dict):
        return None
    title = _clean(raw.get("title"), MAX_TITLE_CHARS)
    if not title or title == "[Removed]":
        return None
    source = raw.get("source")
    name = source.get("name") if isinstance(source, dict) else source
    return Headline(
        title=title,
        source=_clean(name, MAX_SOURCE_CHARS) or default_source,
        url=_url(raw.get("url")),
        published_at=_when(raw.get("publishedAt")),
    )


class NewsApiSource:
    """newsapi.org ``/v2/everything``; the key travels in the ``X-Api-Key`` header, never the URL.

    Args:
        api_key: ``KESTREL_NEWS_API_KEY``.
        http: An ``httpx.Client`` (tests pass one over ``httpx.MockTransport``).
        timeout_s: Request timeout.
    """

    name = "newsapi"

    def __init__(
        self, api_key: str, *, http: httpx.Client | None = None, timeout_s: float = TIMEOUT_S
    ) -> None:
        self._key = api_key
        self._http = http
        self.timeout_s = timeout_s

    def __repr__(self) -> str:
        return "NewsApiSource()"

    def headlines(self, query: str, limit: int) -> list[Headline]:
        """Fetch headlines; on any failure return ``[]`` with one warning.

        Args:
            query: Search terms (``"BTC OR ETH"``).
            limit: Most headlines wanted (clamped to 1..20).

        Returns:
            Cleaned headlines, newest first.
        """
        import httpx  # lazy: keeps `import kestrel.integrations` light

        limit = max(1, min(int(limit), 20))
        http = self._http or httpx.Client(timeout=self.timeout_s)
        try:
            r = http.get(
                NEWSAPI_URL,
                params={"q": query, "pageSize": limit, "sortBy": "publishedAt", "language": "en"},
                headers={"X-Api-Key": self._key},
                timeout=self.timeout_s,
            )
            status = r.status_code
            data = r.json() if status < 400 else None
        except (httpx.HTTPError, ValueError) as exc:
            log.warning("news_failed", source=self.name, kind=type(exc).__name__)
            return []
        finally:
            if self._http is None:
                http.close()
        if status >= 400 or not isinstance(data, dict) or data.get("status") != "ok":
            code = data.get("code") if isinstance(data, dict) else None
            log.warning("news_failed", source=self.name, status=status, code=code)
            return []
        articles = data.get("articles")
        if not isinstance(articles, list):
            articles = []
        out = [h for h in (headline_from(a, self.name) for a in articles) if h is not None]
        return out[:limit]


class DailyCache:
    """Cache another source's headlines per query and UTC day, with a hard daily request cap.

    Args:
        source: The wrapped source.
        cache_dir: Folder for the cache files (``<name>-YYYY-MM-DD-<hash>.json``).
        clock: Clock for the UTC day.
        max_requests_per_day: Requests allowed per UTC day across all queries.
    """

    def __init__(
        self,
        source: NewsSource,
        cache_dir: Path,
        *,
        clock: Clock | None = None,
        max_requests_per_day: int = MAX_REQUESTS_PER_DAY,
    ) -> None:
        self.source = source
        self.name = source.name
        self.cache_dir = Path(cache_dir)
        self.clock = clock or RealClock()
        self.max_requests_per_day = max_requests_per_day

    def headlines(self, query: str, limit: int) -> list[Headline]:
        """Return today's cached headlines for ``query``, fetching at most once a day.

        Args:
            query: Search terms.
            limit: Most headlines wanted.

        Returns:
            Headlines (``[]`` when the source failed or the daily cap is reached).
        """
        day = self.clock.now().astimezone(UTC).date()
        digest = hashlib.sha256(query.encode("utf-8")).hexdigest()[:12]
        path = self.cache_dir / f"{self.name}-{day.isoformat()}-{digest}.json"
        cached = self._load(path)
        if cached is not None:
            return cached[:limit]
        counter = self.cache_dir / f"{self.name}-{day.isoformat()}-requests.json"
        used = self._count(counter)
        if used >= self.max_requests_per_day:
            log.warning("news_daily_cap", source=self.name, requests=used)
            return []
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        counter.write_text(json.dumps({"requests": used + 1}), encoding="utf-8")
        fresh = self.source.headlines(query, limit)
        if fresh:
            rows = [
                {
                    "title": h.title,
                    "source": h.source,
                    "url": h.url,
                    "publishedAt": h.published_at.isoformat() if h.published_at else None,
                }
                for h in fresh
            ]
            path.write_text(json.dumps(rows, indent=1), encoding="utf-8")
        self._prune(day)
        return fresh[:limit]

    def _load(self, path: Path) -> list[Headline] | None:
        try:
            rows = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(rows, list):
            return None
        return [h for h in (headline_from(r, self.name) for r in rows) if h is not None]

    @staticmethod
    def _count(path: Path) -> int:
        try:
            value = json.loads(path.read_text(encoding="utf-8")).get("requests", 0)
        except (OSError, ValueError, AttributeError):
            return 0
        return int(value) if isinstance(value, int) else 0

    def _prune(self, today: date) -> None:
        oldest = (today - timedelta(days=CACHE_KEEP_DAYS)).isoformat()
        pattern = re.compile(rf"^{re.escape(self.name)}-(\d{{4}}-\d{{2}}-\d{{2}})-")
        for f in self.cache_dir.glob(f"{self.name}-*.json"):
            m = pattern.match(f.name)
            if m and m.group(1) < oldest:
                f.unlink(missing_ok=True)


def build_news_source(
    cfg: NewsConfig,
    secrets: Secrets,
    *,
    cache_dir: Path | None = DEFAULT_CACHE_DIR,
    clock: Clock | None = None,
    http: httpx.Client | None = None,
) -> NewsSource | None:
    """Return the cached news source when enabled and keyed, else ``None`` (feature absent).

    Args:
        cfg: ``integrations.news``.
        secrets: Loaded secrets.
        cache_dir: Cache folder (pass ``cfg.data.cache_dir / "news"``); ``None`` disables the
            cache and the daily cap.
        clock: Clock for the cache's UTC day.
        http: Optional ``httpx.Client`` for the source.

    Returns:
        A source, or ``None``.
    """
    if not cfg.enabled or not secrets.has("kestrel_news_api_key"):
        return None
    key = secrets.kestrel_news_api_key
    if key is None:
        return None
    source = NewsApiSource(key.get_secret_value(), http=http)
    if cache_dir is None:
        return source
    return DailyCache(source, cache_dir, clock=clock)


def query_for_symbols(symbols: Iterable[str], max_terms: int = 5) -> str:
    """Build a search query from universe symbols: base assets joined with ``OR``.

    Args:
        symbols: ``"BTC/USDT"`` or ``"AAPL"`` style symbols.
        max_terms: Most terms in the query.

    Returns:
        ``"BTC OR ETH OR SOL"``; ``""`` for no usable symbols.
    """
    terms: list[str] = []
    for symbol in symbols:
        base = re.split(r"[/:\-]", str(symbol))[0].strip().upper()
        if re.fullmatch(r"[A-Z0-9.]{1,12}", base) and base not in terms:
            terms.append(base)
        if len(terms) >= max_terms:
            break
    return " OR ".join(terms)


def headlines_for_report(
    source: NewsSource | None, symbols: Iterable[str], limit: int
) -> list[Headline]:
    """Headlines for the daily report's context section; ``[]`` when the feature is absent.

    Args:
        source: From :func:`build_news_source` (``None`` when absent).
        symbols: The universe.
        limit: ``integrations.news.max_headlines``.

    Returns:
        Up to ``limit`` headlines. Render them escaped, as context only.
    """
    if source is None or limit <= 0:
        return []
    query = query_for_symbols(symbols)
    if not query:
        return []
    return source.headlines(query, limit)[:limit]
