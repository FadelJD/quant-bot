"""Re-run every "Done when" check of plan 04a (CLI and composition root).

Standard library plus kestrel only. No network and no keys: every command runs from a fresh
``kestrel init`` folder on synthetic data; ``kestrel doctor`` runs with ``--offline`` and its
endpoint probes are proved on a mock HTTP transport; the AI commands are proved with a fake
provider client in process. Nothing starts a real paper loop: the refusal paths of ``kestrel run``
run with a timeout as a safety net, and the only loops are rehearsals (``SimClock`` +
``MockAdapter``). One line per check; exit 1 if any check fails. From the repo root:

    uv run python scripts/checks/04a.py
    uv run python scripts/checks/04a.py --fast            # skip static checks and smoke steps
    uv run python scripts/checks/04a.py --only run-gate,rehearse-dod

Done-when lines and the checks that cover them:

- Every command in the plan's table runs from a fresh ``kestrel init`` folder on synthetic data:
  ``init``, ``doctor``, ``config``, ``data`` (fetch, check, ``--against``), ``listings``
  (features, strategies), ``backtest-all``, ``backtest-options``, ``validate``, ``sweep``,
  ``trials``, ``report``, ``ai-commands`` (explain, describe), ``run-gate``, ``rehearse-dod``,
  ``rehearse-keep``, ``state-commands`` (halt, resume, state show, state export).
- ``kestrel run`` without a verdict and with a ``fail`` verdict both refuse with exit 1:
  ``run-gate`` (also: quick-only refused, the override logged at CRITICAL, a pass allowed).
- ``kestrel run --rehearse 7d --config configs/paper_crypto.yaml --strategy X`` exits 0 with
  matching broker, runner and store positions for ``sma_cross``, ``boll_revert`` and ``xs_rank``:
  ``rehearse-dod``.
- ``cli.py`` contains no object construction beyond calls into ``wiring.py``: ``cli-thin``,
  ``wiring-builders``.
- D04 ``backtest-all`` and ``config``; D10 ``data``; D25 ``mock-feed``; D26 ``json-discipline``;
  D06 (CLI half) ``state-commands``; D09 (CLI half) ``report``.
- Plan items: exit codes ``exit-codes``; output discipline ``json-discipline`` and
  ``plain-output``; startup ``startup``; ``--help`` with an example ``help``; configs
  ``templates``; the smoke steps this plan flips ``smoke-04a`` (run as ``--only``).
- Static checks: ``ruff-check``, ``ruff-format``, ``mypy`` (whole tree), ``lint-imports``.
"""

from __future__ import annotations

import argparse
import ast
import contextlib
import inspect
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import traceback
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
CLI_SRC = ROOT / "src" / "kestrel" / "cli.py"
WIRING_SRC = ROOT / "src" / "kestrel" / "wiring.py"
STRATEGIES = ("sma_cross", "boll_revert", "xs_rank")
QUICKSTART = "configs/quickstart_synthetic.yaml"
PAPER = "configs/paper_crypto.yaml"
SCRATCH = Path(tempfile.gettempdir())
"""Replaced by a fresh temporary folder in :func:`main`."""

JSON_OUTPUTS: list[tuple[str, str]] = []
"""Every ``--json`` stdout captured by the checks, for ``json-discipline``."""

HUMAN_OUTPUTS: list[tuple[str, str]] = []
"""Every default-mode stdout captured by the checks, for ``plain-output``."""


class CheckError(Exception):
    """A check failed; the message is the one-line reason."""


def expect(cond: object, message: str) -> None:
    if not cond:
        raise CheckError(message)


@dataclass
class Proc:
    args: list[str]
    code: int
    out: str
    err: str


def _env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = {**os.environ, "NO_COLOR": "1", "COLUMNS": "120", "PYTHONIOENCODING": "utf-8"}
    for name in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "KESTREL_NEWS_API_KEY", "FORCE_COLOR"):
        env.pop(name, None)
    env.update(extra or {})
    return env


def kestrel(
    *args: str,
    cwd: Path | None = None,
    codes: tuple[int, ...] = (0,),
    env: dict[str, str] | None = None,
    timeout: int = 900,
) -> Proc:
    """Run the CLI in a subprocess; fail unless the exit code is in ``codes``."""
    cmd = [sys.executable, "-m", "kestrel.cli", *args]
    proc = subprocess.run(
        cmd,
        cwd=cwd or project(),
        env=_env(env),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
    )
    res = Proc(list(args), proc.returncode, proc.stdout, proc.stderr)
    label = "kestrel " + " ".join(args)
    if res.code not in codes:
        tail = " | ".join((res.err or res.out).strip().splitlines()[-3:])
        raise CheckError(f"`{label}` exited {res.code} (want {codes}): {tail}")
    if "--json" in args:
        JSON_OUTPUTS.append((label, res.out))
    elif res.code == 0 and "--help" not in args:
        HUMAN_OUTPUTS.append((label, res.out))
    return res


def kjson(*args: str, **kwargs: Any) -> Any:
    """Run a ``--json`` command and parse its stdout as one document."""
    res = kestrel(*args, "--json", **kwargs)
    try:
        return json.loads(res.out)
    except ValueError as exc:
        raise CheckError(f"`kestrel {' '.join(args)} --json` stdout is not one JSON doc") from exc


_PROJECT: dict[str, Path] = {}


def project() -> Path:
    """The fresh ``kestrel init`` folder every CLI check runs in (created once)."""
    if "p" not in _PROJECT:
        folder = SCRATCH / "project"
        folder.mkdir(parents=True)
        _PROJECT["p"] = folder
        kestrel("init", "--path", str(folder), cwd=folder)
    return _PROJECT["p"]


@contextlib.contextmanager
def in_project() -> Iterator[Path]:
    """Run in-process code with the project as the working directory."""
    old = Path.cwd()
    os.chdir(project())
    try:
        yield project()
    finally:
        os.chdir(old)


def run_tool(*cmd: str) -> str:
    proc = subprocess.run(
        [shutil.which("uv") or "uv", "run", "--frozen", *cmd],
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=900,
        check=False,
    )
    if proc.returncode != 0:
        tail = " | ".join((proc.stdout + proc.stderr).strip().splitlines()[-4:])
        raise CheckError(f"`{' '.join(cmd)}` exited {proc.returncode}: {tail}")
    return (proc.stdout.strip().splitlines() or [""])[-1]


def quiet_logging() -> None:
    from kestrel.logsetup import configure_logging

    configure_logging(None, level="ERROR", console=False)


def invoke(args: list[str], **kwargs: Any) -> Any:
    """Invoke the CLI in process (``typer.testing``), then restore quiet logging.

    The command's guard points the log handlers at the runner's temporary stderr, which is
    closed afterwards.
    """
    from typer.testing import CliRunner

    from kestrel.cli import app

    try:
        return CliRunner().invoke(app, args, **kwargs)
    finally:
        quiet_logging()


# --------------------------------------------------------------------------- static


def check_ruff() -> str:
    return run_tool("ruff", "check", ".")


