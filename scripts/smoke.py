"""Smoke gate: an infrastructure canary, not the test suite.

Standard library plus kestrel only, no network, one line per step, exit 1 when any ``required``
step fails. Each step is ``required`` (enforced) or ``pending`` (switched on by a later wave
gate; see "Staged gates" in docs/CONTRACTS.md). Pending steps are skipped unless ``--all`` is
given, and even then they never change the exit code. A step once required is never made pending
again. Since plan 04b every step is required; the whole gate must stay under 90 s, and the same
command runs on Windows and Linux, with or without the ``[ml]`` extra (CI's core job).

Usage (identical in PowerShell and bash):

    uv run python scripts/smoke.py            # required steps only (CI and every merge)
    uv run python scripts/smoke.py --all      # also run pending steps, for information
    uv run python scripts/smoke.py --list     # print the steps and their status
    uv run python scripts/smoke.py --only validate   # one step (repeatable)

Owner: plan 01, then plan 04b. Other lanes request changes in their PR description.
"""

from __future__ import annotations

import argparse
import importlib
import json
import os
import pkgutil
import re
import shutil
import subprocess
import sys
import tempfile
import time
import traceback
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src" / "kestrel"
REPORT_LIMIT_BYTES = 5_000_000
"""5 MB in decimal units, the stricter reading of the spec's limit."""
STRATEGIES_ALL = ("sma_cross", "boll_revert", "xs_rank")
STRATEGIES_ML = frozenset({"xs_rank"})
"""Strategies that need the ``[ml]`` extra (decision B05)."""

Status = Literal["required", "pending"]


class StepError(Exception):
    """A smoke step failed; the message is the one-line reason."""


@dataclass(frozen=True)
class Step:
    name: str
    status: Status
    fn: Callable[[Context], str]
    flipped_by: str = ""
    """For pending steps: the plan whose gate makes the step required."""


class Context:
    """Shared scratch space: one temporary project folder created by ``kestrel init``."""

    def __init__(self, workdir: Path) -> None:
        self.workdir = workdir
        self.project = workdir / "project"
        self._initialised = False
        self._runs: dict[str, Path] = {}

    def kestrel(self, *args: str, cwd: Path | None = None, timeout: int = 300) -> str:
        """Run the CLI in a subprocess with this interpreter; raise StepError on non-zero exit."""
        env = {**os.environ, "NO_COLOR": "1", "COLUMNS": "200", "PYTHONIOENCODING": "utf-8"}
        proc = subprocess.run(
            [sys.executable, "-m", "kestrel.cli", *args],
            cwd=cwd or self.project,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
        if proc.returncode != 0:
            tail = (proc.stderr or proc.stdout).strip().splitlines()[-3:]
            raise StepError(
                f"`kestrel {' '.join(args)}` exited {proc.returncode}: {' | '.join(tail)}"
            )
        return proc.stdout

    def init_project(self) -> None:
        if not self._initialised:
            self.project.mkdir(parents=True, exist_ok=True)
            self.kestrel("init", "--path", str(self.project))
            self._initialised = True

    def backtest(self, strategy: str | None = None) -> Path:
        """Run the quickstart backtest once per strategy; return the run directory.

        ``--no-validate``: the ``validate`` step covers validation, and the budget is 90 s.
        """
        key = strategy or "sma_cross"
        if key in self._runs:
            return self._runs[key]
        self.init_project()
        args = ["backtest", "--config", "configs/quickstart_synthetic.yaml", "--no-validate"]
        if strategy:
            args += ["--strategy", strategy]
        doc = json.loads(self.kestrel(*args, "--json"))
        run_dir = self.project / doc["out_dir"]
        if not (run_dir / "metrics.json").is_file():
            raise StepError("backtest wrote no metrics.json")
        self._runs[key] = run_dir
        return run_dir


# --------------------------------------------------------------------------- required steps


def step_imports(_: Context) -> str:
    import kestrel

    names = sorted(m.name for m in pkgutil.walk_packages(kestrel.__path__, "kestrel."))
    for name in names:
        importlib.import_module(name)
    return f"{len(names)} modules import"


def step_cli_help(_: Context) -> str:
    import typer.main
    from typer.testing import CliRunner

    from kestrel.cli import app

    paths: list[list[str]] = [[]]

    def walk(cmd: object, prefix: list[str]) -> None:
        # Duck-typed: recent typer vendors click, so isinstance(click.Group) is unreliable.
        commands = getattr(cmd, "commands", None)
        if isinstance(commands, dict):
            for name, sub in sorted(commands.items()):
                paths.append([*prefix, name])
                walk(sub, [*prefix, name])

    walk(typer.main.get_command(app), [])
    if len(paths) < 2:
        raise StepError("no subcommands found under `kestrel`")
    runner = CliRunner()
    for path in paths:
        result = runner.invoke(app, [*path, "--help"], env={"NO_COLOR": "1", "COLUMNS": "200"})
        if result.exit_code != 0 or "Usage" not in result.output:
            raise StepError(f"`kestrel {' '.join(path)} --help` exited {result.exit_code}")
    return f"--help ok for {len(paths)} commands"


_NAIVE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("datetime.now() without tz", re.compile(r"\bdatetime\.now\(\s*\)")),
    ("utcnow()", re.compile(r"\.utcnow\(")),
    ("utcfromtimestamp()", re.compile(r"\.utcfromtimestamp\(")),
    ("today()", re.compile(r"\b(?:datetime|date|Timestamp)\.today\(")),
    ("Timestamp.now() without tz", re.compile(r"\bTimestamp\.now\(\s*\)")),
)


