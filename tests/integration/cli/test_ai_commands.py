"""The optional AI and news integrations at the CLI (spec 15): ``explain`` and ``strategies
describe`` exist only with a config that enables ``integrations.llm`` and its key; with a provider
they narrate, without one they fall back to plain text. The provider is a fake client and the news
source a fake source: nothing reaches the network."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from kestrel import cli, wiring
from kestrel.clock import SimClock
from kestrel.config import Secrets
from kestrel.integrations import llm as llm_module
from kestrel.integrations import news as news_module
from kestrel.integrations.base import LLMResponse
from kestrel.integrations.news import Headline
from kestrel.live.state import StateStore
from tests.integration.cli.cliutil import fails, jok, ok, write_short_config

FAKE_TEXT = "The backtest returned the figures shown; the verdict lists its reasons."
AI = "configs/ai.yaml"


class FakeClient:
    """A provider client that answers every prompt with :data:`FAKE_TEXT`."""

    provider = "anthropic"
    model = "fake-model"

    def __init__(self) -> None:
        self.prompts: list[str] = []

    def output_ceiling(self, max_tokens: int) -> int:
        return max_tokens

    def complete(self, system: str, prompt: str, *, max_tokens: int) -> LLMResponse:
        self.prompts.append(prompt)
        return LLMResponse(FAKE_TEXT, 120, 30, "anthropic", "fake-model", "end_turn")


class FakeNews:
    """A news source with one headline, whatever the query."""

    name = "fake-news"

    def headlines(self, query: str, limit: int) -> list[Headline]:
        return [Headline("Crypto markets steady", "Wire", "https://news.example.com/a", None)]


@pytest.fixture
def ai_project(kestrel_project: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A project with an AI-enabled config and a (fake) key; the CLI's commands restored after."""
    write_short_config(kestrel_project)
    text = (kestrel_project / "configs" / "short.yaml").read_text(encoding="utf-8")
    (kestrel_project / AI).write_text(
        text + "integrations:\n  llm: { enabled: true, provider: anthropic }\n", encoding="utf-8"
    )
    monkeypatch.setenv("ANTHROPIC_API_KEY", "-".join(["placeholder", "not", "a", "key"]))
    monkeypatch.setattr(cli.app, "registered_commands", list(cli.app.registered_commands))
    monkeypatch.setattr(
        cli.strategies_app, "registered_commands", list(cli.strategies_app.registered_commands)
    )
    return kestrel_project


def test_ai_commands_registered_only_with_an_enabled_config_and_a_key(
    ai_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert cli._register_ai_commands(["explain", "--config", "configs/short.yaml"]) is False
    monkeypatch.delenv("ANTHROPIC_API_KEY")
    assert cli._register_ai_commands(["explain", "--config", AI]) is False
    fails(2, "explain", "--run-id", "x", "--config", AI)  # absent: no such command
    monkeypatch.setenv("ANTHROPIC_API_KEY", "-".join(["placeholder", "not", "a", "key"]))
    assert cli._register_ai_commands(["explain", "--config", AI]) is True
    assert "--run-id" in ok("explain", "--help").stdout
    assert "Usage: " in ok("strategies", "describe", "--help").stdout


def test_explain_describe_and_the_report_narrative_with_a_provider(
    ai_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = FakeClient()
    monkeypatch.setattr(llm_module, "build_client", lambda *a, **k: client)
    assert cli._register_ai_commands(["--config", AI]) is True
    out = jok("backtest", "--config", AI, "--no-validate")
    assert out["narrative"] is True
    report = (ai_project / out["report"]).read_text(encoding="utf-8")
    assert 'id="narrative"' in report and FAKE_TEXT in report
    explained = jok("explain", "--run-id", out["run_id"], "--config", AI)
    assert explained == {"run_id": out["run_id"], "source": "ai", "text": FAKE_TEXT}
    assert FAKE_TEXT in ok("explain", "--run-id", out["run_id"], "--config", AI).stdout
    described = jok("strategies", "describe", "boll_revert", "--config", AI)
    assert described == {"name": "boll_revert", "source": "ai", "text": FAKE_TEXT}
    assert FAKE_TEXT in ok("strategies", "describe", "sma_cross", "--config", AI).stdout
    assert client.prompts and all("placeholder" not in p for p in client.prompts)


def test_explain_and_describe_fall_back_to_plain_text(
    ai_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(llm_module, "build_client", lambda *a, **k: None)
    out = jok("backtest", "--config", "configs/short.yaml", "--no-validate")
    cfg = wiring.resolve_config(ai_project / AI)
    secrets = wiring.load_secrets()
    clock = SimClock(datetime(2025, 1, 1, tzinfo=UTC))
    plain = wiring.explain(cfg, secrets, clock, run_id=out["run_id"])
    assert plain["source"] == "plain" and plain["run_id"] == out["run_id"]
    assert "sharpe" in plain["text"] and FAKE_TEXT not in plain["text"]
    schema = wiring.describe(cfg, secrets, clock, name="sma_cross")
    assert schema["source"] == "schema" and '"fast"' in schema["text"]


def test_report_headlines_from_a_news_source(
    ai_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    text = (ai_project / "configs" / "short.yaml").read_text(encoding="utf-8")
    (ai_project / "configs" / "news.yaml").write_text(
        text + "integrations:\n  news: { enabled: true }\n", encoding="utf-8"
    )
    monkeypatch.setenv("KESTREL_NEWS_API_KEY", "-".join(["placeholder", "news", "key"]))
    monkeypatch.setattr(news_module, "build_news_source", lambda *a, **k: FakeNews())
    out = jok("backtest", "--config", "configs/news.yaml", "--no-validate")
    assert out["narrative"] is False
    report = (ai_project / out["report"]).read_text(encoding="utf-8")
    assert "Crypto markets steady" in report and "news.example.com" in report
    assert "https://news.example.com" not in report  # host only, never the link


def test_weekly_report_renderer_with_the_narrative(
    ai_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(llm_module, "build_client", lambda *a, **k: FakeClient())
    kept = jok("run", "--rehearse", "2d", "--config", AI, "--keep-state", "kept",
               "--start", "2024-06-03")  # fmt: skip
    cfg = wiring.resolve_config(ai_project / AI)
    clock = SimClock(datetime(2024, 6, 6, tzinfo=UTC))
    secrets = Secrets(_env_file=None, ANTHROPIC_API_KEY="-".join(["placeholder", "key"]))  # type: ignore[call-arg]
    render = wiring.build_live_report_renderer(cfg, secrets, clock)
    assert render is not None
    store = StateStore(ai_project / "kept" / "state" / "kestrel.db", mode="existing")
    try:
        path = render(store, kept["run_id"], ai_project / "weekly.html", "UTC")
    finally:
        store.close()
    page = path.read_text(encoding="utf-8")
    assert FAKE_TEXT in page and "kestrel paper trading report" in page
