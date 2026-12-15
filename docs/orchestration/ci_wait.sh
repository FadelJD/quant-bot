#!/usr/bin/env bash
# Wait until every CI check run on a PR's head commit has completed, then print one line per run.
# Usage: docs/orchestration/ci_wait.sh <pr_number | sha:<commit>> [max_minutes]
# Do not pipe this script into grep: the pipeline's exit status would hide a CI failure.
# Exit 0 if every enforced job (the four "test" matrix jobs) succeeded, 1 otherwise, 2 on timeout.
pr=$1; max=${2:-40}; repo=repos/FadelJD/quant-bot
for i in $(seq 1 $((max * 2))); do
  case $pr in sha:*) sha=${pr#sha:} ;; *) sha=$(gh api "$repo/pulls/$pr" --jq .head.sha 2>/dev/null) ;; esac
  runs=$(gh api "$repo/commits/$sha/check-runs" --jq '.check_runs[] | "\(.name)|\(.status)|\(.conclusion)"' 2>/dev/null)
  if [ -n "$runs" ] && ! grep -qv '|completed|' <<<"$runs"; then
    echo "PR #$pr head ${sha:0:7}"; sed 's/|completed|/ -> /' <<<"$runs" | sort
    tests=$(grep -c '^test (' <<<"$runs"); ok=$(grep -c '^test (.*|completed|success$' <<<"$runs")
    [ "$tests" -ge 4 ] && [ "$tests" = "$ok" ] && exit 0 || exit 1
  fi
  sleep 30
done
echo "PR #$pr: CI still running after $max minutes"; exit 2