def _call_args(text: str, start: int) -> str:
    """Text inside the parentheses that open at ``start`` (best effort, single file)."""
    depth = 0
    for i in range(start, len(text)):
        if text[i] == "(":
            depth += 1
        elif text[i] == ")":
            depth -= 1
            if depth == 0:
                return text[start + 1 : i]
    return text[start + 1 :]


def step_naive_datetime(_: Context) -> str:
    hits: list[str] = []
    files = sorted(SRC.rglob("*.py"))
    for path in files:
        text = path.read_text(encoding="utf-8")
        rel = path.relative_to(ROOT).as_posix()
        for label, pattern in _NAIVE_PATTERNS:
            for m in pattern.finditer(text):
                hits.append(f"{rel}:{text.count(chr(10), 0, m.start()) + 1} {label}")
        for m in re.finditer(r"\bfromtimestamp\(", text):
            if "tz" not in _call_args(text, m.end() - 1):
                hits.append(f"{rel}:{text.count(chr(10), 0, m.start()) + 1} fromtimestamp() no tz")
    if hits:
        raise StepError("naive datetime: " + "; ".join(hits[:10]))
    return f"no naive datetime calls in {len(files)} files"


_ENV_LINE = re.compile(r"^([A-Z][A-Z0-9_]*)=(.*)$")
_SECRET_NAME = re.compile(r"KEY|SECRET|TOKEN|PASSWORD", re.IGNORECASE)


