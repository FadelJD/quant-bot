"""Re-run every "Done when" check of plan 05, lane D, validation half (lane 05e).

Standard library plus kestrel only. No network. One line per check; exit 1 if any check fails.
Run from the repository root (any shell):

    uv run python scripts/checks/05e.py           # everything (about 1 to 2 minutes on 4 CPUs)
    uv run python scripts/checks/05e.py --fast    # skip the slow named outcomes (coverage still
                                                  # 100% without them)

What it proves:

- the lane's tests pass, in a random order and in parallel, and the unit set stays fast;
- 100% line and branch coverage of ``src/kestrel/validation/`` from the lane's own tests
  (``coverage report --include="src/kestrel/validation/*" --fail-under=100``);
- the three named validation tests of spec section 10 pass: the overfit fixture gets ``fail``,
  a random walk never gets ``pass`` across 20 seeds (full and quick), a planted drift gets
  ``pass``;
- each defect this lane owns has a named test that passes (D05, D24, D28 validation halves);
- no test is skipped or xfailed, and nothing is excluded from coverage by these tests;
- source changes on this branch stay under ``src/kestrel/validation/`` in ``fix(src):`` commits
  that name the test exposing the defect;
- ruff, ruff format, mypy --strict (whole tree and the lane's tests), lint-imports, and the
  secrets scan are clean.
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
import traceback
from collections.abc import Callable
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
UNIT = ROOT / "tests" / "unit" / "validation"
INTEGRATION = ROOT / "tests" / "integration" / "validation"
HANDOFF = ROOT / "docs" / "handoff" / "05e.md"
THIS = ROOT / "scripts" / "checks" / "05e.py"
AREA = "src/kestrel/validation/"
UNIT_BUDGET_S = 5.0
"""This lane's share of the 10 s unit budget (serial, collection included)."""

NAMED = (
    [f"test_overfit_fixture_fails[{m}]" for m in ("full", "quick")]
    + [f"test_planted_drift_passes[{m}]" for m in ("full", "quick")]
    + [f"test_random_walk_never_passes[{s}-{m}]" for s in range(20) for m in ("full", "quick")]
)
"""Spec section 10's three named tests, as parametrised test ids."""

DEFECTS: dict[str, list[str]] = {
    "D05": [
        "tests/unit/validation/test_runner.py::"
        "test_d05_walk_forward_builds_one_backtester_per_parameter_set[3]",
        "tests/unit/validation/test_runner.py::"
        "test_d05_walk_forward_builds_one_backtester_per_parameter_set[8]",
        "tests/unit/validation/test_runner.py::"
        "test_d05_a_tuned_grid_builds_one_backtester_per_candidate",
        "tests/integration/validation/test_run_validation.py::"
        "test_d05_feature_builds_do_not_depend_on_the_window_count[3]",
        "tests/integration/validation/test_run_validation.py::"
        "test_d05_feature_builds_do_not_depend_on_the_window_count[8]",
    ],
    "D24": [
        "tests/unit/validation/test_report.py::test_d24_payload_hash_ignores_generated_at",
        "tests/integration/validation/test_run_validation.py::"
        "test_d24_identical_runs_give_identical_payloads_whatever_the_clock",
    ],
    "D28": [
        "tests/unit/validation/test_lookahead.py::test_d28_recorder_clears_on_restore",
        "tests/integration/validation/test_lookahead_audit.py::test_d28_xs_rank_passes_the_audit",
        "tests/integration/validation/test_lookahead_audit.py::"
        "test_d28_audit_recorder_resets_a_strategy_restored_by_load_state",
    ],
}
SLOW_DEFECT_TESTS = {
    "tests/integration/validation/test_lookahead_audit.py::test_d28_xs_rank_passes_the_audit",
    "tests/integration/validation/test_lookahead_audit.py::"
    "test_d28_audit_recorder_resets_a_strategy_restored_by_load_state",
}
FAST = False
SCRATCH: Path
_RESULTS: dict[str, str] = {}
"""nodeid -> outcome of the full run (filled by ``check_suite``)."""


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


def run(
    cmd: list[str], *, env: dict[str, str] | None = None, ok: tuple[int, ...] = (0,)
) -> subprocess.CompletedProcess[str]:
    """Run a command from the repository root; raise CheckError with the output tail on failure."""
    full_env = {**os.environ, "NO_COLOR": "1", "PYTHONIOENCODING": "utf-8", **(env or {})}
    full_env.pop("KESTREL_INTEGRATION", None)  # contract tests never run here
    full_env.pop("VIRTUAL_ENV", None)
    proc = subprocess.run(
        cmd,
        cwd=ROOT,
        env=full_env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=3600,
        check=False,
    )
    if proc.returncode not in ok:
        tail = " | ".join((proc.stdout + proc.stderr).strip().splitlines()[-6:])
        shown = " ".join([Path(cmd[0]).stem, *cmd[1:7]])
        raise CheckError(f"`{shown}` exited {proc.returncode}: {tail}")
    return proc


