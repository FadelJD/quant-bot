"""Re-run every "Done when" check of plan 03e (optional integrations: AI narrative and news).

Standard library plus kestrel (and its dependencies) only. No network: every provider is a fake
object or an in-process mock transport, and a socket tripwire records (and blocks) any connection
attempt made by the in-process checks. One line per check; exit 1 if any check fails. Run from the
repo root:

    uv run python scripts/checks/03e.py

Fake keys are assembled at run time from harmless parts so the secrets scan stays clean, and no key
value is ever printed.
"""

from __future__ import annotations

import ast
import contextlib
import importlib
import inspect
import json
import logging
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import tomllib
import traceback
import typing
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
PKG = ROOT / "src" / "kestrel" / "integrations"
OWNED = [*sorted(p.relative_to(ROOT).as_posix() for p in PKG.glob("*.py")), "scripts/checks/03e.py"]
HANDOFF = "docs/handoff/03e.md"
KEY_ENV = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "OPENAI_API_KEY", "KESTREL_NEWS_API_KEY")
AI_NEWS_COMMANDS = {"explain", "describe", "news", "narrate", "narrative", "headlines", "ai"}
SCRATCH: Path
NET_ATTEMPTS: list[str] = []


class CheckError(Exception):
    """A check failed; the message is the one-line reason."""


def expect(cond: bool, message: str) -> None:
    if not cond:
        raise CheckError(message)


def clean_env(**extra: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in KEY_ENV}
    return {**env, "NO_COLOR": "1", "PYTHONIOENCODING": "utf-8", "COLUMNS": "200", **extra}


def run(
    cmd: list[str], *, env: dict[str, str] | None = None, cwd: Path = ROOT, timeout: int = 900
) -> subprocess.CompletedProcess[str]:
    """Run a command; raise CheckError with the output tail on a non-zero exit."""
    proc = subprocess.run(
        cmd,
        cwd=cwd,
        env=env or clean_env(),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
    )
    if proc.returncode != 0:
        tail = " | ".join((proc.stdout + proc.stderr).strip().splitlines()[-4:])
        raise CheckError(f"`{' '.join(cmd[:5])}` exited {proc.returncode}: {tail}")
    return proc


def uv() -> str:
    path = shutil.which("uv")
    if path is None:
        raise CheckError("uv not on PATH")
    return path


# --------------------------------------------------------------------------- fixtures


def fake_key(tag: str) -> str:
    """A key-shaped placeholder built at run time (never a real credential)."""
    return "-".join(["chk03e", tag, "placeholder"])


def make_secrets(*present: str) -> Any:
    """Secrets with only the named variables set to placeholders; the environment is ignored."""
    from kestrel.config import Secrets

    names = ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "KESTREL_NEWS_API_KEY")
    values = {n: (fake_key(n.split("_")[0].lower()) if n in present else None) for n in names}
    return Secrets(_env_file=None, **values)


def llm_cfg(**kw: Any) -> Any:
    from kestrel.config import LLMConfig

    return LLMConfig(**{"enabled": True, **kw})


def sim_clock(when: datetime | None = None) -> Any:
    from kestrel.clock import SimClock

    return SimClock(when or datetime(2026, 12, 15, 9, 0, tzinfo=UTC))