def step_templates(_: Context) -> str:
    from kestrel.config import ENV_TEMPLATE, load_run_config, template_dir
    from kestrel.data.universe import load_universe

    tdir = template_dir()
    configs = sorted(tdir.glob("*.yaml"))
    if not configs:
        raise StepError(f"no run config templates in {tdir}")
    for path in configs:
        cfg = load_run_config(path)
        load_universe(cfg.universe, tdir / "universes")
    universes = sorted((tdir / "universes").glob("*.yaml"))
    for path in universes:
        load_universe(path.stem, tdir / "universes")
    for n, line in enumerate((tdir / ENV_TEMPLATE).read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        m = _ENV_LINE.match(line.strip())
        if m is None:
            raise StepError(f"{ENV_TEMPLATE}:{n} is not NAME=value")
        if _SECRET_NAME.search(m.group(1)) and m.group(2).strip():
            raise StepError(f"{ENV_TEMPLATE}:{n} gives {m.group(1)} a value; names only")
    return (
        f"{len(configs)} run configs and {len(universes)} universes load; env template names only"
    )


def step_templates_sync(_: Context) -> str:
    sys.path.insert(0, str(ROOT / "scripts"))
    try:
        import sync_templates
    finally:
        sys.path.pop(0)
    problems = sync_templates.check()
    if problems:
        raise StepError("; ".join(problems) + " (run scripts/sync_templates.py)")
    return "configs/ and .env.example match src/kestrel/_templates"


def step_contracts(_: Context) -> str:
    from kestrel.config import load_run_config, template_dir
    from kestrel.types import market_meta_from_entry
    from kestrel.validation.schema import check_validation_result

    example = json.loads((template_dir() / "examples" / "validation_example.json").read_text())
    problems = check_validation_result(example)
    if problems:
        raise StepError("validation_example.json: " + "; ".join(problems[:5]))
    meta = json.loads((template_dir() / "examples" / "market_meta_example.json").read_text())
    for symbol, entry in meta["symbols"].items():
        market_meta_from_entry(symbol, entry)
    cfg = template_dir() / "quickstart_synthetic.yaml"
    if load_run_config(cfg).fingerprint() != load_run_config(cfg).fingerprint():
        raise StepError("RunConfig.fingerprint() is not stable")
    return "validation and market_meta examples match the frozen shapes; fingerprint stable"


def step_init(ctx: Context) -> str:
    ctx.init_project()
    missing = [
        p
        for p in ("configs/quickstart_synthetic.yaml", "configs/universes/synthetic_5.yaml", ".env")
        if not (ctx.project / p).is_file()
    ]
    if missing:
        raise StepError(f"kestrel init did not write {missing}")
    return "kestrel init wrote configs/ and .env from the packaged templates"


def step_backtest_sma(ctx: Context) -> str:
    run_dir = ctx.backtest()
    report, metrics = run_dir / "report.html", run_dir / "metrics.json"
    for path in (report, metrics):
        if not path.is_file() or path.stat().st_size == 0:
            raise StepError(f"missing or empty {path.name}")
    data = json.loads(metrics.read_text(encoding="utf-8"))
    if "metrics" not in data:
        raise StepError("metrics.json has no metrics block")
    return f"{run_dir.name}: report.html and metrics.json written"


def step_safety_urls(_: Context) -> str:
    from kestrel.errors import ConfigError
    from kestrel.execution.safety import KNOWN_LIVE_URLS, assert_paper_endpoint

    accepted = []
    for url in KNOWN_LIVE_URLS:
        for provider in ("alpaca", "ccxt"):
            try:
                assert_paper_endpoint(url, provider=provider)
            except ConfigError:
                continue
            accepted.append(f"{provider}:{url}")
    if accepted:
        raise StepError("live URLs accepted: " + ", ".join(accepted))
    return f"all {len(KNOWN_LIVE_URLS)} known live URLs refused for alpaca and ccxt"


def step_rehearsal_7d(_: Context) -> str:
    started = time.perf_counter()
    proc = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "rehearse_check.py")],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=300,
        check=False,
    )
    lines = [ln for ln in proc.stdout.splitlines() if ln.startswith("rehearse ")]
    if proc.returncode != 0:
        bad = [ln for ln in lines if "FAIL" in ln] or (proc.stderr.strip().splitlines()[-2:])
        raise StepError("rehearse_check failed: " + " | ".join(bad))
    return f"{len(lines)} rehearsals clean in {time.perf_counter() - started:.1f}s"


# --------------------------------------------------------------------------- steps flipped later


def ml_installed() -> bool:
    """Whether the ``[ml]`` extra is installed (``lightgbm`` importable by this interpreter)."""
    import importlib.util

    return importlib.util.find_spec("lightgbm") is not None


