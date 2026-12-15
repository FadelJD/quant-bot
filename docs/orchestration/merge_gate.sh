#!/usr/bin/env bash
# Orchestrator merge gate (master index section 6). Usage:
#   docs/orchestration/merge_gate.sh pre  <plan_id> <branch>   # verify branch merged with develop, no push
#   docs/orchestration/merge_gate.sh post <plan_id>            # on develop after the merge
# Prints one line per step and exits non-zero on the first failure.
set -uo pipefail
mode=$1; plan=$2; branch=${3:-}
repo=$(git rev-parse --show-toplevel)
scratch=${KESTREL_SCRATCH:-/tmp/kestrel-gate}
run() { local name=$1; shift; local t0=$SECONDS; if "$@" >"$scratch/$plan-$name.log" 2>&1; then
  echo "PASS $name [$((SECONDS-t0))s]"; else echo "FAIL $name [$((SECONDS-t0))s] see $scratch/$plan-$name.log"; tail -15 "$scratch/$plan-$name.log"; exit 1; fi; }
mkdir -p "$scratch"
git -C "$repo" fetch -q origin
if [ "$mode" = pre ]; then
  wt="$scratch/wt-$plan"; git -C "$repo" worktree remove --force "$wt" 2>/dev/null; rm -rf "$wt"
  git -C "$repo" worktree add -q --detach "$wt" "origin/$branch" || exit 1
  cd "$wt" && git merge -q --no-edit origin/develop || { echo "FAIL merge-conflict"; exit 1; }
else
  cd "$repo" && git checkout -q develop && git merge -q --ff-only origin/develop || exit 1
fi
echo "tree: $(git log --oneline -1)"
run sync uv sync --all-extras --frozen
run secrets-scan bash -c "git ls-files -z | xargs -0 uv run -q detect-secrets-hook --baseline .secrets.baseline"
run ruff-check uv run ruff check .
run ruff-format uv run ruff format --check .
run mypy uv run mypy --strict
run mypy-py311 env UV_PROJECT_ENVIRONMENT="$scratch/venv311" uv run -q -p 3.11 --frozen --all-extras mypy --strict --cache-dir "$scratch/mypycache311"
run lint-imports uv run lint-imports
run smoke uv run python scripts/smoke.py
if [ -f "scripts/checks/$plan.py" ]; then run "checks-$plan" uv run python "scripts/checks/$plan.py"; else echo "FAIL checks-$plan missing"; exit 1; fi
echo "GATE $mode $plan: ok"
