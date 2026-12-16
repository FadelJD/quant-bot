"""Re-run every "Done when" check of plan 05 lane E, live part (lane 05g: ``src/kestrel/live/``).

Standard library plus kestrel only. No network: every loop in these tests runs on ``SimClock`` and
``MockAdapter``. One line per check; exit 1 if any check fails. From the repository root:

    uv run python scripts/checks/05g.py
    uv run python scripts/checks/05g.py --fast    # skip the coverage run, mypy and lint-imports

What it proves:

- the named tests the lane brief requires exist and are collected (``named-tests``): a full
  7-day ``SimClock`` + ``MockAdapter`` run per strategy, a crash after every cycle step,
  restart after missed bars, the lock, orphaned orders, the external halt, the parity monitor on
  a planted mismatch, the dead-man alert, and one ``test_dNN_*`` per defect this lane owns
  (D06, D12, D13, D17, D21, D22) plus D29's live half;
- the handoff note maps each defect to its test (``handoff``);
- no test is skipped or xfailed, nothing is excluded from coverage, no real adapter is built
  (``no-skip-no-exclusion``, ``never-real``);
- source changes are separate ``fix(src):`` commits under ``src/kestrel/live/`` that name a test
  (``src-fixes``);
- tiers and budgets: the unit tests run serially in a fraction of the unit tier's 10 s, the
  integration tests serially under 2 minutes (``tiers``, ``unit``, ``integration``);
- line and branch coverage of ``src/kestrel/live`` is at least 85% with random order and
  ``-n auto`` (``coverage``); nothing is written into the repository (``no-repo-writes``);
- static checks: ruff, ruff format, mypy --strict (whole tree and these tests), lint-imports.
"""

from __future__ import annotations

import argparse
import ast
import os
import re
import shutil
import subprocess
import sys
import time
import traceback
from collections.abc import Callable
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
UNIT = ROOT / "tests" / "unit" / "live"
INTEGRATION = ROOT / "tests" / "integration" / "live"
HANDOFF = ROOT / "docs" / "handoff" / "05g.md"
SCRIPT = ROOT / "scripts" / "checks" / "05g.py"
COVERAGE_TARGET = 85.0
UNIT_BUDGET_S = 10.0
INTEGRATION_BUDGET_S = 120.0

