"""Re-run every "Done when" check of plan 05 lane C (05c: backtest and metrics tests).

Standard library plus kestrel only. No network. One line per check; exit 1 if any check fails.
Run from the repository root (any shell):

    uv run python scripts/checks/05c.py

What it proves: the lane's tests pass (unit and integration, random order, in parallel and
serially within budget), they cover ``src/kestrel/backtest/`` at 100% of lines and branches and
``src/kestrel/reporting/metrics.py`` at 85% or more without any coverage exclusion, every defect
the lane owns (D03, D05 engine half, D18, D19) and every behaviour the plan names has a test that
passes, no owned test skips or xfails, each ``fix(src):`` commit stays inside the lane's area and
names a test that exists, and the static checks are clean.
"""

from __future__ import annotations

import ast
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
UNIT = ["tests/unit/backtest", "tests/unit/metrics"]
INTEGRATION = ["tests/integration/backtest"]
TEST_DIRS = [*UNIT, *INTEGRATION]
HANDOFF = "docs/handoff/05c.md"
SELF = "scripts/checks/05c.py"
AREA = ("src/kestrel/backtest/", "src/kestrel/reporting/metrics.py")
UNIT_BUDGET_S = 6.0
"""This lane's share of the 10 s unit budget (serial; about 2 s idle, 4 s on a busy machine)."""
INTEGRATION_BUDGET_S = 60.0
"""This lane's share of the 2 minute integration budget (serial, this machine)."""

DEFECT_TESTS = {
    "D03": "tests/unit/metrics/test_round_trips.py::"
    "test_d03_hit_rate_counts_fifo_round_trips_not_sell_fills",
    "D05": "tests/unit/backtest/test_engine_runs.py::test_d05_features_built_once_for_many_windows",
    "D18": "tests/unit/backtest/test_engine_runs.py::"
    "test_d18_warmup_counts_each_symbols_own_history",
    "D19": "tests/unit/backtest/test_engine_execution.py::test_d19_fill_uses_previous_bar_volume",
}
"""Defect id -> the named test that fails if the defect comes back."""

REQUIRED_TESTS = {
    "5-bar scenario": "tests/unit/backtest/test_five_bar_scenario.py",
    "next-open fill": "tests/unit/backtest/test_engine_execution.py::"
    "test_fill_is_at_the_next_bars_open_not_this_close",
    "slippage and fee arithmetic": "tests/unit/backtest/test_fills.py::"
    "test_buy_fill_price_fee_and_slippage_cost",
    "partial-fill cap": "tests/unit/backtest/test_engine_execution.py::"
    "test_partial_fill_caps_at_5_percent_of_the_previous_bar_and_cancels_the_rest",
    "lot rounding": "tests/unit/backtest/test_engine_execution.py::"
    "test_capped_quantity_rounds_down_to_the_lot",
    "minimum notional": "tests/unit/backtest/test_engine_execution.py::"
    "test_fill_below_the_minimum_notional_is_cancelled_with_an_event",
    "short clamp counted": "tests/unit/backtest/test_engine_execution.py::"
    "test_negative_targets_are_clamped_to_zero_and_counted",
    "sells before buys": "tests/unit/backtest/test_engine_execution.py::"
    "test_sells_fill_before_buys_whatever_order_risk_sends",
    "equity identity every bar": "tests/integration/backtest/test_backtest_runs.py::"
    "test_equity_identity_on_every_bar",
    "determinism diff": "tests/unit/backtest/test_result.py::"
    "test_determinism_two_runs_save_byte_identical_files",
    "determinism diff (fixtures)": "tests/integration/backtest/test_backtest_runs.py::"
    "test_determinism_two_runs_save_byte_identical_results",
    "this_close warns": "tests/unit/backtest/test_engine_execution.py::"
    "test_this_close_warns_and_fills_on_the_decision_bars_close",
    "metrics by hand": "tests/unit/metrics/test_metrics.py::"
    "test_compute_metrics_on_the_worked_example",
}
"""Behaviour the plan names (lane C) -> the test that proves it."""

FIX_TESTS = {
    "tests/unit/backtest/test_portfolio.py::"
    "test_non_finite_close_is_reported_as_a_non_finite_position_value",
    "tests/unit/metrics/test_metrics.py::"
    "test_constant_returns_have_no_variance_despite_float_noise",
    "tests/unit/metrics/test_metrics.py::"
    "test_compute_metrics_on_a_curve_growing_exactly_1_percent_a_bar",
}
"""Tests that exposed the lane's ``fix(src):`` commits."""


class CheckError(Exception):
    """A check failed; the message is the one-line reason."""


def expect(cond: bool, message: str) -> None:
    if not cond:
        raise CheckError(message)


def uv() -> str:
    path = shutil.which("uv")
    if path is None:
        raise CheckError("uv not on PATH")
    return path