def owned_python() -> list[str]:
    files = sorted(UNIT.glob("*.py")) + sorted(INTEGRATION.glob("*.py")) + [THIS]
    return [p.relative_to(ROOT).as_posix() for p in files]


def summary_seconds(out: str) -> float:
    match = re.search(r" in ([\d.]+)s", out.strip().splitlines()[-1])
    if match is None:
        raise CheckError(f"no timing in pytest summary: {out.strip().splitlines()[-1]}")
    return float(match.group(1))


# --------------------------------------------------------------------------- files


def check_files() -> str:
    needed = [
        UNIT / "__init__.py",
        INTEGRATION / "__init__.py",
        UNIT / "support.py",
        INTEGRATION / "test_named_outcomes.py",
        HANDOFF,
    ]
    missing = [p.relative_to(ROOT).as_posix() for p in needed if not p.is_file()]
    expect(not missing, f"missing: {missing}")
    tests = sorted(UNIT.glob("test_*.py")) + sorted(INTEGRATION.glob("test_*.py"))
    return f"{len(tests)} test files in tests/unit/validation and tests/integration/validation"


def check_no_skips() -> str:
    pattern = re.compile(
        r"pytest\.skip|pytest\.xfail|mark\.skip|mark\.xfail|importorskip|pragma:\s*no cover"
    )
    hits = []
    for rel in owned_python():
        if rel == THIS.relative_to(ROOT).as_posix():
            continue
        for n, line in enumerate((ROOT / rel).read_text(encoding="utf-8").splitlines(), 1):
            if pattern.search(line):
                hits.append(f"{rel}:{n}")
    expect(not hits, f"skip, xfail or coverage pragma in the lane's tests: {hits[:5]}")
    return "no skip, xfail or coverage pragma in the lane's tests"


def check_area_pragmas() -> str:
    found = []
    for path in sorted((ROOT / AREA).glob("*.py")):
        for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if "pragma: no cover" in line:
                found.append(f"{path.name}:{n}")
    expect(found == ["schema.py:302"], f"coverage pragmas in {AREA} changed: {found}")
    return f"one coverage pragma in {AREA}, unchanged (schema.py:302, the defensive fallback)"


# --------------------------------------------------------------------------- tests


def check_unit_serial() -> str:
    cmd = [uv(), "run", "pytest", str(UNIT), "-m", "unit", "-p", "no:xdist", "-q"]
    out = run([*cmd, "--randomly-seed=2026"]).stdout
    seconds = summary_seconds(out)
    last = out.strip().splitlines()[-1].strip("= ")
    expect("failed" not in last and "error" not in last, last)
    expect(seconds < UNIT_BUDGET_S, f"unit tests took {seconds:.1f} s (budget {UNIT_BUDGET_S} s)")
    return f"unit tier, serial, seed 2026: {last} (budget {UNIT_BUDGET_S:.0f} s)"


def check_suite() -> str:
    data = SCRATCH / ".coverage"
    marker = "(unit or integration) and not slow" if FAST else "unit or integration"
    cmd = [
        uv(),
        "run",
        "pytest",
        str(UNIT),
        str(INTEGRATION),
        "-m",
        marker,
        "-n",
        "auto",
        "-rA",
        f"--cov={AREA}",
        "--cov-branch",
        "--cov-report=",
    ]
    t0 = time.perf_counter()
    out = run(cmd, env={"COVERAGE_FILE": str(data)}, ok=(0, 1)).stdout
    seconds = time.perf_counter() - t0
    for line in out.splitlines():
        match = re.match(r"^(PASSED|FAILED|ERROR|SKIPPED|XFAIL|XPASS) (\S+)", line)
        if match:
            _RESULTS[match.group(2)] = match.group(1)
    bad = sorted(k for k, v in _RESULTS.items() if v != "PASSED")
    expect(_RESULTS != {}, "no test results in the pytest output")
    expect(not bad, f"{len(bad)} tests did not pass: {bad[:4]}")
    last = out.strip().splitlines()[-1].strip("= ")
    expect("passed" in last and "failed" not in last and "skipped" not in last, last)
    report = run(
        [
            uv(),
            "run",
            "coverage",
            "report",
            f"--data-file={data}",
            f"--include={AREA}*",
            "--fail-under=100",
            "--show-missing",
        ],
        ok=(0, 2),
    )
    total = next((ln for ln in report.stdout.splitlines() if ln.startswith("TOTAL")), "")
    expect(report.returncode == 0, f"coverage of {AREA} below 100%: {total}")
    parts = total.split()
    return (
        f"{len(_RESULTS)} tests passed with -n auto in {seconds:.0f} s; {AREA}: "
        f"{parts[1]} statements, {parts[3]} branches, 100% line and branch coverage"
    )


def check_named_outcomes() -> str:
    if FAST:
        return "skipped with --fast (slow named outcomes deselected)"
    expect(bool(_RESULTS), "the suite did not run")
    found = {}
    for name in NAMED:
        ids = [k for k in _RESULTS if k.endswith(f"test_named_outcomes.py::{name}")]
        found[name] = _RESULTS[ids[0]] if ids else "missing"
    bad = {k: v for k, v in found.items() if v != "PASSED"}
    expect(not bad, f"named outcomes not passing: {sorted(bad.items())[:4]}")
    return (
        "overfit fixture fail (full, quick); planted drift pass (full, quick); random walk "
        f"never pass on 20 seeds (full, quick): {len(found)} named tests passed"
    )