def step_backtest_all(ctx: Context) -> str:
    """Quickstart backtest with ``--strategy`` for every strategy (D04).

    Without the ``[ml]`` extra (CI's core job) the ``[ml]`` strategies are not run; instead the
    step proves that asking for one fails with exit 1 and names ``kestrel[ml]``.
    """
    done, refused = [], []
    for strategy in STRATEGIES_ALL:
        if strategy in STRATEGIES_ML and not ml_installed():
            ctx.init_project()
            try:
                ctx.kestrel(
                    "backtest", "--config", "configs/quickstart_synthetic.yaml", "--no-validate",
                    "--strategy", strategy,
                )  # fmt: skip
            except StepError as exc:
                if "exited 1" not in str(exc) or "kestrel[ml]" not in str(exc):
                    raise StepError(f"{strategy} without [ml] failed oddly: {exc}") from exc
                refused.append(strategy)
                continue
            raise StepError(f"{strategy} ran without the [ml] extra installed")
        run_dir = ctx.backtest(strategy)
        done.append(run_dir.name)
    detail = "backtests written: " + ", ".join(done)
    if refused:
        detail += f"; {', '.join(refused)} refused cleanly without [ml] (core install)"
    return detail


def step_validate(ctx: Context) -> str:
    from kestrel.validation.schema import check_validation_result

    ctx.init_project()
    ctx.kestrel("validate", "--config", "configs/quickstart_synthetic.yaml", "--quick")
    files = sorted(ctx.project.glob("reports/*/validation.json"))
    if not files:
        raise StepError("validate wrote no validation.json")
    doc = json.loads(files[-1].read_text(encoding="utf-8"))
    problems = check_validation_result(doc)
    if problems:
        raise StepError(
            "validation.json does not match the frozen shape: " + "; ".join(problems[:4])
        )
    return f"verdict {doc['verdict']}; validation.json matches schema"


def step_report_size(ctx: Context) -> str:
    run_dir = ctx.backtest()
    size = (run_dir / "report.html").stat().st_size
    if size >= REPORT_LIMIT_BYTES:
        raise StepError(f"report.html is {size / 1e6:.2f} MB, limit 5 MB (D01)")
    return f"report.html {size / 1e6:.2f} MB"


def step_rehearse_cli(ctx: Context) -> str:
    ctx.init_project()
    doc = json.loads(
        ctx.kestrel("run", "--rehearse", "3d", "--config", "configs/paper_crypto.yaml", "--json")
    )
    if not (doc.get("ok") and doc.get("cycles")):
        raise StepError("rehearsal: " + ("; ".join(doc.get("problems", [])) or "no cycles"))
    return str(doc["summary_line"])


def step_safety_adapters(_: Context) -> str:
    from kestrel.errors import ConfigError
    from kestrel.execution.alpaca_adapter import AlpacaAdapter
    from kestrel.execution.ccxt_adapter import CcxtAdapter
    from kestrel.execution.safety import KNOWN_LIVE_URLS

    class LiveExchange:
        """CCXT-shaped double whose sandbox URL is live; any other attribute is a network call."""

        id = "binance"
        hostname = None

        def __init__(self, url: str) -> None:
            self.urls = {"api": {"public": url}, "test": {"public": url}}
            self.isSandboxModeEnabled = False

        def set_sandbox_mode(self, enabled: bool) -> None:
            self.urls["api"] = dict(self.urls["test"])
            self.isSandboxModeEnabled = enabled

        def __getattr__(self, name: str) -> object:
            raise StepError(f"CcxtAdapter reached {name}() before refusing a live URL")

    for url in KNOWN_LIVE_URLS:
        builders = (
            lambda u=url: AlpacaAdapter("placeholder", "placeholder", base_url=u),
            lambda u=url: CcxtAdapter(
                "binance", "placeholder", "placeholder", exchange=LiveExchange(u)
            ),
        )
        for build in builders:
            try:
                build()
            except ConfigError:
                continue
            raise StepError(f"an adapter accepted {url}")
    return f"Alpaca and CCXT adapters refuse all {len(KNOWN_LIVE_URLS)} known live URLs"