def run(cmd: list[str], *, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    """Run a command from the repo root; raise CheckError with the output tail on failure."""
    full_env = {**os.environ, "NO_COLOR": "1", "PYTHONIOENCODING": "utf-8", **(env or {})}
    full_env.pop("KESTREL_INTEGRATION", None)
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


def pytest(*args: str, env: dict[str, str] | None = None) -> str:
    return run([uv(), "run", "pytest", *args], env=env).stdout


def last_line(out: str) -> str:
    return out.strip().splitlines()[-1].strip("= ")


def seconds_of(out: str) -> float:
    match = re.search(r" in ([0-9.]+)s", out.strip().splitlines()[-1])
    expect(match is not None, f"no timing in {last_line(out)!r}")
    assert match is not None
    return float(match.group(1))


def owned_py() -> list[str]:
    files = [p for d in TEST_DIRS for p in sorted((ROOT / d).rglob("*.py"))]
    return [p.relative_to(ROOT).as_posix() for p in files] + [SELF]


def test_functions(node_file: str) -> set[str]:
    tree = ast.parse((ROOT / node_file).read_text(encoding="utf-8"))
    return {n.name for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)}


def node_exists(node: str) -> bool:
    path, _, name = node.partition("::")
    if not (ROOT / path).is_file():
        return False
    return not name or name in test_functions(path)


# --------------------------------------------------------------------------- files


def check_files() -> str:
    needed = [HANDOFF, SELF, *(f"{d}/__init__.py" for d in TEST_DIRS)]
    missing = [p for p in needed if not (ROOT / p).is_file()]
    expect(not missing, f"missing: {missing}")
    n_tests = sum(
        len(re.findall(r"^def test_", (ROOT / p).read_text(encoding="utf-8"), re.M))
        for p in owned_py()
    )
    return (
        f"handoff note, check script and {len(TEST_DIRS)} test packages; {n_tests} test functions"
    )


def check_named_tests() -> str:
    nodes = [*DEFECT_TESTS.values(), *REQUIRED_TESTS.values(), *FIX_TESTS]
    missing = [v for v in nodes if not node_exists(v)]
    expect(not missing, f"named tests missing: {missing}")
    for defect, node in DEFECT_TESTS.items():
        name = node.split("::")[-1]
        expect(name.startswith(f"test_{defect.lower()}_"), f"{defect} test named {name}")
    counts = (len(DEFECT_TESTS), len(REQUIRED_TESTS), len(FIX_TESTS))
    return "present: {} defect tests, {} plan tests, {} fix tests".format(*counts)


def check_no_skip_or_xfail() -> str:
    pattern = re.compile(r"\b(skip|skipif|xfail|importorskip)\b")
    hits = []
    for rel in owned_py():
        if rel == SELF:
            continue
        for k, line in enumerate((ROOT / rel).read_text(encoding="utf-8").splitlines(), 1):
            code = line.split("#", 1)[0]
            if pattern.search(code):
                hits.append(f"{rel}:{k}")
    expect(not hits, f"skip or xfail in owned tests: {hits[:5]}")
    return "no skip, skipif, xfail or importorskip in the lane's tests"


def check_no_exclusions() -> str:
    files = sorted((ROOT / "src" / "kestrel" / "backtest").glob("*.py"))
    files.append(ROOT / "src" / "kestrel" / "reporting" / "metrics.py")
    hits = [
        f"{p.relative_to(ROOT).as_posix()}:{k}"
        for p in files
        for k, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1)
        if "pragma: no" in line
    ]
    expect(not hits, f"coverage pragmas in the lane's area: {hits}")
    return f"no coverage pragma in the {len(files)} source files under test"


# --------------------------------------------------------------------------- tests


def check_parallel_random() -> str:
    out = pytest(*TEST_DIRS, "-n", "auto", "-q")
    expect("passed" in last_line(out) and "failed" not in last_line(out), last_line(out))
    return f"unit + integration, -n auto, random order: {last_line(out)}"


def check_unit_serial() -> str:
    out = pytest(*UNIT, "-m", "unit", "-p", "no:xdist", "-p", "no:randomly", "-q")
    took = seconds_of(out)
    expect("failed" not in last_line(out), last_line(out))
    expect(took < UNIT_BUDGET_S, f"lane unit tests took {took:.1f} s (budget {UNIT_BUDGET_S} s)")
    return f"unit, serial: {last_line(out)} (lane budget {UNIT_BUDGET_S:.0f} s)"


def check_integration_serial() -> str:
    out = pytest(*INTEGRATION, "-m", "integration", "-p", "no:xdist", "--randomly-seed=505", "-q")
    took = seconds_of(out)
    expect("failed" not in last_line(out), last_line(out))
    expect(took < INTEGRATION_BUDGET_S, f"lane integration tests took {took:.1f} s")
    return f"integration, serial, seed 505: {last_line(out)} (lane budget 60 s)"


def check_defect_and_fix_tests() -> str:
    nodes = [*DEFECT_TESTS.values(), *sorted(FIX_TESTS)]
    out = pytest(*nodes, "-p", "no:randomly", "-rA", "-q")
    for node in nodes:
        name = node.split("::")[-1]
        expect(re.search(rf"^PASSED .*::{name}(\[.*\])?$", out, re.M) is not None, f"{name} failed")
    defects = ", ".join(f"{k} {v.split('::')[-1]}" for k, v in DEFECT_TESTS.items())
    return f"pass: {defects}; and the {len(FIX_TESTS)} tests behind the fix(src) commits"


