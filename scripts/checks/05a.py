"""Re-run every "Done when" check of plan 05, lane A (05a): data, config and the shared core.

Standard library plus kestrel's tooling only. No network: the tests run under the suite's socket
guard. One line per check; exit 1 if any check fails. Run from the repository root (any shell):

    uv run python scripts/checks/05a.py           # everything (about two minutes)
    uv run python scripts/checks/05a.py --fast    # skip the static checks and the smoke gate

Coverage is measured with ``coverage run -m pytest`` rather than ``pytest --cov``: pytest imports
``kestrel.errors`` for the ``filterwarnings`` entry before pytest-cov starts, so ``--cov`` misses
that module's import-time lines (docs/handoff/05a.md, request 1).
"""

from __future__ import annotations

import argparse
import ast
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import traceback
from collections.abc import Callable
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
HANDOFF = ROOT / "docs" / "handoff" / "05a.md"
TEST_DIRS = ["tests/unit/core", "tests/unit/data", "tests/integration/data"]
UNIT_DIRS = ["tests/unit/core", "tests/unit/data"]
INTEGRATION_DIRS = ["tests/integration/data"]
OWNED_PY = [*TEST_DIRS, "scripts/checks/05a.py"]
AREA = [
    "src/kestrel/data/*",
    "src/kestrel/config.py",
    "src/kestrel/clock.py",
    "src/kestrel/errors.py",
    "src/kestrel/types.py",
    "src/kestrel/logsetup.py",
    "src/kestrel/ledger.py",
]
COVERAGE_TARGET = 85.0
UNIT_BUDGET_S = 10.0
INTEGRATION_BUDGET_S = 120.0
CORE_FILES = ("config", "clock", "errors", "types", "logsetup", "ledger")

DEFECT_TESTS: dict[str, list[str]] = {
    "D20": [
        "tests/unit/data/test_gaps.py::test_d20_equities_gaps_follow_the_nyse_calendar",
        "tests/unit/data/test_gaps.py::test_d20_bar_on_a_closed_day_is_reported_not_an_error",
    ],
    "D23": [
        "tests/unit/data/test_cache.py::test_d23_tail_append_rewrites_only_the_affected_partition",
        "tests/unit/data/test_cache.py::"
        "test_d23_crash_between_write_and_rename_keeps_old_file_and_manifest",
        "tests/unit/data/test_cache.py::test_d23_interrupted_year_split_loses_nothing_and_heals",
        "tests/unit/data/test_cache.py::test_d23_empty_ohlcv_takes_no_arguments",
    ],
    "D29": [
        "tests/unit/core/test_config.py::"
        "test_d29_same_config_same_run_id_and_dump_with_windows_paths",
    ],
    "round_qty": [
        "tests/unit/core/test_types.py::test_round_qty_keeps_every_lot_at_500_and_never_rounds_up",
        "tests/unit/core/test_types.py::test_round_qty_rounds_down_by_less_than_one_lot",
    ],
}
"""The defects this lane owns (wave 5 notes), each with the tests that fail if it comes back."""

FIX_TESTS: dict[str, str] = {
    "raise_if_region_blocked survives a broken __str__": (
        "tests/unit/core/test_errors.py::test_raise_if_region_blocked_survives_a_broken_str"
    ),
    "validation rejects a non-monotonic index": (
        "tests/unit/data/test_schema.py::test_validation_rejects_a_non_monotonic_index"
    ),
    "a one-bar intraday equities tail is fetched": (
        "tests/unit/data/test_service.py::test_intraday_equities_one_bar_tail_is_fetched"
    ),
}
"""Source fixes made in this lane (``fix(src):`` commits) and the test that exposed each."""

