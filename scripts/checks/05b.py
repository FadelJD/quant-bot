"""Re-run every "Done when" check of plan 05 lane B (05b: features and strategies tests).

Standard library plus kestrel only. No network: tools run through ``uv run --frozen --offline``
and every test uses synthetic data or the committed fixtures. One line per check; exit 1 if any
check fails. Run from the repository root (any shell):

    uv run python scripts/checks/05b.py            # everything (about a minute)
    uv run python scripts/checks/05b.py --only coverage   # one check (repeatable)

What it proves (``docs/orchestration/wave5_lane_notes.md``, plan 05 lane B, ``docs/SPEC.md`` 17):
the lane's tests pass in random order; every feature family has its hand-computed 10-row test
and a causality test; each strategy has crafted-frame, bounds and state tests; ``xs_rank`` has
the embargo, determinism, under-30-s and missing-extra tests; D28's strategy half and
``strategies/base.py``'s base ``on_bar`` are tested; coverage of ``features/`` and
``strategies/`` is 85% or more; every ``fix(src):`` commit of the lane names its test and stays
in the lane's area; nothing is skipped, xfailed or excluded from coverage.
"""

from __future__ import annotations

import argparse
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
TEST_DIRS = ("tests/unit/features", "tests/unit/strategies", "tests/integration/strategies")
AREA = ("src/kestrel/features", "src/kestrel/strategies")
HANDOFF = "docs/handoff/05b.md"
OWNED = [*TEST_DIRS, "scripts/checks/05b.py"]
COVERAGE_TARGET = 85.0
UNIT_BUDGET_S = 6.0
"""This lane's share of the 10 s unit budget, with slack for a loaded machine."""
INTEGRATION_BUDGET_S = 90.0
"""This lane's share of the 2 minute integration budget (coverage on, so generous)."""
FAMILIES = (
    "adx",
    "boll",
    "dollar_volume",
    "ema",
    "macd",
    "ret",
    "ret_log",
    "rsi",
    "sma",
    "trend_regime",
    "vol",
    "vol_regime",
    "volz",
    "zscore",
)
NAMED_TESTS = {
    "D28 (strategy half)": [
        "tests/integration/strategies/test_xs_rank_training.py::"
        "test_d28_xs_rank_deep_copies_after_construction",
        "tests/integration/strategies/test_xs_rank_training.py::"
        "test_d28_xs_rank_deep_copies_after_training",
        "tests/integration/strategies/test_strategies_in_engine.py::"
        "test_d28_backtester_reruns_xs_rank_from_a_deep_copy",
    ],
    "strategies/base.py base on_bar": [
        "tests/unit/strategies/test_base.py::test_base_on_bar_must_be_overridden",
    ],
    "xs_rank embargo": [
        "tests/integration/strategies/test_xs_rank_training.py::"
        "test_embargo_on_the_constructed_100_bar_case",
    ],
    "xs_rank determinism": [
        "tests/integration/strategies/test_xs_rank_training.py::"
        "test_same_seed_and_data_give_byte_identical_boosters",
    ],
    "xs_rank under 30 s": [
        "tests/integration/strategies/test_xs_rank_end_to_end.py::"
        "test_default_xs_rank_backtests_the_fixtures_in_under_30_s[fixtures_crypto]",
        "tests/integration/strategies/test_xs_rank_end_to_end.py::"
        "test_default_xs_rank_backtests_the_fixtures_in_under_30_s[fixtures_equities]",
    ],
    "xs_rank missing extra": [
        "tests/unit/strategies/test_xs_rank.py::test_missing_lightgbm_names_the_extra",
        "tests/integration/strategies/test_xs_rank_end_to_end.py::"
        "test_without_the_ml_extra_xs_rank_is_listed_and_names_the_extra",
    ],
    "BarContext ends at ctx.ts": [
        "tests/integration/strategies/test_strategies_in_engine.py::"
        f"test_every_context_ends_at_its_bar_and_targets_stay_in_bounds[{name}]"
        for name in ("sma_cross", "boll_revert", "xs_rank")
    ],
    "state round trip": [
        "tests/integration/strategies/test_strategies_in_engine.py::"
        f"test_a_restart_from_json_state_continues_like_an_uninterrupted_run[{name}]"
        for name in ("sma_cross", "boll_revert", "xs_rank")
    ],
    "crafted frames": [
        "tests/unit/strategies/test_sma_cross.py::test_expected_weights_on_a_crafted_frame",
        "tests/unit/strategies/test_boll_revert.py::test_time_exit_counts_bars_after_the_entry_bar",
        "tests/integration/strategies/test_xs_rank_training.py::"
        "test_retrains_and_rebalances_on_cadence",
    ],
}
"""Each "Done when" item that a specific test proves, by node id (all must pass)."""

