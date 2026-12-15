"""Re-run every check of lane 05f (plan 05, lane E: execution, notify, integrations tests).

Standard library plus kestrel's own tools (run through ``uv``). No network: the tests run under
the suite's socket guard, and the contract tier is checked to stay skipped. One line per check;
exit 1 if any check fails. Run from the repository root (any shell):

    uv run python scripts/checks/05f.py

What it proves:

- the lane's tests pass in random order and in parallel, and each package it covers
  (``execution``, ``notify``, ``integrations``) is at 85% line coverage or more;
- the safety gate tests exist, try every URL in ``KNOWN_LIVE_URLS`` against both adapters, and
  pass; the defect tests (D11, D12, D22) and the tests behind each ``fix(src):`` commit pass by
  name;
- contract tests stay skipped without ``KESTREL_INTEGRATION=1``;
- no skip, xfail or coverage pragma was used to get green;
- ruff, ruff format, mypy --strict (whole tree and these tests), import-linter and the secrets
  scan are clean; the handoff note maps each defect to its test.
"""

from __future__ import annotations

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
HANDOFF = ROOT / "docs" / "handoff" / "05f.md"
TEST_DIRS = [
    "tests/unit/execution",
    "tests/unit/notify",
    "tests/unit/integrations",
    "tests/integration/execution",
]
PACKAGES = ("execution", "notify", "integrations")
COVERAGE_TARGET = 85.0
UNIT_CEILING_S = 10.0
"""The whole unit set's budget on CI; this lane's share must stay well inside it."""

DEFECT_TESTS = {
    "D11": "tests/unit/execution/test_ccxt_adapter.py::test_d11_ccxt_quote_timestamp_is_utc",
    "D12": "tests/unit/notify/test_worker.py::test_d12_sends_never_block_the_caller",
    "D22": "tests/unit/execution/test_money.py::"
    "test_d22_execution_values_are_decimal_at_the_boundary",
}
NAMED_TESTS = [
    *DEFECT_TESTS.values(),
    "tests/unit/notify/test_worker.py::test_d12_no_asyncio_run_in_notify",
    "tests/unit/execution/test_money.py::test_d22_money_fields_of_the_protocol_are_decimal",
    "tests/unit/execution/test_money.py::test_d22_no_float_arithmetic_in_execution",
    "tests/unit/execution/test_safety_gate.py::test_assert_paper_endpoint_refuses_every_known_live_url",
    "tests/unit/execution/test_safety_gate.py::test_alpaca_adapter_refuses_every_known_live_url",
    "tests/unit/execution/test_safety_gate.py::test_ccxt_adapter_refuses_every_known_live_url",
    "tests/unit/execution/test_safety_gate.py::test_every_demo_and_look_alike_url_is_refused",
    "tests/unit/execution/test_safety_gate.py::test_paper_allowlist_is_pinned",
    "tests/unit/execution/test_factory_and_stub.py::test_bitkub_stub_refuses_to_construct",
    "tests/unit/notify/test_telegram_notifier.py::test_null_notifier_when_no_token",
    "tests/unit/integrations/test_narrator.py::test_budget_cap_stops_calls",
]


class CheckError(Exception):
    """A check failed; the message is the one-line reason."""


def expect(cond: object, message: str) -> None:
    if not cond:
        raise CheckError(message)


def uv() -> str:
    path = shutil.which("uv")
    if path is None:
        raise CheckError("uv not on PATH")
    return path


def run(
    cmd: list[str], *, env: dict[str, str] | None = None, ok_codes: tuple[int, ...] = (0,)
) -> subprocess.CompletedProcess[str]:
    """Run from the repo root without the contract switch; raise CheckError on a bad exit."""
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
    if proc.returncode not in ok_codes:
        tail = " | ".join((proc.stdout + proc.stderr).strip().splitlines()[-6:])
        shown = " ".join([Path(cmd[0]).stem, *cmd[1:6]])
        raise CheckError(f"`{shown}` exited {proc.returncode}: {tail}")
    return proc


def pytest(*args: str, env: dict[str, str] | None = None) -> str:
    return run([uv(), "run", "pytest", *args], env=env).stdout


def last_line(out: str) -> str:
    return out.strip().splitlines()[-1].strip("= ")


def seconds(out: str) -> float:
    match = re.search(r" in ([0-9.]+)s", last_line(out))
    expect(match is not None, f"no timing in: {last_line(out)}")
    assert match is not None
    return float(match.group(1))


def owned_test_files() -> list[Path]:
    return sorted(p for d in TEST_DIRS for p in (ROOT / d).glob("*.py"))


# --------------------------------------------------------------------------- checks