def check_format() -> str:
    return run_tool("ruff", "format", "--check", ".")


def check_mypy() -> str:
    return run_tool("mypy", "--strict")


def check_lint_imports() -> str:
    return run_tool("lint-imports")


# --------------------------------------------------------------------------- structure


ALLOWED_CALLS = {"Typer", "Console", "Table", "Text", "Path", "_Options", "ParamSpec", "TypeVar"}
"""Argument parsing and printing objects; everything else comes from ``kestrel.wiring``."""

ERROR_CLASSES = {"KestrelError", "ConfigError", "DataError", "AdapterError", "RiskBreach"}
"""Raising a kestrel error is how a command reports a user error; it builds no component."""


def check_cli_thin() -> str:
    tree = ast.parse(CLI_SRC.read_text(encoding="utf-8"))
    bad_imports = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module and node.module.startswith("kestrel"):
            names = {a.name for a in node.names}
            ok = (
                node.module == "kestrel" and names <= {"__version__", "wiring"}
            ) or node.module == "kestrel.errors"
            if not ok:
                bad_imports.append(f"from {node.module} import {sorted(names)}")
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.startswith("kestrel"):
                    bad_imports.append(f"import {alias.name}")
    expect(not bad_imports, f"cli.py imports more than wiring and errors: {bad_imports}")
    constructed = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
        owner = (
            func.value.id
            if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name)
            else ""
        )
        allowed = ALLOWED_CALLS | ERROR_CLASSES
        if name[:1].isupper() and name not in allowed and owner not in ("wiring", "typer"):
            constructed.append(f"{owner + '.' if owner else ''}{name} (line {node.lineno})")
    expect(not constructed, f"cli.py constructs objects outside wiring.py: {constructed}")
    for path in (CLI_SRC, WIRING_SRC):
        text = path.read_text(encoding="utf-8")
        expect(not re.search(r"^\s*global\s", text, re.M), f"{path.name} uses global state")
    wiring_calls = len(re.findall(r"\bwiring\.\w+\(", CLI_SRC.read_text(encoding="utf-8")))
    return (
        f"cli.py imports only kestrel.wiring, kestrel.errors and the version; no construction "
        f"outside {sorted(ALLOWED_CALLS)}; {wiring_calls} calls into wiring; no global state"
    )


BUILDERS = (
    "build_data_service",
    "build_strategy",
    "build_risk",
    "build_adapter",
    "build_notifier",
    "build_ledger",
    "build_runner",
    "build_narrator",
    "build_universe",
    "build_store",
    "build_news_source",
)


def check_wiring_builders() -> str:
    from kestrel import wiring
    from kestrel.clock import SimClock
    from kestrel.config import Secrets

    for name in BUILDERS:
        fn = getattr(wiring, name, None)
        expect(callable(fn), f"wiring.{name} is missing")
        params = list(inspect.signature(fn).parameters)[:3]
        expect(params == ["cfg", "secrets", "clock"], f"wiring.{name} takes {params}")
    # Each builder returns a ready object from a resolved config (no keys, no network).
    with in_project() as root:
        cfg = wiring.resolve_config(root / QUICKSTART)
        secrets = Secrets(_env_file=None)  # type: ignore[call-arg]
        clock = SimClock(datetime(2025, 6, 2, tzinfo=UTC))
        built = {
            "universe": wiring.build_universe(cfg, secrets, clock),
            "data": wiring.build_data_service(cfg, secrets, clock),
            "strategy": wiring.build_strategy(cfg, secrets, clock),
            "risk": wiring.build_risk(cfg, secrets, clock),
            "notifier": wiring.build_notifier(cfg, secrets, clock),
            "ledger": wiring.build_ledger(cfg, secrets, clock),
            "narrator": wiring.build_narrator(cfg, secrets, clock),
            "news": wiring.build_news_source(cfg, secrets, clock),
        }
    expect(built["strategy"].name == "sma_cross", "build_strategy built another strategy")
    expect(built["notifier"].name == "null", f"notifier without keys: {built['notifier'].name}")
    expect(not built["narrator"].available, "a narrator is available without keys")
    expect(built["news"] is None, "a news source exists without keys")
    return f"{len(BUILDERS)} builders take (cfg, secrets, clock) and return ready objects"


def _command_paths() -> list[list[str]]:
    import typer.main

    from kestrel.cli import app

    paths: list[list[str]] = []

    def walk(cmd: Any, prefix: list[str]) -> None:
        for name, sub in sorted((getattr(cmd, "commands", None) or {}).items()):
            paths.append([*prefix, name])
            walk(sub, [*prefix, name])

    walk(typer.main.get_command(app), [])
    return paths


READ_COMMANDS = (
    ["doctor"],
    ["data", "check"],
    ["features", "list"],
    ["strategies", "list"],
    ["strategies", "schema"],
    ["config", "show"],
    ["config", "validate"],
    ["trials"],
    ["state", "show"],
    ["report"],
)


def check_help() -> str:
    paths = _command_paths()
    leaves = [p for p in paths if not any(q[: len(p)] == p and q != p for q in paths)]
    missing_example, missing_json = [], []
    for path in paths:
        res = invoke([*path, "--help"], env={"NO_COLOR": "1", "COLUMNS": "200"})
        expect(res.exit_code == 0 and "Usage" in res.output, f"{path} --help failed")
        if (path in leaves or path == ["trials"]) and "for example:" not in res.output.lower():
            missing_example.append(" ".join(path))
        if path in READ_COMMANDS and "--json" not in res.output:
            missing_json.append(" ".join(path))
    expect(not missing_example, f"--help without an example: {missing_example}")
    expect(not missing_json, f"read commands without --json: {missing_json}")
    names = {" ".join(p) for p in paths}
    wanted = {
        "init", "doctor", "data fetch", "data check", "features list", "strategies list",
        "strategies schema", "backtest", "validate", "sweep", "trials", "trials reset", "report",
        "run", "halt", "resume", "state show", "state export", "config show", "config validate",
    }  # fmt: skip
    expect(wanted <= names, f"missing commands: {sorted(wanted - names)}")
    expect(not names & {"explain", "strategies describe"}, "AI commands registered without keys")
    return f"{len(paths)} commands: every one with --help and an example; read commands --json"


def check_startup() -> str:
    best = 9.9
    for _ in range(3):
        t0 = time.perf_counter()
        subprocess.run(
            [sys.executable, "-m", "kestrel.cli", "--help"],
            capture_output=True,
            check=True,
            env=_env(),
            cwd=SCRATCH,
        )
        best = min(best, time.perf_counter() - t0)
    code = "import sys, kestrel.cli; print(sorted(m for m in ('pandas', 'numpy', 'lightgbm', " \
        "'ccxt', 'kestrel.wiring', 'kestrel.live') if m in sys.modules))"  # fmt: skip
    proc = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=True, cwd=SCRATCH
    )
    heavy = proc.stdout.strip()
    expect(heavy == "[]", f"`import kestrel.cli` imports heavy modules: {heavy}")
    expect(best < 0.5, f"`kestrel --help` took {best:.2f}s (target 0.5 s)")
    expect(not (SCRATCH / "logs").exists(), "`kestrel --help` created logs/")
    return f"`kestrel --help` in {best:.2f}s (target 0.5 s); import pulls no heavy module"