SCRATCH: Path
LAST_RUN: dict[str, str] = {}
"""Output of the full lane run, shared by the checks that read it."""


class CheckError(Exception):
    """A check failed; the message is the one-line reason."""


def expect(cond: bool, message: str) -> None:
    if not cond:
        raise CheckError(message)


def uv() -> list[str]:
    path = shutil.which("uv")
    if path is None:
        raise CheckError("uv not on PATH")
    return [path, "run", "--frozen", "--offline"]


def run(cmd: list[str], *, ok_codes: tuple[int, ...] = (0,)) -> subprocess.CompletedProcess[str]:
    """Run from the repo root; raise CheckError with the output tail on an unexpected exit."""
    env = {**os.environ, "NO_COLOR": "1", "PYTHONIOENCODING": "utf-8"}
    env.pop("KESTREL_INTEGRATION", None)  # contract tests never run here
    env.pop("VIRTUAL_ENV", None)
    proc = subprocess.run(
        cmd,
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=1800,
        check=False,
    )
    if proc.returncode not in ok_codes:
        tail = " | ".join((proc.stdout + proc.stderr).strip().splitlines()[-6:])
        shown = " ".join([Path(cmd[0]).stem, *cmd[1:8]])
        raise CheckError(f"`{shown}` exited {proc.returncode}: {tail}")
    return proc


def git(*args: str) -> str:
    return run(["git", *args]).stdout


def owned_test_files() -> list[Path]:
    return sorted(p for d in TEST_DIRS for p in (ROOT / d).glob("*.py"))


# --------------------------------------------------------------------------- files


def check_files() -> str:
    missing = [p for p in [*TEST_DIRS, HANDOFF] if not (ROOT / p).exists()]
    expect(not missing, f"missing: {missing}")
    no_init = [d for d in TEST_DIRS if not (ROOT / d / "__init__.py").is_file()]
    expect(not no_init, f"test folders without __init__.py: {no_init}")
    tests = [p for p in owned_test_files() if p.name.startswith("test_")]
    return f"{len(tests)} test files in {len(TEST_DIRS)} packages; {HANDOFF} present"


def check_no_skip_or_xfail() -> str:
    banned = re.compile(r"pytest\.skip|mark\.skip|skipif|xfail|importorskip|pragma: no cover")
    hits = []
    for path in owned_test_files():
        for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if banned.search(line):
                hits.append(f"{path.relative_to(ROOT).as_posix()}:{n}")
    expect(not hits, f"skip, xfail or coverage pragma in the lane's tests: {hits}")
    return "no skip, xfail, importorskip or coverage pragma in the lane's tests"


def check_no_new_exclusions() -> str:
    """The lane's area carries no coverage pragma (none existed; none may be added)."""
    hits = []
    for area in AREA:
        for path in sorted((ROOT / area).rglob("*.py")):
            for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                if "pragma: no cover" in line:
                    hits.append(f"{path.relative_to(ROOT).as_posix()}:{n}")
    expect(not hits, f"coverage exclusions in the lane's area: {hits}")
    return f"no coverage exclusion in {', '.join(AREA)}"


# --------------------------------------------------------------------------- static


def check_ruff() -> str:
    run([*uv(), "ruff", "check", *OWNED])
    run([*uv(), "ruff", "format", "--check", *OWNED])
    return f"ruff check and ruff format --check clean on {len(OWNED)} owned paths"


