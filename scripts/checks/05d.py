"""Re-run every "Done when" check of lane 05d (plan 05, lane D, risk half: tests for ``risk/``).

Standard library plus kestrel only. No network. One line per check; exit 1 if any check fails.
Run from the repository root (any shell):

    uv run python scripts/checks/05d.py

Done-when lines and the checks that cover them:

- 100% line and branch coverage of ``src/kestrel/risk/``: ``coverage`` (the unit and property
  tests, then ``coverage report --include="src/kestrel/risk/*" --fail-under=100`` as the definition
  of done runs it) and ``coverage-unit-only`` (the unit tests alone reach it as well).
- The Hypothesis property test with 500 examples, kept out of the unit set: ``property-test``.
- No-trade band, vol-target arithmetic, daily-loss halt on the same bar, drawdown halt, halt
  idempotence and state round trip each have passing tests: ``required-tests``.
- D02 and D07 each have a named test (``test_dNN_*``) listed in the handoff note: ``defect-tests``.
- Each named test fails when its defect comes back, and each ``fix(src)`` test fails without its
  fix: ``mutants`` (re-introduces every defect by monkeypatching, one pytest run each).
- Unit tests fast, in any order and in parallel: ``unit-tests``.
- Never skip, xfail or exclude from coverage: ``no-escape-hatches``.
- Handoff note: ``handoff``. Static checks: ``ruff``, ``mypy``, ``lint-imports``,
  ``secrets-scan``.
"""

from __future__ import annotations

import ast
import os
import re
import shutil
import subprocess
import sys
import tempfile
import textwrap
import time
import traceback
from collections.abc import Callable
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
UNIT = "tests/unit/risk"
PROPERTY = "tests/property"
PROPERTY_FILE = ROOT / PROPERTY / "test_risk_properties.py"
RISK_SRC = ROOT / "src" / "kestrel" / "risk"
HANDOFF = ROOT / "docs" / "handoff" / "05d.md"
OWNED_PY = [UNIT, PROPERTY, "scripts/checks/05d.py"]
BAND = "tests/unit/risk/test_no_trade_band.py::"
MONITOR = "tests/unit/risk/test_engine_monitoring.py::"
HALTS = "tests/unit/risk/test_engine_halts.py::"
STATE = "tests/unit/risk/test_engine_state.py::"
MALFORMED = STATE + "test_load_state_refuses_a_malformed_state_and_changes_nothing"
SIZING = "tests/unit/risk/test_sizing.py::"
LIMITS = "tests/unit/risk/test_apply_limits.py::"
PROP = "tests/property/test_risk_properties.py::"
UNIT_BUDGET_S = 2.0
"""This lane's share of the 10 s unit budget (eight lanes); measured about 0.3 s."""

DEFECT_TESTS = {
    "D02": [
        BAND + "test_d02_drift_inside_the_band_is_not_retraded",
        BAND + "test_d02_constant_targets_on_drifting_prices_trade_rarely",
    ],
    "D07": [
        MONITOR + "test_d07_first_day_start_of_day_is_the_initial_equity",
        MONITOR + "test_d07_new_day_starts_from_the_previous_days_last_equity",
    ],
}

REQUIRED = {
    "property test, 500 examples": [
        PROP + "test_no_post_risk_order_breaches_any_limit",
        PROP + "test_halts_fire_on_the_breaching_mark_and_only_then",
    ],
    "no-trade band": [
        *DEFECT_TESTS["D02"],
        BAND + "test_drift_beyond_the_band_trades_back_to_target",
        BAND + "test_entries_and_exits_always_go_however_small",
        BAND + "test_gross_pressure_defers_a_top_up",
    ],
    "vol-target arithmetic": [
        SIZING + "test_vol_target_two_symbols_by_hand",
        SIZING + "test_vol_target_three_symbols_each_contributes_an_equal_share",
        SIZING + "test_vol_target_scales_the_gross_pro_rata_after_the_cap",
    ],
    "daily-loss halt on the same bar": [
        MONITOR + "test_daily_loss_halt_fires_on_the_same_bar_as_the_crash",
    ],
    "drawdown halt": [
        MONITOR + "test_drawdown_halt_fires_on_the_mark_that_crosses_15_percent",
        MONITOR + "test_drawdown_halt_needs_a_resume",
    ],
    "halt idempotence": [
        HALTS + "test_halting_twice_submits_one_set_of_flatten_orders",
        HALTS + "test_manual_halt_twice_returns_one_breach",
    ],
    "state round trip": [
        STATE + "test_state_round_trips_through_json",
        STATE + "test_a_restored_engine_behaves_like_the_original",
    ],
}