def check_templates() -> str:
    from kestrel import wiring
    from kestrel.config import load_run_config, template_dir

    sys.path.insert(0, str(ROOT / "scripts"))
    try:
        import sync_templates
    finally:
        sys.path.pop(0)
    problems = sync_templates.check()
    expect(not problems, f"configs/ out of sync: {problems}")
    names = sorted(p.stem for p in template_dir().glob("*.yaml"))
    want = ["backtest_crypto", "backtest_equities", "paper_crypto", "paper_equities",
            "quickstart_synthetic"]  # fmt: skip
    expect(names == want, f"run config templates: {names}")
    for name in names:
        path = template_dir() / f"{name}.yaml"
        cfg = load_run_config(path)
        expect(
            set(cfg.strategy.params_by_name) == set(STRATEGIES),
            f"{name}: params_by_name has {sorted(cfg.strategy.params_by_name)}",
        )
        bad = wiring.config_problems(path)
        expect(not bad, f"{name}: {bad}")
        text = path.read_text(encoding="utf-8")
        expect("#" in text, f"{name} has no comments")
        expect(max(len(line) for line in text.splitlines()) <= 100, f"{name}: line over 100")
    paper = (template_dir() / "paper_crypto.yaml").read_text(encoding="utf-8").lower()
    expect("| okx" not in paper and "okx sandbox" not in paper, "paper_crypto lists okx (02e)")
    return f"{len(names)} run configs: params_by_name for all three strategies, valid, in sync"


# --------------------------------------------------------------------------- CLI end to end


def check_init() -> str:
    root = project()
    for rel in (".env", QUICKSTART, PAPER, "configs/universes/synthetic_5.yaml",
                "reports/doctor.json"):  # fmt: skip
        expect((root / rel).is_file(), f"init did not write {rel}")
    for folder in ("data/cache", "state", "reports", "logs"):
        expect((root / folder).is_dir(), f"init did not create {folder}/")
    doctor = json.loads((root / "reports" / "doctor.json").read_text(encoding="utf-8"))
    expect("secrets_present" in doctor, "doctor report incomplete")
    env = root / ".env"
    env.write_text(env.read_text(encoding="utf-8") + "\n# owner edit\n", encoding="utf-8")
    before = env.read_bytes()
    again = kjson("init", "--path", str(root))
    expect(again["written"] == [], f"second init wrote {again['written']}")
    expect(env.read_bytes() == before, "second init changed .env")
    (root / QUICKSTART).write_text("# edited\n" + (root / QUICKSTART).read_text(), "utf-8")
    forced = kjson("init", "--path", str(root), "--force")
    expect(".env" not in forced["written"] and QUICKSTART in forced["written"], "init --force")
    expect(env.read_bytes() == before, "init --force replaced .env")
    return "configs, .env, folders and reports/doctor.json; idempotent; .env never overwritten"


def check_doctor() -> str:
    fake = "doctor-placeholder-not-a-key-1234"
    res = kestrel("doctor", "--offline", "--json", env={"ANTHROPIC_API_KEY": fake})
    doc = json.loads(res.out)
    expect(doc["secrets_present"].get("anthropic_api_key") is True, "key presence not reported")
    expect(fake not in res.out + res.err, "doctor printed a key value")
    for key in ("paper_endpoints", "cache_mb", "disk_free_gb", "ml_extra", "lock", "state",
                "ai", "news", "ai_spend", "python_ok"):  # fmt: skip
        expect(key in doc, f"doctor --json lacks {key}")
    expect(all("offline" in p["detail"] for p in doc["paper_endpoints"]), "offline probed")
    human = kestrel("doctor", "--offline", "--config", PAPER)
    expect("keys (values are never shown)" in human.out, "doctor table missing")
    return (
        f"doctor --offline: {len(doc['secrets_present'])} keys by presence only, "
        f"{len(doc['paper_endpoints'])} endpoints listed, lock/state/AI spend reported"
    )


def check_doctor_probes() -> str:
    import httpx

    from kestrel import wiring
    from kestrel.execution.safety import assert_paper_endpoint

    endpoints = wiring.paper_endpoints(None)
    expect(len(endpoints) >= 3, f"endpoints: {endpoints}")
    for adapter, url in endpoints:
        provider = "alpaca" if adapter == "alpaca" else "ccxt"
        assert_paper_endpoint(url, provider=provider, exchange=adapter.partition(":")[2] or None)
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        host = request.url.host
        if host.startswith("paper-api"):
            return httpx.Response(401, text="unauthorized")
        if "bybit" in host:
            return httpx.Response(403, text="Service unavailable from a restricted location")
        if "binancefuture" in host:
            raise httpx.ConnectError("refused", request=request)
        return httpx.Response(451, text="unavailable for legal reasons")

    client = httpx.Client(transport=httpx.MockTransport(handler))
    probes = {p.url: p for p in wiring.probe_endpoints(endpoints, client=client)}
    expect(len(seen) == len(endpoints), "each endpoint probed exactly once (no retry)")
    alpaca = probes["https://paper-api.alpaca.markets"]
    expect(alpaca.reachable and "401" in alpaca.detail, f"alpaca: {alpaca}")
    blocked = [p for p in probes.values() if "region" in p.detail]
    expect(len(blocked) == 2, f"451 and location-403 not reported as region blocks: {probes}")
    down = [p for p in probes.values() if p.detail.startswith("unreachable")]
    expect(len(down) == 1, "a connection error is not reported as unreachable")
    none = wiring.paper_endpoints(
        wiring.resolve_config(project() / QUICKSTART)  # adapter.kind mock
    )
    expect(none == [], "a mock config probes endpoints")
    return (
        f"{len(endpoints)} allowlisted paper endpoints, one GET each: 401 reachable, 451 and "
        "location 403 region-blocked, connect error unreachable; mock probes nothing"
    )


def check_config() -> str:
    from kestrel import wiring

    shown = kjson("config", "show", "--config", PAPER, "--strategy", "boll_revert")
    cfg = wiring.resolve_config(project() / PAPER, strategy="boll_revert")
    expect(shown["fingerprint"] == cfg.fingerprint(), "config show fingerprint differs")
    block = shown["config"]["strategy"]["params_by_name"]["boll_revert"]
    expect(shown["config"]["strategy"]["params"] == block, "D04: --strategy ignored its block")
    xs = wiring.resolve_config(project() / PAPER, strategy="xs_rank")
    expect(xs.strategy.params == xs.strategy.params_by_name["xs_rank"], "xs_rank block")
    text = kestrel("config", "show", "--config", QUICKSTART).out
    expect("fingerprint" in text and "params_by_name" in text, "config show human output")
    ok = kjson("config", "validate")
    expect(ok["ok"] and len(ok["configs"]) == 5, f"config validate: {ok}")
    bad = project() / "configs" / "broken.yaml"
    bad.write_text(
        (project() / QUICKSTART)
        .read_text(encoding="utf-8")
        .replace("sma_cross: { fast: 10, slow: 30 }", "sma_cross: { fast: 10, slow: 30, x: 1 }"),
        encoding="utf-8",
    )
    try:
        res = kestrel("config", "validate", "--config", "configs/broken.yaml", codes=(1,))
        expect("FAIL" in res.out, "config validate did not flag the broken file")
        res = kestrel("backtest", "--config", "configs/broken.yaml", codes=(1,))
        expect(res.err.count("\n") >= 1 and "error:" in res.err, "no one-line error")
    finally:
        bad.unlink()
    return "config show (resolved, fingerprint) and config validate; a bad config exits 1"