def check_mypy() -> str:
    run([*uv(), "mypy", "--strict"])
    run([*uv(), "mypy", "--strict", "--platform", "win32"])
    run([*uv(), "mypy", "--strict", *OWNED])
    return "mypy --strict clean: whole tree (linux, win32) and the lane's tests and script"


def check_lint_imports() -> str:
    out = run([*uv(), "lint-imports"]).stdout
    match = re.search(r"Contracts: (\d+) kept, 0 broken", out)
    expect(match is not None, out.strip()[-200:])
    for contract in (
        "strategies never import execution or live KEPT",
        "numeric layers never import side-effect layers KEPT",
    ):
        expect(contract in out, f"contract not reported kept: {contract}")
    return f"lint-imports: {match.group(1) if match else '?'} contracts kept, 0 broken"


def check_secrets() -> str:
    files = [p.relative_to(ROOT).as_posix() for p in owned_test_files()]
    files += ["scripts/checks/05b.py", HANDOFF]
    run([*uv(), "detect-secrets-hook", "--baseline", ".secrets.baseline", *files])
    return f"detect-secrets clean on the {len(files)} files this lane owns"


# --------------------------------------------------------------------------- collection


def _collected() -> set[str]:
    out = run([*uv(), "pytest", "--collect-only", "-q", "-p", "no:randomly", *TEST_DIRS]).stdout
    return {line.strip() for line in out.splitlines() if "::" in line}


def check_every_family_tested() -> str:
    ids = _collected()
    unit = "tests/unit/features/"
    worked = {
        re.sub(r".*\[(.*)\]$", r"\1", i)
        for i in ids
        if i.startswith(unit + "test_indicators.py::test_worked_example_matches")
    }
    docs = {
        re.sub(r".*\[(.*)\]$", r"\1", i)
        for i in ids
        if i.startswith(unit + "test_indicators.py::test_docstring_worked_table")
    }
    formula = {
        re.sub(r".*\[(.*)\]$", r"\1", i)
        for i in ids
        if i.startswith(unit + "test_indicators.py::test_family_matches_its_formula")
    }
    causal = {
        re.sub(r".*\[(.*)\]$", r"\1", i)
        for i in ids
        if i.startswith(unit + "test_causality.py::test_family_is_causal[")
    }
    sweep = {
        re.sub(r".*\[(.*)\]$", r"\1", i)
        for i in ids
        if "test_pipeline_causality.py::test_family_is_causal_at_its_example_parameters[" in i
    }
    from kestrel.features import FEATURES, parse_feature_name

    expect(set(FEATURES) == set(FAMILIES), f"registry families changed: {sorted(FEATURES)}")
    worked_families = {parse_feature_name(n)[0].family for n in worked}
    for label, got in (
        ("worked example", worked_families),
        ("docstring table", docs),
        ("formula", formula),
        ("causality (unit)", causal),
        ("causality sweep (integration)", sweep),
    ):
        expect(got == set(FAMILIES), f"{label} tests miss {sorted(set(FAMILIES) - got)}")
    return (
        f"{len(FAMILIES)} families x (hand-computed 10-row example, docstring table, formula on "
        f"160 bars, causality unit, causality sweep); {len(ids)} tests collected"
    )


# --------------------------------------------------------------------------- test runs


_UNIT_PROBE = r"""
import sys, time
import pytest
t0 = time.perf_counter()
rc = pytest.main(["-q", "-m", "unit", "-p", "no:xdist", "--randomly-seed=12345",
                  "tests/unit/features", "tests/unit/strategies"])
print("UNIT-RESULT", int(rc), sys.modules.get("lightgbm") is not None,
      round(time.perf_counter() - t0, 2))
"""


