"""Absent key means absent feature (spec section 15).

"With no key, every AI feature is simply absent from the CLI help and the reports, with no
errors." Here: ``available()`` reports it off with a reason, no client or news source is built, and
every narrative use returns ``None`` without reading a file or writing a log line.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from kestrel.config import IntegrationsConfig, LLMConfig, NewsConfig
from kestrel.integrations import (
    HEADLINES_LABEL,
    HEADLINES_SECTION_ID,
    NARRATIVE_LABEL,
    NARRATIVE_SECTION_ID,
    available,
)
from kestrel.integrations import llm as llm_module
from kestrel.integrations.llm import (
    MemoryUsageStore,
    build_client,
    build_narrator,
    resolve_provider,
)
from kestrel.integrations.narratives import describe_strategy, explain_run, narrate_report
from kestrel.integrations.news import build_news_source, headlines_for_report
from tests.helpers import REPO_ROOT
from tests.unit.integrations._doubles import events, llm_cfg, make_secrets, sim_clock

ON = IntegrationsConfig(llm=LLMConfig(enabled=True), news=NewsConfig(enabled=True))


def test_nothing_is_on_by_default_even_with_every_key() -> None:
    a = available(
        IntegrationsConfig(),
        make_secrets("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "KESTREL_NEWS_API_KEY"),
    )
    assert (a.ai, a.news, a.any) == (False, False, False)
    assert a.ai_provider is None and a.ai_model is None
    assert a.ai_reason == "integrations.llm.enabled is false"
    assert a.news_reason == "integrations.news.enabled is false"


def test_enabled_without_keys_is_absent_with_reasons() -> None:
    with events() as logs:
        a = available(ON, make_secrets())
    assert logs == []
    assert not a.any
    assert a.ai_reason == "ANTHROPIC_API_KEY is not set; OPENAI_API_KEY is not set"
    assert a.news_reason == "KESTREL_NEWS_API_KEY is not set"


def test_reasons_never_carry_a_key() -> None:
    secrets = make_secrets("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "KESTREL_NEWS_API_KEY")
    a = available(ON, secrets)
    assert a.ai and a.news and a.any
    assert "placeholder" not in repr(a) and "placeholder" not in repr(
        resolve_provider(ON.llm, secrets)
    )
    assert a.news_reason == "newsapi"


def test_absent_means_no_client_no_source_and_no_narrative(tmp_path: Path) -> None:
    secrets = make_secrets()
    store = MemoryUsageStore()
    with events() as logs:
        assert build_client(ON.llm, secrets) is None
        narrator = build_narrator(ON.llm, secrets, store, clock=sim_clock())
        assert narrator.available is False
        assert narrate_report(narrator, "daily", metrics={"equity": 1.0}) is None
        assert narrate_report(narrator, "weekly", metrics={"equity": 1.0}) is None
        # Absent comes first: no file is read, even for a run that does not exist.
        assert explain_run(narrator, tmp_path / "nowhere", "../../etc") is None
        assert describe_strategy(narrator, "no_such_strategy") is None
        assert build_news_source(ON.news, secrets, cache_dir=tmp_path / "news") is None
        assert headlines_for_report(None, ["BTC/USDT"], 5) == []
        assert narrator.tokens_this_month() == 0
    assert logs == []
    assert store.rows == []
    assert list(tmp_path.iterdir()) == []


def test_disabled_with_keys_is_absent_too(tmp_path: Path) -> None:
    secrets = make_secrets("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "KESTREL_NEWS_API_KEY")
    off = IntegrationsConfig()
    assert build_client(off.llm, secrets) is None
    assert build_narrator(off.llm, secrets, MemoryUsageStore()).available is False
    assert build_news_source(off.news, secrets, cache_dir=tmp_path) is None


def test_without_the_ai_extra_anthropic_is_absent_and_openai_still_works(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(llm_module, "sdk_available", lambda: False)
    only_anthropic = make_secrets("ANTHROPIC_API_KEY")
    choice = resolve_provider(llm_cfg(), only_anthropic)
    assert choice.provider is None
    assert "install the [ai] extra" in choice.reason
    assert build_client(llm_cfg(), only_anthropic) is None
    both = make_secrets("ANTHROPIC_API_KEY", "OPENAI_API_KEY")
    assert resolve_provider(llm_cfg(), both).provider == "openai"


@pytest.mark.parametrize(
    ("cfg", "present", "provider", "model"),
    [
        ({}, ("ANTHROPIC_API_KEY", "OPENAI_API_KEY"), "anthropic", "claude-opus-5-5"),
        ({}, ("OPENAI_API_KEY",), "openai", "gpt-5-mini"),
        ({"provider": "openai"}, ("ANTHROPIC_API_KEY", "OPENAI_API_KEY"), "openai", "gpt-5-mini"),
        ({"provider": "anthropic"}, ("OPENAI_API_KEY",), None, None),
        ({"model": "gpt-x"}, ("ANTHROPIC_API_KEY", "OPENAI_API_KEY"), "openai", "gpt-x"),
        ({"model": "claude-other"}, ("OPENAI_API_KEY",), None, None),
        ({"provider": "openai", "model": "claude-x"}, ("OPENAI_API_KEY",), "openai", "claude-x"),
    ],
)
def test_provider_choice(
    cfg: dict[str, str], present: tuple[str, ...], provider: str | None, model: str | None
) -> None:
    choice = resolve_provider(llm_cfg(**cfg), make_secrets(*present))
    assert (choice.provider, choice.model) == (provider, model)
    if provider is None:
        assert choice.reason
    else:
        assert choice.reason == f"{provider} ({model})"


def test_model_mismatch_is_explained() -> None:
    choice = resolve_provider(llm_cfg(model="claude-other"), make_secrets("OPENAI_API_KEY"))
    assert (
        choice.reason == "ANTHROPIC_API_KEY is not set; model 'claude-other' is not a openai model"
    )


def test_report_sections_are_named_and_labelled() -> None:
    assert NARRATIVE_SECTION_ID == "narrative" and HEADLINES_SECTION_ID == "headlines"
    assert "Not financial advice" in NARRATIVE_LABEL
    assert "Never used as a trading signal" in HEADLINES_LABEL


@pytest.mark.integration  # a fresh interpreter: about 0.5 s
def test_the_core_import_loads_no_provider_sdk() -> None:
    code = (
        "import sys\n"
        "import kestrel.integrations, kestrel.integrations.llm, kestrel.integrations.narratives\n"
        "import kestrel.integrations.news, kestrel.integrations.payload\n"
        "print('anthropic' in sys.modules, 'httpx' in sys.modules)\n"
    )
    out = subprocess.run(
        [sys.executable, "-c", code],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
        timeout=120,
    ).stdout
    assert out.split() == ["False", "False"]
