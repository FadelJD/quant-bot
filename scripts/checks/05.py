"""Re-run every "Done when" check of plan 05's shared setup (lane 05-setup).

Standard library plus kestrel only. No network. One line per check; exit 1 if any check fails.
Run from the repository root (any shell):

    uv run python scripts/checks/05.py

The test runs use the repository's own pytest configuration, so they pass only while the guards in
``tests/conftest.py`` behave as ``tests/README.md`` says (the end-to-end smoke test proves it).
"""

from __future__ import annotations

import ast
import os
import re
import shutil
import subprocess
import sys
import time
import tomllib
import traceback
from collections.abc import Callable
from importlib import metadata
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TESTS = ROOT / "tests"
SRC = ROOT / "src" / "kestrel"
HANDOFF = ROOT / "docs" / "handoff" / "05-setup.md"
OWNED_PY = [
    "tests/conftest.py",
    "tests/helpers",
    "tests/unit/test_suite_smoke.py",
    "tests/integration/test_suite_smoke.py",
    "scripts/checks/05.py",
]
TIERS = {"unit", "integration", "contract", "benchmark"}
MARKERS = TIERS | {"slow"}
ERROR_FILTERS = {
    "error::kestrel.errors.NaiveDatetimeWarning",
    "error::FutureWarning",
    "error::pandas.errors.Pandas4Warning",
}
EXCLUDE_LINES = ["pragma: no cover", "if TYPE_CHECKING:", r"^\s*\.\.\.\s*$"]
PRAGMA = re.compile(r"#\s*pragma:\s*no cover(?P<rest>.*)$")
PLUGINS = ("pytest-xdist", "pytest-randomly", "pytest-cov", "pytest-benchmark", "hypothesis")
UNIT_BUDGET_S = 10.0
INTEGRATION_BUDGET_S = 120.0


class CheckError(Exception):
    """A check failed; the message is the one-line reason."""


def run(cmd: list[str], *, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    """Run a command from the repo root; raise CheckError with the output tail on failure."""
    full_env = {**os.environ, "NO_COLOR": "1", "PYTHONIOENCODING": "utf-8", **(env or {})}
    full_env.pop("KESTREL_INTEGRATION", None)  # contract tests never run here
    proc = subprocess.run(
        cmd,
        cwd=ROOT,
        env=full_env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=1800,
        check=False,
    )
    if proc.returncode != 0:
        tail = " | ".join((proc.stdout + proc.stderr).strip().splitlines()[-6:])
        shown = " ".join([Path(cmd[0]).stem, *cmd[1:7]])
        raise CheckError(f"`{shown}` exited {proc.returncode}: {tail}")
    return proc


def uv() -> str:
    path = shutil.which("uv")
    if path is None:
        raise CheckError("uv not on PATH")
    return path


def expect(cond: bool, message: str) -> None:
    if not cond:
        raise CheckError(message)


def pyproject() -> dict[str, object]:
    return tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))


def section(doc: dict[str, object], *keys: str) -> dict[str, object]:
    node: object = doc
    for key in keys:
        if not isinstance(node, dict) or key not in node:
            raise CheckError(f"pyproject has no [{'.'.join(keys)}]")
        node = node[key]
    if not isinstance(node, dict):
        raise CheckError(f"[{'.'.join(keys)}] is not a table")
    return node


def strings(table: dict[str, object], key: str) -> list[str]:
    value = table.get(key, [])
    if not isinstance(value, list):
        raise CheckError(f"{key} is not a list")
    return [str(v) for v in value]


# --------------------------------------------------------------------------- configuration


def check_files() -> str:
    needed = [
        "tests/conftest.py",
        "tests/README.md",
        "tests/helpers/__init__.py",
        "tests/unit/test_suite_smoke.py",
        "tests/integration/test_suite_smoke.py",
        "docs/handoff/05-setup.md",
    ]
    missing = [p for p in needed if not (ROOT / p).is_file()]
    expect(not missing, f"missing: {missing}")
    scenarios = sorted((TESTS / "fixtures" / "scenarios").glob("*.yaml"))
    expect(len(scenarios) >= 4, f"only {len(scenarios)} scenario files")
    return f"{len(needed)} owned files and {len(scenarios)} scenario files present"