def check_data() -> str:
    alt = project() / "configs" / "alt_cache.yaml"
    text = (project() / QUICKSTART).read_text(encoding="utf-8")
    alt.write_text(
        text.replace("  source: synthetic", "  source: synthetic\n  cache_dir: alt/cache\n"
                     "  manifest_path: alt/manifest.json"),
        encoding="utf-8",
    )  # fmt: skip
    first = kestrel("data", "fetch", "--config", "configs/alt_cache.yaml")
    rows = re.findall(r"^\S+: \d+ bars \S+ to \S+$", first.out, re.M)
    expect(len(rows) == 5 and "fetches: 5" in first.out, f"first fetch: {first.out!r}")
    second = kestrel("data", "fetch", "--config", "configs/alt_cache.yaml")
    expect("fetches: 0" in second.out, "a repeated fetch refetched")
    # D10: data check reads the config's own cache, not a synthetic service.
    alt_check = kjson("data", "check", "--config", "configs/alt_cache.yaml")
    expect(alt_check["cache_dir"] == "alt/cache", f"cache_dir {alt_check['cache_dir']}")
    expect(len(alt_check["rows"]) == 5, f"alt cache rows: {len(alt_check['rows'])}")
    expect(all(r["status"] == "ok" for r in alt_check["rows"]), "alt cache not ok")
    default = kjson("data", "check", "--config", QUICKSTART)
    expect(default["cache_dir"] == "data/cache", "default config read another cache")
    expect(
        {r["symbol"] for r in default["rows"]} <= {f"SYN{i}/USDT" for i in range(1, 6)},
        "data check listed series that are not in data/cache",
    )
    nothing = SCRATCH / "empty-project"
    nothing.mkdir()
    shutil.copytree(project() / "configs", nothing / "configs")
    empty = kjson("data", "check", "--config", QUICKSTART, cwd=nothing)
    expect(empty["rows"] == [] and not (nothing / "data").exists(), "data check fetched")
    cross = kjson(
        "data", "check", "--config", "configs/alt_cache.yaml", "--against", "synthetic",
        "--from", "2024-01-01", "--to", "2024-06-30",
    )  # fmt: skip
    expect(len(cross["cross_check"]) == 5, "cross-check rows")
    expect(all(c["divergent"] == 0 and c["compared"] > 100 for c in cross["cross_check"]), "I10")
    # A corrupted cache file is a data error: exit 2.
    victim = sorted((project() / "alt" / "cache").rglob("*.parquet"))[0]
    victim.write_bytes(victim.read_bytes()[:-8] + b"corrupt!")
    bad = kestrel("data", "check", "--config", "configs/alt_cache.yaml", codes=(2,))
    expect(re.search(r"hash_mismatch|invalid|unreadable", bad.out), "corruption not reported")
    alt.unlink()
    return (
        "data fetch prints rows and fetches 5 then 0; data check reads the configured cache "
        "(D10) and never fetches; --against compares closes (I10); a corrupt file exits 2"
    )


def check_listings() -> str:
    from kestrel import wiring
    from kestrel.features import feature_table
    from kestrel.strategies import STRATEGIES

    feats = kjson("features", "list")
    expect(len(feats) == len(feature_table()), "features list is not the registry")
    human = kestrel("features", "list").out
    expect(all(r["family"] in human for r in feats), "features list human output")
    strats = kjson("strategies", "list")
    expect([r["name"] for r in strats] == sorted(STRATEGIES), f"strategies: {strats}")
    expect(all("available" in r for r in strats), "no available column")
    schema = kjson("strategies", "schema", "sma_cross")
    expect("fast" in schema.get("properties", {}), "schema lacks fast")
    kestrel("strategies", "schema", "nope", codes=(1,))
    # rich markup in descriptions is escaped ([ml] stays visible).
    original = wiring.strategies_rows
    wiring.strategies_rows = lambda: [  # type: ignore[assignment]
        {"name": "xs_rank", "description": "needs [ml]: test", "available": False, "extra": "ml"}
    ]
    try:
        out = invoke(["strategies", "list"], env={"COLUMNS": "200"}).output
    finally:
        wiring.strategies_rows = original  # type: ignore[assignment]
    expect("needs [ml]: test" in out and "no (needs [ml])" in out, f"markup eaten: {out!r}")
    return (
        f"features list ({len(feats)} families), strategies list ({len(strats)}, with "
        "availability, [ml] escaped), strategies schema"
    )


_RUNS: dict[str, dict[str, Any]] = {}


def backtest_json(strategy: str) -> dict[str, Any]:
    if strategy not in _RUNS:
        _RUNS[strategy] = kjson("backtest", "--config", QUICKSTART, "--strategy", strategy)
    return _RUNS[strategy]


def check_backtest_all() -> str:
    from kestrel.config import load_run_config
    from kestrel.validation.schema import check_validation_result

    cfg = load_run_config(project() / QUICKSTART)
    done = []
    for strategy in STRATEGIES:
        out = backtest_json(strategy)
        block = cfg.strategy.params_by_name[strategy]
        got = {k: out["params"][k] for k in block}
        expect(got == block, f"D04: {strategy} ran {got}, config block {block}")
        if strategy != "sma_cross":
            expect(out["params"].get("fast") is None, f"D04: {strategy} got sma_cross params")
        folder = project() / out["out_dir"]
        for name in ("report.html", "metrics.json", "run.json", "result.json",
                     "validation.json", "data_manifest.json"):  # fmt: skip
            expect((folder / name).is_file(), f"{strategy}: no {name}")
        val = json.loads((folder / "validation.json").read_text(encoding="utf-8"))
        expect(not check_validation_result(val) and val["quick"] is True, "B06 quick validation")
        expect(out["verdict"] in ("pass", "caution", "fail") and out["quick"] is True, "verdict")
        run_json = json.loads((folder / "run.json").read_text(encoding="utf-8"))
        expect(run_json.get("config_fingerprint") == out["config_fingerprint"], "run.json fp")
        expect(run_json.get("data_fingerprint") == out["data_fingerprint"], "run.json data fp")
        done.append(f"{strategy} {out['verdict']}")
    trials = kjson("trials")
    expect(all(trials["trials"].get(s, 0) >= 1 for s in STRATEGIES), f"ledger: {trials}")
    kinds = {r["kind"] for r in trials["runs"]}
    expect({"backtest", "validation"} <= kinds, f"ledger kinds {kinds}")
    return (
        "--strategy runs each strategy's own params_by_name block (D04); report.html, "
        f"metrics.json, run.json, result, quick validation (B06), ledger rows: {done}"
    )