class FakeMessages:
    """Stands in for ``anthropic.Anthropic().beta.messages``: records kwargs, replays replies."""

    def __init__(self, *replies: Any) -> None:
        self.calls: list[dict[str, Any]] = []
        self.replies = list(replies) or [reply()]

    def create(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        r = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
        if isinstance(r, BaseException):
            raise r
        return r


def reply(
    text: str = "Equity rose on the day, led by BTC/USDT.",
    *,
    stop: str = "end_turn",
    tin: int = 900,
    tout: int = 300,
    model: str = "claude-opus-5-5",
) -> Any:
    return SimpleNamespace(
        stop_reason=stop,
        model=model,
        content=[
            SimpleNamespace(type="thinking", thinking=""),
            SimpleNamespace(type="text", text=text),
        ],
        usage=SimpleNamespace(
            input_tokens=tin,
            output_tokens=tout,
            cache_read_input_tokens=0,
            cache_creation_input_tokens=0,
        ),
    )


def fake_anthropic(*replies: Any, **kw: Any) -> tuple[Any, FakeMessages]:
    from kestrel.integrations.anthropic_client import AnthropicClient

    messages = FakeMessages(*replies)
    client = AnthropicClient(
        fake_key("anthropic"), client=SimpleNamespace(beta=SimpleNamespace(messages=messages)), **kw
    )
    return client, messages


def daily_payload() -> Any:
    from kestrel.integrations.payload import build_payload

    return build_payload(
        "daily",
        strategy="sma_cross",
        market="crypto",
        metrics={"equity": 101_250.0, "daily_return": 0.0125, "drawdown": -0.031},
        positions=[{"symbol": "BTC/USDT", "weight": 0.25, "pnl": 812.5}],
        warnings={"stale_data": 1},
    )


class _Capture(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.DEBUG)
        self.events: list[dict[str, Any]] = []

    def emit(self, record: logging.LogRecord) -> None:
        ev = dict(record.msg) if isinstance(record.msg, dict) else {"event": record.getMessage()}
        ev["_level"] = record.levelname.lower()
        self.events.append(ev)


@contextlib.contextmanager
def captured() -> Iterator[list[dict[str, Any]]]:
    """Collect every structlog event (after redaction) emitted inside the block."""
    handler = _Capture()
    root = logging.getLogger()
    root.addHandler(handler)
    try:
        yield handler.events
    finally:
        root.removeHandler(handler)


def warnings_in(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [e for e in events if e["_level"] in ("warning", "error", "critical")]


def one_warning(events: list[dict[str, Any]], what: str, **fields: Any) -> dict[str, Any]:
    warns = warnings_in(events)
    expect(len(warns) == 1, f"{what}: expected exactly one warning, got {len(warns)}")
    for k, v in fields.items():
        expect(warns[0].get(k) == v, f"{what}: warning {k}={warns[0].get(k)!r}, expected {v!r}")
    return warns[0]


# --------------------------------------------------------------------------- network tripwire


def install_tripwire() -> None:
    """Make every in-process socket connection or DNS lookup fail, and record the attempt."""

    def blocked(where: str) -> Callable[..., Any]:
        def _raise(*args: Any, **kwargs: Any) -> Any:
            NET_ATTEMPTS.append(f"{where}{args[1:2] or args[:1]}")
            raise OSError(f"network blocked by scripts/checks/03e.py ({where})")

        return _raise

    socket.socket.connect = blocked("connect")  # type: ignore[method-assign]
    socket.socket.connect_ex = blocked("connect_ex")  # type: ignore[method-assign]
    socket.create_connection = blocked("create_connection")  # type: ignore[assignment]
    socket.getaddrinfo = blocked("getaddrinfo")  # type: ignore[assignment]


# --------------------------------------------------------------------------- static checks


def check_ruff() -> str:
    run([uv(), "run", "ruff", "check", *OWNED])
    run([uv(), "run", "ruff", "format", "--check", *OWNED])
    return f"ruff check and ruff format --check clean on {len(OWNED)} owned files"


def check_mypy() -> str:
    run([uv(), "run", "mypy", "--strict"])
    run([uv(), "run", "mypy", "--strict", "--platform", "win32"])
    return "mypy --strict clean on the whole tree (linux and win32)"


def check_lint_imports() -> str:
    out = run([uv(), "run", "lint-imports"]).stdout
    expect(" 0 broken" in out, "import-linter reports broken contracts")
    doc = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    contracts = doc["tool"]["importlinter"]["contracts"]
    guarded: set[str] = set()
    for c in contracts:
        if c.get("type") == "forbidden" and "kestrel.integrations" in c["forbidden_modules"]:
            guarded.update(c["source_modules"])
    for mod in ("kestrel.strategies", "kestrel.risk", "kestrel.backtest", "kestrel.live.runner"):
        expect(mod in guarded, f"no import-linter contract forbids {mod} -> kestrel.integrations")
    return "contracts kept; strategies, risk, backtest and live.runner may not import integrations"


def check_secrets_scan() -> str:
    files = [*OWNED, HANDOFF] if (ROOT / HANDOFF).is_file() else OWNED
    run([uv(), "run", "detect-secrets-hook", "--baseline", ".secrets.baseline", *files])
    return f"detect-secrets-hook clean on the {len(files)} owned files"


def _calls_to(tree: ast.AST, attr: str) -> int:
    return sum(
        1
        for n in ast.walk(tree)
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == attr
    )


def check_static_boundary() -> str:
    """The allowlist is the only path, the SDK is lazy, and the providers never share a file."""
    src = ROOT / "src" / "kestrel"
    complete_calls: dict[str, int] = {}
    create_calls: dict[str, int] = {}
    for path in src.rglob("*.py"):
        rel = path.relative_to(ROOT).as_posix()
        text = path.read_text(encoding="utf-8")
        tree = ast.parse(text)
        if _calls_to(tree, "complete"):
            complete_calls[rel] = _calls_to(tree, "complete")
        if "messages.create" in text or "chat/completions" in text:
            create_calls[rel] = 1
        for node in tree.body:  # module level only: the SDK must be imported lazily
            names = []
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                names = [node.module]
            for name in names:
                expect(
                    name.split(".")[0] != "anthropic",
                    f"{rel} imports the anthropic SDK at module level",
                )
    expect(
        complete_calls == {"src/kestrel/integrations/llm.py": 1},
        f"provider .complete() must be called only by Narrator, found {complete_calls}",
    )
    narrate_src = inspect.getsource(importlib.import_module("kestrel.integrations.llm").Narrator)
    expect("client.complete(" in narrate_src, "Narrator does not own the provider call")
    expect(
        set(create_calls)
        == {
            "src/kestrel/integrations/anthropic_client.py",
            "src/kestrel/integrations/openai_client.py",
        },
        f"provider requests outside the provider modules: {sorted(create_calls)}",
    )
    a_src = (PKG / "anthropic_client.py").read_text(encoding="utf-8").lower()
    o_src = (PKG / "openai_client.py").read_text(encoding="utf-8").lower()
    expect("openai" not in a_src and "httpx" not in a_src.replace("httpx2", ""), "mixed providers")
    expect("import anthropic" not in o_src and "claude" not in o_src, "mixed providers (openai)")
    from kestrel.integrations.payload import build_payload

    params = set(inspect.signature(build_payload).parameters)
    expect(not params & {"headlines", "news", "trades", "orders"}, "payload takes raw data")
    # kestrel ships no prices as facts: no price table literal anywhere in the package.
    for path in PKG.glob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Dict):
                keys = {k.value for k in node.keys if isinstance(k, ast.Constant)}
                expect("usd_per_million_input" not in keys, f"price literal in {path.name}")
    return (
        "only Narrator calls a provider; requests only in the two provider modules; "
        "no module-level SDK import; providers in separate files; no shipped prices"
    )


# --------------------------------------------------------------------------- absent means absent

CORE_CODE = r"""
import importlib, importlib.util, json, pkgutil, sys
import kestrel.integrations as pkg
mods = sorted(m.name for m in pkgutil.walk_packages(pkg.__path__, "kestrel.integrations."))
for m in mods:
    importlib.import_module(m)
from kestrel.config import IntegrationsConfig, LLMConfig, Secrets
from kestrel.integrations import available
from kestrel.integrations.llm import build_client
k = lambda t: "-".join(["chk03e", t, "placeholder"])
none = dict(ANTHROPIC_API_KEY=None, OPENAI_API_KEY=None, KESTREL_NEWS_API_KEY=None)
on = IntegrationsConfig(llm=LLMConfig(enabled=True))
only_a = Secrets(_env_file=None, **{**none, "ANTHROPIC_API_KEY": k("a")})
both = Secrets(_env_file=None, **{**none, "ANTHROPIC_API_KEY": k("a"), "OPENAI_API_KEY": k("o")})
explicit = IntegrationsConfig(llm=LLMConfig(enabled=True, provider="anthropic"))
a1, a2, a3 = available(on, only_a), available(on, both), available(explicit, both)
print(json.dumps({
    "sdk_found": importlib.util.find_spec("anthropic") is not None,
    "modules": len(mods),
    "only_anthropic_key": [a1.ai, a1.ai_reason],
    "client_only_a": build_client(on.llm, only_a) is None,
    "both_keys": [a2.ai, a2.ai_provider],
    "explicit_anthropic": a3.ai,
    "sdk_imported": "anthropic" in sys.modules,
}))
"""

BLOCKER = r"""
import importlib.abc, sys
class _NoSdk(importlib.abc.MetaPathFinder):
    def find_spec(self, name, path=None, target=None):
        if name == "anthropic" or name.startswith("anthropic."):
            raise ModuleNotFoundError(f"No module named {name!r}")
        return None
sys.meta_path.insert(0, _NoSdk())
"""


def _core_result(out: str) -> dict[str, Any]:
    res: dict[str, Any] = json.loads(out.strip().splitlines()[-1])
    expect(not res["sdk_found"], "the anthropic SDK is visible in the core-only environment")
    expect(res["modules"] >= 7, f"only {res['modules']} integration modules imported")
    expect(res["only_anthropic_key"][0] is False, "AI shown as available without the SDK")
    expect("[ai] extra" in res["only_anthropic_key"][1], "no reason given for the missing extra")
    expect(res["client_only_a"], "build_client returned a client without the SDK")
    expect(res["both_keys"] == [True, "openai"], f"openai fallback wrong: {res['both_keys']}")
    expect(res["explicit_anthropic"] is False, "provider=anthropic shown available without SDK")
    expect(not res["sdk_imported"], "anthropic imported in the core-only environment")
    return res


def check_core_install_without_ai_extra() -> str:
    """The core install (no [ai] extra) imports every module and shows the AI feature absent."""
    cmd = [uv(), "run", "--project", str(ROOT), "--isolated", "--no-extra", "ai", "--no-dev"]
    proc = subprocess.run(
        [*cmd, "--frozen", "--offline", "python", "-c", CORE_CODE],
        cwd=SCRATCH,
        env=clean_env(),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=600,
        check=False,
    )
    if proc.returncode == 0:
        _core_result(proc.stdout)
        return "fresh isolated env without [ai]: 8 modules import, SDK absent, AI off (OpenAI ok)"
    if "offline" not in proc.stderr.lower() and "cache" not in proc.stderr.lower():
        tail = " | ".join(proc.stderr.strip().splitlines()[-3:])
        raise CheckError(f"core-only environment failed: {tail}")
    # uv cannot build the isolated env offline (empty cache): simulate the missing package.
    sim = run([sys.executable, "-c", BLOCKER + CORE_CODE], cwd=SCRATCH)
    _core_result(sim.stdout)
    return "SDK import blocked (isolated env unavailable offline): modules import, AI off"


def check_sdk_lazy() -> str:
    code = (
        "import importlib, pkgutil, sys\n"
        "import kestrel.integrations as p\n"
        "for m in pkgutil.walk_packages(p.__path__, 'kestrel.integrations.'):\n"
        "    importlib.import_module(m.name)\n"
        "from kestrel.config import IntegrationsConfig, Secrets\n"
        "from kestrel.integrations import available\n"
        "available(IntegrationsConfig(), Secrets(_env_file=None))\n"
        "print('anthropic' in sys.modules, 'httpx' in sys.modules)\n"
    )
    out = run([sys.executable, "-c", code], cwd=SCRATCH).stdout.split()
    expect(out == ["False", "False"], f"importing integrations pulled in SDK/httpx: {out}")
    return "importing kestrel.integrations (SDK installed) loads neither anthropic nor httpx"


def check_absent_means_absent() -> str:
    from kestrel.config import IntegrationsConfig, LLMConfig, NewsConfig
    from kestrel.integrations import available
    from kestrel.integrations.llm import MemoryUsageStore, build_client, build_narrator
    from kestrel.integrations.narratives import describe_strategy, explain_run, narrate_report
    from kestrel.integrations.news import build_news_source, headlines_for_report

    defaults = IntegrationsConfig()
    expect(not defaults.llm.enabled and not defaults.news.enabled, "integrations on by default")
    expect(defaults.llm.price_table == {}, "a default price table ships with kestrel")
    all_keys = make_secrets("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "KESTREL_NEWS_API_KEY")
    no_keys = make_secrets()
    cases = [
        ("disabled, every key set", IntegrationsConfig(), all_keys),
        ("enabled, no key", IntegrationsConfig(llm=LLMConfig(enabled=True)), no_keys),
        (
            "openai chosen, only an anthropic key",
            IntegrationsConfig(llm=LLMConfig(enabled=True, provider="openai")),
            make_secrets("ANTHROPIC_API_KEY"),
        ),
        (
            "news enabled, no news key",
            IntegrationsConfig(news=NewsConfig(enabled=True)),
            make_secrets("ANTHROPIC_API_KEY"),
        ),
    ]
    missing_dir = SCRATCH / "does-not-exist"
    with captured() as events:
        for name, cfg, secrets in cases:
            avail = available(cfg, secrets)
            expect(not avail.ai and not avail.news and not avail.any, f"{name}: shown available")
            expect(build_client(cfg.llm, secrets) is None, f"{name}: a client was built")
            narrator = build_narrator(cfg.llm, secrets, MemoryUsageStore())
            expect(not narrator.available, f"{name}: narrator available")
            expect(narrator.narrate("daily", daily_payload()) is None, f"{name}: narrated")
            expect(
                narrate_report(narrator, "daily", metrics={"equity": 1.0}) is None, f"{name}: daily"
            )
            expect(explain_run(narrator, missing_dir, "x") is None, f"{name}: explain ran")
            expect(describe_strategy(narrator, "no_such") is None, f"{name}: describe ran")
            source = build_news_source(cfg.news, secrets, cache_dir=SCRATCH / "news-absent")
            expect(source is None, f"{name}: news source built")
            expect(headlines_for_report(source, ["BTC/USDT"], 5) == [], f"{name}: headlines")
    expect(events == [], f"absent features logged {len(events)} events: {events[:1]}")
    expect(not (SCRATCH / "news-absent").exists(), "absent news created its cache folder")
    return f"{len(cases)} absent configurations: no client, no call, no file read, no log line"


def check_cli_without_keys() -> str:
    code = (
        "import json, typer.main\n"
        "from kestrel.cli import app\n"
        "paths = []\n"
        "def walk(cmd, prefix):\n"
        "    for name, sub in sorted((getattr(cmd, 'commands', None) or {}).items()):\n"
        "        paths.append(prefix + [name]); walk(sub, prefix + [name])\n"
        "walk(typer.main.get_command(app), [])\n"
        "print(json.dumps(paths))\n"
    )
    folder = SCRATCH / "cli-nokeys"
    folder.mkdir(exist_ok=True)
    paths = json.loads(run([sys.executable, "-c", code], cwd=folder).stdout.strip())
    found = [" ".join(p) for p in paths if set(p) & AI_NEWS_COMMANDS]
    expect(not found, f"AI or news commands registered without keys: {found}")
    expect(len(paths) > 5, "command tree looks empty")
    return f"{len(paths)} commands without keys, none of them AI or news"


def check_report_without_keys() -> str:
    from kestrel.integrations import (
        HEADLINES_LABEL,
        HEADLINES_SECTION_ID,
        NARRATIVE_LABEL,
        NARRATIVE_SECTION_ID,
    )

    project = SCRATCH / "report-nokeys"
    project.mkdir(exist_ok=True)
    cli = [sys.executable, "-m", "kestrel.cli"]
    run([*cli, "init", "--path", str(project)], cwd=project)
    run([*cli, "backtest", "--config", "configs/quickstart_synthetic.yaml"], cwd=project)
    reports = sorted(project.glob("reports/*/report.html"))
    expect(bool(reports), "quickstart backtest wrote no report.html")
    html = reports[-1].read_text(encoding="utf-8")
    # Section ids are checked as HTML attributes: the bare words also occur in ordinary report text.
    markers = (
        f'id="{NARRATIVE_SECTION_ID}"',
        f'id="{HEADLINES_SECTION_ID}"',
        NARRATIVE_LABEL,
        HEADLINES_LABEL,
    )
    for marker in markers:
        expect(marker not in html, f"report has an AI/news section without keys: {marker!r}")
    return "quickstart report.html without keys has no narrative or headlines section"


# --------------------------------------------------------------------------- Anthropic provider


def check_anthropic_default_model() -> str:
    import anthropic
    from anthropic.types import Model

    from kestrel.integrations.anthropic_client import ANTHROPIC_DEFAULT_MODEL, AnthropicClient
    from kestrel.integrations.llm import build_client, resolve_provider

    published = set(typing.get_args(typing.get_args(Model)[0]))
    expect(ANTHROPIC_DEFAULT_MODEL == "claude-opus-5-5", "default model is not claude-opus-5-5")
    expect(ANTHROPIC_DEFAULT_MODEL in published, "default model missing from the SDK's list")
    expect(not re.search(r"\d{8}$", ANTHROPIC_DEFAULT_MODEL), "default model has a date suffix")
    secrets = make_secrets("ANTHROPIC_API_KEY")
    client = build_client(llm_cfg(), secrets)
    expect(isinstance(client, AnthropicClient), "auto with an Anthropic key is not Anthropic")
    assert isinstance(client, AnthropicClient)
    sdk = client._client
    expect(isinstance(sdk, anthropic.Anthropic), "the real SDK client was not built")
    expect(sdk.api_key == fake_key("anthropic"), "the SDK key does not come from Secrets")
    expect(float(sdk.timeout) == 60.0, f"timeout {sdk.timeout}, expected 60 s")
    expect(sdk.max_retries == 1, f"max_retries {sdk.max_retries}, expected one retry")
    custom = resolve_provider(llm_cfg(model="claude-sonnet-5-5"), secrets)
    expect(custom.model == "claude-sonnet-5-5", "configured model id ignored")
    wrong = resolve_provider(llm_cfg(model="gpt-5-mini"), secrets)
    expect(wrong.provider is None, "auto sent a non-Claude model to Anthropic")
    return (
        f"{ANTHROPIC_DEFAULT_MODEL} is in SDK {anthropic.__version__}'s model list; client from "
        "Secrets key, timeout 60 s, one SDK retry; model id configurable"
    )


def check_anthropic_request_shape() -> str:
    from anthropic.resources.beta.messages import Messages

    from kestrel.integrations.anthropic_client import FALLBACK_BETA
    from kestrel.integrations.llm import SYSTEM_PROMPT, MemoryUsageStore, Narrator

    client, messages = fake_anthropic()
    narrator = Narrator(client, llm_cfg(), MemoryUsageStore(), clock=sim_clock())
    expect(narrator.narrate("daily", daily_payload()) is not None, "no narrative")
    kw = messages.calls[0]
    inspect.signature(Messages.create).bind(None, **kw)  # every kwarg is a real SDK parameter
    expect(
        set(kw)
        == {"model", "max_tokens", "system", "messages", "output_config", "betas", "fallbacks"},
        f"unexpected request keys {sorted(kw)}",
    )
    for banned in ("thinking", "temperature", "top_p", "top_k"):
        expect(banned not in kw, f"request sends {banned} (400 on claude-opus-5-5)")
    expect(kw["model"] == "claude-opus-5-5", "wrong model")
    expect(kw["output_config"] == {"effort": "low"}, f"output_config {kw['output_config']}")
    expect(kw["betas"] == [FALLBACK_BETA] and kw["fallbacks"] == "default", "no fallbacks")
    expect(FALLBACK_BETA == "server-side-fallback-2026-07-01", "wrong fallback beta")
    roles = [m["role"] for m in kw["messages"]]
    expect(roles == ["user"], f"messages {roles}: one user turn, no assistant prefill")
    expect(kw["system"] == SYSTEM_PROMPT, "system prompt is not the one system prompt")
    expect(kw["max_tokens"] == 4000, f"max_tokens {kw['max_tokens']}, expected 800 + 3200")
    medium, m2 = fake_anthropic(effort="medium")
    Narrator(medium, llm_cfg(), MemoryUsageStore(), clock=sim_clock()).narrate(
        "daily", daily_payload()
    )
    expect(m2.calls[0]["output_config"] == {"effort": "medium"}, "effort not configurable")
    return (
        "beta.messages.create(model, max_tokens=4000, system, [user], effort low, "
        "fallbacks default + beta); no thinking/sampling/prefill; binds to the SDK signature"
    )


def _sdk_over(handler: Callable[[Any], Any]) -> tuple[Any, list[Any]]:
    """An AnthropicClient over the real SDK whose HTTP goes to an in-process handler."""
    import anthropic
    import httpx2

    from kestrel.integrations.anthropic_client import AnthropicClient

    seen: list[Any] = []

    def record(request: Any) -> Any:
        seen.append(request)
        return handler(request)

    sdk = anthropic.Anthropic(
        api_key=fake_key("anthropic"),
        base_url="https://api.anthropic.com",
        max_retries=1,
        timeout=60.0,
        http_client=httpx2.Client(transport=httpx2.MockTransport(record)),
    )
    return AnthropicClient(fake_key("anthropic"), client=sdk), seen


def _message_json(stop: str = "end_turn", text: str = "Equity rose on the day.") -> dict[str, Any]:
    out: dict[str, Any] = {
        "id": "msg_check",
        "type": "message",
        "role": "assistant",
        "model": "claude-opus-5-5",
        "content": [
            {"type": "thinking", "thinking": "", "signature": "sig"},
            {"type": "text", "text": text},
        ],
        "stop_reason": stop,
        "stop_sequence": None,
        "usage": {
            "input_tokens": 1200,
            "output_tokens": 340,
            "cache_read_input_tokens": 0,
            "cache_creation_input_tokens": 0,
        },
    }
    if stop == "refusal":
        out["stop_details"] = {"type": "refusal", "category": None, "explanation": None}
    return out


def check_anthropic_sdk_wire() -> str:
    import httpx2

    from kestrel.integrations.llm import MemoryUsageStore, Narrator

    def ok(_req: Any) -> Any:
        return httpx2.Response(200, json=_message_json())

    client, seen = _sdk_over(ok)
    store = MemoryUsageStore()
    with captured() as events:
        text = Narrator(client, llm_cfg(), store, clock=sim_clock()).narrate(
            "daily", daily_payload()
        )
    expect(text == "Equity rose on the day.", f"text {text!r} (thinking must be skipped)")
    expect(len(seen) == 1, f"{len(seen)} HTTP requests")
    req = seen[0]
    body = json.loads(req.content)
    expect(req.method == "POST" and req.url.path == "/v1/messages", f"request {req.url}")
    expect("server-side-fallback-2026-07-01" in req.headers.get("anthropic-beta", ""), "no beta")
    auth = req.headers.get("authorization", "") or req.headers.get("x-api-key", "")
    expect(fake_key("anthropic") in auth, "the request does not carry the key from Secrets")
    expect(body["fallbacks"] == "default" and body["output_config"] == {"effort": "low"}, "body")
    expect(not {"thinking", "temperature", "top_p", "top_k"} & set(body), "banned body field")
    expect(store.rows and store.rows[0][3:5] == (1200, 340), f"usage rows {store.rows}")
    calls = [e for e in events if e.get("event") == "llm_call"]
    expect(len(calls) == 1, "call not logged")
    expect(
        calls[0].get("input_tokens") == 1200 and calls[0].get("output_tokens") == 340,
        f"call log lacks token counts: {calls[0]}",
    )
    expect(warnings_in(events) == [], "warning on a clean call")

    results = []
    for stop in ("refusal", "max_tokens"):
        c, _ = _sdk_over(lambda _r, s=stop: httpx2.Response(200, json=_message_json(s)))
        st = MemoryUsageStore()
        with captured() as ev:
            out = Narrator(c, llm_cfg(), st, clock=sim_clock()).narrate("daily", daily_payload())
        expect(out is None, f"{stop}: text returned")
        one_warning(ev, stop, event="llm_degraded", reason=stop)
        expect(st.llm_tokens_since(datetime(2026, 1, 1, tzinfo=UTC)) == 1540, f"{stop}: usage")
        results.append(stop)

    script: list[Callable[[], Any]] = []

    def scripted(_req: Any) -> Any:
        step = script.pop(0)()
        if isinstance(step, Exception):
            raise step
        return step

    rate = {"retry-after-ms": "1"}

    def err(status: int, kind: str) -> Callable[[], Any]:
        body = {"type": "error", "error": {"type": kind, "message": "check"}}
        return lambda: httpx2.Response(status, headers=rate, json=body)

    def good() -> Any:
        return httpx2.Response(200, json=_message_json())

    def conn() -> Any:
        return httpx2.ConnectError("down")

    def slow() -> Any:
        return httpx2.ReadTimeout("slow")

    limited, server, bad = err(429, "rate_limit_error"), err(500, "api_error"), err(400, "x")
    scenarios: list[tuple[str, list[Callable[[], Any]], int, str | None]] = [
        ("429 then 200", [limited, good], 2, None),
        ("429 twice", [limited, limited], 2, "rate_limited"),
        ("500 twice", [server, server], 2, "http_status"),
        ("400", [bad], 1, "http_status"),
        ("connect error", [conn, conn], 2, "connection"),
        ("read timeout", [slow, slow], 2, "timeout"),
    ]
    for name, steps, n_requests, kind in scenarios:
        script[:] = list(steps)
        c, seen_now = _sdk_over(scripted)
        st = MemoryUsageStore()
        with captured() as ev:
            out = Narrator(c, llm_cfg(), st, clock=sim_clock()).narrate("daily", daily_payload())
        expect(len(seen_now) == n_requests, f"{name}: {len(seen_now)} requests, want {n_requests}")
        if kind is None:
            expect(out is not None and warnings_in(ev) == [], f"{name}: retry did not recover")
        else:
            expect(out is None, f"{name}: text returned")
            one_warning(ev, name, event="llm_degraded", reason="provider_error", kind=kind)
            expect(st.rows == [], f"{name}: usage recorded for a failed call")
        results.append(name)
    return "real SDK over a mock transport: request, parse, usage; " + ", ".join(results)


def check_sdk_error_mapping() -> str:
    import anthropic
    import httpx2

    from kestrel.integrations.llm import MemoryUsageStore, Narrator

    req = httpx2.Request("POST", "https://api.anthropic.com/v1/messages")
    errors = [
        (
            anthropic.RateLimitError("rl", response=httpx2.Response(429, request=req), body=None),
            "rate_limited",
        ),
        (
            anthropic.InternalServerError(
                "st", response=httpx2.Response(500, request=req), body=None
            ),
            "http_status",
        ),
        (anthropic.APITimeoutError(request=req), "timeout"),
        (anthropic.APIConnectionError(request=req), "connection"),
        (
            anthropic.APIResponseValidationError(
                response=httpx2.Response(200, request=req), body=None
            ),
            "bad_response",
        ),
        (RuntimeError("unexpected"), "RuntimeError"),
    ]
    for exc, kind in errors:
        client, _ = fake_anthropic(exc)
        store = MemoryUsageStore()
        with captured() as ev:
            out = Narrator(client, llm_cfg(), store, clock=sim_clock()).narrate(
                "daily", daily_payload()
            )
        expect(out is None, f"{kind}: text returned")
        one_warning(ev, kind, event="llm_degraded", reason="provider_error", kind=kind)
        expect(store.rows == [], f"{kind}: usage recorded")
    return "typed SDK errors map most-specific first; any failure -> None + one warning"


# --------------------------------------------------------------------------- narrator and budget


class FakeNotifier:
    name = "fake"

    def __init__(self) -> None:
        self.alerts: list[Any] = []

    def send(self, alert: Any) -> bool:
        self.alerts.append(alert)
        return True


def check_narrative_and_budget() -> str:
    from kestrel.integrations.llm import MemoryUsageStore, Narrator, month_start

    clock = sim_clock()
    # A narrative is produced and its usage recorded.
    client, messages = fake_anthropic(reply(tin=900, tout=300))
    store = MemoryUsageStore()
    with captured() as ev:
        text = Narrator(client, llm_cfg(), store, clock=clock).narrate("daily", daily_payload())
    expect(text == "Equity rose on the day, led by BTC/USDT.", f"narrative {text!r}")
    expect(store.rows[0][1:] == ("anthropic", "claude-opus-5-5", 900, 300, "daily"), "usage row")
    expect(store.rows[0][0] == clock.now(), "usage timestamp not from the clock")
    expect(any(e.get("event") == "llm_call" for e in ev), "call not logged")

    # The cap stops calls: no request at all at or near the cap.
    for used in (200_000, 199_000):
        client, messages = fake_anthropic()
        store = MemoryUsageStore()
        store.add_llm_usage(clock.now(), "anthropic", "claude-opus-5-5", used, 0, "daily")
        with captured() as ev:
            out = Narrator(client, llm_cfg(), store, clock=clock).narrate("daily", daily_payload())
        expect(out is None and messages.calls == [], f"called at {used} of 200000 tokens")
        one_warning(ev, f"cap at {used}", event="llm_degraded", reason="budget")

    # Last month's usage does not count.
    client, messages = fake_anthropic()
    store = MemoryUsageStore()
    store.add_llm_usage(clock.now() - timedelta(days=20), "anthropic", "m", 200_000, 0, "daily")
    Narrator(client, llm_cfg(), store, clock=clock).narrate("daily", daily_payload())
    expect(len(messages.calls) == 1, "last month's usage blocked this month's call")

    # No usage store: the budget cannot be enforced, so no call.
    client, messages = fake_anthropic()
    with captured() as ev:
        out = Narrator(client, llm_cfg(), None, clock=clock).narrate("daily", daily_payload())
    expect(out is None and messages.calls == [], "called without a usage store")
    one_warning(ev, "no store", reason="no_usage_store")

    # budget_80pct: once per month, on the call that crosses 80%.
    cfg = llm_cfg(monthly_token_budget=100_000)
    notifier = FakeNotifier()
    client, messages = fake_anthropic(reply(tin=1500, tout=500))
    store = MemoryUsageStore()
    store.add_llm_usage(clock.now(), "anthropic", "m", 79_000, 0, "daily")
    narrator = Narrator(client, cfg, store, clock=clock, notifier=notifier)
    for _ in range(3):
        narrator.narrate("daily", daily_payload())
    expect(len(messages.calls) == 3, f"{len(messages.calls)} calls")
    expect([a.type for a in notifier.alerts] == ["budget_80pct"], "80% alert not exactly once")
    clock.set(month_start(clock.now()) + timedelta(days=40))  # next month
    store.add_llm_usage(clock.now(), "anthropic", "m", 79_500, 0, "daily")
    fresh = Narrator(client, cfg, store, clock=clock, notifier=notifier)  # a restarted process
    fresh.narrate("daily", daily_payload())
    fresh.narrate("daily", daily_payload())
    expect(len(notifier.alerts) == 2, f"{len(notifier.alerts)} alerts over two months")
    return (
        "narrative produced and usage recorded; cap and reservation stop calls; old months "
        "ignored; no store -> no call; budget_80pct once per month"
    )


def check_degrade_paths() -> str:
    from kestrel.integrations.base import LLMError
    from kestrel.integrations.llm import MemoryUsageStore, Narrator
    from kestrel.integrations.payload import build_payload

    cases: list[tuple[str, Any, str, bool]] = [
        ("refusal", reply(stop="refusal"), "refusal", True),
        ("max_tokens", reply(stop="max_tokens"), "max_tokens", True),
        ("pause", reply(stop="pause_turn"), "stop_other", True),
        ("empty", reply(text="   "), "empty", True),
        ("advice", reply(text="Strong week. You should buy more ETH."), "advice_check", True),
        ("llm error", LLMError("anthropic", "rate_limited", status=429), "provider_error", False),
    ]
    for name, r, reason, billed in cases:
        client, _ = fake_anthropic(r)
        store = MemoryUsageStore()
        with captured() as ev:
            out = Narrator(client, llm_cfg(), store, clock=sim_clock()).narrate(
                "weekly", build_payload("weekly", metrics={"weekly_return": 0.01})
            )
        expect(out is None, f"{name}: text returned")
        one_warning(ev, name, event="llm_degraded", reason=reason)
        expect(bool(store.rows) == billed, f"{name}: usage recorded={bool(store.rows)}")

    class BrokenStore(MemoryUsageStore):
        def add_llm_usage(self, *args: Any, **kwargs: Any) -> None:
            raise RuntimeError("disk full")

    client, _ = fake_anthropic()
    with captured() as ev:
        out = Narrator(client, llm_cfg(), BrokenStore(), clock=sim_clock()).narrate(
            "daily", daily_payload()
        )
    expect(out is None, "text returned although usage could not be recorded")
    one_warning(ev, "store failure", reason="usage_not_recorded")
    return f"{len(cases) + 1} failure paths: each returns None with exactly one warning line"


def check_advice_check() -> str:
    from kestrel.integrations.llm import advice_violation

    bad = [
        "Buy BTC now.",
        "Equity rose. Sell ETH before the weekend.",
        "- Sell ETH",
        "1. Buy SOL",
        "You should consider reducing exposure.",
        "Investors may want to add to BTC.",
        "We recommend selling the losers.",
        "I suggest buying the dip.",
        "Consider trimming the ETH position.",
        "Now is a good time to buy.",
        "It would be wise to exit.",
        "We would buy here.",
        "Go long on BTC.",
        "Take profits on SOL.",
        "Increase your position in AAPL.",
        "A strong buy rating.",
    ]
    fine = [
        "The strategy sold BTC after the fast average crossed below the slow one.",
        "Buy-and-hold returned 5% over the same period.",
        "Sell orders were filled at the open.",
        "This suggests increased sensitivity to the parameters.",
        "The strategy holds a symbol when its fast average is above the slow one.",
        "Short positions are not allowed; negative targets were clamped.",
        "Exits were triggered by the risk layer twice.",
        "Holding periods averaged 4.2 bars.",
        "Drawdown reached -3.1%, and one stale_data warning fired.",
    ]
    missed = [t for t in bad if advice_violation(t) is None]
    flagged = [t for t in fine if advice_violation(t) is not None]
    expect(not missed, f"advice not caught: {missed}")
    expect(not flagged, f"description flagged as advice: {flagged}")
    return f"{len(bad)} buy/sell imperatives rejected, {len(fine)} descriptive sentences kept"


def check_system_prompt() -> str:
    from kestrel.integrations.base import PURPOSES
    from kestrel.integrations.llm import (
        SYSTEM_PROMPT,
        TASKS,
        MemoryUsageStore,
        Narrator,
        build_prompt,
    )
    from kestrel.integrations.payload import build_payload

    low = SYSTEM_PROMPT.lower()
    for phrase in (
        "plain language",
        "exactly as it appears",
        "never recommend",
        "financial advice",
        "australian and british english",
        "word limit",
    ):
        expect(phrase in low, f"system prompt lacks {phrase!r}")
    expect(set(TASKS) == set(PURPOSES), "a use has no task line")
    client, messages = fake_anthropic()
    narrator = Narrator(client, llm_cfg(), MemoryUsageStore(), clock=sim_clock())
    for purpose in PURPOSES:
        payload = build_payload(purpose, metrics={"sharpe": 0.5})
        narrator.narrate(purpose, payload)
        words = TASKS[purpose][1]
        expect(0 < words <= 400, f"{purpose}: word limit {words}")
        expect(f"Word limit: {words} words." in build_prompt(payload), f"{purpose}: no limit")
    expect({c["system"] for c in messages.calls} == {SYSTEM_PROMPT}, "more than one system prompt")
    return "one system prompt (plain, numbers as given, no advice, AU/UK, word limit) for 4 uses"


# --------------------------------------------------------------------------- payload allowlist


def check_payload_allowlist() -> str:
    from kestrel.integrations.llm import MemoryUsageStore, Narrator
    from kestrel.integrations.payload import (
        METRIC_DATE_FIELDS,
        METRIC_FIELDS,
        POSITION_FIELDS,
        TOP_LEVEL_KEYS,
        Payload,
        build_payload,
    )

    secret = "s" + "k-" + "chk03e" + "Q7x" * 8
    account = "PA" + "3K9" * 4
    dirty = build_payload(
        "explain",
        strategy="sma_cross",
        market="crypto",
        timeframe="1d",
        params={"fast": 10, "slow": 30, "api_key": fake_key("p"), "window": [1, 2]},
        metrics={
            "sharpe": 0.42,
            "total_return": float("nan"),
            "max_drawdown": float("-inf"),
            "start": "2022-01-01T00:00:00+00:00",
            "account_id": account,
            "broker_account": 99887766,
            "order_id": "ord-123456",
            "api_key": fake_key("m"),
            "trades": [{"symbol": "BTC/USDT", "qty": 1.5}],
            "config": {"adapter": {"kind": "alpaca"}},
            "by_regime": {"bull": {"sharpe": 1.0}},
        },
        verdict="fail",
        reasons=[f"fail: dsr 0.71 below 0.9 with key {secret}", "Bearer " + "tok" * 6],
        checks={"dsr": 0.71, "trials_source": "ledger", "implausible_reason": "x", "acct": account},
        positions=[
            {"symbol": "BTC/USDT", "weight": 0.25, "pnl": 812.5, "qty": 0.5, "order_id": "o-1"},
            {"symbol": "ETH/USDT; DROP TABLE", "weight": 0.1, "pnl": 1.0},
            {"symbol": "AAPL", "weight": 0.2, "pnl": -50.0, "client_order_id": "k-1"},
        ],
        warnings={"stale_data": 2, "reconcile_drift": 1, "bad key!": 3, "nested": {"a": 1}},
        strategy_doc={"name": "sma_cross", "source": "x = 1", "account": account},
    )
    data = dirty.data
    expect(set(data) <= TOP_LEVEL_KEYS, f"top-level keys {sorted(data)}")
    expect(
        set(data["metrics"]) <= METRIC_FIELDS | METRIC_DATE_FIELDS,
        f"metrics {sorted(data['metrics'])}",
    )
    expect(data["metrics"]["total_return"] is None, "NaN passed through")
    for pos in data["positions"]:
        expect(set(pos) <= set(POSITION_FIELDS), f"position fields {sorted(pos)}")
    expect([p["symbol"] for p in data["positions"]] == ["BTC/USDT", "AAPL"], "bad symbol kept")
    expect(data["warnings"] == {"stale_data": 2, "reconcile_drift": 1}, "warning counts")
    expect(data["params"] == {"fast": 10, "slow": 30}, f"params {data['params']}")
    expect(set(data["validation"]["checks"]) == {"dsr", "trials_source"}, "checks allowlist")
    for needle in (
        secret,
        account,
        "ord-123456",
        "o-1",
        "k-1",
        "alpaca",
        "qty",
        fake_key("p"),
        fake_key("m"),
        "tok" * 6,
        "99887766",
    ):
        expect(needle not in dirty.body, f"payload leaks {needle[:6]}...")
    for path in (
        "metrics.account_id",
        "metrics.order_id",
        "metrics.trades",
        "positions[0].qty",
        "positions[2].client_order_id",
        "params.<invalid key>",
        "strategy_doc.account",
        "metrics.broker_account",
    ):
        expect(path in dirty.dropped, f"{path} not reported as dropped")

    try:
        Payload("daily", "{}", ())
    except TypeError:
        pass
    else:
        raise CheckError("a Payload can be built without build_payload()")
    client, messages = fake_anthropic()
    narrator = Narrator(client, llm_cfg(), MemoryUsageStore(), clock=sim_clock())
    try:
        narrator.narrate("daily", {"metrics": {"sharpe": 1.0}})  # type: ignore[arg-type]
    except TypeError:
        pass
    else:
        raise CheckError("Narrator accepted raw run data")
    expect(messages.calls == [], "raw data reached the provider")
    narrator.narrate("explain", dirty)
    prompt = messages.calls[0]["messages"][0]["content"]
    sent = json.loads(prompt.split("<data>\n", 1)[1].rsplit("\n</data>", 1)[0])
    expect(sent == data, "the provider received something other than the payload")
    return (
        f"keys, account/order ids, configs, trade logs and secrets dropped ({len(dirty.dropped)} "
        "paths); Payload only from build_payload; provider sees exactly the payload"
    )


# --------------------------------------------------------------------------- uses, spend, OpenAI


def check_three_uses() -> str:
    from kestrel.errors import ConfigError
    from kestrel.integrations.llm import MemoryUsageStore, Narrator
    from kestrel.integrations.narratives import (
        describe_strategy,
        explain_run,
        narrate_report,
        plain_summary,
        run_payload,
    )

    client, messages = fake_anthropic()
    narrator = Narrator(client, llm_cfg(), MemoryUsageStore(), clock=sim_clock())
    for period in ("daily", "weekly"):
        out = narrate_report(
            narrator,
            period,
            metrics={"equity": 100_500.0, f"{period}_return": 0.005},
            positions=[{"symbol": "ETH/USDT", "weight": 0.2, "pnl": 100.0}],
            warnings={"stale_data": 1},
        )
        expect(out is not None, f"{period}: no narrative")

    validation = json.loads(
        (ROOT / "src/kestrel/_templates/examples/validation_example.json").read_text("utf-8")
    )
    run_id = "sma_cross-crypto-20220101-20251231-8810596f"
    folder = SCRATCH / "reports" / run_id
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "metrics.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "run_id": run_id,
                "strategy": "sma_cross",
                "params": {"fast": 10, "slow": 30},
                "metrics": {"sharpe": 0.28, "total_return": 0.12, "n_trades": 431},
                "validation": validation,
                "config": {"market": "crypto", "timeframe": "1d", "data": {"exchange": "binance"}},
            }
        ),
        encoding="utf-8",
    )
    expect(explain_run(narrator, SCRATCH / "reports", run_id) is not None, "explain: no text")
    sent = messages.calls[-1]["messages"][0]["content"]
    expect('"verdict":"fail"' in sent and "deflated Sharpe" in sent, "explain lacks the verdict")
    expect(validation["config_fingerprint"] not in sent and run_id not in sent, "explain leaks ids")
    expect("binance" not in sent, "explain leaks config")
    summary = plain_summary(run_payload(folder))
    expect("validation verdict: fail" in summary, "plain summary lacks the verdict")
    for bad_id in ("../etc", "a/b", ".."):
        try:
            explain_run(narrator, SCRATCH / "reports", bad_id)
        except ConfigError:
            continue
        raise CheckError(f"run id {bad_id!r} accepted")
    try:
        explain_run(narrator, SCRATCH / "reports", "missing-run")
    except ConfigError:
        pass
    else:
        raise CheckError("explain of a missing run did not raise ConfigError")

    expect(describe_strategy(narrator, "sma_cross") is not None, "describe: no text")
    sent = messages.calls[-1]["messages"][0]["content"]
    expect("class SmaCross" in sent and '"fast"' in sent, "describe lacks code or params")
    try:
        describe_strategy(narrator, "no_such_strategy")
    except ConfigError:
        pass
    else:
        raise CheckError("describe of an unknown strategy did not raise ConfigError")
    purposes = [
        json.loads(c["messages"][0]["content"].split("<data>\n")[1].split("\n</data>")[0])[
            "purpose"
        ]
        for c in messages.calls
    ]
    expect(purposes == ["daily", "weekly", "explain", "describe"], f"purposes {purposes}")
    return "daily and weekly narratives, explain --run-id (verdict, no ids), describe (code)"