def check_pytest_config() -> str:
    ini = section(pyproject(), "tool", "pytest", "ini_options")
    markers = {m.split(":", 1)[0].strip() for m in strings(ini, "markers")}
    expect(markers == MARKERS, f"markers {sorted(markers)} != {sorted(MARKERS)}")
    addopts = str(ini.get("addopts", ""))
    for flag in ("--strict-markers", "--strict-config"):
        expect(flag in addopts, f"addopts lacks {flag}")
    expect(ini.get("xfail_strict") is True, "xfail_strict is not true")
    expect(ini.get("testpaths") == ["tests"], "testpaths is not ['tests']")
    filters = set(strings(ini, "filterwarnings"))
    # The kestrel filter is added by tests/conftest.py's pytest_configure, not the ini: naming a
    # kestrel class in the ini imports kestrel before pytest-cov starts (coverage undercount).
    conftest = (ROOT / "tests" / "conftest.py").read_text(encoding="utf-8")
    added = '"filterwarnings", "error::kestrel.errors.NaiveDatetimeWarning"'
    if added in conftest:
        filters.add("error::kestrel.errors.NaiveDatetimeWarning")
    expect(filters >= ERROR_FILTERS, f"filterwarnings lacks {sorted(ERROR_FILTERS - filters)}")
    return "5 markers, strict markers and config, xfail_strict, 3 warnings are errors"


def check_coverage_config() -> str:
    doc = pyproject()
    run_cfg = section(doc, "tool", "coverage", "run")
    report = section(doc, "tool", "coverage", "report")
    expect(run_cfg.get("source") == ["src/kestrel"], "coverage source is not src/kestrel")
    expect(run_cfg.get("branch") is True, "branch coverage is off")
    excluded = strings(report, "exclude_lines")
    expect(excluded == EXCLUDE_LINES, f"exclude_lines is {excluded}")
    expect("fail_under" not in report, "fail_under is set: coverage gates are the orchestrator's")
    return "exclude_lines = pragma with reason, TYPE_CHECKING, Protocol '...'; no fail_under"


def check_pragma_reasons() -> str:
    bare: list[str] = []
    count = 0
    for path in sorted(SRC.rglob("*.py")):
        for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            match = PRAGMA.search(line)
            if match is None:
                continue
            count += 1
            reason = match.group("rest").strip()
            if not reason.startswith("-") or not reason.lstrip("- ").strip():
                bare.append(f"{path.relative_to(ROOT).as_posix()}:{n}")
    expect(not bare, f"pragma without a reason: {bare}")
    return f"{count} '# pragma: no cover - <reason>' lines under src/, none bare"


def _base_name(base: ast.expr) -> str:
    if isinstance(base, ast.Subscript):  # Protocol[T]
        base = base.value
    if isinstance(base, ast.Name):
        return base.id
    return base.attr if isinstance(base, ast.Attribute) else ""


def _protocol_bodies(tree: ast.Module) -> set[int]:
    """Lines of bare ``...`` statements that are the body of a method of a Protocol class."""
    lines: set[int] = set()
    for cls in ast.walk(tree):
        if not isinstance(cls, ast.ClassDef):
            continue
        if "Protocol" not in {_base_name(b) for b in cls.bases}:
            continue
        for fn in cls.body:
            if isinstance(fn, ast.FunctionDef | ast.AsyncFunctionDef):
                for stmt in fn.body:
                    value = getattr(stmt, "value", None)
                    if isinstance(stmt, ast.Expr) and getattr(value, "value", None) is Ellipsis:
                        lines.add(stmt.lineno)
    return lines