# Each mutant re-introduces one defect inside the pytest process (``pytest_configure`` of a
# plugin module); every test listed with it must then fail.
_MUTANT_HEADER = """
import math
from datetime import date, datetime

import kestrel.risk.engine as E
import kestrel.risk.limits as L
import kestrel.risk.sizing as S
from kestrel.clock import ensure_utc
"""

MUTANTS: dict[str, tuple[str, str, list[str]]] = {
    "d02-band-off": (
        "D02: every drift is re-traded (the no-trade band does nothing)",
        """
        def pytest_configure(config):
            L.no_trade_band = lambda weights, current, *, band, max_gross: (dict(weights), [])
        """,
        DEFECT_TESTS["D02"],
    ),
    "d07-start-of-day": (
        "D07: the start-of-day equity is taken from the mark that opens the day",
        """
        def on_equity(self, ts, equity):
            t, eq = ensure_utc(ts), float(equity)
            day = self.day_of(t)
            if day != self.sod_date:
                self.sod_date, self.sod_equity = day, eq
                if self._halt.halted and self._halt.until_next_day:
                    self._halt = E.HaltState(False)
            self.peak_equity = max(self.peak_equity, eq)
            self.last_equity = eq
            return self._check_limits(t, eq)

        def pytest_configure(config):
            E.RiskEngine.on_equity = on_equity
        """,
        DEFECT_TESTS["D07"],
    ),
    "halt-late": (
        "a breach is seen one mark late (not on the same bar)",
        """
        ORIGINAL = E.RiskEngine.on_equity

        def on_equity(self, ts, equity):
            previous = self.last_equity
            out = ORIGINAL(self, ts, previous)
            self.last_equity = float(equity)
            return out

        def pytest_configure(config):
            E.RiskEngine.on_equity = on_equity
        """,
        [
            MONITOR + "test_daily_loss_halt_fires_on_the_same_bar_as_the_crash",
            MONITOR + "test_drawdown_halt_fires_on_the_mark_that_crosses_15_percent",
            PROP + "test_halts_fire_on_the_breaching_mark_and_only_then",
        ],
    ),
    "halt-twice": (
        "a second breach while halted halts again (and would flatten again)",
        """
        def trip(self, breach):
            self._halt = E.HaltState(
                True, breach.reason, breach.ts, breach.until_next_day, breach.kind
            )
            self.breaches.append((breach.ts, breach.reason))
            self.breach_log.append(breach)
            return True

        def pytest_configure(config):
            E.RiskEngine._trip = trip
        """,
        [
            HALTS + "test_halting_twice_submits_one_set_of_flatten_orders",
            HALTS + "test_manual_halt_twice_returns_one_breach",
            PROP + "test_halts_fire_on_the_breaching_mark_and_only_then",
        ],
    ),
    "vol-target-without-n": (
        "vol_target forgets to split target_vol across the n symbols",
        """
        def weights(targets, vols, *, target_vol, max_weight):
            out = {}
            for s, raw in targets.items():
                if raw > 0:
                    v = vols.get(s)
                    unknown = v is None or math.isnan(v) or v <= 0
                    out[s] = min(raw if unknown else target_vol / v, max_weight)
            return out

        def pytest_configure(config):
            S.vol_target_weights = weights
            L.vol_target_weights = weights
        """,
        [
            SIZING + "test_vol_target_two_symbols_by_hand",
            SIZING + "test_vol_target_three_symbols_each_contributes_an_equal_share",
        ],
    ),
    "state-loses-the-day": (
        "a restart loses the trading day, so the start of day restarts from the last equity",
        """
        ORIGINAL = E.RiskEngine.load_state

        def load_state(self, state):
            ORIGINAL(self, state)
            self.sod_date = None

        def pytest_configure(config):
            E.RiskEngine.load_state = load_state
        """,
        [
            STATE + "test_state_round_trips_through_json",
            STATE + "test_a_restart_keeps_the_start_of_day_so_a_crash_after_it_still_halts",
        ],
    ),
    "fix-gross-fit-off": (
        "fix(src) 1 undone: buys fill the gross while an unsellable sell is dropped",
        """
        def pytest_configure(config):
            L._fit_buys_to_gross = lambda orders, **kwargs: (list(orders), [])
        """,
        [
            LIMITS + "test_unsellable_dust_never_lets_buys_breach_the_gross_limit",
            LIMITS + "test_a_dropped_partial_sell_never_lets_buys_breach_the_gross_limit",
            LIMITS + "test_buys_too_small_after_the_gross_cut_are_dropped",
            PROP + "test_no_post_risk_order_breaches_any_limit",
        ],
    ),
    "fix-load-state-half-applied": (
        "fix(src) 2 undone: load_state as it was (assigns before parsing, other exceptions)",
        """
        def load_state(self, state):
            version = state.get("schema_version")
            if version != E.STATE_SCHEMA_VERSION:
                raise ValueError(f"risk state schema_version {version!r}")
            h = state.get("halt") or {}
            since = h.get("since")
            halt = (
                E.HaltState(
                    True,
                    str(h.get("reason", "")),
                    ensure_utc(datetime.fromisoformat(str(since))) if since else None,
                    bool(h.get("until_next_day", False)),
                    E._kind(h.get("kind")),
                )
                if h.get("halted")
                else E.HaltState(False)
            )
            sod_date = state.get("sod_date")
            log = [E.Breach.from_dict(dict(b)) for b in state.get("breaches", [])]
            self.peak_equity = float(state["peak_equity"])
            self.sod_equity = float(state["sod_equity"])
            self.last_equity = float(state["last_equity"])
            self.sod_date = date.fromisoformat(str(sod_date)) if sod_date else None
            self._halt = halt
            self.consecutive_adapter_errors = int(state.get("consecutive_adapter_errors", 0))
            self.stale_skips = int(state.get("stale_skips", 0))
            self.clamped_shorts = int(state.get("clamped_shorts", 0))
            self.breach_log = log
            self.breaches = [(b.ts, b.reason) for b in log]

        def pytest_configure(config):
            E.RiskEngine.load_state = load_state
        """,
        [
            MALFORMED + "[sod-date]",
            MALFORMED + "[peak-nan]",
            MALFORMED + "[halt-not-a-mapping]",
        ],
    ),
    "fix-non-finite-start": (
        "fix(src) 3 undone: a NaN starting or recorded equity is accepted",
        """
        def pytest_configure(config):
            E._finite = lambda value, what: float(value)
        """,
        [
            MONITOR + "test_a_non_finite_start_or_seed_equity_is_refused[nan]",
        ],
    ),
}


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
    if proc.returncode not in ok:
        tail = " | ".join((proc.stdout + proc.stderr).strip().splitlines()[-6:])
        shown = " ".join([Path(cmd[0]).stem, *cmd[1:7]])
        raise CheckError(f"`{shown}` exited {proc.returncode}: {tail}")
    return proc