def check_files() -> str:
    missing = [d for d in TEST_DIRS if not (ROOT / d / "__init__.py").is_file()]
    expect(not missing, f"folders without __init__.py: {missing}")
    expect(HANDOFF.is_file(), "docs/handoff/05f.md is missing")
    tests = [p for p in owned_test_files() if p.name.startswith("test_")]
    expect(len(tests) >= 20, f"only {len(tests)} test files")
    folders = len(TEST_DIRS)
    return f"{len(tests)} test files in {folders} folders, each with __init__.py; handoff present"


def check_lane_tests_and_coverage() -> str:
    with tempfile.TemporaryDirectory(prefix="kestrel-05f-") as tmp:
        report = Path(tmp) / "coverage.json"
        cov = [f"--cov=src/kestrel/{pkg}" for pkg in PACKAGES]
        out = pytest(
            *TEST_DIRS,
            "-m",
            "unit or integration",
            "-n",
            "auto",
            *cov,
            f"--cov-report=json:{report}",
            env={"COVERAGE_FILE": str(Path(tmp) / ".coverage")},
        )
        summary = last_line(out)
        expect("passed" in summary and "failed" not in summary and "error" not in summary, summary)
        expect("Using --randomly-seed=" in out, "pytest-randomly is not active")
        data = json.loads(report.read_text(encoding="utf-8"))
    per_pkg: dict[str, list[int]] = {pkg: [0, 0] for pkg in PACKAGES}
    for name, entry in data["files"].items():
        parts = Path(name).as_posix().split("/")
        for pkg in PACKAGES:
            if f"kestrel/{pkg}" in "/".join(parts):
                per_pkg[pkg][0] += entry["summary"]["covered_lines"]
                per_pkg[pkg][1] += entry["summary"]["num_statements"]
    lines = []
    for pkg, (covered, total) in per_pkg.items():
        expect(total > 0, f"no coverage data for {pkg}")
        pct = 100.0 * covered / total
        expect(pct >= COVERAGE_TARGET, f"{pkg} line coverage {pct:.1f}% < {COVERAGE_TARGET}%")
        lines.append(f"{pkg} {pct:.1f}%")
    return f"{summary}; line coverage " + ", ".join(lines) + f" (target {COVERAGE_TARGET:g}%)"


def check_named_tests() -> str:
    out = pytest(*NAMED_TESTS, "-p", "no:randomly", "-rA", "-q")
    passed = set(re.findall(r"^PASSED (\S+)", out, re.MULTILINE))
    missing = [t for t in NAMED_TESTS if not any(p == t or p.startswith(t + "[") for p in passed)]
    expect(not missing, f"did not pass: {missing}")
    pairs = ", ".join(f"{d} -> {t.split('::')[1]}" for d, t in DEFECT_TESTS.items())
    return f"{len(NAMED_TESTS)} named tests pass (safety gate, Bitkub stub, budget); {pairs}"


def check_safety_gate_covers_both_adapters() -> str:
    text = (ROOT / "tests/unit/execution/test_safety_gate.py").read_text(encoding="utf-8")
    for needle in (
        "for url in KNOWN_LIVE_URLS",
        "AlpacaAdapter(",
        "CcxtAdapter(",
        "assert_paper_endpoint",
        "KNOWN_DEMO_URLS",
        'CCXT_SANDBOX_EXCHANGES == ("binance", "bybit")',
    ):
        expect(needle in text, f"test_safety_gate.py no longer contains {needle!r}")
    from kestrel.execution.safety import KNOWN_LIVE_URLS

    return f"the gate tests walk all {len(KNOWN_LIVE_URLS)} live URLs for both adapters"


def check_fix_commits() -> str:
    # Merge commits are left out: a merge of develop into the branch (as the orchestrator's gate
    # makes) carries other lanes' reviewed source changes, not this lane's own.
    log = run(
        ["git", "log", "--no-merges", "origin/develop..HEAD", "--format=%h%x09%s", "--", "src"]
    ).stdout
    commits = [line.split("\t", 1) for line in log.strip().splitlines() if line.strip()]
    tests_text = "\n".join(p.read_text(encoding="utf-8") for p in owned_test_files())
    bad: list[str] = []
    names: list[str] = []
    for sha, subject in commits:
        match = re.search(r"\((test_\w+)\)", subject)
        if not subject.startswith("fix(src): ") or match is None:
            bad.append(f"{sha} {subject}")
            continue
        if f"def {match.group(1)}(" not in tests_text:
            bad.append(f"{sha} names {match.group(1)}, which is not a test here")
        names.append(match.group(1))
    expect(not bad, f"source commits that are not fix(src) naming a lane test: {bad}")
    if names:
        out = pytest(*TEST_DIRS, "-p", "no:randomly", "-q", "-k", " or ".join(names), "-rA")
        for name in names:
            expect(f"::{name} " in out or f"::{name}\n" in out, f"{name} did not run")
        expect("failed" not in last_line(out), last_line(out))
    paths = run(["git", "diff", "--name-only", "origin/develop...HEAD", "--", "src"]).stdout.split()
    outside = [p for p in paths if not p.startswith(tuple(f"src/kestrel/{k}/" for k in PACKAGES))]
    expect(not outside, f"source changes outside the lane's area: {outside}")
    return (
        f"{len(commits)} fix(src) commit(s), each naming a passing test: {', '.join(names) or '-'}"
    )