def check_backtest_options() -> str:
    out = kjson(
        "backtest", "--config", QUICKSTART, "--no-validate", "--enforce-halts",
        "--from", "2023-01-01", "--to", "2024-12-31", "--show-config",
    )  # fmt: skip
    expect(out["verdict"] is None, "--no-validate still validated")
    folder = project() / out["out_dir"]
    expect(not (folder / "validation.json").exists(), "--no-validate wrote validation.json")
    metrics = json.loads((folder / "metrics.json").read_text(encoding="utf-8"))
    expect(metrics["config"]["risk"]["backtest_halts"] == "enforce", "--enforce-halts (02d)")
    expect(metrics["config"]["backtest"]["start"] == "2023-01-01", "--from ignored")
    human = kestrel("backtest", "--config", QUICKSTART, "--no-validate", "--show-config")
    expect("# resolved config" in human.out and "report:" in human.out, "human backtest")
    expect("not validated" in human.out, "provisional notice missing")
    return "--no-validate, --enforce-halts (in the printed config), --from/--to, --show-config"


def check_validate() -> str:
    from kestrel.validation.schema import check_validation_result

    full = kjson("validate", "--config", QUICKSTART, "--strategy", "boll_revert")
    expect(full["verdict"] == "fail" and full["quick"] is False, f"full verdict {full['verdict']}")
    expect(not check_validation_result(full["validation"]), "validation --json not schema 2")
    folder = project() / full["out_dir"]
    expect((folder / "validation.json").is_file() and (folder / "report.html").is_file(), "files")
    report = (folder / "report.html").read_text(encoding="utf-8")
    expect("fail" in report.lower(), "report not re-rendered with the verdict")
    expect(full["trials"].startswith("n_trials"), "trials text missing")
    quick = kjson(
        "validate", "--config", QUICKSTART, "--strategy", "sma_cross", "--quick", "--n-trials",
        "7",
    )  # fmt: skip
    expect(quick["quick"] is True, "--quick ignored")
    expect(quick["validation"]["trials"]["source"] == "cli", "--n-trials not used")
    expect(quick["validation"]["trials"]["n_trials"] == 7, "--n-trials value")
    human = kestrel("validate", "--config", QUICKSTART, "--strategy", "sma_cross", "--quick")
    expect("verdict:" in human.out and "n_trials" in human.out, "validate human output")
    return "full suite writes validation.json and re-renders; --quick; --n-trials (source cli)"


def check_sweep() -> str:
    from kestrel import wiring
    from kestrel.clock import RealClock

    before = wiring.ledger_at(project() / "state", RealClock()).trials_for("sma_cross")
    out = kjson(
        "sweep", "--config", QUICKSTART, "--param", "fast=5:15:5", "--param", "slow=30:40:10",
        "--jobs", "2",
    )  # fmt: skip
    expect(out["n_points"] == 6 and out["n_trials"] == 6 and out["jobs"] == 2, f"{out['jobs']}")
    csv_path = project() / out["csv"]
    lines = csv_path.read_text(encoding="utf-8").strip().splitlines()
    expect(len(lines) == 7 and lines[0].startswith("fast,slow,sharpe"), "sweep.csv shape")
    heat = (project() / out["heatmap"]).read_text(encoding="utf-8")
    expect("<table>" in heat and "Sharpe" in heat and "http" not in heat, "heatmap.html")
    after = wiring.ledger_at(project() / "state", RealClock()).trials_for("sma_cross")
    expect(after - before >= 5, f"sweep points not in the ledger ({before} -> {after})")
    human = kestrel("sweep", "--config", QUICKSTART, "--param", "fast=10", "--jobs", "1")
    expect("n_trials 1" in human.out, "grid size not printed as the trial count")
    bad = kestrel("sweep", "--config", QUICKSTART, "--param", "fast=5:1:1", codes=(1,))
    expect("lo <= hi" in bad.err, "bad range not refused")
    return f"6-point grid on 2 processes; CSV, heatmap; ledger {before} -> {after} trials"


def check_trials() -> str:
    for strategy in STRATEGIES:
        backtest_json(strategy)  # cached when backtest-all ran
    out = kjson("trials", "--strategy", "boll_revert")
    expect(list(out["trials"]) == ["boll_revert"], "trials --strategy filter")
    expect(all(r["strategy"] == "boll_revert" for r in out["runs"]), "runs filter")
    human = kestrel("trials").out
    expect("sma_cross" in human and "latest runs" in human, "trials human output")
    refused = kestrel("trials", "reset", "--strategy", "xs_rank", codes=(1,))
    expect("less strict" in refused.err, "reset without --yes does not warn")
    done = kjson("trials", "reset", "--strategy", "xs_rank", "--yes")
    expect(done["deleted"] >= 1, "reset deleted nothing")
    expect(kjson("trials")["trials"].get("xs_rank", 0) == 0, "xs_rank trials remain")
    return f"trials view and filter; reset needs --yes, warns, deleted {done['deleted']} rows"


def check_report() -> str:
    out = backtest_json("sma_cross")
    folder = project() / out["out_dir"]
    report = folder / "report.html"
    first = report.read_bytes()
    report.unlink()
    res = kjson("report", "--run-id", out["run_id"])
    expect(report.read_bytes() == first, "D09: report --run-id gave other bytes")
    expect(res["report"].endswith("report.html"), "report --json")
    kestrel("report", "--run-id", out["run_id"], "--reports-dir", "reports")
    miss = kestrel("report", "--run-id", "no-such-run", codes=(1,))
    expect("no run folder" in miss.err, "missing run not explained")
    kestrel("report", "--run-id", "../escape", codes=(1,))
    return "report --run-id re-renders byte-identical from disk (D09); a missing run exits 1"