def check_spend_estimate() -> str:
    from kestrel.config import ModelPrice
    from kestrel.integrations.llm import MemoryUsageStore, estimate_monthly_spend

    now = datetime(2026, 12, 16, 0, 0, tzinfo=UTC)  # 15 of 31 days elapsed
    store = MemoryUsageStore()
    est0 = estimate_monthly_spend(llm_cfg(), store, now=now)
    expect(est0.usd == 0.0 and est0.basis == "no_usage", "no usage should cost nothing")
    store.add_llm_usage(now, "anthropic", "claude-opus-5-5", 1_000_000, 100_000, "daily")
    no_price = estimate_monthly_spend(llm_cfg(), store, now=now)
    expect(no_price.usd is None and "price_table" in no_price.note, "priced without a table")
    prices = {"claude-opus-5-5": ModelPrice(usd_per_million_input=1.5, usd_per_million_output=7.0)}
    est = estimate_monthly_spend(llm_cfg(price_table=prices), store, now=now)
    expect(est.basis == "by_model" and est.usd == 2.2, f"estimate {est}")
    expect(est.projected_usd is not None and abs(est.projected_usd - 2.2 * 31 / 15) < 1e-3, "proj")

    class TotalsOnly:
        def add_llm_usage(self, *a: Any) -> None: ...

        def llm_tokens_since(self, since: datetime) -> int:
            return 1_100_000

    upper = estimate_monthly_spend(llm_cfg(price_table=prices), TotalsOnly(), now=now)
    expect(upper.basis == "upper_bound" and upper.usd == 7.7, f"upper bound {upper}")
    line = est.line()
    expect(line.isascii() and "estimate" in line and "$2.20" in line, f"doctor line {line!r}")
    return "estimate from the owner's price table only (by model or upper bound), labelled"