UT, IT = "tests/unit/live/", "tests/integration/live/"
REQUIRED: dict[str, list[str]] = {
    "7-day run per strategy": [
        f"{IT}test_seven_day_runs.py::test_a_simulated_week_ends_clean_and_matches_the_broker[{s}]"
        for s in ("sma_cross", "boll_revert", "xs_rank")
    ],
    "crash between every pair of steps": [
        f"{IT}test_crash_restart.py::test_a_crash_between_cycle_steps_leaves_consistent_state"
        f"[after-{p}]"
        for p in ("1", "2", "3", "4", "5", "persist", "6", "7")
    ],
    "restart after missed bars": [
        f"{IT}test_crash_restart.py::"
        "test_restart_after_missed_bars_reconciles_first_and_does_not_replay"
    ],
    "lock blocks a second instance": [
        f"{IT}test_instance_lock.py::test_a_second_runner_on_the_same_database_is_refused",
        f"{IT}test_instance_lock.py::"
        "test_another_process_holding_the_lock_blocks_a_start_until_it_stops",
        f"{UT}test_lock.py::test_a_second_lock_in_the_same_process_is_refused",
    ],
    "orphaned open order": [
        f"{IT}test_orphans.py::test_stale_orphans_are_cancelled_and_unknown_kestrel_orders_too",
        f"{IT}test_orphans.py::test_an_orphan_that_filled_while_the_process_was_down_is_recorded",
    ],
    "external halt flattens": [
        f"{IT}test_halts.py::test_d13_external_halt_flattens_on_the_next_cycle"
    ],
    "parity on a planted mismatch": [
        f"{IT}test_monitors.py::test_the_parity_monitor_fires_on_a_planted_mismatch",
        f"{UT}test_parity.py::test_the_monitor_fires_on_a_planted_mismatch",
    ],
    "dead-man alert": [
        f"{IT}test_monitors.py::test_the_dead_man_thread_alerts_while_a_cycle_hangs",
        f"{IT}test_monitors.py::test_heartbeat_and_dead_man_follow_completed_cycles",
    ],
}
DEFECTS: dict[str, list[str]] = {
    "D06": [
        f"{IT}test_read_commands.py::test_d06_read_commands_never_create_a_database",
        f"{UT}test_state.py::test_d06_read_modes_never_create_a_database",
    ],
    "D12": [f"{IT}test_telegram_wiring.py::test_d12_serve_wires_the_telegram_bot"],
    "D13": [f"{IT}test_halts.py::test_d13_external_halt_flattens_on_the_next_cycle"],
    "D17": [f"{IT}test_scheduling.py::test_d17_one_scheduling_path"],
    "D21": [f"{IT}test_data_layer.py::test_d21_live_bars_come_through_the_data_layer"],
    "D22": [
        f"{IT}test_decimal_boundary.py::test_d22_runner_keeps_decimals_at_the_boundary",
        f"{UT}test_state.py::test_d22_money_round_trips_as_decimal_text",
    ],
    "D29": [f"{UT}test_runner_parts.py::test_d29_live_store_config_row_is_portable"],
    # Found by 05g, fixed by the orchestrator after the merge.
    "D30": [
        f"{UT}test_d30_snapshot.py::test_d30_adapter_error_after_a_fill_persists_post_trade_positions",
        f"{UT}test_d30_snapshot.py::test_d30_failed_reread_after_an_adapter_error_marks_the_snapshot_stale",
        f"{UT}test_d30_snapshot.py::test_d30_failed_reread_after_a_halt_flatten_persists_post_trade_positions",
    ],
    "D31": [
        f"{IT}test_d31_rehearse_models.py::test_d31_rehearse_keeps_xs_rank_models_in_its_own_folder"
    ],
}
REAL_ADAPTERS = {"CcxtAdapter", "AlpacaAdapter", "build_adapter", "PtbTransport", "BitkubAdapter"}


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


def run(cmd: list[str], *, ok_codes: tuple[int, ...] = (0,)) -> subprocess.CompletedProcess[str]:
    """Run a command from the repo root; raise CheckError with the output tail on failure."""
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
        shown = " ".join([Path(cmd[0]).stem, *cmd[1:7]])
        raise CheckError(f"`{shown}` exited {proc.returncode}: {tail}")
    return proc


def pytest(*args: str) -> str:
    return run([uv(), "run", "--frozen", "pytest", *args]).stdout


def owned_tests() -> list[Path]:
    return sorted([*UNIT.glob("*.py"), *INTEGRATION.glob("*.py")])


def last_line(out: str) -> str:
    return out.strip().splitlines()[-1].strip("= ")


def seconds(out: str) -> float:
    match = re.search(r" in ([0-9.]+)s", last_line(out))
    expect(match is not None, f"no timing in: {last_line(out)}")
    assert match is not None
    return float(match.group(1))


_COLLECTED: list[str] = []


def collected() -> list[str]:
    if not _COLLECTED:
        out = pytest(str(UNIT), str(INTEGRATION), "--collect-only", "-q", "-p", "no:randomly")
        _COLLECTED.extend(line for line in out.splitlines() if "::" in line)
    return _COLLECTED


# --------------------------------------------------------------------------- checks


def check_files() -> str:
    for path in (UNIT / "__init__.py", INTEGRATION / "__init__.py", HANDOFF, SCRIPT):
        expect(path.is_file(), f"missing {path.relative_to(ROOT)}")
    tests = [p for p in owned_tests() if p.name.startswith("test_")]
    expect(len(tests) >= 20, f"only {len(tests)} test files")
    return f"{len(tests)} test files in tests/unit/live and tests/integration/live, both packages"


def check_named_tests() -> str:
    have = set(collected())
    missing = [
        node
        for nodes in (*REQUIRED.values(), *DEFECTS.values())
        for node in nodes
        if node not in have and not any(h.startswith(node + "[") for h in have)
    ]
    expect(not missing, f"not collected: {missing}")
    return (
        f"{len(have)} tests collected; every required item ({len(REQUIRED)}) and defect "
        f"({', '.join(DEFECTS)}) has its named test"
    )