def check_run_gate() -> str:
    from structlog.testing import capture_logs

    from kestrel import wiring
    from kestrel.errors import ConfigError
    from kestrel.validation.report import ValidationReport

    # No verdict at all (B07): refuse with exit 1, before any adapter or key is touched.
    none = kestrel("run", "--config", PAPER, codes=(1,), timeout=120)
    expect("no validation verdict" in none.err, f"no-verdict refusal: {none.err!r}")
    # A full fail verdict for the same config (check_validate ran boll_revert): refuse.
    full = [
        p for p in (project() / "reports").glob("boll_revert-*/validation.json")
        if not json.loads(p.read_text(encoding="utf-8"))["quick"]
    ]  # fmt: skip
    if not full:
        kjson("validate", "--config", QUICKSTART, "--strategy", "boll_revert")
    fail = kestrel("run", "--config", QUICKSTART, "--strategy", "boll_revert", codes=(1,),
                   timeout=120)  # fmt: skip
    expect("FAIL" in fail.err and "--i-understand-this-is-overfit" in fail.err, fail.err)
    # Only a quick verdict (the backtest's) exists for xs_rank: refused too.
    backtest_json("xs_rank")
    quick = kestrel("run", "--config", QUICKSTART, "--strategy", "xs_rank", codes=(1,),
                    timeout=120)  # fmt: skip
    expect("refusing to start" in quick.err, f"quick-only not refused: {quick.err!r}")
    with in_project() as root:
        cfg = wiring.resolve_config(root / QUICKSTART, strategy="boll_revert")
        with capture_logs() as logs:
            gate = wiring.run_gate(cfg, override=True)
        expect(gate.overridden and gate.verdict == "fail", "override not honoured")
        expect(
            any(e.get("event") == "overfit_override" and e.get("log_level") == "critical"
                for e in logs),
            "override not logged at CRITICAL",
        )  # fmt: skip
        # A full pass verdict for exactly this config opens the gate; another config does not.
        reports = SCRATCH / "gate-reports"
        passing = cfg.model_copy(update={"reports_dir": reports})
        src = sorted(root.glob("reports/boll_revert-*/validation.json"))[-1]
        doc = json.loads(src.read_text(encoding="utf-8"))
        doc.update(verdict="pass", quick=False, reasons=[],
                   config_fingerprint=passing.fingerprint())  # fmt: skip
        ValidationReport.from_dict(doc).save(reports / "fabricated" / "validation.json")
        ok = wiring.run_gate(passing, override=False)
        expect(ok.verdict == "pass" and not ok.overridden, "a pass verdict did not open the gate")
        other = passing.model_copy(update={"display_tz": "UTC"})
        try:
            wiring.run_gate(other, override=False)
        except ConfigError:
            pass
        else:
            raise CheckError("a pass for another config fingerprint opened the gate")
    return (
        "run refuses with exit 1 without a verdict and with a fail verdict (and with only a "
        "quick one); override logged CRITICAL; only a pass for the exact fingerprint opens it"
    )


def check_rehearse_dod() -> str:
    """The definition-of-done commands, run in parallel from the init folder."""
    procs = {}
    for strategy in STRATEGIES:
        procs[strategy] = subprocess.Popen(
            [sys.executable, "-m", "kestrel.cli", "run", "--rehearse", "7d", "--config", PAPER,
             "--strategy", strategy],
            cwd=project(),
            env=_env(),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
        )  # fmt: skip
    lines = []
    models = project() / "artifacts" / "models"
    before = sorted(p.name for p in models.iterdir()) if models.is_dir() else []
    for strategy, proc in procs.items():
        out, err = proc.communicate(timeout=1200)
        tail = " | ".join(err.strip().splitlines()[-2:])
        expect(proc.returncode == 0, f"{strategy}: rehearsal exited {proc.returncode}: {tail}")
        first = out.strip().splitlines()[0]
        expect("broker, runner and store match" in first, f"{strategy}: {first}")
        expect(" 168 cycles (ok 168)" in first, f"{strategy}: not 168 clean cycles: {first}")
        expect("verdict: none" in out, f"{strategy}: verdict status not printed")
        HUMAN_OUTPUTS.append((f"run --rehearse 7d --strategy {strategy}", out))
        lines.append(first.split(":")[0] + ": " + first.split("final equity")[1].split(";")[0])
    after = sorted(p.name for p in models.iterdir()) if models.is_dir() else []
    expect(after == before, f"a rehearsal wrote model files into the project: {after}")
    return "exit 0, 168 ok cycles, broker = runner = store: " + "; ".join(lines)


def check_rehearse_keep() -> str:
    keep = project() / "rehearsal"
    out = kjson("run", "--rehearse", "2d", "--config", QUICKSTART, "--keep-state", "rehearsal",
                "--start", "2025-03-03")  # fmt: skip
    expect(out["ok"] and out["positions_match"] and out["orders_match"], f"rehearsal: {out}")
    expect(out["start"].startswith("2025-03-03"), f"--start ignored: {out['start']}")
    expect((keep / "state" / "kestrel.db").is_file(), "--keep-state kept nothing")
    shown = kjson("state", "show", "--state-dir", "rehearsal/state")
    expect(shown["status"]["run_id"] == out["run_id"], "kept state is another run")
    kestrel("run", "--config", QUICKSTART, "--keep-state", "x", codes=(1,), timeout=120)
    kestrel("run", "--rehearse", "seven", "--config", QUICKSTART, codes=(1,), timeout=120)
    return f"--rehearse 2d --json --start --keep-state: {out['cycles']} cycles, state kept"


def check_state_commands() -> str:
    empty = SCRATCH / "no-state"
    empty.mkdir()
    for args in (["state", "show"], ["state", "export", "b.db"], ["halt", "--reason", "x"],
                 ["resume", "--reason", "x"]):  # fmt: skip
        res = kestrel(*args, cwd=empty, codes=(1,))
        expect("no kestrel state database" in res.err, f"{args}: {res.err!r}")
    created = sorted(p.name for p in empty.iterdir())
    expect(created in ([], ["logs"]), f"D06: a refused command created {created}")
    state = ["--state-dir", "rehearsal/state"]
    if not (project() / "rehearsal" / "state" / "kestrel.db").is_file():
        check_rehearse_keep()
    first = kjson("halt", "--reason", "Manual Stop", *state)
    expect(first["set"] and first["halt"]["halted"], "halt not set")
    again = kjson("halt", "--reason", "other", *state)
    expect(not again["set"], "a second halt replaced the first")
    wrong = kestrel("resume", "--reason", "wrong", *state, codes=(1,))
    expect("does not match" in wrong.err, "wrong reason accepted")
    expect(kjson("state", "show", *state)["status"]["halt"]["halted"], "halt lost")
    ok = kjson("resume", "--reason", "manual  stop", *state)
    expect(ok["resumed"] and not ok["halt"]["halted"], "resume with the reason failed")
    not_halted = kjson("resume", "--reason", "x", *state)
    expect(not not_halted["was_halted"], "resume when not halted")
    human = kestrel("state", "show", *state).out
    expect("positions" in human and "equity" in human, "state show human output")
    backup = kjson("state", "export", "backup/state.db", *state)
    expect((project() / backup["exported"]).is_file(), "export wrote nothing")
    again_export = kestrel("state", "export", "backup/state.db", *state, codes=(1,))
    expect("--overwrite" in again_export.err, "existing backup not protected")
    kestrel("state", "export", "backup/state.db", "--overwrite", *state)
    return (
        "D06: state show/export, halt and resume on a missing db exit 1 and create nothing; "
        "halt, second halt kept, resume needs the reason typed back, export with --overwrite"
    )