def pytest(*args: str, env: dict[str, str] | None = None, ok: tuple[int, ...] = (0,)) -> str:
    return run([uv(), "run", "pytest", *args], env=env, ok=ok).stdout


def _summary_seconds(output: str) -> float:
    match = re.search(r" in ([0-9.]+)s", output.strip().splitlines()[-1])
    expect(match is not None, f"no timing in: {output.strip().splitlines()[-1]}")
    assert match is not None
    return float(match.group(1))


def _test_names(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    return {
        node.name
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef) and node.name.startswith("test_")
    }


def _passed(output: str) -> set[str]:
    return set(re.findall(r"^PASSED (\S+)", output, re.MULTILINE))


def _failed(output: str) -> set[str]:
    return set(re.findall(r"^FAILED (\S+?)(?: - |$)", output, re.MULTILINE))


# --------------------------------------------------------------------------- checks


def check_files() -> str:
    for folder in (UNIT, PROPERTY):
        expect((ROOT / folder / "__init__.py").is_file(), f"{folder}/__init__.py missing")
    tests = sorted((ROOT / UNIT).glob("test_*.py"))
    expect(len(tests) >= 7, f"only {len(tests)} test files in {UNIT}")
    expect(PROPERTY_FILE.is_file(), f"{PROPERTY_FILE.relative_to(ROOT)} missing")
    return f"{len(tests)} unit test files, the property test, __init__.py in both folders"