def check_defect_tests() -> str:
    expect(bool(_RESULTS), "the suite did not run")
    lines = []
    text = HANDOFF.read_text(encoding="utf-8")
    for defect, tests in DEFECTS.items():
        for test in tests:
            if FAST and test in SLOW_DEFECT_TESTS:
                continue
            outcome = _RESULTS.get(test, "missing")
            expect(outcome == "PASSED", f"{defect}: {test} {outcome}")
            expect(f"{defect} -> {test.split('[')[0]}" in text, f"{defect}: {test} not in handoff")
        lines.append(f"{defect} ({len(tests)})")
    return "defect tests pass and are listed in the handoff note: " + ", ".join(lines)


# --------------------------------------------------------------------------- scope


def check_src_scope() -> str:
    base = run(["git", "merge-base", "HEAD", "origin/develop"]).stdout.strip()
    changed = run(["git", "diff", "--name-only", f"{base}..HEAD", "--", "src"]).stdout.split()
    outside = [p for p in changed if not p.startswith(AREA)]
    expect(not outside, f"source changes outside {AREA}: {outside}")
    log = run(["git", "log", "--format=%H%x00%s%x00%b%x01", f"{base}..HEAD", "--", "src"]).stdout
    commits = [c.strip("\n") for c in log.split("\x01") if c.strip()]
    for commit in commits:
        sha, subject, body = commit.split("\x00")
        expect(subject.startswith("fix(src):"), f"{sha[:8]} touches src/ as {subject!r}")
        named = re.search(r"tests/\S+\.py::\s*test_\w+", body)
        expect(named is not None, f"{sha[:8]} names no test")
        touched = run(["git", "show", "--name-only", "--format=", sha]).stdout.split()
        expect(all(p.startswith(AREA) for p in touched), f"{sha[:8]} mixes source and other files")
    return f"{len(commits)} fix(src) commit(s), each under {AREA} only and naming its test"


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
    return "the test runs left nothing in the repository"


# --------------------------------------------------------------------------- static


def check_ruff() -> str:
    files = owned_python()
    run([uv(), "run", "ruff", "check", *files, AREA])
    run([uv(), "run", "ruff", "format", "--check", *files, AREA])
    return f"ruff check and ruff format --check clean on {len(files)} owned files"


def check_mypy() -> str:
    run([uv(), "run", "mypy", "--strict"])
    run([uv(), "run", "mypy", "--strict", *owned_python()])
    return "mypy --strict clean: whole tree and the lane's tests"


def check_lint_imports() -> str:
    out = run([uv(), "run", "lint-imports"]).stdout
    match = re.search(r"Contracts: (\d+) kept, 0 broken", out)
    expect(match is not None, out.strip()[-200:])
    assert match is not None
    return f"lint-imports: {match.group(1)} contracts kept, 0 broken"


def check_secrets_scan() -> str:
    files = [*owned_python(), HANDOFF.relative_to(ROOT).as_posix()]
    run([uv(), "run", "detect-secrets-hook", "--baseline", ".secrets.baseline", *files])
    return f"detect-secrets clean on the {len(files)} files this lane owns"


CHECKS: list[tuple[str, Callable[[], str]]] = [
    ("files", check_files),
    ("no-skips", check_no_skips),
    ("area-pragmas", check_area_pragmas),
    ("unit-serial", check_unit_serial),
    ("suite-coverage-100", check_suite),
    ("named-outcomes", check_named_outcomes),
    ("defect-tests", check_defect_tests),
    ("src-scope", check_src_scope),
    ("no-repo-writes", check_no_repo_writes),
    ("ruff", check_ruff),
    ("mypy", check_mypy),
    ("lint-imports", check_lint_imports),
    ("secrets-scan", check_secrets_scan),
]


def main(argv: list[str] | None = None) -> int:
    global FAST, SCRATCH, UNTRACKED_BEFORE
    parser = argparse.ArgumentParser(description="plan 05 lane 05e (validation) checks")
    parser.add_argument("--fast", action="store_true", help="skip the slow named outcomes")
    parser.add_argument("--only", action="append", help="run only the named check (repeatable)")
    args = parser.parse_args(argv)
    FAST = bool(args.fast)
    UNTRACKED_BEFORE = _untracked()
    failed: list[str] = []
    started = time.perf_counter()
    with tempfile.TemporaryDirectory(prefix="kestrel-check05e-", ignore_cleanup_errors=True) as tmp:
        SCRATCH = Path(tmp)
        for name, fn in CHECKS:
            if args.only and name not in args.only:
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
        print(f"checks/05e: FAIL ({', '.join(failed)}) in {total:.1f}s")
        return 1
    print(f"checks/05e: ok in {total:.1f}s")
    return 0


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    sys.exit(main())