def check_coverage() -> str:
    with tempfile.TemporaryDirectory(prefix="kestrel-05c-cov-") as tmp:
        data = str(Path(tmp) / ".coverage")
        env = {"COVERAGE_FILE": data}
        pytest(*TEST_DIRS, "-n", "auto", "-q", "--cov", "--cov-report=", env=env)
        report = [uv(), "run", "coverage", "report", f"--data-file={data}"]
        bt = run([*report, "--include=src/kestrel/backtest/*", "--fail-under=100"]).stdout
        mx = run([*report, "--include=src/kestrel/reporting/metrics.py", "--fail-under=85"]).stdout
    bt_total = bt.strip().splitlines()[-1].split()[-1]
    mx_total = mx.strip().splitlines()[-1].split()[-1]
    return (
        f"line + branch coverage: backtest/ {bt_total} (gate 100%), "
        f"reporting/metrics.py {mx_total} (gate 85%)"
    )


def commits(*rev: str) -> list[tuple[str, str, str, list[str]]]:
    """``(sha, subject, body, files)`` of the non-merge commits in ``rev``, newest first."""
    log = run(["git", "log", "--no-merges", "--format=%H%x1f%s%x1f%b%x1e", *rev]).stdout
    out = []
    for entry in log.split("\x1e"):
        if entry.strip():
            sha, subject, body = entry.strip().split("\x1f", 2)
            files = run(["git", "diff-tree", "--no-commit-id", "--name-only", "-r", sha]).stdout
            out.append((sha, subject, body, files.split()))
    return out


def check_fix_commits() -> str:
    base = run(["git", "merge-base", "HEAD", "origin/develop"]).stdout.strip()
    for sha, subject, _, files in commits(f"{base}..HEAD"):
        src = [f for f in files if f.startswith("src/")]
        expect(
            not src or subject.startswith("fix(src):"),
            f"{sha[:8]} touches src/ without a fix(src): subject: {src}",
        )
    names = {node.split("::")[-1] for node in FIX_TESTS}
    found: set[str] = set()
    fixes = 0
    grep = [f"--grep={n}" for n in sorted(names)]
    for sha, subject, body, files in commits("HEAD", "--fixed-strings", *grep):
        if not subject.startswith("fix(src):"):
            continue
        fixes += 1
        named = set(re.findall(r"test_[a-z0-9_]+", body.replace("\n", ""))) & names
        expect(bool(named), f"{sha[:8]} names none of the fix tests")
        found |= named
        outside = [f for f in files if not f.startswith(AREA)]
        expect(not outside, f"{sha[:8]} changes files outside the lane's area: {outside}")
    expect(found == names, f"no fix(src) commit names {sorted(names - found)}")
    return f"{fixes} fix(src) commits, each inside the lane's area and naming the test behind it"


# --------------------------------------------------------------------------- static


def check_ruff() -> str:
    files = owned_py()
    run([uv(), "run", "ruff", "check", *files])
    run([uv(), "run", "ruff", "format", "--check", *files])
    return f"ruff check and ruff format --check clean on {len(files)} owned files"


def check_source_lint() -> str:
    run([uv(), "run", "ruff", "check", *AREA])
    run([uv(), "run", "ruff", "format", "--check", *AREA])
    return "ruff check and ruff format --check clean on backtest/ and reporting/metrics.py"


def check_mypy() -> str:
    out = run([uv(), "run", "mypy", "--strict"]).stdout
    return f"mypy --strict (whole tree): {last_line(out)}"


def check_lint_imports() -> str:
    out = run([uv(), "run", "lint-imports"]).stdout
    match = re.search(r"Contracts: (\d+) kept, 0 broken", out)
    expect(match is not None, out.strip()[-200:])
    assert match is not None
    return f"lint-imports: {match.group(1)} contracts kept, 0 broken"


def check_secrets_scan() -> str:
    files = [*owned_py(), HANDOFF]
    run([uv(), "run", "detect-secrets-hook", "--baseline", ".secrets.baseline", *files])
    return f"detect-secrets clean on the {len(files)} files this lane owns"


CHECKS: list[tuple[str, Callable[[], str]]] = [
    ("files", check_files),
    ("named-tests", check_named_tests),
    ("no-skip-or-xfail", check_no_skip_or_xfail),
    ("no-coverage-exclusions", check_no_exclusions),
    ("parallel-random", check_parallel_random),
    ("unit-serial", check_unit_serial),
    ("integration-serial", check_integration_serial),
    ("defect-and-fix-tests", check_defect_and_fix_tests),
    ("coverage", check_coverage),
    ("fix-commits", check_fix_commits),
    ("ruff", check_ruff),
    ("source-lint", check_source_lint),
    ("mypy", check_mypy),
    ("lint-imports", check_lint_imports),
    ("secrets-scan", check_secrets_scan),
]


def main() -> int:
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
        print(f"checks/05c: FAIL ({', '.join(failed)}) in {total:.1f}s")
        return 1
    print(f"checks/05c: ok in {total:.1f}s")
    return 0


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    sys.exit(main())
