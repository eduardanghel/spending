#!/usr/bin/env bash
# Act on an agent run's structured result (GITHUB_TOKEN). Env: MODE, NUMBER,
# BRANCH, SHA, RESULT (JSON), OUTCOME (step outcome), RUN_URL, OWNER, GH_TOKEN.
set -euo pipefail
R="$GITHUB_REPOSITORY"
json="${RESULT:-}"; [ -n "$json" ] || json='{}'
field() { jq -r --arg k "$1" '.[$k] // empty' <<<"$json"; }
status=$(field status); title=$(field title); summary=$(field summary)
question=$(field question); why=$(field why)
run="[run]($RUN_URL)"

ask_owner() {  # $1 = issue/PR number, $2 = heading, $3 = text
  gh issue edit "$1" -R "$R" --add-label needs-human >/dev/null
  gh issue comment "$1" -R "$R" --body "@$OWNER **$2** · $run

$3

_Reply here. Your reply re-queues this automatically._" >/dev/null
}

if [ -z "$status" ]; then
  target="$NUMBER"
  gh issue comment "$target" -R "$R" --body "Agent ($MODE) ended without a result ($OUTCOME) · $run. The orchestrator will retry." >/dev/null || true
  [ "$MODE" = plan ] || [ "$MODE" = build ] && gh issue edit "$NUMBER" -R "$R" --remove-label in-progress >/dev/null || true
  exit 1
fi

case "$MODE:$status" in
  plan:done|build:done)
    gh issue edit "$NUMBER" -R "$R" --remove-label in-progress >/dev/null || true
    gh api "repos/$R/branches/$BRANCH" --silent || { echo "::error::agent said done but $BRANCH was not pushed"; exit 1; }
    body="$summary

---
Issue: #$NUMBER · $run
<!-- why: ${why//$'\n'/ } -->"
    labels=(--label agent-pr); [ "$MODE" = plan ] && labels+=(--label kind:plan)
    existing=$(gh pr list -R "$R" --head "$BRANCH" --state open --json number --jq '.[0].number')
    if [ -n "$existing" ]; then
      gh pr edit "$existing" -R "$R" --title "$title" --body "$body" "${labels[@]/--label/--add-label}" >/dev/null
    else
      gh pr create -R "$R" --base main --head "$BRANCH" --title "$title" --body "$body" "${labels[@]}" >/dev/null
    fi ;;

  plan:needs_approval|build:needs_approval|fix:needs_approval)
    [ "$MODE" = fix ] || gh issue edit "$NUMBER" -R "$R" --remove-label in-progress >/dev/null || true
    ask_owner "$NUMBER" "Needs your approval" "$question" ;;

  plan:blocked|build:blocked|fix:blocked)
    [ "$MODE" = fix ] || gh issue edit "$NUMBER" -R "$R" --remove-label in-progress >/dev/null || true
    ask_owner "$NUMBER" "Blocked on something only you can do" "$question" ;;

  review:approve|review:changes)
    state=success; [ "$status" = approve ] || state=failure
    gh api "repos/$R/statuses/$SHA" -f state="$state" -f context=agent-review \
      -f description="Independent agent review: $status" -f target_url="$RUN_URL" >/dev/null
    gh pr comment "$NUMBER" -R "$R" --body "<!-- agent-review -->
### Independent review: $([ "$status" = approve ] && echo approved || echo changes requested)
_Reviewed $SHA · ${run}_

$summary" >/dev/null ;;

  fix:done)
    gh pr comment "$NUMBER" -R "$R" --body "**Fix round** · $run

$summary" >/dev/null ;;

  verify:pass)
    gh issue comment "$NUMBER" -R "$R" --body "### Verified on staging ($SHA) · $run

$summary" >/dev/null
    gh issue edit "$NUMBER" -R "$R" --remove-label verifying >/dev/null
    gh issue close "$NUMBER" -R "$R" --reason completed >/dev/null ;;

  verify:fail)
    gh issue comment "$NUMBER" -R "$R" --body "### Verification failed on staging ($SHA) · $run

$summary

Re-queued as a bug. The next build run reads this report." >/dev/null
    gh issue edit "$NUMBER" -R "$R" --remove-label verifying --add-label bug --add-label ready >/dev/null ;;

  *)
    echo "::error::unexpected result '$status' for mode $MODE"; exit 1 ;;
esac