def check_openai_client() -> str:
    import httpx

    from kestrel.integrations.base import LLMError
    from kestrel.integrations.llm import MemoryUsageStore, Narrator, build_client
    from kestrel.integrations.openai_client import OPENAI_URL, OpenAIClient

    def completion(finish: str = "stop", content: str = "Equity rose.") -> dict[str, Any]:
        return {
            "model": "gpt-5-mini",
            "choices": [
                {"finish_reason": finish, "message": {"role": "assistant", "content": content}}
            ],
            "usage": {"prompt_tokens": 700, "completion_tokens": 200},
        }

    def client_for(steps: list[Any]) -> tuple[OpenAIClient, list[Any], list[float]]:
        seen: list[Any] = []
        sleeps: list[float] = []

        def handler(request: Any) -> Any:
            seen.append(request)
            step = steps.pop(0)
            if isinstance(step, Exception):
                raise step
            return step

        http = httpx.Client(transport=httpx.MockTransport(handler))
        c = OpenAIClient(fake_key("openai"), http=http, sleep=sleeps.append)
        return c, seen, sleeps

    c, seen, _ = client_for([httpx.Response(200, json=completion())])
    resp = c.complete("sys", "prompt", max_tokens=800)
    req = seen[0]
    body = json.loads(req.content)
    expect(str(req.url) == OPENAI_URL and req.method == "POST", f"request {req.url}")
    expect(req.headers["authorization"] == "Bearer " + fake_key("openai"), "auth header")
    expect(set(body) == {"model", "max_completion_tokens", "messages"}, f"body {sorted(body)}")
    expect([m["role"] for m in body["messages"]] == ["system", "user"], "roles")
    expect(body["max_completion_tokens"] == 4000, "answer allowance plus headroom")
    expect(resp.text == "Equity rose." and resp.total_tokens == 900, f"response {resp}")
    expect(c.timeout_s == 60.0, "timeout is not 60 s")

    c, seen, sleeps = client_for(
        [httpx.Response(429, headers={"retry-after": "3"}), httpx.Response(200, json=completion())]
    )
    expect(c.complete("s", "p", max_tokens=10).text == "Equity rose.", "no recovery after 429")
    expect(len(seen) == 2 and sleeps == [3.0], f"retry: {len(seen)} requests, sleeps {sleeps}")
    for name, steps, n, kind in (
        ("500 twice", [httpx.Response(500), httpx.Response(503)], 2, "http_status"),
        ("429 twice", [httpx.Response(429), httpx.Response(429)], 2, "rate_limited"),
        ("401", [httpx.Response(401)], 1, "http_status"),
        ("timeout", [httpx.ReadTimeout("slow")], 1, "timeout"),
        ("connect", [httpx.ConnectError("down")], 1, "connection"),
        ("bad json", [httpx.Response(200, text="not json")], 1, "bad_response"),
    ):
        c, seen, _ = client_for(list(steps))
        try:
            c.complete("s", "p", max_tokens=10)
        except LLMError as exc:
            expect(exc.kind == kind, f"{name}: kind {exc.kind}, want {kind}")
        else:
            raise CheckError(f"{name}: no LLMError")
        expect(len(seen) == n, f"{name}: {len(seen)} requests, want {n}")
    for finish, stop in (("length", "max_tokens"), ("content_filter", "refusal")):
        c, _, _ = client_for([httpx.Response(200, json=completion(finish))])
        expect(c.complete("s", "p", max_tokens=10).stop_reason == stop, f"{finish} -> {stop}")

    secrets = make_secrets("OPENAI_API_KEY")
    built = build_client(llm_cfg(), secrets)
    expect(isinstance(built, OpenAIClient), "auto with only an OpenAI key is not OpenAI")
    c, _, _ = client_for([httpx.Response(500), httpx.Response(500)])
    with captured() as ev:
        out = Narrator(c, llm_cfg(), MemoryUsageStore(), clock=sim_clock()).narrate(
            "daily", daily_payload()
        )
    expect(out is None, "failing OpenAI produced text")
    one_warning(ev, "openai 500", reason="provider_error", provider="openai")
    return "httpx Chat Completions: shape, parse, one retry on 429/5xx, typed failures, degrade"