def check_unit_tier() -> str:
    out = run([*uv(), "python", "-c", _UNIT_PROBE], ok_codes=(0, 1)).stdout
    match = re.search(r"UNIT-RESULT (\d+) (True|False) ([0-9.]+)", out)
    expect(match is not None, f"no result line: {out.strip()[-300:]}")
    assert match is not None
    rc, lightgbm, seconds = int(match.group(1)), match.group(2) == "True", float(match.group(3))
    summary = [ln for ln in out.splitlines() if " in " in ln and ("passed" in ln or "failed" in ln)]
    expect(rc == 0, f"unit tests failed: {summary[-1] if summary else out[-300:]}")
    expect(not lightgbm, "the unit tier imported LightGBM (keep model tests in integration)")
    expect(seconds < UNIT_BUDGET_S, f"lane unit tests took {seconds:.1f} s (cap {UNIT_BUDGET_S} s)")
    return (
        f"unit tier, serial, seed 12345: {summary[-1].strip('= ') if summary else ''}; "
        f"{seconds:.1f} s; LightGBM not imported"
    )


def _lane_run() -> str:
    if "out" not in LAST_RUN:
        cov_json = SCRATCH / "coverage.json"
        cmd = [
            *uv(),
            "pytest",
            "-m",
            "unit or integration",
            "-p",
            "no:xdist",
            "-rA",
            *[f"--cov={a}" for a in AREA],
            "--cov-report=",
            f"--cov-report=json:{cov_json}",
            *TEST_DIRS,
        ]
        started = time.perf_counter()
        proc = run(cmd, ok_codes=(0, 1))
        LAST_RUN["seconds"] = f"{time.perf_counter() - started:.1f}"
        LAST_RUN["out"] = proc.stdout
        LAST_RUN["rc"] = str(proc.returncode)
        LAST_RUN["coverage"] = cov_json.read_text(encoding="utf-8") if cov_json.is_file() else ""
    return LAST_RUN["out"]


def check_lane_tests_pass() -> str:
    out = _lane_run()
    last = out.strip().splitlines()[-1] if out.strip() else ""
    failed = re.findall(r"^FAILED (\S+)", out, re.M)
    expect(LAST_RUN["rc"] == "0" and not failed, f"failed: {failed[:5]} ({last})")
    expect("passed" in last and "error" not in last and "skipped" not in last, last)
    seconds = float(LAST_RUN["seconds"])
    expect(seconds < INTEGRATION_BUDGET_S, f"lane run took {seconds:.1f} s with coverage")
    return f"unit and integration, random order, coverage on: {last.strip('= ')}"


def check_named_tests() -> str:
    out = _lane_run()
    passed = set(re.findall(r"^PASSED (\S+)", out, re.M))
    missing = [
        f"{label}: {node}"
        for label, nodes in NAMED_TESTS.items()
        for node in nodes
        if node not in passed
    ]
    expect(not missing, f"did not pass: {missing}")
    total = sum(len(v) for v in NAMED_TESTS.values())
    return f"{total} named tests passed ({', '.join(NAMED_TESTS)})"


def _coverage() -> dict[str, object]:
    _lane_run()
    text = LAST_RUN.get("coverage", "")
    expect(bool(text), "no coverage JSON written")
    data: dict[str, object] = json.loads(text)
    return data


def check_coverage() -> str:
    files = _coverage()["files"]
    assert isinstance(files, dict)
    parts = []
    for area in AREA:
        stmts = hits = branches = branch_hits = 0
        for name, entry in files.items():
            if not Path(name).as_posix().startswith(area):
                continue
            s = entry["summary"]
            stmts += s["num_statements"]
            hits += s["covered_lines"]
            branches += s.get("num_branches", 0)
            branch_hits += s.get("covered_branches", 0)
        expect(stmts > 0, f"no coverage data for {area}")
        pct = 100.0 * (hits + branch_hits) / (stmts + branches)
        expect(pct >= COVERAGE_TARGET, f"{area}: {pct:.1f}% < {COVERAGE_TARGET}%")
        parts.append(f"{area.split('/')[-1]} {pct:.1f}%")
    return f"line and branch coverage {', '.join(parts)} (target {COVERAGE_TARGET:.0f}%)"