def check_ai_commands() -> str:
    from kestrel import wiring
    from kestrel.clock import RealClock
    from kestrel.config import Secrets
    from kestrel.integrations import NARRATIVE_SECTION_ID
    from kestrel.integrations import llm as llm_mod
    from kestrel.integrations.base import LLMResponse

    ai_cfg = project() / "configs" / "ai.yaml"
    ai_cfg.write_text(
        (project() / QUICKSTART).read_text(encoding="utf-8")
        + "integrations:\n  llm: { enabled: true, provider: anthropic }\n",
        encoding="utf-8",
    )
    key = {"ANTHROPIC_API_KEY": "placeholder-not-a-key"}  # pragma: allowlist secret
    absent = kestrel("explain", "--run-id", "x", "--config", "configs/ai.yaml", codes=(2,))
    expect("No such command" in absent.err, "explain registered without a key")
    helped = kestrel("explain", "--help", "--config", "configs/ai.yaml", env=key)
    expect("--run-id" in helped.out, "explain not registered with a key and enabled config")
    described = kestrel("strategies", "describe", "--help", "--config", "configs/ai.yaml", env=key)
    expect("Usage" in described.out, "strategies describe not registered")
    kestrel("strategies", "describe", "--help", "--config", QUICKSTART, env=key, codes=(2,))

    class FakeClient:
        provider = "anthropic"
        model = "fake-model"

        def output_ceiling(self, max_tokens: int) -> int:
            return max_tokens

        def complete(self, system: str, prompt: str, *, max_tokens: int) -> LLMResponse:
            return LLMResponse(FAKE_TEXT, 120, 30, "anthropic", "fake-model", "end_turn")

    original = llm_mod.build_client
    llm_mod.build_client = lambda *a, **k: FakeClient()  # type: ignore[assignment,return-value]
    try:
        with in_project() as root:
            cfg = wiring.resolve_config(root / "configs" / "ai.yaml")
            secrets = Secrets(_env_file=None, ANTHROPIC_API_KEY="placeholder-not-a-key")  # type: ignore[call-arg]
            run_id = backtest_json("sma_cross")["run_id"]
            text = wiring.explain(cfg, secrets, RealClock(), run_id=run_id)
            expect(text["source"] == "ai" and "verdict" in text["text"], f"explain: {text}")
            desc = wiring.describe(cfg, secrets, RealClock(), name="boll_revert")
            expect(desc["source"] == "ai", f"describe: {desc}")
            out = wiring.backtest(cfg, secrets, RealClock(), validate=False)
            html = out.report.read_text(encoding="utf-8")
            expect(out.narrative and FAKE_TEXT in html, "no narrative in the report")
            # 03c renders the section as id="narrative"; 03e's constant says "ai-narrative"
            # (request in docs/handoff/04a.md). Either id proves the section is there.
            expect('id="narrative"' in html or NARRATIVE_SECTION_ID in html, "no section id")
    finally:
        llm_mod.build_client = original  # type: ignore[assignment]
        ai_cfg.unlink()
    with in_project() as root:
        cfg = wiring.resolve_config(root / QUICKSTART)
        plain = wiring.explain(cfg, Secrets(_env_file=None), RealClock(), run_id=run_id)  # type: ignore[call-arg]
        expect(plain["source"] == "plain" and plain["text"], "explain fallback")
    return (
        "explain and strategies describe absent without a key, registered with one and "
        "llm.enabled; fake provider: explain, describe and the report narrative; plain fallback"
    )


FAKE_TEXT = "The backtest returned the figures shown; the verdict lists its reasons."


def check_mock_feed() -> str:
    from kestrel import wiring
    from kestrel.clock import SimClock
    from kestrel.config import Secrets
    from kestrel.execution.mock_adapter import BarPriceFeed
    from kestrel.live.state import StateStore
    from kestrel.notify.base import NullNotifier

    with in_project() as root:
        cfg = wiring.resolve_config(root / QUICKSTART)
        expect(cfg.adapter.kind == "mock", "quickstart is not a mock config")
        clock = SimClock(datetime(2025, 6, 2, 0, 0, 10, tzinfo=UTC))
        secrets = Secrets(_env_file=None)  # type: ignore[call-arg]
        data = wiring.build_data_service(cfg, secrets, clock, purpose="live")
        calls = {"n": 0}
        real = data.get_bars

        def counting(*args: Any, **kwargs: Any) -> Any:
            calls["n"] += 1
            return real(*args, **kwargs)

        data.get_bars = counting  # type: ignore[method-assign]
        store = StateStore(":memory:")
        runner = wiring.build_runner(cfg, secrets, clock, data=data, store=store,
                                     notifier=NullNotifier())  # fmt: skip
        loaded = calls["n"]
        adapter = runner.adapter
        expect(isinstance(getattr(adapter, "price_feed", None), BarPriceFeed), "not BarPriceFeed")
        for _ in range(20):
            for symbol in runner.symbols:
                adapter.get_quote(symbol)
        expect(calls["n"] == loaded, f"D25: quotes refetched bars ({calls['n'] - loaded} calls)")
        n = runner.run_until(clock.now() + timedelta(days=3))
        statuses = dict(runner.statuses)
        store.close()
    expect(loaded == len(runner.symbols), f"frames loaded {loaded} times for 5 symbols")
    expect(n >= 3 and set(statuses) <= {"ok", "stale_skipped"}, f"cycles {n}: {statuses}")
    return (
        f"mock paper run: frames loaded once ({loaded} series), 100 quotes made no fetch (D25); "
        f"{n} SimClock cycles {statuses}"
    )


def check_exit_codes() -> str:
    from kestrel import wiring
    from kestrel.errors import AdapterError, ConfigError, DataError, RiskBreach

    original = wiring.state_show
    seen = {}
    try:
        for exc, code in ((ConfigError("c"), 1), (DataError("d"), 2), (AdapterError("a"), 3),
                          (RiskBreach("r"), 4), (RuntimeError("boom"), 1)):  # fmt: skip

            def raiser(*_a: Any, _e: BaseException = exc, **_k: Any) -> Any:
                raise _e

            wiring.state_show = raiser  # type: ignore[assignment]
            res = invoke(["state", "show"])
            expect(res.exit_code == code, f"{type(exc).__name__}: exit {res.exit_code}")
            expect("Traceback" not in res.output, "a traceback without --debug")
            expect(res.output.strip().count("\n") == 0, f"not one line: {res.output!r}")
            js = invoke(["state", "show", "--json"])
            doc = json.loads(js.stdout)
            expect(doc["exit_code"] == code and doc["ok"] is False, "--json error document")
            dbg = invoke(["--debug", "state", "show"])
            expect("Traceback" in dbg.output, "--debug shows no traceback")
            seen[type(exc).__name__] = code
    finally:
        wiring.state_show = original  # type: ignore[assignment]
    return f"one line, no traceback, --json error doc, --debug traceback: {seen}"


SAMPLE_COMMANDS: tuple[tuple[str, ...], ...] = (
    ("doctor", "--offline"),
    ("features", "list"),
    ("strategies", "list"),
    ("config", "show", "--config", QUICKSTART),
    ("config", "validate"),
    ("trials",),
    ("data", "check", "--config", QUICKSTART),
    ("backtest", "--config", QUICKSTART, "--no-validate"),
)
"""Run in both modes when ``--only`` skipped the checks that collect outputs."""