PLAN_ITEMS: dict[str, str] = {
    "incremental fetch appends only the tail": "test_service.py::test_fetches_only_what_the_cache_",
    "second fetch makes zero calls": "test_data_integration.py::test_data_fetch_twice_through_",
    "validation rejects duplicates": "test_schema.py::test_validation_rejects_duplicates",
    "rejects a non-monotonic index": "test_schema.py::test_validation_rejects_a_non_monotonic",
    "rejects bad OHLC and negative prices": "test_schema.py::test_validation_rejects_bad_bars",
    "gap detection, crypto": "test_gaps.py::test_crypto_every_grid_bar_is_expected",
    "gap detection, equities": "test_gaps.py::test_d20_equities_gaps_follow_the_nyse_calendar",
    "forward-fill flag": "test_gaps.py::test_allow_gaps_fills_flat_candles_and_logs_each_gap",
    "manifest written with hashes": "test_cache.py::test_manifest_is_pretty_stable_json",
    "token bucket": "test_ratelimit.py::test_token_bucket_bursts_to_capacity_then_waits_for_r",
    "429 backoff with an injected sleep": "test_ratelimit.py::test_backoff_doubles_with_jitter_a",
    "atomic write under a simulated crash": "test_data_integration.py::test_a_crash_at_any_write",
    "universes": "test_universe.py::test_every_packaged_universe_loads",
    "YAML round-trip with defaults": "test_config.py::test_yaml_round_trip_fills_every_default",
    "bad params name the field": "test_config.py::test_bad_values_name_the_field",
    "secrets never in repr": "test_config.py::test_secrets_never_appear_in_repr_or_str",
    "secrets never in logs": "test_config.py::test_secrets_never_appear_in_logs",
}
"""Plan 05 lane A's list ("data and config"), each with a test that covers it."""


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


def pytest_cmd(*args: str) -> list[str]:
    """``pytest`` with the repository's own configuration (guards, strict markers, warnings)."""
    return [uv(), "run", "pytest", "-q", *args]


def summary_seconds(output: str) -> float:
    last = output.strip().splitlines()[-1]
    match = re.search(r" in ([0-9.]+)s", last)
    expect(match is not None, f"no timing in: {last}")
    assert match is not None
    return float(match.group(1))