def check_contract_gate() -> str:
    out = run(
        [uv(), "run", "pytest", "tests/integration/execution", "-m", "contract", "-rs"],
        ok_codes=(0, 5),
    ).stdout
    summary = last_line(out)
    expect("2 skipped" in summary and "passed" not in summary, summary)
    expect("KESTREL_INTEGRATION=1" in out, "the skip reason does not name KESTREL_INTEGRATION=1")
    return "2 contract tests (Binance testnet, Alpaca paper) skipped without KESTREL_INTEGRATION=1"


def check_no_skip_or_xfail() -> str:
    pattern = re.compile(r"xfail|skipif|importorskip|pytest\.skip\(|mark\.skip\b|pragma: no cover")
    hits = []
    for path in owned_test_files():
        for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if pattern.search(line):
                hits.append((path.name, n, line.strip()))
    allowed = [h for h in hits if h[0] == "test_contract.py" and 'pytest.skip(f"contract' in h[2]]
    others = [h for h in hits if h not in allowed]
    expect(not others, f"skip/xfail/pragma in lane tests: {others}")
    expect(len(allowed) <= 1, f"more than one contract skip: {allowed}")
    return "no skip, xfail or coverage pragma (one owner-only contract skip when keys are absent)"


def check_unit_budget() -> str:
    out = pytest(*TEST_DIRS[:3], "-m", "unit", "-p", "no:xdist", "--randomly-seed=12345", "-q")
    took = seconds(out)
    expect(took < UNIT_CEILING_S, f"lane unit set took {took:.1f} s (whole-set budget 10 s)")
    return f"lane unit set, serial: {last_line(out)}"


def check_ruff() -> str:
    files = [*TEST_DIRS, "scripts/checks/05f.py", "src/kestrel/notify"]
    run([uv(), "run", "ruff", "check", *files])
    run([uv(), "run", "ruff", "format", "--check", *files])
    return "ruff check and ruff format --check clean on the lane's files"


def check_mypy() -> str:
    run([uv(), "run", "mypy", "--strict"])
    run([uv(), "run", "mypy", "--strict", *TEST_DIRS])
    return "mypy --strict clean: whole tree and the lane's tests"


def check_lint_imports() -> str:
    out = run([uv(), "run", "lint-imports"]).stdout
    match = re.search(r"Contracts: (\d+) kept, 0 broken", out)
    expect(match is not None, out.strip()[-200:])
    assert match is not None
    return f"lint-imports: {match.group(1)} contracts kept, 0 broken"


def check_secrets_scan() -> str:
    files = [p.relative_to(ROOT).as_posix() for p in owned_test_files()]
    files += ["scripts/checks/05f.py", HANDOFF.relative_to(ROOT).as_posix()]
    run([uv(), "run", "detect-secrets-hook", "--baseline", ".secrets.baseline", *files])
    return f"detect-secrets clean on the {len(files)} files this lane owns"


def check_handoff() -> str:
    text = HANDOFF.read_text(encoding="utf-8")
    headings = [
        "Summary line",
        "Done",
        "Not done and why",
        "Defects closed",
        "Contract changes",
        "Dependency requests",
        "Owner decisions",
        "Smoke gate",
        "Requests for other owners",
        "Decisions",
    ]
    missing = [h for h in headings if h not in text]
    expect(not missing, f"handoff lacks {missing}")
    for defect, test in DEFECT_TESTS.items():
        expect(f"{defect} -> {test}" in text, f"handoff does not map {defect} -> {test}")
    return "handoff has every template heading and maps D11, D12, D22 to their tests"


CHECKS: list[tuple[str, Callable[[], str]]] = [
    ("files", check_files),
    ("lane-tests-coverage", check_lane_tests_and_coverage),
    ("named-tests", check_named_tests),
    ("safety-gate", check_safety_gate_covers_both_adapters),
    ("fix-commits", check_fix_commits),
    ("contract-gate", check_contract_gate),
    ("no-skip-xfail", check_no_skip_or_xfail),
    ("unit-budget", check_unit_budget),
    ("ruff", check_ruff),
    ("mypy", check_mypy),
    ("lint-imports", check_lint_imports),
    ("secrets-scan", check_secrets_scan),
    ("handoff", check_handoff),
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
        print(f"checks/05f: FAIL ({', '.join(failed)}) in {total:.1f}s")
        return 1
    print(f"checks/05f: ok in {total:.1f}s")
    return 0


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    sys.exit(main())
