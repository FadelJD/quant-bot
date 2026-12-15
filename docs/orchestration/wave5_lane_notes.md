# Wave 5 lane notes (plan 05: tests and quality gates)

Plan: `plans/2026_11_11_05_test_suite_and_quality_gates.md`. The brief allows splitting test
writing by package; **source fixes go through the orchestrator one at a time**. How that works here:

- A lane that finds a defect writes the test that exposes it (asserting what the spec says), then
  the smallest fix in a **separate commit** whose subject starts `fix(src):` and names the test.
  No other edits under `src/` are allowed in a test lane.
- The orchestrator merges test PRs one at a time and reviews every `fix(src):` commit on its own
  before the merge. If two lanes touch the same source file, the later PR is rebased after the
  earlier merge and its gate re-run.
- Never skip, xfail, delete or weaken a test, lower a threshold, or exclude logic from coverage to
  get green (brief). A coverage exclusion needs a one-line reason in the same comment.

## Step 1: shared setup (one agent, first, alone): `05-setup`
- Owns `tests/conftest.py`, `tests/helpers/`, `tests/fixtures/scenarios/`, the
  `[tool.pytest.ini_options]` and `[tool.coverage.*]` sections of `pyproject.toml` (04b owns the rest
  of the file), `tests/README.md`, `scripts/checks/05.py`, `docs/handoff/05-setup.md`.
- Builds: markers (`unit` default, `integration`, `contract`, `slow`, `benchmark`); a socket guard
  that fails any test opening a network connection; an environment scrubber (`KESTREL_*`, `APCA_*`,
  `*_API_KEY`, `*_TOKEN`) applied to every test; fixtures for synthetic OHLCV, the committed
  fixture data, `SimClock`, `MockAdapter` with YAML scenarios, a temporary project folder
  (`kestrel init`), a `RunConfig` builder; `pytest-randomly` and `-n auto` must both work.
- Adds the missing one-line reasons to existing `# pragma: no cover` lines in `src/` (comment-only
  `fix(src):` commit; list each one). Audits `exclude_lines` in the coverage config and keeps only
  entries with a stated reason (protocol `...` bodies, `TYPE_CHECKING`, the Bitkub stub).
- Leaves one smoke test per marker so `pytest -m "unit or integration"` collects and passes.

## Step 2: package lanes (parallel), each owning `tests/unit/<area>/` and `tests/integration/<area>/`

| Lane | Area (source under test) | Coverage target |
| --- | --- | --- |
| `05a` | data, config, clock, errors, types, logsetup, ledger | 85% |
| `05b` | features, strategies (incl. xs_rank) | 85% |
| `05c` | backtest, reporting/metrics | **100% on `backtest/`** |
| `05d` | risk (incl. the hypothesis property test, 500 examples) | **100% on `risk/`** |
| `05e` | validation (overfit fixture `fail`, random walk never `pass` over 20 seeds, planted drift `pass`) | **100% on `validation/`** |
| `05f` | execution, notify, integrations | 85% |
| `05g` | live (7-day SimClock run per strategy, crash injection, restart, lock, orphans, external halt, parity, dead-man) | 85% |
| `05h` | cli, wiring, reporting html/export, end to end with the golden `metrics.json`, benchmark, wheel smoke | 85% |

Each lane:
- Reads plan 05's lane text for its area (lanes A to F there map onto the table above), the
  relevant handoff notes in `docs/handoff/` (they record the worked numbers, seeds and "the check
  that fails if the defect returns"), and `scripts/checks/<plan>.py` for its area (good patterns).
- Writes one named test per defect it owns in the register (master index section 8), so each
  closed defect has a test that would fail if it came back; lists them in its handoff note.
- Keeps unit tests fast (synthetic data, a few hundred bars): the whole `unit` set must stay under
  10 s on CI, the `integration` set under 2 minutes.
- Measures its own coverage with `uv run pytest tests/unit/<area> tests/integration/<area> --cov=src/kestrel/<pkg> --cov-report=term-missing`.
- Commits `scripts/checks/05<x>.py` (runs its tests and its coverage target) and
  `docs/handoff/05<x>.md`.

## Defect -> named test (brief: a defect is closed only when a named test or check would fail if it came back)

Every lane writes one test per defect below, named `test_dNN_<short_description>`, asserting the
spec's behaviour, and lists `DNN -> tests/...::test_name` in its handoff note. The checks in
`scripts/checks/` already prove each fix; the test makes it permanent in the suite.

| Lane | Defects |
| --- | --- |
| `05a` | D20 (equities gaps vs the NYSE calendar), D23 (partition rewrite and crash safety), D29 (same config, same run id and config dump with Windows-style paths), and the `round_qty` relative-tolerance fix (no lot lost at 500.0, never rounds up) |
| `05b` | D28 strategy half (`xs_rank` deep-copies after construction and after training) |
| `05c` | D03 (round-trip hit rate), D05 engine half (one feature build for many windows), D18 (per-symbol warm-up), D19 (previous-bar volume for fills) |
| `05d` | D02 (no-trade band), D07 (start-of-day equity) |
| `05e` | D05 validation half (one backtester per parameter set), D24 validation half (payload hash ignores `generated_at`), D28 audit half (the recorder clears on restore; `xs_rank` passes the audit) |
| `05f` | D11 (CCXT quote timestamp in UTC), D22 adapter half (Decimal boundary), D12 notifier half (non-blocking sends) |
| `05g` | D06 (read commands never create a database), D12 wiring half, D13 (external halt flattens), D17 (one scheduling path), D21 (live bars through the data layer), D22 runner half |
| `05h` | D01 (report under 5 MB), D04 (`--strategy` picks its own params), D08 (templates in the wheel), D09 (`report --run-id` regenerates), D10 (`data check` reads the real config), D24 report half (byte-identical renders), D25 (mock feed does not refetch), D26 (`--json` is one document) |

Closed by CI gates or check scripts rather than tests (no test needed): D14 (lint and types gate),
D15 (lock, secrets baseline, Docker build job), D16 (docs check), D27 (locked install gate).

## After wave 5 (orchestrator)
Turn on in `ci.yml`: pytest with `--cov-fail-under=85`, the 100% gate on `backtest/`, `risk/`,
`validation/`, and the benchmark job (all present and non-blocking today). A gate once on stays on.
