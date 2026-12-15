"""Optional integrations, each behind a key and a feature flag. The bot runs fully without them.

Absent means absent (plan 03e item 1): with no key, or ``enabled: false``, :func:`available`
reports the feature off, 04a registers no command for it, reports carry no section for it, and
nothing is logged. The core install (without the ``[ai]`` extra) imports this package and every
module in it; the Anthropic SDK is only imported inside the Anthropic client.

Modules: :mod:`.llm` (narrator, budget, provider choice), :mod:`.payload` (the allowlist),
:mod:`.narratives` (the three uses), :mod:`.news` (headlines), :mod:`.anthropic_client` and
:mod:`.openai_client` (one provider each), :mod:`.base` (shared types).
"""

from __future__ import annotations

from dataclasses import dataclass

from kestrel.config import IntegrationsConfig, Secrets

NARRATIVE_SECTION_ID = "ai-narrative"
"""HTML ``id`` of the report section that holds the AI narrative (only when one was produced)."""

HEADLINES_SECTION_ID = "news-headlines"
"""HTML ``id`` of the report section that holds news headlines (only when there are some)."""

NARRATIVE_LABEL = "AI-written summary of the figures in this report. Not financial advice."
"""Caption to show with a narrative."""

HEADLINES_LABEL = "Headlines for context only. Never used as a trading signal."
"""Caption to show with headlines."""


@dataclass(frozen=True)
class Availability:
    """Which optional integrations are on. Safe to print: presence and reasons only.

    Attributes:
        ai: The AI narrative can run (enabled, keyed, provider installed).
        news: News headlines can be fetched (enabled and keyed).
        ai_provider: ``"anthropic"``, ``"openai"`` or ``None``.
        ai_model: The model id that would be called, or ``None``.
        ai_reason: One line on why the AI narrative is on or off.
        news_reason: One line on why news is on or off.
    """

    ai: bool
    news: bool
    ai_provider: str | None
    ai_model: str | None
    ai_reason: str
    news_reason: str

    @property
    def any(self) -> bool:
        """Whether any optional integration is on."""
        return self.ai or self.news


def available(cfg: IntegrationsConfig, secrets: Secrets) -> Availability:
    """Report which optional integrations are on. Never logs, never raises, never calls out.

    04a registers ``explain`` and ``strategies describe`` only when ``ai`` is true, and the
    report writers add a narrative or headlines section only when one was produced.

    Args:
        cfg: ``RunConfig.integrations``.
        secrets: Loaded secrets (``Secrets.load()`` in the CLI); only presence is read.

    Returns:
        The availability of each integration with a one-line reason.
    """
    from kestrel.integrations.llm import resolve_provider

    choice = resolve_provider(cfg.llm, secrets)
    if not cfg.news.enabled:
        news, news_reason = False, "integrations.news.enabled is false"
    elif not secrets.has("kestrel_news_api_key"):
        news, news_reason = False, "KESTREL_NEWS_API_KEY is not set"
    else:
        news, news_reason = True, "newsapi"
    return Availability(
        ai=choice.provider is not None,
        news=news,
        ai_provider=choice.provider,
        ai_model=choice.model,
        ai_reason=choice.reason,
        news_reason=news_reason,
    )


__all__ = [
    "HEADLINES_LABEL",
    "HEADLINES_SECTION_ID",
    "NARRATIVE_LABEL",
    "NARRATIVE_SECTION_ID",
    "Availability",
    "available",
]
