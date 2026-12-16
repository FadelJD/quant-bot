"""Re-run every "Done when" check of plan 01 (foundation and contract freeze).

Standard library plus kestrel (and its dependencies) only. No network: every ``uv`` call runs
with ``--offline`` against the local cache that ``uv sync`` filled. One line per check; exit 1 if
any check fails. Run from the repo root:

    uv run python scripts/checks/01.py            # everything (about 1 to 2 minutes)
    uv run python scripts/checks/01.py --fast     # skip the slow environment and wheel checks

Not checkable here, recorded in docs/handoff/01.md: CI green on both OSes on the PR (only GitHub
can run Windows), and that ``develop`` is pushed (the orchestrator merges).
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import tomllib
import traceback
from collections.abc import Callable
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
SCRATCH: Path


class CheckError(Exception):
    """A check failed; the message is the one-line reason."""


def run(cmd: list[str], *, env: dict[str, str] | None = None, cwd: Path = ROOT) -> str:
    """Run a command; raise CheckError with the output tail on a non-zero exit."""
    full_env = {**os.environ, "NO_COLOR": "1", "PYTHONIOENCODING": "utf-8", **(env or {})}
    full_env.pop("VIRTUAL_ENV", None)
    proc = subprocess.run(
        cmd,
        cwd=cwd,
        env=full_env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=900,
        check=False,
    )
    if proc.returncode != 0:
        tail = " | ".join((proc.stdout + proc.stderr).strip().splitlines()[-4:])
        raise CheckError(f"`{' '.join(cmd[:4])}` exited {proc.returncode}: {tail}")
    return proc.stdout


def uv() -> str:
    path = shutil.which("uv")
    if path is None:
        raise CheckError("uv not on PATH")
    return path


# --------------------------------------------------------------------------- checks


def check_pins() -> str:
    if (ROOT / ".python-version").read_text().strip() != "3.12":
        raise CheckError(".python-version is not 3.12")
    tracked = run(["git", "ls-files", "uv.lock", ".secrets.baseline", ".python-version"]).split()
    for name in ("uv.lock", ".secrets.baseline", ".python-version"):
        if name not in tracked:
            raise CheckError(f"{name} is not committed (D15, D27)")
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    deps = " ".join(project["project"]["dependencies"])
    dev = " ".join(project["dependency-groups"]["dev"])
    for needle, where, label in (
        ("psutil", deps, "runtime"),
        ("pytest-randomly", dev, "dev"),
        ("types-psutil", dev, "dev"),
    ):
        if needle not in where:
            raise CheckError(f"{needle} missing from the {label} dependencies (B11)")
    if "mutmut" in deps + dev:
        raise CheckError("mutmut must not be a dependency (B11)")
    return ".python-version 3.12; uv.lock, .secrets.baseline committed; B11 deps present"


def check_lock() -> str:
    run([uv(), "lock", "--check", "--offline"])
    return "uv.lock matches pyproject.toml"


def _sync_env(name: str, python: str, *args: str) -> dict[str, str]:
    env = {"UV_PROJECT_ENVIRONMENT": str(SCRATCH / name), "UV_PYTHON": python}
    run([uv(), "sync", "--frozen", "--offline", *args], env=env)
    return env


def check_sync_311() -> str:
    env = _sync_env("venv311", "3.11", "--all-extras")
    out = run([uv(), "run", "--no-sync", "python", "-c", _IMPORT_ALL], env=env)
    return f"uv sync --all-extras --frozen on 3.11: {out.strip().splitlines()[-1]}"


def check_sync_312() -> str:
    env = _sync_env("venv312", "3.12", "--all-extras")
    out = run([uv(), "run", "--no-sync", "python", "-c", _IMPORT_ALL], env=env)
    return f"uv sync --all-extras --frozen on 3.12: {out.strip().splitlines()[-1]}"


_IMPORT_ALL = (
    "import importlib, importlib.util, pkgutil, sys, kestrel, kestrel.cli; "
    "mods = [m.name for m in pkgutil.walk_packages(kestrel.__path__, 'kestrel.')]; "
    "[importlib.import_module(m) for m in mods]; "
    "print(len(mods), 'modules import on', sys.version.split()[0], "
    "'| lightgbm:', importlib.util.find_spec('lightgbm') is not None)"
)


def check_core_without_ml() -> str:
    env = _sync_env("venvcore", "3.12", "--no-dev")
    out = run([uv(), "run", "--no-sync", "python", "-c", _IMPORT_ALL], env=env).strip()
    if not out.endswith("lightgbm: False"):
        raise CheckError(f"core environment unexpectedly has lightgbm: {out}")
    return f"core install without [ml]: {out.splitlines()[-1]}"


def check_ruff() -> str:
    run([uv(), "run", "ruff", "check", "."])
    return "ruff check . clean"


def check_format() -> str:
    run([uv(), "run", "ruff", "format", "--check", "."])
    return "ruff format --check . clean"


def check_mypy() -> str:
    run([uv(), "run", "mypy", "--strict"])
    run([uv(), "run", "mypy", "--strict", "--platform", "win32"])
    return "mypy --strict clean (linux and win32)"


def check_lint_imports() -> str:
    out = run([uv(), "run", "lint-imports"])
    if "0 broken" not in out:
        raise CheckError("import-linter reports broken contracts")
    return "lint-imports: contracts kept"


def check_smoke() -> str:
    out = run([sys.executable, str(ROOT / "scripts" / "smoke.py")])
    if "smoke: ok" not in out:
        raise CheckError("smoke gate did not report ok")
    return out.strip().splitlines()[-1]


def check_rehearsal() -> str:
    out = run([sys.executable, str(ROOT / "scripts" / "rehearse_check.py")])
    lines = [ln for ln in out.splitlines() if ln.startswith("rehearse ")]
    if len(lines) != 4 or "rehearse_check: ok" not in out:
        raise CheckError("expected 4 clean rehearsals (2 strategies x 1d, 1h)")
    return "7-day paper rehearsal clean for sma_cross and boll_revert on 1d and 1h"


def check_wheel() -> str:
    sys.path.insert(0, str(ROOT / "scripts"))
    try:
        import smoke
    finally:
        sys.path.pop(0)
    work = SCRATCH / "wheel"
    work.mkdir()
    try:
        detail = smoke.step_wheel(smoke.Context(work))
    except smoke.StepError as exc:
        raise CheckError(str(exc)) from exc
    project = work / "wheel-project"
    for rel in (".env", "configs/quickstart_synthetic.yaml", "configs/universes/synthetic_5.yaml"):
        if not (project / rel).is_file():
            raise CheckError(f"kestrel init from the wheel did not write {rel} (D08)")
    return f"{detail}; configs/ and .env written (D08)"


def check_secrets() -> str:
    files = run(["git", "ls-files", "-z"]).split("\0")
    files = [f for f in files if f]
    hook = [uv(), "run", "detect-secrets-hook", "--baseline", ".secrets.baseline"]
    run([*hook, *files])
    planted_dir = SCRATCH / "planted"
    planted_dir.mkdir()
    fake = "sk-" + "Zq3" * 16  # 51 characters, obviously fake
    planted = planted_dir / "planted_fake_key.py"
    planted.write_text(f'OPENAI_API_KEY = "{fake}"\n', encoding="utf-8")
    try:
        run([*hook, str(planted)])
    except CheckError:
        return f"secrets scan clean on {len(files)} files and fails on a planted fake sk- key"
    raise CheckError("detect-secrets-hook did not flag a planted fake sk- key")


def check_docs() -> str:
    for rel in ("docs/CONTRACTS.md", "docs/SPEC.md", "docs/handoff/01.md"):
        if not (ROOT / rel).is_file():
            raise CheckError(f"{rel} missing")
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    if "docs/SPEC.md" not in readme:
        raise CheckError("README does not point at docs/SPEC.md (D16)")
    missing = sorted(
        {p for p in re.findall(r"docs/[\w./-]+\.md", readme) if not (ROOT / p).is_file()}
    )
    if missing:
        raise CheckError(f"README points at missing files: {missing} (D16)")
    handoff = (ROOT / "docs/handoff/01.md").read_text(encoding="utf-8")
    for heading in (
        "Summary line",
        "Done:",
        "Not done and why:",
        "Defects closed",
        "Contract changes",
        "Dependency requests",
        "Owner decisions",
        "Smoke gate",
    ):
        if heading not in handoff:
            raise CheckError(f"docs/handoff/01.md lacks '{heading}'")
    return "CONTRACTS, SPEC and handoff present; README spec pointer resolves (D16)"


CONTRACT_NAMES = (
    "MarketMeta",
    "OrderIntent",
    "market_meta.json",
    "MarketMetaFile",
    "RunConfig",
    "fingerprint",
    "with_strategy",
    "template_dir",
    "install_templates",
    "Secrets.load",
    "Clock",
    "SimClock",
    "Strategy",
    "BarContext",
    "Fill",
    "BacktestResult",
    "MarketAdapter",
    "Quote",
    "Position",
    "Balance",
    "OrderRequest",
    "Order",
    "Notifier",
    "Alert",
    "BarSource",
    "StateReader",
    "UsageStore",
    "RunLedger",
    "ValidationResult",
    "check_validation_result",
    "raise_if_region_blocked",
    "RegionBlockedError",
    "render_live_report",
    "latest_verdict",
    "purged_kfold",
    "rehearse",
    "Developer loop",
    "Staged gates",
)


def _models() -> list[Any]:
    from pydantic import BaseModel

    import kestrel.config as c

    seen: list[Any] = []

    def walk(model: type[BaseModel]) -> None:
        if model in seen:
            return
        seen.append(model)
        for field in model.model_fields.values():
            for arg in _flatten(field.annotation):
                if isinstance(arg, type) and issubclass(arg, BaseModel):
                    walk(arg)

    walk(c.RunConfig)
    return seen


def _flatten(annotation: Any) -> list[Any]:
    from typing import get_args

    out = [annotation]
    for arg in get_args(annotation):
        out.extend(_flatten(arg))
    return out


def check_contracts_doc() -> str:
    text = (ROOT / "docs/CONTRACTS.md").read_text(encoding="utf-8")
    missing = [n for n in CONTRACT_NAMES if n not in text]
    n_fields = 0
    for model in _models():
        section = f"`{model.__name__}`"
        if section not in text:
            missing.append(section)
            continue
        for name in model.model_fields:
            n_fields += 1
            if f"| `{name}` |" not in text:
                missing.append(f"{model.__name__}.{name}")
    if missing:
        raise CheckError("docs/CONTRACTS.md is missing: " + ", ".join(missing[:12]))
    # The names that already exist in code must resolve.
    from kestrel.data.fetchers import BarSource  # noqa: F401
    from kestrel.errors import RegionBlockedError, raise_if_region_blocked  # noqa: F401
    from kestrel.execution.protocol import MarketAdapter  # noqa: F401
    from kestrel.integrations.llm import UsageStore  # noqa: F401
    from kestrel.ledger import RunLedger  # noqa: F401
    from kestrel.live.state import StateStore
    from kestrel.notify.base import Alert, Notifier  # noqa: F401
    from kestrel.notify.telegram import StateReader
    from kestrel.validation.purged_cv import purged_kfold  # noqa: F401
    from kestrel.validation.schema import ValidationResult  # noqa: F401

    for proto, impl in ((StateReader, StateStore),):
        absent = [m for m in vars(proto) if not m.startswith("_") and not hasattr(impl, m)]
        if absent:
            raise CheckError(f"StateStore does not implement StateReader.{absent}")
    return f"{len(CONTRACT_NAMES)} contracts and all {n_fields} config fields documented"


def check_config() -> str:
    from kestrel.config import Secrets, StrategyConfig, load_run_config, template_dir

    cfg = load_run_config(template_dir() / "quickstart_synthetic.yaml")
    bare = StrategyConfig(name="sma_cross")
    expect = {
        "risk.rebalance_band": (cfg.risk.rebalance_band, 0.02),
        "risk.backtest_halts": (cfg.risk.backtest_halts, "record"),
        "backtest.participation_basis": (cfg.backtest.participation_basis, "prev_bar"),
        "data.cross_check_source": (cfg.data.cross_check_source, None),
        "live.heartbeat_path": (cfg.live.heartbeat_path, None),
        "live.dead_man_bars": (cfg.live.dead_man_bars, 3),
        "validation.cost_stress_multiplier": (cfg.validation.cost_stress_multiplier, 2.0),
        "validation.quick": (cfg.validation.quick, False),
        "integrations.llm.price_table": (cfg.integrations.llm.price_table, {}),
        "strategy.params_by_name (model default)": (bare.params_by_name, {}),
    }
    wrong = [f"{k}={got!r} (want {want!r})" for k, (got, want) in expect.items() if got != want]
    if wrong:
        raise CheckError("config defaults: " + "; ".join(wrong))
    fp = cfg.fingerprint()
    if (
        not re.fullmatch(r"[0-9a-f]{64}", fp)
        or fp != load_run_config(template_dir() / "quickstart_synthetic.yaml").fingerprint()
    ):
        raise CheckError("fingerprint is not a stable SHA-256 hex digest")
    changed = cfg.model_copy(deep=True)
    eleven = {**cfg.strategy.params, "fast": 11}
    changed.strategy = StrategyConfig(
        name="sma_cross",
        params=eleven,
        params_by_name={**cfg.strategy.params_by_name, "sma_cross": eleven},
    )
    if changed.fingerprint() == fp:
        raise CheckError("fingerprint ignores a parameter change")
    other = cfg.with_strategy("boll_revert")
    if other.strategy.params != cfg.strategy.params_by_name["boll_revert"]:
        raise CheckError(f"with_strategy did not pick boll_revert's block: {other.strategy.params}")
    lone = cfg.model_copy(deep=True)
    lone.strategy = StrategyConfig(name="sma_cross", params=dict(cfg.strategy.params))
    if lone.with_strategy("boll_revert").strategy.params:
        raise CheckError("with_strategy leaked sma_cross params into boll_revert")
    # Secrets: no implicit .env; explicit load reads it.
    tmp = SCRATCH / "secrets"
    tmp.mkdir()
    dotenv = "KESTREL_TELEGRAM_CHAT_ID=from-dotenv\n"  # pragma: allowlist secret (not a secret)
    (tmp / ".env").write_text(dotenv, encoding="utf-8")
    cwd = Path.cwd()
    saved = os.environ.pop("KESTREL_TELEGRAM_CHAT_ID", None)
    try:
        os.chdir(tmp)
        if Secrets().kestrel_telegram_chat_id is not None:
            raise CheckError("Secrets() read .env implicitly")
        if Secrets.load().kestrel_telegram_chat_id != "from-dotenv":
            raise CheckError("Secrets.load() did not read .env")
        if Secrets.load(None).kestrel_telegram_chat_id is not None:
            raise CheckError("Secrets.load(None) read .env")
    finally:
        os.chdir(cwd)
        if saved is not None:
            os.environ["KESTREL_TELEGRAM_CHAT_ID"] = saved
    return "new config fields and defaults present; fingerprint stable; Secrets env file injectable"


def check_region_helper() -> str:
    from kestrel.errors import AdapterError, RegionBlockedError, raise_if_region_blocked

    class FakeProviderError(Exception):
        def __init__(self, msg: str, status: int | None = None) -> None:
            super().__init__(msg)
            self.status_code = status

    cases = [
        (FakeProviderError("Service unavailable from a restricted location", None), True),
        (FakeProviderError("GET https://api.binance.com 451", None), True),
        (FakeProviderError("whatever", 451), True),
        (FakeProviderError("Forbidden: not available in your region", 403), True),
        (FakeProviderError("Forbidden: bad signature", 403), False),
        (FakeProviderError("timeout", None), False),
        (FakeProviderError("server error 500", 500), False),
    ]
    for exc, blocked in cases:
        try:
            raise_if_region_blocked(exc, "binance")
        except RegionBlockedError as err:
            if not blocked or not isinstance(err, AdapterError) or err.__cause__ is not exc:
                raise CheckError(f"wrongly blocked or not chained: {exc}") from err
            continue
        if blocked:
            raise CheckError(f"not recognised as a region block: {exc}")
    return f"raise_if_region_blocked: {len(cases)} cases behave"


def check_templates() -> str:
    from kestrel.config import install_templates, template_dir

    tdir = template_dir()
    if "_templates" not in tdir.parts:
        raise CheckError(f"template_dir() is {tdir}")
    sys.path.insert(0, str(ROOT / "scripts"))
    try:
        import sync_templates
    finally:
        sys.path.pop(0)
    problems = sync_templates.check()
    if problems:
        raise CheckError("; ".join(problems))
    project = SCRATCH / "init"
    project.mkdir()
    first = install_templates(project)
    (project / ".env").write_text("KESTREL_DISPLAY_TZ=UTC\n", encoding="utf-8")
    second = install_templates(project, overwrite=True)
    if (project / ".env").read_text(encoding="utf-8") != "KESTREL_DISPLAY_TZ=UTC\n":
        raise CheckError("install_templates overwrote .env")
    if not first or any(p.name == ".env" for p in second):
        raise CheckError("install_templates wrote nothing, or rewrote .env")
    return f"{len(first)} templates installed; .env never overwritten; repo copies in sync (D08)"


def check_ci() -> str:
    import yaml

    wf = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
    triggers = wf.get("on") or wf.get(True)
    if set(triggers) != {"pull_request", "workflow_dispatch"}:
        raise CheckError(f"triggers are {sorted(triggers)}")
    if sorted(triggers["pull_request"]["branches"]) != ["develop", "main"]:
        raise CheckError("pull_request must target develop and main only")
    if wf["concurrency"].get("cancel-in-progress") is not True:
        raise CheckError("concurrency must cancel in-progress runs")
    test = wf["jobs"]["test"]
    matrix = test["strategy"]["matrix"]
    if sorted(matrix["os"]) != ["ubuntu-latest", "windows-latest"] or sorted(matrix["python"]) != [
        "3.11",
        "3.12",
    ]:
        raise CheckError("matrix must be ubuntu/windows x 3.11/3.12")
    steps = {s.get("name", s.get("uses", "")): s for s in test["steps"]}
    enforced = (
        ("Install (locked)", "uv sync --all-extras --frozen"),
        ("Secrets scan", "detect-secrets-hook"),
        ("Format", "ruff format --check"),
        ("Lint", "ruff check"),
        ("Type check", "mypy --strict"),
        ("Import boundaries", "lint-imports"),
        ("Import check", "import_module"),
        ("Smoke gate", "scripts/smoke.py"),
    )
    for name, needle in enforced:
        step = steps.get(name)
        if step is None or needle not in step["run"] or step.get("continue-on-error"):
            raise CheckError(f"enforced step '{name}' missing, changed or not blocking")
    # Switched on by plan 05 (wave 5 gate); a gate once on stays on.
    for name, needle in (
        ("Tests with coverage", "--cov-fail-under=85"),
        ("Coverage 100% on backtest, risk, validation", "--fail-under=100"),
    ):
        step = steps.get(name)
        if step is None or needle not in step["run"] or step.get("continue-on-error"):
            raise CheckError(f"step '{name}' missing, changed or not blocking (plan 05)")
    bench = wf["jobs"].get("benchmark")
    if bench is None or bench.get("continue-on-error"):
        raise CheckError("benchmark job must be present and blocking (switched on by plan 05)")
    if not any("--benchmark-only" in s.get("run", "") for s in bench["steps"]):
        raise CheckError("benchmark job must run pytest -m benchmark --benchmark-only")
    if "docker" not in wf["jobs"] or wf["jobs"]["docker"].get("continue-on-error"):
        raise CheckError("docker job must be present and blocking (switched on by plan 04b)")
    uses = [s.get("uses", "") for s in test["steps"]]
    if any(u.startswith("astral-sh/setup-uv@v3") for u in uses):
        raise CheckError("setup-uv@v3 is the version that failed (D27)")
    return "ci.yml: PR triggers, cancel-in-progress, 4-job matrix, staged gates as documented"


CHECKS: tuple[tuple[str, Callable[[], str], bool], ...] = (
    # (name, function, slow)
    ("pins", check_pins, False),
    ("lock", check_lock, False),
    ("ruff-check", check_ruff, False),
    ("ruff-format", check_format, False),
    ("mypy", check_mypy, False),
    ("lint-imports", check_lint_imports, False),
    ("config", check_config, False),
    ("region-helper", check_region_helper, False),
    ("templates", check_templates, False),
    ("contracts-doc", check_contracts_doc, False),
    ("docs", check_docs, False),
    ("ci-workflow", check_ci, False),
    ("secrets", check_secrets, False),
    ("smoke", check_smoke, False),
    ("rehearsal", check_rehearsal, False),
    ("sync-3.11", check_sync_311, True),
    ("sync-3.12", check_sync_312, True),
    ("core-without-ml", check_core_without_ml, True),
    ("wheel", check_wheel, True),
)


def main(argv: list[str] | None = None) -> int:
    global SCRATCH
    parser = argparse.ArgumentParser(description="plan 01 done-when checks")
    parser.add_argument("--fast", action="store_true", help="skip the slow env and wheel checks")
    args = parser.parse_args(argv)
    failed: list[str] = []
    started = time.perf_counter()
    with tempfile.TemporaryDirectory(prefix="kestrel-check01-", ignore_cleanup_errors=True) as tmp:
        SCRATCH = Path(tmp)
        for name, fn, slow in CHECKS:
            if slow and args.fast:
                print(f"SKIP  {name} (--fast)")
                continue
            t0 = time.perf_counter()
            try:
                detail, ok = fn(), True
            except CheckError as exc:
                detail, ok = str(exc), False
            except Exception as exc:  # noqa: BLE001 - any crash is a failed check
                detail, ok = f"{type(exc).__name__}: {exc}", False
                traceback.print_exc()
            print(
                f"{'PASS' if ok else 'FAIL':5} {name}: {detail} [{time.perf_counter() - t0:.1f}s]"
            )
            if not ok:
                failed.append(name)
    total = time.perf_counter() - started
    if failed:
        print(f"checks/01: FAIL ({', '.join(failed)}) in {total:.1f}s")
        return 1
    print(f"checks/01: ok in {total:.1f}s")
    return 0


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    sys.exit(main())
