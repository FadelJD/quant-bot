# Brief: run the plans unattended

I won't be watching this run. Execute every plan in plans/ on your own until
the definition of done below is met. Where this brief and the plans disagree,
this brief wins. Where the plans and docs/SPEC.md disagree, the spec wins. A
finished wave is not a stopping point.

## First, before plan 01
1. Save this brief word for word as docs/BRIEF.md and your pre-flight answers
   as docs/PREFLIGHT.md. Create STATUS.md (wave, plan, branch, next command,
   what is parked) and point it at both. Commit and push. A fresh session told
   "Continue from STATUS.md" must be able to resume from the repo alone.
2. Your pre-flight table lists 18 plans but you reported 19 in plans/. Say in
   STATUS.md what the nineteenth is, and if it is a plan, place it in a wave.
3. Commit these amendments into the plans so every lane reads the same thing:
   - One owner per file. A lane that needs a change in a file it doesn't own
     writes the change as a request in its PR, and you apply it after the
     owner's merge. This covers scripts/smoke.py (04b owns, 04a requests) and
     ci.yml (04b owns, 04c requests).
   - Wave 4 order: 04a first, then 04b and 04c.
   - Plan 01 freezes the validation-result data shape in CONTRACTS, so 03c
     can render panels while 03a is still building.
   - src/kestrel/reporting/__init__.py belongs to 02c, then 03c.
   - Add D26 (log lines on stdout break --json, plan 04a) and D27 (CI needs
     uv.lock, plan 01) to the defect register.
   - Every lane commits its "done when" check as scripts/checks/<plan>.py so
     any gate can re-run it.

## Permissions I am giving you
- Create and push develop, main and feat/<plan> branches. Create main once,
  at the current head of claude/new-session-u3eief before plan 01, as the
  base for the final PR. Never push to it again.
- Open PRs into develop and merge them yourself when the wave's gate passes.
- Open one PR from develop into main at the end and leave it open for me.
- Not allowed: merging into main, tagging, publishing a release or a package,
  changing repo settings or GitHub's default branch.
- Push after every commit. Nothing that matters may exist only in the
  container.
- If a branch, PR or merge is still denied after this, try once more and then
  stop trying. Do the same work on claude/new-session-u3eief instead, one
  lane at a time with the gates run locally, and list what was denied in
  STATUS.md.

## How to run the waves
- Plan 01 alone, merged. Then wave 2 as seven lanes, each a subagent in its
  own worktree on feat/<plan>. Same pattern for waves 3 and 4. Plans 05 and
  06 as written. You may split the test writing in 05 by package, but fixes
  to src/ go through you one at a time. If you can't launch isolated
  subagents, run the lanes one after another yourself.
- Give each lane agent its plan file, CONTRACTS, the spec sections it needs
  and the rules in this brief. It knows nothing else.
- You do every merge, one PR at a time. After each merge, run the smoke on
  develop: the commands from your pre-flight answer 7 until scripts/smoke.py
  exists, then that script, plus the committed 7-day paper rehearsal. Don't
  parse --json until D26 is fixed. A red develop gets fixed before anything
  else merges.
- Don't take a lane's word that it is done. Re-run its
  scripts/checks/<plan>.py on develop after the merge.

## Gates
CI can't be fully green before wave 5, because there are no tests until then.
So gates are staged, and plan 01 writes the schedule into CONTRACTS. Plan 01
may edit ci.yml for this; 04b owns it from wave 4.
- From plan 01: lock file, secrets scan, formatting, import check, smoke.
  Plan 01 runs the repo-wide format and safe ruff fixes before any lane
  branches. CI steps not yet enforced stay in the file but don't block.
- As each lane merges: its own packages are clean under ruff, mypy --strict
  and import-linter.
- From plan 05: pytest, the 85% coverage gate, and the 100% gate on backtest,
  risk and validation.
A gate that has been switched on is never switched off.

Keep CI lean. Lanes prove their work locally. CI runs on PRs into develop and
main, with in-progress runs cancelled by a new push. If Actions stops running
(quota or outage), don't wait: gate on the local checks, mark the Windows and
Docker results NOT RUN, and carry on.

## Rules that don't bend
- Paper only. Never loosen the paper-only endpoint allowlist or the run gate,
  and never add a live endpoint. If a plan or a failing check seems to need
  that, park the item for me.
- No keys, accounts or money. Don't ask for secrets and never print one.
- No retries against blocked hosts. Verify provider facts from the installed
  SDK source and GitHub (ccxt's exchange definitions, alpaca-py's base URLs).
  What can't be confirmed that way goes into OWNER_TODO as an owner check.
- Tests assert what the spec says, not what the code happens to do. When a
  test fails, fix the code. Never skip, xfail, delete or weaken a test, lower
  a threshold, or exclude logic from coverage to get green. A coverage
  exclusion needs a one-line reason.
- A defect is closed only when a named test or check would fail if it came
  back. Otherwise it is deferred, with the reason.

## Decisions
Your pre-flight defaults stand, with one change: no tag and no release. Plan
06 stops at release-ready: CHANGELOG, version, wheel built and install-tested,
final PR open with green checks.
The rest as you proposed: seven lanes in wave 2; synthetic fixtures only; drop
OKX from the sandbox allowlist if its demo mode can't be verified offline;
xs_rank behind the ML extra and marked experimental if Windows CI fails;
backtest runs quick validation by default with --no-validate; kestrel run
refuses when there is no verdict at all (log it as stricter than the spec);
rebalance band 0.02, slippage from the previous bar's volume, the first plotly
option under 2 MB; add pytest-randomly and psutil, skip mutmut; spec section
21 as you listed it. Log each one in DECISIONS.md. For anything new, pick the
safer option, log it and keep going.

## When something won't go through
Three attempts per plan item, each logged with what changed. Then park it:
write up what fails and why in STATUS.md and the PR, and carry on with
everything that doesn't depend on it. This includes Windows CI failures. The
"experimental" route is for xs_rank only.

## Definition of done
On the head of develop, all of these pass:
    uv sync --all-extras --frozen
    uv run ruff check . && uv run ruff format --check .
    uv run mypy --strict
    uv run lint-imports
    uv run detect-secrets scan --baseline .secrets.baseline
    uv run python scripts/smoke.py
    uv run pytest -m "unit or integration" --cov --cov-fail-under=85 -n auto
    uv run coverage report --include="src/kestrel/backtest/*,src/kestrel/risk/*,src/kestrel/validation/*" --fail-under=100
    uv run pytest -m benchmark --benchmark-only
    uv run kestrel run --rehearse 7d --config configs/paper_crypto.yaml    (once per strategy)
    uv build    (then install the wheel in a clean folder: kestrel init and the quickstart backtest pass)
And:
- CI on the final PR's head shows all four matrix jobs, the benchmark and the
  Docker build green.
- D01 to D27 are each closed or deferred as defined above.
- The final PR from develop into main is open, and it is the only open PR.

Before you call it done, hand the check to a fresh subagent that has seen none
of the work. It clones develop, runs the commands above, and checks the defect
register against the tests. Fix what it finds.

## When to stop
Stop only when the definition of done is met, or when everything left is
parked. Push STATUS.md first, then send me one closing message: whether the
definition of done was fully met, the PR link, what is parked and why, the
final OWNER_TODO with my start-up steps, the provider facts you couldn't
verify, the defect register, timings and report screenshots.
