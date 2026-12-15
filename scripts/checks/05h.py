"""Re-run every "Done when" check of plan 05 lane F (lane 05h: CLI, wiring, report, end to end).

Standard library plus kestrel only. No network: the tests run with the suite's socket guard, and
the wheel is built with ``uv build --offline``. One line per check; exit 1 if any check fails.
From the repository root (any shell):

    uv run python scripts/checks/05h.py
    uv run python scripts/checks/05h.py --fast      # skip the static checks and the benchmark

Checks and the plan lines they cover:

- ``files``: the lane's folders (each with ``__init__.py``), the golden files and the handoff.
- ``defect-tests``: D01, D04, D08, D09, D10, D24, D25, D26 each have a named ``test_dNN_`` test
  in the lane's folders, and the handoff maps each id to a test that exists.
- ``rules``: no skip, xfail or coverage pragma in the lane's tests (brief).
- ``golden``: the golden ``metrics.json`` is schema 2, belongs to the committed golden config
  (run id from its fingerprint) and carries a full validation.
- ``unit``: the lane's unit tests pass, serial, random order, and their share of the 10 s budget.
- ``integration``: the lane's integration tests pass, serial, random order (2 minute budget for
  the whole integration set; this lane's share is reported).
- ``coverage``: unit and integration tests together, ``-n auto``: at least 85% on each of
  ``cli.py``, ``wiring.py``, ``reporting/html.py``, ``reporting/export.py``.
- ``ci-selection``: CI's ``-m "unit or integration"`` takes every lane test except the
  benchmark, and ``-m benchmark`` takes the benchmark.
- ``benchmark``: ``pytest -m benchmark --benchmark-only``: the spec workload under 60 s.
- Static: ``ruff-check``, ``ruff-format`` (the lane's files), ``mypy`` (whole tree, strict),
  ``lint-imports``.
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
TEST_DIRS = (
    "tests/unit/cli",
    "tests/unit/reporting",
    "tests/integration/cli",
    "tests/integration/e2e",
    "tests/benchmark",
)
UNIT_DIRS = TEST_DIRS[:2]
INTEGRATION_DIRS = TEST_DIRS[2:4]
OWNED = [*TEST_DIRS, "tests/fixtures/golden", "scripts/checks/05h.py"]
HANDOFF = ROOT / "docs" / "handoff" / "05h.md"
GOLDEN_CONFIG = ROOT / "tests" / "fixtures" / "golden" / "e2e_fixtures_crypto.yaml"
GOLDEN_METRICS = ROOT / "tests" / "fixtures" / "golden" / "e2e_fixtures_crypto_metrics.json"
DEFECTS = ("D01", "D04", "D08", "D09", "D10", "D24", "D25", "D26")
AREA = (
    "src/kestrel/cli.py",
    "src/kestrel/wiring.py",
    "src/kestrel/reporting/html.py",
    "src/kestrel/reporting/export.py",
)
COVERAGE_TARGET = 85.0
UNIT_SHARE_S = 10.0
INTEGRATION_SHARE_S = 120.0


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


def run(cmd: list[str], *, timeout: int = 1800) -> subprocess.CompletedProcess[str]:
    """Run from the repo root; raise CheckError with the output tail on a non-zero exit."""
    env = {**os.environ, "NO_COLOR": "1", "PYTHONIOENCODING": "utf-8"}
    env.pop("KESTREL_INTEGRATION", None)  # contract tests never run here
    proc = subprocess.run(
        cmd,
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
    )
    if proc.returncode != 0:
        tail = " | ".join((proc.stdout + proc.stderr).strip().splitlines()[-8:])
        shown = " ".join([Path(cmd[0]).stem, *cmd[1:8]])
        raise CheckError(f"`{shown}` exited {proc.returncode}: {tail}")
    return proc


def pytest(*args: str, timeout: int = 1800) -> str:
    return run([uv(), "run", "--frozen", "pytest", *args], timeout=timeout).stdout


def last_line(output: str) -> str:
    return output.strip().splitlines()[-1].strip("= ")


def seconds_of(output: str) -> float:
    match = re.search(r" in ([0-9.]+)s", last_line(output))
    expect(match is not None, f"no timing in: {last_line(output)}")
    assert match is not None
    return float(match.group(1))


def test_functions() -> dict[str, list[str]]:
    """``name -> [file::name, ...]`` for every test function in the lane's folders."""
    found: dict[str, list[str]] = {}
    for folder in TEST_DIRS:
        for path in sorted((ROOT / folder).rglob("test_*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in tree.body:
                if isinstance(node, ast.FunctionDef) and node.name.startswith("test_"):
                    rel = path.relative_to(ROOT).as_posix()
                    found.setdefault(node.name, []).append(f"{rel}::{node.name}")
    return found


# --------------------------------------------------------------------------- files and rules


def check_files() -> str:
    for folder in TEST_DIRS:
        expect((ROOT / folder / "__init__.py").is_file(), f"{folder}/__init__.py missing")
        expect(list((ROOT / folder).glob("test_*.py")), f"no tests in {folder}")
    for path in (GOLDEN_CONFIG, GOLDEN_METRICS, HANDOFF):
        expect(path.is_file(), f"missing {path.relative_to(ROOT).as_posix()}")
    n = sum(len(v) for v in test_functions().values())
    return f"{len(TEST_DIRS)} test folders with __init__.py, {n} test functions, golden, handoff"


def check_defect_tests() -> str:
    tests = test_functions()
    handoff = HANDOFF.read_text(encoding="utf-8")
    mapped = []
    for defect in DEFECTS:
        prefix = f"test_{defect.lower()}_"
        named = sorted(name for name in tests if name.startswith(prefix))
        expect(named, f"no test named {prefix}* for {defect}")
        refs = re.findall(rf"{defect}(?: \([^)]*\))? -> `(tests/[\w/]+\.py::(\w+))`", handoff)
        expect(refs, f"handoff does not map {defect} -> tests/...::test_name")
        for ref, name in refs:
            expect(ref in tests.get(name, []), f"handoff maps {defect} to {ref}, which is missing")
        mapped.append(f"{defect} {len(named)}")
    return "named test and handoff entry for each: " + ", ".join(mapped)


def check_rules() -> str:
    banned = re.compile(r"pytest\.skip|mark\.skip|skipif|xfail|pragma: no cover|importorskip")
    hits = []
    for folder in TEST_DIRS:
        for path in sorted((ROOT / folder).rglob("*.py")):
            for i, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
                if banned.search(line):
                    hits.append(f"{path.relative_to(ROOT).as_posix()}:{i}")
    expect(not hits, f"skip, xfail or coverage pragma in lane tests: {hits}")
    return "no skip, xfail, importorskip or coverage pragma in the lane's tests"


def check_golden() -> str:
    from kestrel.backtest.runner import run_id_for
    from kestrel.config import load_run_config

    doc = json.loads(GOLDEN_METRICS.read_text(encoding="utf-8"))
    expect(doc.get("schema_version") == 2, "golden metrics.json is not schema 2")
    raw = load_run_config(GOLDEN_CONFIG)
    cfg = raw.with_strategy(raw.strategy.name)  # as kestrel.wiring.resolve_config does
    expect(doc["run_id"] == run_id_for(cfg, cfg.strategy.name), f"stale run id {doc['run_id']}")
    expect(
        doc["validation"]["config_fingerprint"] == cfg.fingerprint(),
        "golden validation is for another config",
    )
    expect(doc["validation"] and doc["validation"]["quick"] is False, "golden has no full verdict")
    expect(doc["verdict"] in ("pass", "caution", "fail"), "golden has no verdict")
    expect(GOLDEN_METRICS.read_bytes().isascii(), "golden file is not ASCII")
    return (
        f"{doc['run_id']}: schema 2, full validation, verdict {doc['verdict']}, "
        f"{doc['n_trades']} fills"
    )


# --------------------------------------------------------------------------- test runs


def check_unit() -> str:
    out = pytest(*UNIT_DIRS, "-m", "unit", "-p", "no:xdist", "-q")
    seconds = seconds_of(out)
    expect(seconds < UNIT_SHARE_S, f"lane unit tests took {seconds:.1f} s")
    return f"serial, random order: {last_line(out)} (whole unit set budget 10 s)"


def check_integration() -> str:
    out = pytest(*INTEGRATION_DIRS, "-m", "integration", "-p", "no:xdist", "-q")
    seconds = seconds_of(out)
    expect(seconds < INTEGRATION_SHARE_S, f"lane integration tests took {seconds:.1f} s")
    return f"serial, random order: {last_line(out)} (whole integration set budget 2 min)"


def check_coverage() -> str:
    with tempfile.TemporaryDirectory(prefix="kestrel-05h-cov-") as tmp:
        report = Path(tmp) / "coverage.json"
        pytest(
            *UNIT_DIRS,
            *INTEGRATION_DIRS,
            "-m",
            "unit or integration",
            "-n",
            "auto",
            "-q",
            "--cov=src/kestrel",
            f"--cov-report=json:{report}",
            "--cov-report=",
        )
        files = json.loads(report.read_text(encoding="utf-8"))["files"]
    parts, low = [], []
    covered = total = 0
    for rel in AREA:
        entry = next((v for k, v in files.items() if Path(k).as_posix().endswith(rel)), None)
        expect(entry is not None, f"{rel} not in the coverage report")
        assert entry is not None
        summary = entry["summary"]
        pct = float(summary["percent_covered"])
        covered += summary["covered_lines"] + summary.get("covered_branches", 0)
        total += summary["num_statements"] + summary.get("num_branches", 0)
        parts.append(f"{Path(rel).name} {pct:.0f}%")
        if pct < COVERAGE_TARGET:
            low.append(f"{rel} {pct:.1f}%")
    expect(not low, f"under {COVERAGE_TARGET:.0f}%: {low}")
    overall = 100.0 * covered / max(total, 1)
    return f"area {overall:.1f}% (target 85%): " + ", ".join(parts)


def check_ci_selection() -> str:
    ci = pytest(*TEST_DIRS, "-m", "unit or integration", "--collect-only", "-q")
    bench = pytest(*TEST_DIRS, "-m", "benchmark", "--collect-only", "-q")
    ci_ids = [line for line in ci.splitlines() if "::" in line]
    bench_ids = [line for line in bench.splitlines() if "::" in line]
    expect(bench_ids and all(i.startswith("tests/benchmark/") for i in bench_ids), "benchmark")
    expect(not any(i.startswith("tests/benchmark/") for i in ci_ids), "benchmark in CI's set")
    return f"CI selection {len(ci_ids)} tests; benchmark selection {len(bench_ids)}"


def check_benchmark() -> str:
    out = pytest("tests/benchmark", "-m", "benchmark", "--benchmark-only", "-q", timeout=900)
    match = re.search(r"test_spec_workload_runs_under_60_seconds\s+([0-9,.]+)", out)
    shown = ""
    if match:
        value = float(match.group(1).replace(",", ""))
        unit = re.search(r"\(time in (\w+)\)", out)
        scale = {"us": 1e-6, "ms": 1e-3, "s": 1.0}.get(unit.group(1) if unit else "s", 1.0)
        shown = f", spec workload {value * scale:.1f} s"
    return f"pytest -m benchmark --benchmark-only: {last_line(out)}{shown} (target 60 s)"


# --------------------------------------------------------------------------- static


def check_ruff() -> str:
    run([uv(), "run", "--frozen", "ruff", "check", *OWNED])
    return "ruff check clean on the lane's files"


def check_format() -> str:
    run([uv(), "run", "--frozen", "ruff", "format", "--check", *OWNED])
    return "ruff format --check clean on the lane's files"


def check_mypy() -> str:
    out = run([uv(), "run", "--frozen", "mypy", "--strict"]).stdout
    return last_line(out)


def check_lint_imports() -> str:
    out = run([uv(), "run", "--frozen", "lint-imports"]).stdout
    kept = re.search(r"Contracts: (\d+) kept, (\d+) broken", out)
    expect(kept is not None and kept.group(2) == "0", "import contracts broken")
    assert kept is not None
    return f"import-linter: {kept.group(1)} kept, 0 broken"


CHECKS: list[tuple[str, Callable[[], str], bool]] = [
    ("files", check_files, False),
    ("defect-tests", check_defect_tests, False),
    ("rules", check_rules, False),
    ("golden", check_golden, False),
    ("unit", check_unit, False),
    ("integration", check_integration, False),
    ("coverage", check_coverage, False),
    ("ci-selection", check_ci_selection, False),
    ("benchmark", check_benchmark, True),
    ("ruff-check", check_ruff, True),
    ("ruff-format", check_format, True),
    ("mypy", check_mypy, True),
    ("lint-imports", check_lint_imports, True),
]
"""``(name, check, slow)``; ``--fast`` skips the slow ones (static checks and the benchmark)."""


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="lane 05h checks")
    parser.add_argument("--fast", action="store_true", help="skip static checks and benchmark")
    args = parser.parse_args(argv)
    failed: list[str] = []
    started = time.perf_counter()
    for name, fn, slow in CHECKS:
        if args.fast and slow:
            print(f"SKIP  {name}: --fast", flush=True)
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
        print(f"checks/05h: FAIL ({', '.join(failed)}) in {total:.1f}s")
        return 1
    print(f"checks/05h: ok in {total:.1f}s")
    return 0


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    sys.exit(main())