def check_handoff() -> str:
    text = HANDOFF.read_text(encoding="utf-8")
    headings = (
        "Summary line (goes to BUILD_LOG):",
        "Done",
        "Not done and why",
        "Defects closed",
        "Contract changes",
        "Dependency requests",
        "Owner decisions",
        "Smoke gate",
        "Requests for other owners",
        "Decisions",
    )
    missing = [h for h in headings if h not in text]
    expect(not missing, f"handoff lacks {missing}")
    for defect, nodes in DEFECTS.items():
        for node in nodes:
            expect(f"{defect} -> {node}" in text, f"handoff does not map {defect} -> {node}")
    return f"docs/handoff/05g.md has the template headings and maps {len(DEFECTS)} defects"


def _calls(tree: ast.AST) -> set[str]:
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            func = node.func
            names.add(func.id if isinstance(func, ast.Name) else getattr(func, "attr", ""))
    return names


def check_no_skip_no_exclusion() -> str:
    bad = []
    for path in owned_tests():
        text = path.read_text(encoding="utf-8")
        tree = ast.parse(text)
        attrs = {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
        for word in ("skip", "skipif", "xfail", "importorskip"):
            if word in attrs:
                bad.append(f"{path.name}: {word}")
        if "pragma: no cover" in text:
            bad.append(f"{path.name}: pragma")
    diff = run(["git", "diff", "origin/develop...HEAD", "--", "src", "pyproject.toml"]).stdout
    added = [ln for ln in diff.splitlines() if ln.startswith("+") and "pragma: no cover" in ln]
    expect(not bad and not added, f"skips, xfails or exclusions: {bad + added}")
    return "no skip, skipif, xfail or importorskip; no coverage exclusion added anywhere"


def check_never_real() -> str:
    offenders = []
    for path in owned_tests():
        tree = ast.parse(path.read_text(encoding="utf-8"))
        used = _calls(tree) & REAL_ADAPTERS
        if used:
            offenders.append(f"{path.name}: {sorted(used)}")
    expect(not offenders, f"a test builds a real adapter: {offenders}")
    rehearse = (INTEGRATION / "test_rehearse.py").read_text(encoding="utf-8")
    expect("no_real_adapter" in rehearse, "the rehearsal tests lost their real-adapter tripwire")
    return "no test calls a real adapter, the adapter factory or the PTB transport"


def check_src_fixes() -> str:
    log = run(["git", "log", "--format=%H%x00%s%x00%b%x1e", "origin/develop..HEAD"]).stdout.split(
        "\x1e"
    )
    fixes = []
    for entry in (e.strip() for e in log):
        if not entry:
            continue
        sha, subject, body = entry.split("\x00", 2)
        files = run(["git", "show", "--name-only", "--format=", sha]).stdout.split()
        src = [f for f in files if f.startswith("src/")]
        if not src:
            continue
        expect(
            subject.startswith("fix(src):"), f"{sha[:8]} changes src/ without fix(src): {subject}"
        )
        expect(
            all(f.startswith("src/kestrel/live/") for f in src),
            f"{sha[:8]} touches source outside src/kestrel/live/: {src}",
        )
        expect(len(src) == len(files), f"{sha[:8]} mixes source and test changes")
        expect("test_" in body or "test_" in subject, f"{sha[:8]} does not name a test")
        fixes.append(sha[:8])
    return f"{len(fixes)} fix(src) commit(s), each separate, under src/kestrel/live/, naming a test"


def check_tiers() -> str:
    every = collected()
    units = [n for n in every if n.startswith(UT)]
    integ = [n for n in every if n.startswith(IT)]
    out_u = pytest(str(UNIT), "-m", "unit", "--collect-only", "-q", "-p", "no:randomly")
    out_i = pytest(
        str(INTEGRATION), "-m", "integration", "--collect-only", "-q", "-p", "no:randomly"
    )
    expect(len([ln for ln in out_u.splitlines() if "::" in ln]) == len(units), "unit tier")
    expect(len([ln for ln in out_i.splitlines() if "::" in ln]) == len(integ), "integration tier")
    return f"{len(units)} unit and {len(integ)} integration tests, each in its folder's tier"


def check_unit() -> str:
    out = pytest(str(UNIT), "-p", "no:xdist", "--randomly-seed=2026", "-q")
    took = seconds(out)
    expect("failed" not in last_line(out) and "error" not in last_line(out), last_line(out))
    expect(took < UNIT_BUDGET_S, f"{took:.1f} s")
    return f"serial, seed 2026: {last_line(out)} (unit tier budget {UNIT_BUDGET_S:.0f} s)"


def check_integration() -> str:
    out = pytest(str(INTEGRATION), "-p", "no:xdist", "--randomly-seed=2027", "-q")
    took = seconds(out)
    expect("failed" not in last_line(out) and "error" not in last_line(out), last_line(out))
    expect(took < INTEGRATION_BUDGET_S, f"integration folder took {took:.1f} s")
    return f"serial, seed 2027: {last_line(out)} (budget 2 min)"


def check_coverage() -> str:
    out = pytest(
        str(UNIT),
        str(INTEGRATION),
        "-n",
        "auto",
        "-q",
        "--cov=src/kestrel/live",
        "--cov-branch",
        "--cov-report=term",
        f"--cov-fail-under={COVERAGE_TARGET}",
    )
    match = re.search(r"^TOTAL\s.*?(\d+(?:\.\d+)?)%\s*$", out, re.M)
    expect(match is not None, "no coverage total")
    assert match is not None
    total = float(match.group(1))
    expect(total >= COVERAGE_TARGET, f"coverage {total}% < {COVERAGE_TARGET}%")
    return f"src/kestrel/live line+branch coverage {total:.0f}% (target 85%), -n auto, random order"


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


def check_ruff() -> str:
    paths = [str(UNIT), str(INTEGRATION), str(SCRIPT)]
    run([uv(), "run", "--frozen", "ruff", "check", *paths])
    run([uv(), "run", "--frozen", "ruff", "format", "--check", *paths])
    return "ruff check and ruff format --check clean on the lane's files"


def check_mypy() -> str:
    run([uv(), "run", "--frozen", "mypy", "--strict"])
    run([uv(), "run", "--frozen", "mypy", "--strict", str(UNIT), str(INTEGRATION), str(SCRIPT)])
    return "mypy --strict clean on the whole tree and on the lane's tests and script"


def check_lint_imports() -> str:
    out = run([uv(), "run", "--frozen", "lint-imports"]).stdout
    match = re.search(r"Contracts: (\d+) kept, 0 broken", out)
    expect(match is not None, out.strip()[-200:])
    assert match is not None
    return f"lint-imports: {match.group(1)} contracts kept, 0 broken"


CHECKS: list[tuple[str, Callable[[], str], bool]] = [
    ("files", check_files, False),
    ("named-tests", check_named_tests, False),
    ("handoff", check_handoff, False),
    ("no-skip-no-exclusion", check_no_skip_no_exclusion, False),
    ("never-real", check_never_real, False),
    ("src-fixes", check_src_fixes, False),
    ("tiers", check_tiers, False),
    ("unit", check_unit, False),
    ("integration", check_integration, False),
    ("coverage", check_coverage, True),
    ("no-repo-writes", check_no_repo_writes, False),
    ("ruff", check_ruff, False),
    ("mypy", check_mypy, True),
    ("lint-imports", check_lint_imports, True),
]


def main(argv: list[str] | None = None) -> int:
    global UNTRACKED_BEFORE
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--fast", action="store_true", help="skip coverage, mypy, lint-imports")
    parser.add_argument("--only", default="", help="comma-separated check names")
    args = parser.parse_args(argv)
    only = {n.strip() for n in args.only.split(",") if n.strip()}
    UNTRACKED_BEFORE = _untracked()
    failed: list[str] = []
    started = time.perf_counter()
    for name, fn, slow in CHECKS:
        if (only and name not in only) or (args.fast and slow and not only):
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
        print(f"checks/05g: FAIL ({', '.join(failed)}) in {total:.1f}s")
        return 1
    print(f"checks/05g: ok in {total:.1f}s")
    return 0


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    sys.exit(main())