# --------------------------------------------------------------------------- news


def check_news() -> str:
    import httpx

    from kestrel.config import NewsConfig
    from kestrel.integrations.news import (
        NEWSAPI_URL,
        DailyCache,
        NewsApiSource,
        build_news_source,
        headlines_for_report,
        query_for_symbols,
    )

    seen: list[Any] = []
    steps: list[Any] = []

    def handler(request: Any) -> Any:
        seen.append(request)
        step = steps.pop(0) if steps else httpx.Response(200, json=ok_body)
        if isinstance(step, Exception):
            raise step
        return step

    ok_body = {
        "status": "ok",
        "articles": [
            {
                "title": "Bitcoin\x07 steady\n as markets wait",
                "source": {"name": "Wire"},
                "url": "https://news.example/a",
                "publishedAt": "2026-12-15T08:00:00Z",
            },
            {"title": "[Removed]", "source": {"name": "x"}, "url": "https://x"},
            {"title": "Ether update", "source": {"name": "Desk"}, "url": "javascript:alert(1)"},
        ],
    }
    http = httpx.Client(transport=httpx.MockTransport(handler))
    src = NewsApiSource(fake_key("news"), http=http)
    got = src.headlines("BTC OR ETH", 5)
    req = seen[-1]
    expect(str(req.url).startswith(NEWSAPI_URL) and req.method == "GET", f"url {req.url}")
    expect(req.headers.get("x-api-key") == fake_key("news"), "key not in the X-Api-Key header")
    expect(fake_key("news") not in str(req.url), "key in the URL")
    expect(req.url.params.get("q") == "BTC OR ETH" and req.url.params.get("pageSize") == "5", "q")
    expect([h.title for h in got] == ["Bitcoin steady as markets wait", "Ether update"], "titles")
    expect(got[1].url == "" and got[0].published_at is not None, "url or time not cleaned")
    for name, step in (
        ("500", httpx.Response(500)),
        ("error body", httpx.Response(200, json={"status": "error", "code": "rateLimited"})),
        ("bad json", httpx.Response(200, text="<html>")),
        ("connect", httpx.ConnectError("down")),
    ):
        steps[:] = [step]
        with captured() as ev:
            expect(src.headlines("BTC", 5) == [], f"{name}: headlines returned")
        one_warning(ev, f"news {name}", event="news_failed")

    clock = sim_clock()
    cache_dir = SCRATCH / "news-cache"
    cached = DailyCache(src, cache_dir, clock=clock, max_requests_per_day=3)
    before = len(seen)
    first = cached.headlines("BTC OR ETH", 5)
    again = cached.headlines("BTC OR ETH", 5)
    expect(len(seen) == before + 1 and first == again and first, "not cached for the day")
    clock.advance(timedelta(days=1))
    cached.headlines("BTC OR ETH", 5)
    expect(len(seen) == before + 2, "next day did not refetch")
    cached.headlines("SOL", 5)
    cached.headlines("AAPL", 5)
    with captured() as ev:
        expect(cached.headlines("MSFT", 5) == [], "daily cap not enforced")
    expect(len(seen) == before + 4, f"{len(seen) - before} requests, cap is 3 a day")
    one_warning(ev, "daily cap", event="news_daily_cap")
    clock.advance(timedelta(days=10))
    cached.headlines("BTC OR ETH", 5)
    old = [f for f in cache_dir.iterdir() if "2026-12-15" in f.name]
    expect(not old, "cache files older than a week were kept")

    expect(
        query_for_symbols(["BTC/USDT", "ETH/USDT", "BTC/USD", "AAPL"]) == "BTC OR ETH OR AAPL",
        "query from symbols",
    )
    expect(headlines_for_report(None, ["BTC/USDT"], 5) == [], "absent source gave headlines")
    on = NewsConfig(enabled=True)
    built = build_news_source(on, make_secrets("KESTREL_NEWS_API_KEY"), cache_dir=cache_dir)
    expect(isinstance(built, DailyCache), "keyed news source is not cached per day")
    return "newsapi request (key in header), cleaning, one warning on failure, per-day cache + cap"