def check_unit_tests() -> str:
    serial = pytest(UNIT, "-m", "unit", "-p", "no:xdist", "--randomly-seed=2026", "-q")
    seconds = _summary_seconds(serial)
    expect(seconds < UNIT_BUDGET_S, f"risk unit tests took {seconds:.2f} s (lane budget 2 s)")
    expect(" passed" in serial.strip().splitlines()[-1], serial.strip().splitlines()[-1])
    parallel = pytest(UNIT, PROPERTY, "-m", "unit or integration", "-n", "auto")
    expect("Using --randomly-seed=" in parallel, "pytest-randomly is not active")
    return (
        f"serial seed 2026: {serial.strip().splitlines()[-1]}; "
        f"-n auto, random order: {parallel.strip().splitlines()[-1].strip('= ')}"
    )


def check_property_test() -> str:
    tree = ast.parse(PROPERTY_FILE.read_text(encoding="utf-8"))
    found: dict[str, int] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name.startswith("test_"):
            for dec in node.decorator_list:
                if isinstance(dec, ast.Call) and getattr(dec.func, "id", "") == "settings":
                    for kw in dec.keywords:
                        value = kw.value.value if isinstance(kw.value, ast.Constant) else None
                        if kw.arg == "max_examples" and isinstance(value, int):
                            found[node.name] = value
    limits = found.get("test_no_post_risk_order_breaches_any_limit")
    expect(limits == 500, f"limits property has max_examples={limits}, expected 500")
    out = pytest(PROPERTY, "-m", "integration and slow", "-p", "no:randomly", "-rA")
    passed = {name.split("::")[-1] for name in _passed(out)}
    expect(set(found) <= passed, f"property tests passed: {sorted(passed)}")
    unit = pytest(PROPERTY, "-m", "unit", "-q", ok=(5,))  # 5: nothing collected
    expect("no tests ran" in unit or "deselected" in unit, unit.strip()[-120:])
    return (
        f"max_examples {found}; integration tier, slow, none in the unit set; "
        f"passed in {_summary_seconds(out):.1f} s"
    )


def _coverage(paths: list[str], tmp: Path, name: str) -> str:
    env = {"COVERAGE_FILE": str(tmp / f".coverage.{name}")}
    pytest(*paths, "--cov=src/kestrel/risk", "--cov-branch", "--cov-report=", "-q", env=env)
    report = run(
        [
            uv(),
            "run",
            "coverage",
            "report",
            "--include=src/kestrel/risk/*",
            "--fail-under=100",
            "--show-missing",
        ],
        env=env,
    ).stdout
    total = next((ln for ln in report.splitlines() if ln.startswith("TOTAL")), "")
    expect(total.rstrip().endswith("100%"), f"risk coverage: {total}")
    files = sum(1 for ln in report.splitlines() if "src/kestrel/risk/" in ln.replace("\\", "/"))
    expect(files == 5, f"coverage report lists {files} risk files, expected 5")
    return total


def check_coverage() -> str:
    with tempfile.TemporaryDirectory(prefix="kestrel-check05d-") as tmp:
        total = _coverage([UNIT, PROPERTY], Path(tmp), "all")
    return f'coverage report --include="src/kestrel/risk/*" --fail-under=100 (branch): {total}'


def check_coverage_unit_only() -> str:
    with tempfile.TemporaryDirectory(prefix="kestrel-check05d-") as tmp:
        total = _coverage([UNIT], Path(tmp), "unit")
    return f"unit tests alone, line and branch: {total}"


def check_required_tests() -> str:
    ids = sorted({t for tests in REQUIRED.values() for t in tests})
    out = pytest(*ids, "-p", "no:randomly", "-rA")
    passed = _passed(out)
    missing = [t for t in ids if t not in passed]
    expect(not missing, f"did not pass: {missing}")
    return "; ".join(f"{what} ({len(tests)})" for what, tests in REQUIRED.items())


def check_defect_tests() -> str:
    note = HANDOFF.read_text(encoding="utf-8") if HANDOFF.is_file() else ""
    for defect, tests in DEFECT_TESTS.items():
        for test in tests:
            path, name = test.split("::")
            expect(name.startswith(f"test_{defect.lower()}_"), f"{name} is not test_{defect}_*")
            expect(name in _test_names(ROOT / path), f"{test} does not exist")
            expect(f"{defect} -> {test}" in note, f"handoff does not list `{defect} -> {test}`")
    return ", ".join(f"{d}: {len(t)} named tests" for d, t in DEFECT_TESTS.items())