def _ensure_outputs() -> None:
    if len(JSON_OUTPUTS) >= 15 and len(HUMAN_OUTPUTS) >= 15:
        return
    for args in SAMPLE_COMMANDS:
        kestrel(*args)
        kestrel(*args, "--json")


def check_json_discipline() -> str:
    _ensure_outputs()
    expect(len(JSON_OUTPUTS) >= 8, f"only {len(JSON_OUTPUTS)} --json outputs collected")
    for label, out in JSON_OUTPUTS:
        try:
            json.loads(out)
        except ValueError as exc:
            raise CheckError(f"D26: `{label}` stdout is not one JSON document") from exc
        expect(out.isascii(), f"`{label}` JSON is not ASCII")
    # Logs exist but never reach stdout: a fresh fetch logs to stderr only.
    folder = SCRATCH / "json-logs"
    folder.mkdir()
    shutil.copytree(project() / "configs", folder / "configs")
    res = kestrel("backtest", "--config", QUICKSTART, "--no-validate", "--json", cwd=folder)
    json.loads(res.out)
    expect('"fetch"' in res.err, "no log lines on stderr")
    expect(list((folder / "logs").glob("kestrel-*.jsonl")), "no daily log file")
    return f"{len(JSON_OUTPUTS)} --json outputs are each one ASCII JSON doc; logs on stderr (D26)"


def _colours(text: str) -> set[str]:
    """SGR colour parameters (30-38, 40-48, 90-97, 100-107) in ``text``; bold or italic is
    not colour, so NO_COLOR keeps them (no-color.org)."""
    found: set[str] = set()
    for params in re.findall(r"\x1b\[([0-9;]*)m", text):
        for p in params.split(";"):
            if p.isdigit() and (30 <= int(p) <= 38 or 40 <= int(p) <= 48 or 90 <= int(p) <= 107):
                found.add(p)
    return found


def check_plain_output() -> str:
    _ensure_outputs()
    expect(len(HUMAN_OUTPUTS) >= 8, f"only {len(HUMAN_OUTPUTS)} human outputs collected")
    for label, out in HUMAN_OUTPUTS:
        expect("\x1b[" not in out, f"`{label}` has escape codes when not a terminal")
        expect(
            out.isascii(), f"`{label}` prints non-ASCII: {sorted({c for c in out if ord(c) > 127})}"
        )
    args = ("validate", "--config", QUICKSTART, "--strategy", "boll_revert", "--quick")
    coloured = kestrel(*args, env={"FORCE_COLOR": "1", "NO_COLOR": ""})
    plain = kestrel(*args, env={"FORCE_COLOR": "1", "NO_COLOR": "1"})
    expect(_colours(coloured.out), "FORCE_COLOR gave no colour (the NO_COLOR test is void)")
    expect(not _colours(plain.out), f"NO_COLOR still prints colour codes {_colours(plain.out)}")
    return (
        f"{len(HUMAN_OUTPUTS)} default outputs are ASCII (any console code page) with no escape "
        "codes off a terminal; NO_COLOR removes colour even when forced"
    )


def check_smoke_04a() -> str:
    proc = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "smoke.py"), "--only", "backtest-all-strategies",
         "--only", "rehearse-cli-3d"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=1200,
        check=False,
    )  # fmt: skip
    lines = [ln for ln in proc.stdout.splitlines() if ln.startswith(("PASS", "FAIL"))]
    expect(len(lines) == 2 and all(ln.startswith("PASS") for ln in lines), " | ".join(lines))
    return "smoke steps backtest-all-strategies and rehearse-cli-3d pass (flipped by request)"


def check_handoff() -> str:
    text = (ROOT / "docs" / "handoff" / "04a.md").read_text(encoding="utf-8")
    for needle in ("D04", "D10", "D25", "D26", "D06", "D09", "Requests for other owners",
                   "Decisions", "scripts/smoke.py", "scripts/checks/01.py"):  # fmt: skip
        expect(needle in text, f"handoff note lacks {needle}")
    return "docs/handoff/04a.md names every defect, the requests and the decisions"


# --------------------------------------------------------------------------- runner

CHECKS: tuple[tuple[str, Callable[[], str], bool], ...] = (
    ("ruff-check", check_ruff, True),
    ("ruff-format", check_format, True),
    ("mypy", check_mypy, True),
    ("lint-imports", check_lint_imports, True),
    ("cli-thin", check_cli_thin, False),
    ("wiring-builders", check_wiring_builders, False),
    ("help", check_help, False),
    ("startup", check_startup, False),
    ("templates", check_templates, False),
    ("init", check_init, False),
    ("doctor", check_doctor, False),
    ("doctor-probes", check_doctor_probes, False),
    ("config", check_config, False),
    ("data", check_data, False),
    ("listings", check_listings, False),
    ("backtest-all", check_backtest_all, False),
    ("backtest-options", check_backtest_options, False),
    ("validate", check_validate, False),
    ("sweep", check_sweep, False),
    ("trials", check_trials, False),
    ("report", check_report, False),
    ("run-gate", check_run_gate, False),
    ("rehearse-dod", check_rehearse_dod, False),
    ("rehearse-keep", check_rehearse_keep, False),
    ("state-commands", check_state_commands, False),
    ("ai-commands", check_ai_commands, False),
    ("mock-feed", check_mock_feed, False),
    ("exit-codes", check_exit_codes, False),
    ("json-discipline", check_json_discipline, False),
    ("plain-output", check_plain_output, False),
    ("smoke-04a", check_smoke_04a, True),
    ("handoff", check_handoff, False),
)


def main(argv: list[str] | None = None) -> int:
    global SCRATCH
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--fast", action="store_true", help="skip static checks and smoke steps")
    parser.add_argument("--only", default="", help="comma-separated check names")
    parser.add_argument("--verbose", action="store_true", help="print tracebacks")
    args = parser.parse_args(argv)
    only = {n.strip() for n in args.only.split(",") if n.strip()}
    unknown = only - {name for name, _, _ in CHECKS}
    if unknown:
        parser.error(f"unknown checks: {sorted(unknown)}")
    quiet_logging()
    failed = 0
    started_all = time.perf_counter()
    with tempfile.TemporaryDirectory(prefix="kestrel-check04a-", ignore_cleanup_errors=True) as tmp:
        SCRATCH = Path(tmp)
        for name, fn, slow in CHECKS:
            if (only and name not in only) or (args.fast and slow and not only):
                continue
            started = time.perf_counter()
            try:
                detail = fn()
                print(f"PASS  {name}: {detail} [{time.perf_counter() - started:.1f}s]", flush=True)
            except Exception as exc:  # noqa: BLE001 - every failure is reported, not raised
                failed += 1
                print(f"FAIL  {name}: {type(exc).__name__}: {exc}", flush=True)
                if args.verbose:
                    traceback.print_exc()
    total = time.perf_counter() - started_all
    print(f"checks/04a: {'ok' if not failed else f'{failed} FAILED'} in {total:.1f}s")
    return 1 if failed else 0


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    sys.exit(main())