# --------------------------------------------------------------------------- handoff and network


def check_handoff() -> str:
    path = ROOT / HANDOFF
    expect(path.is_file(), f"{HANDOFF} missing")
    text = path.read_text(encoding="utf-8")
    for heading in (
        "Summary line",
        "Done:",
        "Not done and why:",
        "Defects closed",
        "Contract changes",
        "Dependency requests:",
        "Owner decisions",
        "Smoke gate:",
        "Requests for other owners",
        "Decisions",
        "Adding a provider",
        "Adding a news source",
    ):
        expect(heading in text, f"handoff lacks {heading!r}")
    return f"{HANDOFF} has every template heading, requests, decisions and the extension guide"


def check_no_network() -> str:
    before = list(NET_ATTEMPTS)
    try:
        socket.create_connection(("192.0.2.1", 443), timeout=0.1)
    except OSError:
        pass
    else:
        raise CheckError("the network tripwire is not armed")
    expect(len(NET_ATTEMPTS) == len(before) + 1, "the tripwire did not record the attempt")
    expect(before == [], f"in-process checks tried the network: {before[:3]}")
    return "socket tripwire armed; no in-process check attempted a connection"


CHECKS: tuple[tuple[str, Callable[[], str]], ...] = (
    ("ruff", check_ruff),
    ("mypy", check_mypy),
    ("lint-imports", check_lint_imports),
    ("secrets-scan", check_secrets_scan),
    ("static-boundary", check_static_boundary),
    ("core-install-without-ai-extra", check_core_install_without_ai_extra),
    ("sdk-lazy", check_sdk_lazy),
    ("absent-means-absent", check_absent_means_absent),
    ("cli-without-keys", check_cli_without_keys),
    ("report-without-keys", check_report_without_keys),
    ("anthropic-default-model", check_anthropic_default_model),
    ("anthropic-request-shape", check_anthropic_request_shape),
    ("anthropic-sdk-wire", check_anthropic_sdk_wire),
    ("sdk-error-mapping", check_sdk_error_mapping),
    ("narrative-and-budget", check_narrative_and_budget),
    ("degrade-paths", check_degrade_paths),
    ("advice-check", check_advice_check),
    ("system-prompt", check_system_prompt),
    ("payload-allowlist", check_payload_allowlist),
    ("three-uses", check_three_uses),
    ("spend-estimate", check_spend_estimate),
    ("openai-client", check_openai_client),
    ("news", check_news),
    ("handoff", check_handoff),
    ("no-network", check_no_network),
)


