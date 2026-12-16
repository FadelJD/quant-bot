#!/usr/bin/env bash
# Open a lane PR into develop. Usage: docs/orchestration/open_pr.sh <plan_id> <branch> "<title>"
# Body = the handoff summary line + the "Requests for other owners" section + attribution.
set -euo pipefail
plan=$1; branch=$2; title=$3
note=$(git show "origin/$branch:docs/handoff/$plan.md")
summary=$(printf '%s\n' "$note" | awk '/^Summary line/{getline; print; exit}')
requests=$(printf '%s\n' "$note" | awk 'BEGIN{IGNORECASE=1} /^#*[ ]*Requests for other owners/{f=1; next} f && /^#+ |^[A-Z][^:]*:[ ]*$/{exit} f')
body=$(printf 'Plan %s. Handoff note: `docs/handoff/%s.md`.\n\n%s\n\n## Requests for other owners\n\n%s\n\n🤖 Generated with [Claude Code](https://claude.com/claude-code)\n\nhttps://claude.ai/code/session_01FBuhptUboLNoqGRKRTtUSF\n' \
  "$plan" "$plan" "$summary" "${requests:-None.}")
gh api repos/FadelJD/quant-bot/pulls -f title="$title" -f head="$branch" -f base=develop -f body="$body" --jq '"PR #\(.number) \(.html_url)"'