def test_functions(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    return {n.name for n in tree.body if isinstance(n, ast.FunctionDef) and n.name[:5] == "test_"}


def all_test_ids() -> list[str]:
    ids = []
    for folder in TEST_DIRS:
        for path in sorted((ROOT / folder).glob("test_*.py")):
            rel = path.relative_to(ROOT).as_posix()
            ids += [f"{rel}::{name}" for name in sorted(test_functions(path))]
    return ids


# --------------------------------------------------------------------------- layout


def check_files() -> str:
    missing = [d for d in TEST_DIRS if not (ROOT / d / "__init__.py").is_file()]
    expect(not missing, f"test folders without __init__.py: {missing}")
    names = {p.stem for p in (ROOT / "tests" / "unit" / "core").glob("test_*.py")}
    want = {f"test_{n}" for n in CORE_FILES}
    expect(want <= names, f"tests/unit/core lacks {sorted(want - names)}")
    expect(HANDOFF.is_file(), f"{HANDOFF.relative_to(ROOT)} missing")
    text = HANDOFF.read_text(encoding="utf-8")
    for defect, tests in DEFECT_TESTS.items():
        for node in tests:
            expect(node in text, f"handoff note does not list {defect} -> {node}")
    for node in FIX_TESTS.values():
        expect(node in text, f"handoff note does not list the fix test {node}")
    count = len(all_test_ids())
    return f"{len(TEST_DIRS)} test folders (packages), {count} test functions, handoff lists all"


def check_no_skip_or_xfail() -> str:
    found = []
    pattern = re.compile(r"\b(pytest\.(skip|xfail|importorskip)|mark\.(skip|skipif|xfail))\b")
    for folder in TEST_DIRS:
        for path in sorted((ROOT / folder).rglob("*.py")):
            for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                if pattern.search(line) or "pragma: no cover" in line:
                    found.append(f"{path.relative_to(ROOT).as_posix()}:{lineno}")
    expect(not found, f"skip, xfail or a coverage pragma in lane tests: {found[:5]}")
    return "no skip, xfail or coverage pragma in the lane's tests (brief)"


def check_plan_items() -> str:
    ids = all_test_ids()
    missing = [item for item, needle in PLAN_ITEMS.items() if not any(needle in i for i in ids)]
    expect(not missing, f"plan 05 lane A items without a test: {missing}")
    return f"all {len(PLAN_ITEMS)} items of plan 05 lane A have a test"


# --------------------------------------------------------------------------- test runs


def _passed(output: str) -> set[str]:
    return set(re.findall(r"^PASSED (\S+)", output, re.M))


def check_defect_tests() -> str:
    nodes = [n for tests in DEFECT_TESTS.values() for n in tests]
    out = run([*pytest_cmd("-rA", "-p", "no:randomly", "-p", "no:xdist"), *nodes]).stdout
    passed = _passed(out)
    missing = [n for n in nodes if n not in passed]
    expect(not missing, f"defect tests not passing: {missing}")
    return "; ".join(f"{d} -> {len(t)} test(s) pass" for d, t in DEFECT_TESTS.items())


def check_fix_tests() -> str:
    nodes = list(FIX_TESTS.values())
    out = run([*pytest_cmd("-rA", "-p", "no:randomly", "-p", "no:xdist"), *nodes]).stdout
    missing = [n for n in nodes if n not in _passed(out)]
    expect(not missing, f"fix tests not passing: {missing}")
    return f"{len(nodes)} tests behind this lane's fix(src) commits pass"


def check_unit_serial() -> str:
    out = run(pytest_cmd("-m", "unit", "-p", "no:xdist", "--randomly-seed=12345", *UNIT_DIRS))
    seconds = summary_seconds(out.stdout)
    expect(seconds < UNIT_BUDGET_S, f"lane unit tests took {seconds:.1f} s (whole-tier budget)")
    last = out.stdout.strip().splitlines()[-1]
    return f"lane unit tests, serial, seed 12345: {last} (tier budget 10 s)"


def check_integration_serial() -> str:
    cmd = pytest_cmd("-m", "integration", "-p", "no:xdist", "--randomly-seed=54321")
    out = run([*cmd, *INTEGRATION_DIRS])
    seconds = summary_seconds(out.stdout)
    expect(seconds < INTEGRATION_BUDGET_S, f"lane integration tests took {seconds:.1f} s")
    return f"lane integration tests, serial: {out.stdout.strip().splitlines()[-1]} (budget 2 min)"


def check_parallel_random() -> str:
    out = run(pytest_cmd("-n", "4", "--randomly-seed=777", *TEST_DIRS))
    return f"-n 4 with random order (seed 777): {out.stdout.strip().splitlines()[-1]}"


def check_coverage() -> str:
    with tempfile.TemporaryDirectory(prefix="kestrel-05a-cov-") as tmp:
        data = str(Path(tmp) / ".coverage")
        env = {"COVERAGE_FILE": data}
        cov = [uv(), "run", "coverage", "run", "--branch", "--source=src/kestrel", "-m", "pytest"]
        run([*cov, "-q", "-p", "no:randomly", "-p", "no:xdist", *TEST_DIRS], env=env)
        report = Path(tmp) / "coverage.json"
        run(
            [uv(), "run", "coverage", "json", "-o", str(report), f"--include={','.join(AREA)}"],
            env=env,
        )
        doc = json.loads(report.read_text(encoding="utf-8"))
    total = float(doc["totals"]["percent_covered"])
    files = {
        Path(name).as_posix().split("src/kestrel/")[-1]: float(info["summary"]["percent_covered"])
        for name, info in doc["files"].items()
    }
    expect(len(files) >= 17, f"coverage saw only {len(files)} files of the area")
    expect(total >= COVERAGE_TARGET, f"area coverage {total:.1f}% < {COVERAGE_TARGET:.0f}%")
    low = min(files, key=lambda k: files[k])
    return (
        f"area coverage {total:.1f}% (target {COVERAGE_TARGET:.0f}%, lines and branches) over "
        f"{len(files)} files; lowest {low} {files[low]:.1f}%"
    )


def _untracked() -> set[str]:
    out = run(["git", "status", "--porcelain", "--ignored", "--untracked-files=all"]).stdout
    skip = ("__pycache__", ".ruff_cache", ".mypy_cache", ".venv/", ".coverage", ".hypothesis")
    return {line for line in out.splitlines() if not any(s in line for s in skip)}


UNTRACKED_BEFORE: set[str] = set()


def check_no_repo_writes() -> str:
    added = sorted(_untracked() - UNTRACKED_BEFORE)
    expect(not added, f"the test runs wrote into the repository: {added[:5]}")
    return "the test runs left nothing in the repository"


# --------------------------------------------------------------------------- static


def check_ruff() -> str:
    run([uv(), "run", "ruff", "check", *OWNED_PY])
    run([uv(), "run", "ruff", "format", "--check", *OWNED_PY])
    return "ruff check and ruff format --check clean on the lane's tests and this script"


def check_mypy() -> str:
    out = run([uv(), "run", "mypy", "--strict"]).stdout.strip().splitlines()[-1]
    run([uv(), "run", "mypy", "--strict", *TEST_DIRS])
    return f"mypy --strict: whole tree ({out}); the lane's tests clean too"


def check_lint_imports() -> str:
    out = run([uv(), "run", "lint-imports"]).stdout
    match = re.search(r"Contracts: (\d+) kept, 0 broken", out)
    expect(match is not None, out.strip()[-200:])
    assert match is not None
    return f"lint-imports: {match.group(1)} contracts kept, 0 broken"


def check_secrets_scan() -> str:
    files = [
        p.relative_to(ROOT).as_posix() for d in TEST_DIRS for p in sorted((ROOT / d).rglob("*.py"))
    ] + ["scripts/checks/05a.py"]
    if HANDOFF.is_file():
        files.append(HANDOFF.relative_to(ROOT).as_posix())
    run([uv(), "run", "detect-secrets-hook", "--baseline", ".secrets.baseline", *files])
    return f"detect-secrets clean on the {len(files)} files this lane owns"


def check_smoke() -> str:
    out = run([uv(), "run", "python", "scripts/smoke.py"])
    lines = [ln for ln in (out.stdout + out.stderr).splitlines() if ln.startswith("smoke:")]
    expect(bool(lines), "scripts/smoke.py printed no summary line")
    return lines[-1]


CHECKS: list[tuple[str, Callable[[], str], bool]] = [
    ("files", check_files, False),
    ("no-skip-or-xfail", check_no_skip_or_xfail, False),
    ("plan-items", check_plan_items, False),
    ("defect-tests", check_defect_tests, False),
    ("fix-tests", check_fix_tests, False),
    ("unit-serial", check_unit_serial, False),
    ("integration-serial", check_integration_serial, False),
    ("parallel-random", check_parallel_random, False),
    ("coverage", check_coverage, False),
    ("no-repo-writes", check_no_repo_writes, False),
    ("ruff", check_ruff, True),
    ("mypy", check_mypy, True),
    ("lint-imports", check_lint_imports, True),
    ("secrets-scan", check_secrets_scan, True),
    ("smoke", check_smoke, True),
]


def main() -> int:
    global UNTRACKED_BEFORE
    parser = argparse.ArgumentParser(description="plan 05 lane A (05a) done-when checks")
    parser.add_argument("--fast", action="store_true", help="skip static checks and smoke")
    args = parser.parse_args()
    UNTRACKED_BEFORE = _untracked()
    failed: list[str] = []
    started = time.perf_counter()
    for name, fn, slow in CHECKS:
        if slow and args.fast:
            print(f"SKIP  {name} (--fast)", flush=True)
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
            f"{'PASS' if ok else 'FAIL':5} {name}: {detail} [{time.perf_counter() - t0:.1f}s]",
            flush=True,
        )
        if not ok:
            failed.append(name)
    total = time.perf_counter() - started
    if failed:
        print(f"checks/05a: FAIL ({', '.join(failed)}) in {total:.1f}s")
        return 1
    print(f"checks/05a: ok in {total:.1f}s")
    return 0


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    sys.exit(main())