def main() -> int:
    global SCRATCH
    for name in KEY_ENV:  # the in-process SDK must never see a developer's real key
        os.environ.pop(name, None)
    from kestrel.logsetup import configure_logging

    configure_logging(None, console=False)  # events reach the capture handler only
    install_tripwire()
    failed: list[str] = []
    started = time.perf_counter()
    with tempfile.TemporaryDirectory(prefix="kestrel-check03e-", ignore_cleanup_errors=True) as tmp:
        SCRATCH = Path(tmp)
        for name, fn in CHECKS:
            t0 = time.perf_counter()
            try:
                detail, ok = fn(), True
            except CheckError as exc:
                detail, ok = str(exc), False
            except Exception as exc:  # noqa: BLE001 - any crash is a failed check
                detail, ok = f"{type(exc).__name__}: {exc}", False
                traceback.print_exc()
            print(
                f"{'PASS' if ok else 'FAIL':5} {name}: {detail} [{time.perf_counter() - t0:.1f}s]",
                flush=True,
            )
            if not ok:
                failed.append(name)
    total = time.perf_counter() - started
    if failed:
        print(f"checks/03e: FAIL ({', '.join(failed)}) in {total:.1f}s")
        return 1
    print(f"checks/03e: ok in {total:.1f}s")
    return 0


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    sys.exit(main())