def check_mutants() -> str:
    lines: list[str] = []
    with tempfile.TemporaryDirectory(prefix="kestrel-check05d-mutants-") as tmp:
        for name, (what, body, tests) in MUTANTS.items():
            module = f"mutant_{name.replace('-', '_')}"
            source = _MUTANT_HEADER + textwrap.dedent(body)
            (Path(tmp) / f"{module}.py").write_text(source, encoding="utf-8")
            path = os.pathsep.join([tmp, os.environ.get("PYTHONPATH", "")])
            out = pytest(
                *tests,
                "-p",
                module,
                "-p",
                "no:randomly",
                "-q",
                "-rf",
                env={"PYTHONPATH": path},
                ok=(1,),
            )
            failed = _failed(out)
            survived = [t for t in tests if t not in failed]
            expect(not survived, f"{name} ({what}): still passing {survived}")
            lines.append(name)
    return f"{len(lines)} defects re-introduced, every listed test failed: {', '.join(lines)}"


ESCAPES = re.compile(r"pytest\.skip|mark\.skip|skipif|xfail|importorskip|pragma: no cover")


def check_no_escape_hatches() -> str:
    files = [
        *(ROOT / UNIT).glob("*.py"),
        *(ROOT / PROPERTY).glob("*.py"),
        *RISK_SRC.glob("*.py"),
    ]
    hits = [
        f"{p.relative_to(ROOT)}:{i}"
        for p in files
        for i, line in enumerate(p.read_text(encoding="utf-8").splitlines(), start=1)
        if ESCAPES.search(line)
    ]
    expect(not hits, f"skip, xfail or coverage pragma at {hits}")
    return f"no skip, xfail or coverage pragma in {len(files)} files (tests and src/kestrel/risk)"


HEADINGS = (
    "Summary line",
    "Done",
    "Not done and why",
    "Defects closed",
    "Contract changes",
    "Dependency requests",
    "Owner decisions",
    "Requests for other owners",
    "Decisions",
    "Smoke gate",
)


def check_handoff() -> str:
    expect(HANDOFF.is_file(), f"{HANDOFF.relative_to(ROOT)} missing")
    text = HANDOFF.read_text(encoding="utf-8")
    missing = [h for h in HEADINGS if h not in text]
    expect(not missing, f"handoff note lacks {missing}")
    expect(text.count("fix(src)") >= 3, "handoff note does not list the fix(src) commits")
    return "docs/handoff/05d.md has the template headings and lists D02, D07 and 3 fixes"


def check_ruff() -> str:
    targets = [*OWNED_PY, "src/kestrel/risk"]
    run([uv(), "run", "ruff", "check", *targets])
    run([uv(), "run", "ruff", "format", "--check", *targets])
    run([uv(), "run", "ruff", "check", "."])
    run([uv(), "run", "ruff", "format", "--check", "."])
    return "ruff check and ruff format --check clean (owned files and the whole tree)"


def check_mypy() -> str:
    run([uv(), "run", "mypy", "--strict"])
    run([uv(), "run", "mypy", "--strict", *OWNED_PY])
    return "mypy --strict clean: whole tree and this lane's tests and script"


def check_lint_imports() -> str:
    out = run([uv(), "run", "lint-imports"]).stdout
    match = re.search(r"Contracts: (\d+) kept, 0 broken", out)
    expect(match is not None, out.strip()[-200:])
    assert match is not None
    return f"lint-imports: {match.group(1)} contracts kept, 0 broken"


def check_secrets_scan() -> str:
    files = [
        str(p.relative_to(ROOT))
        for folder in (UNIT, PROPERTY, "src/kestrel/risk")
        for p in sorted((ROOT / folder).glob("*.py"))
    ]
    files += ["scripts/checks/05d.py", str(HANDOFF.relative_to(ROOT))]
    run([uv(), "run", "detect-secrets-hook", "--baseline", ".secrets.baseline", *files])
    return f"detect-secrets clean on {len(files)} files (this lane's and src/kestrel/risk)"


CHECKS: list[tuple[str, Callable[[], str]]] = [
    ("files", check_files),
    ("unit-tests", check_unit_tests),
    ("property-test", check_property_test),
    ("coverage", check_coverage),
    ("coverage-unit-only", check_coverage_unit_only),
    ("required-tests", check_required_tests),
    ("defect-tests", check_defect_tests),
    ("mutants", check_mutants),
    ("no-escape-hatches", check_no_escape_hatches),
    ("handoff", check_handoff),
    ("ruff", check_ruff),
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
        print(f"checks/05d: FAIL ({', '.join(failed)}) in {total:.1f}s")
        return 1
    print(f"checks/05d: ok in {total:.1f}s")
    return 0


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    sys.exit(main())