def check_base_on_bar_covered() -> str:
    """``strategies/base.py``: the base ``on_bar`` raise, once hidden by an exclusion, runs."""
    files = _coverage()["files"]
    assert isinstance(files, dict)
    path = ROOT / "src/kestrel/strategies/base.py"
    lines = path.read_text(encoding="utf-8").splitlines()
    target = next(
        n
        for n, line in enumerate(lines, 1)
        if line.strip() == "raise NotImplementedError" and "def on_bar" in "\n".join(lines[: n - 1])
    )
    entry = next(v for k, v in files.items() if Path(k).as_posix().endswith("strategies/base.py"))
    expect(target in entry["executed_lines"], f"base.py:{target} is not covered")
    return f"strategies/base.py:{target} (base on_bar raises NotImplementedError) is covered"


# --------------------------------------------------------------------------- history


def check_fix_commits() -> str:
    """Each of this lane's ``fix(src):`` commits names an existing test and stays in the area."""
    log = git("log", "--format=%H%x1f%s%x1f%b%x1e", "--", *AREA)
    lane_dirs = tuple(f"{d}/" for d in TEST_DIRS)
    found = []
    for record in log.split("\x1e"):
        if not record.strip():
            continue
        sha, subject, body = [*record.strip("\n").split("\x1f"), "", ""][:3]
        if not subject.startswith("fix(src):"):
            continue
        text = re.sub(r"\s*\n\s*", "", body)  # test ids may wrap across lines
        named = re.findall(r"(tests/[\w/]+\.py)::(test_\w+)", text)
        if not named or not any(path.startswith(lane_dirs) for path, _ in named):
            continue  # another lane's or an earlier wave's fix
        for path, test in named:
            source = (ROOT / path).read_text(encoding="utf-8") if (ROOT / path).is_file() else ""
            expect(f"def {test}(" in source, f"{sha[:8]} names {path}::{test}, not found")
        changed = git("show", "--name-only", "--format=", sha).split()
        outside = [p for p in changed if not p.startswith(AREA)]
        expect(not outside, f"{sha[:8]} changes files outside the lane's area: {outside}")
        found.append(f"{sha[:8]} ({named[0][1]})")
    expect(bool(found), "no fix(src) commit of this lane found (the handoff lists two)")
    return f"{len(found)} fix(src) commits, each naming its test, area only: {'; '.join(found)}"


# --------------------------------------------------------------------------- runner


def _untracked() -> set[str]:
    out = git("status", "--porcelain", "--ignored", "--untracked-files=all")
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


CHECKS: tuple[tuple[str, Callable[[], str]], ...] = (
    ("files", check_files),
    ("no-skip-or-xfail", check_no_skip_or_xfail),
    ("no-new-exclusions", check_no_new_exclusions),
    ("ruff", check_ruff),
    ("mypy", check_mypy),
    ("lint-imports", check_lint_imports),
    ("secrets", check_secrets),
    ("every-family-tested", check_every_family_tested),
    ("unit-tier", check_unit_tier),
    ("lane-tests-pass", check_lane_tests_pass),
    ("named-tests", check_named_tests),
    ("coverage", check_coverage),
    ("base-on-bar-covered", check_base_on_bar_covered),
    ("fix-commits", check_fix_commits),
    ("no-repo-writes", check_no_repo_writes),
)


def main(argv: list[str] | None = None) -> int:
    global SCRATCH, UNTRACKED_BEFORE
    parser = argparse.ArgumentParser(description="plan 05 lane B (05b) done-when checks")
    parser.add_argument("--only", action="append", default=[], help="run only this check")
    args = parser.parse_args(argv)
    unknown = sorted(set(args.only) - {name for name, _ in CHECKS})
    if unknown:
        parser.error(f"unknown check(s) {unknown}")
    UNTRACKED_BEFORE = _untracked()
    failed: list[str] = []
    started = time.perf_counter()
    with tempfile.TemporaryDirectory(prefix="kestrel-check05b-") as tmp:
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
        print(f"checks/05b: FAIL ({', '.join(failed)}) in {total:.1f}s")
        return 1
    print(f"checks/05b: ok in {total:.1f}s")
    return 0


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    sys.exit(main())