def check_ellipsis_exclusion() -> str:
    regex = re.compile(EXCLUDE_LINES[2])
    stray: list[str] = []
    count = 0
    for path in sorted(SRC.rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        allowed = _protocol_bodies(ast.parse(text))
        for n, line in enumerate(text.splitlines(), 1):
            if regex.search(line):
                count += 1
                if n not in allowed:
                    stray.append(f"{path.relative_to(ROOT).as_posix()}:{n}")
    expect(not stray, f"'...' lines coverage would exclude outside a Protocol body: {stray}")
    return f"{count} lines excluded as '...', each the body of a Protocol method"


def check_scenarios() -> str:
    from kestrel.execution.mock_adapter import Scenario

    readme = (TESTS / "README.md").read_text(encoding="utf-8")
    names = []
    for path in sorted((TESTS / "fixtures" / "scenarios").glob("*.yaml")):
        Scenario.from_yaml(path)
        first = path.read_text(encoding="utf-8").lstrip().splitlines()[0]
        expect(first.startswith("#"), f"{path.name}: no header comment saying what it scripts")
        expect(f"| `{path.stem}` |" in readme, f"{path.stem} missing from the README table")
        names.append(path.stem)
    return f"{len(names)} scenarios load, each with a header and a README row"


def check_readme_fixtures() -> str:
    tree = ast.parse((TESTS / "conftest.py").read_text(encoding="utf-8"))
    fixtures = set()
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and not node.name.startswith("_"):
            for deco in node.decorator_list:
                target = deco.func if isinstance(deco, ast.Call) else deco
                if isinstance(target, ast.Attribute) and target.attr == "fixture":
                    fixtures.add(node.name)
    readme = (TESTS / "README.md").read_text(encoding="utf-8")
    part = readme.split("\n## Fixtures", 1)[1].split("\n## ", 1)[0]
    table = set(re.findall(r"^\| `([a-z_]+)` \|", part, re.M))
    expect(fixtures == table, f"conftest {sorted(fixtures)} != README table {sorted(table)}")
    return f"{len(fixtures)} fixtures, each documented in tests/README.md"


def check_init_files() -> str:
    missing = []
    folders = {p.parent for p in TESTS.rglob("test_*.py")}
    for folder in sorted(folders):
        for d in [folder, *folder.parents]:
            if d == TESTS.parent:
                break
            if not (d / "__init__.py").is_file():
                missing.append(d.relative_to(ROOT).as_posix())
    expect(not missing, f"test folders without __init__.py: {sorted(set(missing))}")
    return f"{len(folders)} test folders, each a package"


def check_plugins() -> str:
    versions = []
    for name in PLUGINS:
        try:
            versions.append(f"{name} {metadata.version(name)}")
        except metadata.PackageNotFoundError as exc:
            raise CheckError(f"{name} is not installed") from exc
    return ", ".join(versions)


# --------------------------------------------------------------------------- test runs


def _summary_seconds(output: str) -> float:
    match = re.search(r" in ([0-9.]+)s", output.strip().splitlines()[-1])
    expect(match is not None, f"no timing in: {output.strip().splitlines()[-1]}")
    assert match is not None
    return float(match.group(1))


def check_ci_selection() -> str:
    out = run([uv(), "run", "pytest", "-m", "unit or integration", "-n", "auto"]).stdout
    expect("Using --randomly-seed=" in out, "pytest-randomly is not active")
    expect("socket guard on" in out, "the conftest header line is missing")
    last = out.strip().splitlines()[-1]
    expect("passed" in last and "failed" not in last and "error" not in last, last)
    return f"-m 'unit or integration' -n auto, random order: {last.strip('= ')}"


def check_unit_serial() -> str:
    # The spec's tier budgets (unit under 10 s, integration under 2 min) are measured the way CI
    # and the definition of done run the suite: in parallel with -n auto (orchestrator decision,
    # DECISIONS.md, 2026-12-15). The thresholds are unchanged.
    cmd = [uv(), "run", "pytest", "-m", "unit", "-n", "auto", "--randomly-seed=12345", "-q"]
    out = run(cmd).stdout
    seconds = _summary_seconds(out)
    expect(seconds < UNIT_BUDGET_S, f"unit set took {seconds:.1f} s (budget {UNIT_BUDGET_S} s)")
    return f"unit set, -n auto, seed 12345: {out.strip().splitlines()[-1]} (budget 10 s)"


def check_integration_serial() -> str:
    cmd = [uv(), "run", "pytest", "-m", "integration", "-n", "auto", "--randomly-seed=54321"]
    out = run([*cmd, "-rA"]).stdout
    seconds = _summary_seconds(out)
    expect(seconds < INTEGRATION_BUDGET_S, f"integration set took {seconds:.1f} s")
    for name in (
        "test_suite_guards_end_to_end",
        "test_suite_rejects_a_slow_unit_test_and_two_tiers",
    ):
        expect(re.search(rf"^PASSED .*::{name}$", out, re.M) is not None, f"{name} did not pass")
    return f"integration set, -n auto, seed 54321, guard probes passed in {seconds:.1f} s (2 min)"


def check_contract_gate() -> str:
    out = run([uv(), "run", "pytest", "-m", "contract", "-rs"]).stdout
    expect("KESTREL_INTEGRATION=1" in out and " skipped" in out, "contract test was not skipped")
    expect("passed" not in out.strip().splitlines()[-1], "a contract test ran")
    return "contract tier skipped without KESTREL_INTEGRATION=1"


def _untracked() -> set[str]:
    out = run(["git", "status", "--porcelain", "--ignored", "--untracked-files=all"]).stdout
    skip = ("__pycache__", ".ruff_cache", ".mypy_cache", ".venv/", ".coverage", ".hypothesis")
    return {
        line[3:]
        for line in out.splitlines()
        if line[:2] in ("??", "!!") and not any(s in line for s in skip)
    }


UNTRACKED_BEFORE: set[str] = set()


def check_no_repo_writes() -> str:
    added = sorted(_untracked() - UNTRACKED_BEFORE)
    expect(not added, f"the test runs wrote into the repository: {added[:5]}")
    return "the test runs left nothing in the repository (each test has its own folder)"


# --------------------------------------------------------------------------- static


def check_ruff() -> str:
    run([uv(), "run", "ruff", "check", "tests", "scripts/checks/05.py"])
    run([uv(), "run", "ruff", "format", "--check", "tests", "scripts/checks/05.py"])
    return "ruff check and ruff format --check clean on tests/ and this script"


def check_mypy() -> str:
    run([uv(), "run", "mypy", "--strict"])
    run([uv(), "run", "mypy", "--strict", "--platform", "win32"])
    run([uv(), "run", "mypy", "--strict", *OWNED_PY])
    return "mypy --strict clean: whole tree (linux, win32) and the test setup"


def check_lint_imports() -> str:
    out = run([uv(), "run", "lint-imports"]).stdout
    match = re.search(r"Contracts: (\d+) kept, 0 broken", out)
    expect(match is not None, out.strip()[-200:])
    assert match is not None
    return f"lint-imports: {match.group(1)} contracts kept, 0 broken"


def owned_files() -> list[str]:
    """Every file this lane owns, as repository-relative POSIX paths."""
    paths = [ROOT / "tests" / "conftest.py", ROOT / "tests" / "README.md", HANDOFF]
    paths += sorted((TESTS / "helpers").glob("*.py"))
    paths += sorted((TESTS / "fixtures" / "scenarios").glob("*.yaml"))
    paths += [TESTS / "unit" / "test_suite_smoke.py", TESTS / "integration" / "test_suite_smoke.py"]
    paths.append(ROOT / "scripts" / "checks" / "05.py")
    return [p.relative_to(ROOT).as_posix() for p in paths]


def check_secrets_scan() -> str:
    files = owned_files()
    run([uv(), "run", "detect-secrets-hook", "--baseline", ".secrets.baseline", *files])
    return f"detect-secrets clean on the {len(files)} files this lane owns"


CHECKS: list[tuple[str, Callable[[], str]]] = [
    ("files", check_files),
    ("pytest-config", check_pytest_config),
    ("coverage-config", check_coverage_config),
    ("pragma-reasons", check_pragma_reasons),
    ("ellipsis-exclusion", check_ellipsis_exclusion),
    ("scenarios", check_scenarios),
    ("readme-fixtures", check_readme_fixtures),
    ("init-files", check_init_files),
    ("plugins", check_plugins),
    ("ci-selection", check_ci_selection),
    ("unit-serial", check_unit_serial),
    ("integration-serial", check_integration_serial),
    ("contract-gate", check_contract_gate),
    ("no-repo-writes", check_no_repo_writes),
    ("ruff", check_ruff),
    ("mypy", check_mypy),
    ("lint-imports", check_lint_imports),
    ("secrets-scan", check_secrets_scan),
]


def main() -> int:
    global UNTRACKED_BEFORE
    UNTRACKED_BEFORE = _untracked()
    failed: list[str] = []
    started = time.perf_counter()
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
        print(f"checks/05: FAIL ({', '.join(failed)}) in {total:.1f}s")
        return 1
    print(f"checks/05: ok in {total:.1f}s")
    return 0


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    sys.exit(main())