def step_integrations_absent(ctx: Context) -> str:
    """No keys: no AI or news integration is available, and the report has neither section.

    Proves spec section 15's "absent key means feature absent" in the gate itself (03e). Section
    ids are matched as HTML ``id`` attributes: the bare words also occur in ordinary report text.
    """
    from kestrel.config import IntegrationsConfig, LLMConfig, NewsConfig, Secrets
    from kestrel.integrations import (
        HEADLINES_LABEL,
        HEADLINES_SECTION_ID,
        NARRATIVE_LABEL,
        NARRATIVE_SECTION_ID,
        available,
    )

    keyless = Secrets(
        _env_file=None, ANTHROPIC_API_KEY=None, OPENAI_API_KEY=None, KESTREL_NEWS_API_KEY=None
    )
    enabled = IntegrationsConfig(llm=LLMConfig(enabled=True), news=NewsConfig(enabled=True))
    for label, cfg in (("default config", IntegrationsConfig()), ("enabled config", enabled)):
        got = available(cfg, keyless)
        if got.ai or got.news:
            raise StepError(f"{label}: an integration is available without keys ({got})")
    html = (ctx.backtest() / "report.html").read_text(encoding="utf-8")
    markers = (
        f'id="{NARRATIVE_SECTION_ID}"',
        f'id="{HEADLINES_SECTION_ID}"',
        NARRATIVE_LABEL,
        HEADLINES_LABEL,
    )
    leaked = [m for m in markers if m in html]
    if leaked:
        raise StepError(f"report has an AI or news section without keys: {leaked}")
    return "no keys: AI and news absent even when enabled; report has neither section"


def step_wheel(ctx: Context) -> str:
    """Build the wheel and run it from a fresh venv, without network.

    The wheel is installed with ``--no-deps``; its dependencies come from this environment's
    site-packages through ``PYTHONPATH`` (``.pth`` files are not processed there, so the editable
    checkout stays invisible and ``kestrel`` resolves to the wheel). The proof with dependencies
    resolved from the wheel's own metadata is CI's ``wheel`` job (``pipx install``); the offline
    proof with the locked dependencies is ``scripts/checks/04b.py`` (``wheel-install``).
    """
    import sysconfig

    uv = shutil.which("uv")
    if uv is None:
        raise StepError("uv not on PATH")
    dist = ctx.workdir / "dist"
    _run([uv, "build", "--wheel", "--out-dir", str(dist)], cwd=ROOT)
    wheel = next(dist.glob("kestrel-*.whl"))
    venv = ctx.workdir / "wheel-venv"
    _run([uv, "venv", "--python", sys.executable, str(venv)], cwd=ctx.workdir)
    py = venv / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    _run(
        [uv, "pip", "install", "--offline", "--no-deps", "--python", str(py), str(wheel)],
        cwd=ctx.workdir,
    )
    deps = {"PYTHONPATH": sysconfig.get_paths()["purelib"]}
    project = ctx.workdir / "wheel-project"
    project.mkdir()
    where = _run([str(py), "-c", "import kestrel; print(kestrel.__file__)"], project, deps)
    if Path(where.strip()).resolve().is_relative_to(ROOT):
        raise StepError(f"kestrel imported from the checkout ({where.strip()}), not the wheel")
    _run([str(py), "-m", "kestrel.cli", "init", "--path", str(project)], project, deps)
    _run(
        [str(py), "-m", "kestrel.cli", "backtest", "--config", "configs/quickstart_synthetic.yaml",
         "--no-validate"],
        project,
        deps,
    )  # fmt: skip
    if not list(project.glob("reports/*/metrics.json")):
        raise StepError("wheel install: backtest wrote no metrics.json")
    return f"{wheel.name}: init and quickstart backtest ok from a fresh venv"


def _run(cmd: list[str], cwd: Path, extra_env: dict[str, str] | None = None) -> str:
    env = {**os.environ, "NO_COLOR": "1", "PYTHONIOENCODING": "utf-8", **(extra_env or {})}
    env.pop("VIRTUAL_ENV", None)
    proc = subprocess.run(
        cmd,
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=600,
        check=False,
    )
    if proc.returncode != 0:
        tail = (proc.stderr or proc.stdout).strip().splitlines()[-2:]
        raise StepError(f"`{Path(cmd[0]).name} {' '.join(cmd[1:3])}` failed: {' | '.join(tail)}")
    return proc.stdout


# --------------------------------------------------------------------------- runner

STEPS: tuple[Step, ...] = (
    Step("imports", "required", step_imports),
    Step("cli-help", "required", step_cli_help),
    Step("naive-datetime", "required", step_naive_datetime),
    Step("templates", "required", step_templates),
    Step("templates-sync", "required", step_templates_sync),
    Step("contracts", "required", step_contracts),
    Step("init", "required", step_init),
    Step("backtest-sma_cross", "required", step_backtest_sma),
    Step("safety-urls", "required", step_safety_urls),
    Step("rehearsal-7d", "required", step_rehearsal_7d),
    Step("backtest-all-strategies", "required", step_backtest_all, "04a (D04)"),
    Step("validate", "required", step_validate, "03a (schema v2)"),
    Step("report-under-5mb", "required", step_report_size, "03c (D01)"),
    Step("rehearse-cli-3d", "required", step_rehearse_cli, "04a (I5)"),
    Step("safety-adapters", "required", step_safety_adapters),
    Step("integrations-absent", "required", step_integrations_absent, "04b (03e)"),
    Step("wheel-install", "required", step_wheel, "04b"),
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="kestrel smoke gate")
    parser.add_argument("--all", action="store_true", help="also run pending steps (never fatal)")
    parser.add_argument("--list", action="store_true", help="list steps and exit")
    parser.add_argument("--only", action="append", help="run only the named step (repeatable)")
    args = parser.parse_args(argv)
    if args.list:
        for step in STEPS:
            extra = f" (flipped by {step.flipped_by})" if step.flipped_by else ""
            print(f"{step.status:8} {step.name}{extra}")
        return 0
    os.environ.setdefault("NO_COLOR", "1")
    started = time.perf_counter()
    failed: list[str] = []
    with tempfile.TemporaryDirectory(prefix="kestrel-smoke-", ignore_cleanup_errors=True) as tmp:
        ctx = Context(Path(tmp))
        for step in STEPS:
            if args.only and step.name not in args.only:
                continue
            if step.status == "pending" and not (args.all or args.only):
                print(f"SKIP  pending   {step.name} (flipped by {step.flipped_by})")
                continue
            t0 = time.perf_counter()
            try:
                detail = step.fn(ctx)
                ok = True
            except StepError as exc:
                detail, ok = str(exc), False
            except Exception as exc:  # noqa: BLE001 - any crash is a failed step, never a hang
                detail, ok = f"{type(exc).__name__}: {exc}", False
                if os.environ.get("KESTREL_SMOKE_DEBUG"):
                    traceback.print_exc()
            label = "PASS" if ok else "FAIL"
            print(
                f"{label:5} {step.status:9} {step.name}: {detail} [{time.perf_counter() - t0:.1f}s]"
            )
            if not ok and step.status == "required":
                failed.append(step.name)
    total = time.perf_counter() - started
    if failed:
        print(f"smoke: FAIL ({', '.join(failed)}) in {total:.1f}s")
        return 1
    print(f"smoke: ok in {total:.1f}s")
    return 0


if __name__ == "__main__":
    # A Windows console or CI pipe may not be UTF-8; never crash on printing a message.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    sys.exit(main())
