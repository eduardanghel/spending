#!/usr/bin/env bash
# Act on an agent run's structured result (GITHUB_TOKEN). Env: MODE, NUMBER,
# BRANCH, SHA, RESULT (JSON) or RESULT_FILE (a file holding it), OUTCOME (step outcome),
# EXECUTION_FILE, RUN_URL, OWNER, GH_TOKEN. Runs in agent.yml's publish job, after the
# workflow has pushed the agent's branch.
# The brief's markers come as env from agent-context.sh's outputs, never from .agent/ files,
# which the agent can rewrite: EDDIE_GATHERED, EDDIE_CUTOFF, HAS_EDDIE_SECTION,
# HAS_CORRECTION_SECTION, CORRECTION_NONE, CORRECTION_ERROR ("true" or empty).
set -euo pipefail
R="$GITHUB_REPOSITORY"
HERE="$(cd "$(dirname "$0")" && pwd)"
# Every body goes to gh as a file. Linux refuses any one argument over 128 KiB, and an
# agent's summary, review or ruling can be longer. body_file writes the text to a temp file
# and prints its path, and the files are all removed when this script exits.
BODIES=$(mktemp -d)
trap 'rm -rf "$BODIES"' EXIT
body_file() { local f; f=$(mktemp -p "$BODIES"); printf '%s' "$1" > "$f"; echo "$f"; }
# agent.yml hands control back to the orchestrator after this, however it ends.
json="${RESULT:-}"
if [ -z "$json" ] && [ -n "${RESULT_FILE:-}" ] && [ -f "$RESULT_FILE" ]; then json=$(cat "$RESULT_FILE"); fi
[ -n "$json" ] || json='{}'
# A review or arbitrate agent can write its own step's outputs (through $GITHUB_OUTPUT), so
# a verdict from a Claude step that didn't succeed may be forged. It counts as no result.
# The transcript is still read for a usage limit: agent.yml copies it from the action's
# fixed path, not from the step's output, and limit_reset caps how far off a reset can be.
case "$MODE" in
  review|arbitrate)
    if [ "${OUTCOME:-}" != success ]; then json='{}'; fi ;;
esac
field() { jq -r --arg k "$1" '.[$k] // empty' <<<"$json"; }
status=$(field status); title=$(field title); summary=$(field summary)
question=$(field question); why=$(field why)
run="[run]($RUN_URL)"
# Failed verifications of one issue before Eddie is asked (vfail-N, cleared when it passes).
MAX_VFAILS=3

clear_tries() {  # $1 = pr|issue: a completed review/verify resets its retry counter
  local l
  for l in $(gh "$1" view "$NUMBER" -R "$R" --json labels --jq '.labels[].name | select(startswith("try-"))'); do
    gh "$1" edit "$NUMBER" -R "$R" --remove-label "$l" >/dev/null || true
  done
}

has_correction() { jq -e '[.labels[].name] | index("correction") != null' >/dev/null; }

# The attempt cap counts plan and build runs that ended without a result. A build that
# opened or updated a PR, or found nothing to change, did its job, so a later build of the
# same issue (after a failed verify, say) starts again from zero. An incomplete one still
# counts, or a build that never finishes would never be capped.
clear_attempts() {
  local l
  for l in $(gh issue view "$NUMBER" -R "$R" --json labels | jq -r '.labels[].name | select(startswith("attempt-"))'); do
    gh issue edit "$NUMBER" -R "$R" --remove-label "$l" >/dev/null || true
  done
}

clear_waits() {  # verify "not yet" rounds on this issue
  local l
  for l in $(gh issue view "$NUMBER" -R "$R" --json labels --jq '.labels[].name | select(startswith("wait-"))'); do
    gh issue edit "$NUMBER" -R "$R" --remove-label "$l" >/dev/null || true
  done
}

ask_owner() {  # $1 = issue/PR number, $2 = heading, $3 = text
  # An agent can leave `question` empty and explain in `summary` instead. Never send Eddie
  # a bare heading: fall back to the summary, then to a pointer at the run.
  local text="$3"
  [ -n "${text//[[:space:]]/}" ] || text="$summary"
  [ -n "${text//[[:space:]]/}" ] || text="The agent gave no details. Its run log is linked above."
  set -- "$1" "$2" "$text"
  gh issue edit "$1" -R "$R" --add-label needs-human >/dev/null
  gh issue comment "$1" -R "$R" --body-file "$(body_file "@$OWNER **$2** · $run

$3

_Reply here. Your reply re-queues this automatically._")" >/dev/null
}

# --- Claude usage limit: pause the pipeline instead of burning retries --------------
limit_reset() {  # prints the reset epoch if this run died on a usage limit, else nothing
  [ -n "${EXECUTION_FILE:-}" ] && [ -f "$EXECUTION_FILE" ] || return 0
  # Only the run's final result counts: transcripts can mention rate limits innocently.
  local final
  final=$(jq -r 'if type == "array" then .[-1] else . end | [.result // "", (.error // "" | tostring), (.subtype // "")] | join(" ")' \
    "$EXECUTION_FILE" 2>/dev/null || tail -c 2000 "$EXECUTION_FILE")
  grep -qiE 'usage limit|hit your (usage )?limit|rate_limit|429|limit reached|resets? at' <<<"$final" || return 0
  local epoch
  epoch=$(grep -oE 'limit reached\|[0-9]{10}' <<<"$final" | grep -oE '[0-9]{10}' | head -1 || true)
  [ -n "$epoch" ] || epoch=$(( $(date +%s) + 3600 ))   # unknown reset time: look again in an hour
  # Usage limits reset within hours. A later time is wrong or forged, and would park the
  # pipeline indefinitely.
  local cap=$(( $(date +%s) + 6 * 3600 ))
  [ "$epoch" -le "$cap" ] || epoch=$cap
  echo "$epoch"
}

# This run doesn't count as an attempt: take back the label its dispatch added.
give_back_try() {
  local last labels prefix
  if [ "$MODE" = plan ] || [ "$MODE" = build ] || [ "$MODE" = verify ] || [ "$MODE" = human ] || [ "$MODE" = triage ]; then
    last=$(gh issue view "$NUMBER" -R "$R" --json labels --jq '[.labels[].name | select(startswith("attempt-") or startswith("try-"))] | sort | last // empty') || last=""
    gh issue edit "$NUMBER" -R "$R" --remove-label in-progress ${last:+--remove-label "$last"} >/dev/null || true
    if [ "$MODE" = human ]; then   # his reply is still unread
      gh label create human-reply -R "$R" --color FBCA04 --force >/dev/null || true
      gh issue edit "$NUMBER" -R "$R" --add-label human-reply >/dev/null || true
    fi
  else
    case "$MODE" in rebase) prefix=rebase- ;; fix) prefix=fix- ;; *) prefix=try- ;; esac
    labels=$(gh pr view "$NUMBER" -R "$R" --json labels) || labels='{"labels":[]}'
    # A correction round was dispatched through the try-N cap, not as a fix-N round.
    if [ "$MODE" = fix ] && has_correction <<<"$labels"; then prefix=try-; fi
    last=$(jq -r --arg p "$prefix" '[.labels[].name | select(startswith($p))] | sort | last // empty' <<<"$labels")
    # A round for Eddie's feedback never added a fix-N label, so there is none to give back.
    if [ "$MODE" = fix ] && [ "${HAS_EDDIE_SECTION:-}" = true ]; then last=""; fi
    [ -n "$last" ] && gh pr edit "$NUMBER" -R "$R" --remove-label "$last" >/dev/null || true
  fi
}

# --- The shared API budget: too little left to report means retry, not a failed try ---
# Every run shares the workflow token's budget of about 1,000 requests an hour. A report
# that runs out part-way leaves half its changes and counts as a failed try, and three of
# those pause a whole mode. So it checks first (reading the limit costs nothing). If the
# budget resets within REPORT_WAIT seconds, which fits the publish job's timeout, it waits.
# Otherwise it drops the result, gives the try back, and the item is simply run again
# later. Unreadable limits change nothing.
REPORT_BUDGET=40
REPORT_WAIT=600
if budget=$(gh api rate_limit 2>/dev/null | jq -r '[.resources.core, .resources.graphql] | min_by(.remaining) | "\(.remaining) \(.reset)"' 2>/dev/null) &&
   read -r left reset_at <<<"$budget" && [[ "$left" =~ ^[0-9]+$ ]] && [[ "$reset_at" =~ ^[0-9]+$ ]] &&
   [ "$left" -lt "$REPORT_BUDGET" ]; then
  wait_s=$(( reset_at - $(date +%s) ))
  if [ "$wait_s" -le "$REPORT_WAIT" ]; then
    echo "::warning::API budget low ($left left); waiting ${wait_s}s for it to reset before reporting"
    if [ "$wait_s" -gt 0 ]; then sleep $(( wait_s + 5 )); fi
  else
    echo "::warning::API budget low ($left left, resets in ${wait_s}s); this run's result is dropped and its item runs again later, without counting a try"
    give_back_try
    exit 0
  fi
fi

if [ -z "$status" ] && reset=$(limit_reset) && [ -n "$reset" ]; then
  when=$(date -u -d "@$reset" '+%H:%M UTC on %a %d %b')
  give_back_try
  gh label create cooldown -R "$R" --color FBCA04 --description "Pipeline paused until a usage limit resets" --force >/dev/null
  existing=$(gh issue list -R "$R" --label cooldown --state open --json number --jq '.[0].number // empty')
  body="The pipeline hit the Claude usage limit during the $MODE run for #$NUMBER ($run). Nothing is lost: the workflow pushed the branch as it stood, and the run will be retried.

It resumes on its own after **$when** (the next orchestrator pass after that; at most 3 hours later). Nothing for you to do unless you want to resume earlier, in which case close this issue.

<!-- until: $reset -->"
  if [ -n "$existing" ]; then
    gh issue edit "$existing" -R "$R" --body-file "$(body_file "$body")" >/dev/null   # already emailed once; stay quiet
  else
    n=$(gh issue create -R "$R" --label cooldown --title "Paused: Claude usage limit reached" --body-file "$(body_file "$body")" | sed 's#.*/##')
    gh issue comment "$n" -R "$R" --body-file "$(body_file "@$OWNER Paused until $when because of the Claude usage limit. It will resume by itself.")" >/dev/null
  fi
  exit 0
fi

if [ -z "$status" ] && [ "$MODE" = human ]; then
  # His reply is still unread: put the label back so the next pass retries (try-N caps it).
  gh label create human-reply -R "$R" --color FBCA04 --force >/dev/null || true
  gh issue edit "$NUMBER" -R "$R" --add-label human-reply >/dev/null || true
  gh issue comment "$NUMBER" -R "$R" --body-file "$(body_file "Agent (human) ended without a result ($OUTCOME) · $run. Your reply is still unread, and it will be read again on the next pass.")" >/dev/null || true
  exit 1
fi

if [ -z "$status" ]; then
  target="$NUMBER"
  gh issue comment "$target" -R "$R" --body-file "$(body_file "Agent ($MODE) ended without a result ($OUTCOME) · $run. The orchestrator will retry.")" >/dev/null || true
  [ "$MODE" = plan ] || [ "$MODE" = build ] && gh issue edit "$NUMBER" -R "$R" --remove-label in-progress >/dev/null || true
  exit 1
fi

case "$MODE:$status" in
  plan:done|build:done)
    gh issue edit "$NUMBER" -R "$R" --remove-label in-progress >/dev/null || true
    # A partial build brought in line with a correction is now done with it, unless its brief
    # couldn't be gathered.
    [ "$MODE" = build ] && [ "${CORRECTION_ERROR:-}" != true ] && { gh issue edit "$NUMBER" -R "$R" --remove-label correction >/dev/null 2>&1 || true; }
    gh api "repos/$R/branches/$BRANCH" --silent || { echo "::error::agent said done but $BRANCH was not pushed"; exit 1; }
    body="$summary

---
Issue: #$NUMBER · $run
<!-- why: ${why//$'\n'/ } -->"
    labels=(--label agent-pr); [ "$MODE" = plan ] && labels+=(--label kind:plan)
    # The issue still has `correction` (its brief couldn't be gathered): move it to the PR,
    # so the orchestrator's step 2 gives the PR a correction fix round.
    carry=false
    if [ "$MODE" = build ] && gh issue view "$NUMBER" -R "$R" --json labels | has_correction; then
      carry=true; labels+=(--label correction)
    fi
    existing=$(gh pr list -R "$R" --head "$BRANCH" --state open --json number --jq '.[0].number')
    if [ -n "$existing" ]; then
      gh pr edit "$existing" -R "$R" --title "$title" --body-file "$(body_file "$body")" "${labels[@]/--label/--add-label}" >/dev/null
    else
      gh pr create -R "$R" --base staging --head "$BRANCH" --title "$title" --body-file "$(body_file "$body")" "${labels[@]}" >/dev/null
    fi
    if [ "$carry" = true ]; then gh issue edit "$NUMBER" -R "$R" --remove-label correction >/dev/null 2>&1 || true; fi
    clear_attempts
    gh workflow run ci.yml -R "$R" --ref "$BRANCH" ;;

  build:no_change)
    # Nothing to fix, so there's no PR. Check the issue again on staging instead; the
    # orchestrator redeploys first for a failed deploy. The build did its job, so its
    # attempts are given back; the vfail-N count caps the verify-fail cycle instead.
    if ! gh issue view "$NUMBER" -R "$R" --json labels | jq -e '[.labels[].name] | index("bug")' >/dev/null; then
      gh issue edit "$NUMBER" -R "$R" --remove-label in-progress >/dev/null || true
      gh issue comment "$NUMBER" -R "$R" --body-file "$(body_file "The build said no change was needed, but that's only for bugs. Retrying · $run")" >/dev/null
      exit 1
    fi
    gh issue edit "$NUMBER" -R "$R" --remove-label in-progress --remove-label ready --add-label verifying >/dev/null
    clear_attempts
    gh issue comment "$NUMBER" -R "$R" --body-file "$(body_file "### No code change needed · $run

$summary

Back to verification on staging.")" >/dev/null ;;

  plan:incomplete|build:incomplete)
    # Progress is pushed; the orchestrator re-dispatches it (attempt cap still applies).
    gh issue edit "$NUMBER" -R "$R" --remove-label in-progress >/dev/null || true
    [ "$MODE" = build ] && [ "${CORRECTION_ERROR:-}" != true ] && { gh issue edit "$NUMBER" -R "$R" --remove-label correction >/dev/null 2>&1 || true; }
    gh issue comment "$NUMBER" -R "$R" --body-file "$(body_file "Partial progress pushed to \`$BRANCH\`; the next run resumes it · $run

$summary")" >/dev/null ;;

  fix:incomplete)
    gh pr comment "$NUMBER" -R "$R" --body-file "$(body_file "Fix round incomplete; progress pushed, it will continue · $run

$summary")" >/dev/null
    gh workflow run ci.yml -R "$R" --ref "$BRANCH" ;;

  rebase:done)
    head=$(gh api "repos/$R/branches/$BRANCH" --jq .commit.sha)
    if [ "$head" = "$SHA" ]; then
      gh pr comment "$NUMBER" -R "$R" --body-file "$(body_file "Rebase run ended without pushing a rebased branch · $run

$summary")" >/dev/null
    else
      # "Fix round" so the scoped re-review reads it as what changed since the last review.
      gh pr comment "$NUMBER" -R "$R" --body-file "$(body_file "**Fix round** (rebased onto staging) · $run

$summary")" >/dev/null
      # Statuses are per commit. An arbiter's ruling still stands after a rebase, so
      # carry it to the new head, or the PR would be escalated as if it were never made.
      arb=$(gh api "repos/$R/commits/$SHA/statuses" --jq '[.[] | select(.context == "agent-arbiter")][0] // empty')
      if [ -n "$arb" ]; then
        desc="$(jq -r '.description // "" | sub(" \\(carried over a rebase\\)$"; "")' <<<"$arb") (carried over a rebase)"
        url=$(jq -r '.target_url // empty' <<<"$arb")
        gh api "repos/$R/statuses/$head" -f state="$(jq -r .state <<<"$arb")" -f context=agent-arbiter \
          -f description="${desc:0:140}" ${url:+-f target_url="$url"} >/dev/null || echo "::warning::couldn't carry the arbiter's status to $head"
      fi
      # The cap counts failed rebases in a row, not every conflict in the PR's life.
      for l in $(gh pr view "$NUMBER" -R "$R" --json labels | jq -r '.labels[].name | select(startswith("rebase-"))'); do
        gh pr edit "$NUMBER" -R "$R" --remove-label "$l" >/dev/null || true
      done
      gh workflow run ci.yml -R "$R" --ref "$BRANCH"
    fi ;;

  rebase:incomplete)
    gh pr comment "$NUMBER" -R "$R" --body-file "$(body_file "Rebase incomplete; the orchestrator will try again · $run

$summary")" >/dev/null ;;

  plan:needs_approval|build:needs_approval|fix:needs_approval|rebase:needs_approval|triage:needs_approval)
    [ "$MODE" = fix ] || [ "$MODE" = rebase ] || gh issue edit "$NUMBER" -R "$R" --remove-label in-progress >/dev/null || true
    ask_owner "$NUMBER" "Needs your approval" "$question" ;;

  plan:blocked|build:blocked|fix:blocked|rebase:blocked|triage:blocked)
    [ "$MODE" = fix ] || [ "$MODE" = rebase ] || gh issue edit "$NUMBER" -R "$R" --remove-label in-progress >/dev/null || true
    ask_owner "$NUMBER" "Blocked on something only you can do" "$question" ;;

  review:approve|review:changes)
    clear_tries pr
    # When this review read Eddie's feedback; anything of his newer than it blocks the merge.
    gathered="${EDDIE_GATHERED:-}"
    state=success; [ "$status" = approve ] || state=failure
    gh api "repos/$R/statuses/$SHA" -f state="$state" -f context=agent-review \
      -f description="Independent agent review: $status" -f target_url="$RUN_URL" >/dev/null
    gh pr comment "$NUMBER" -R "$R" --body-file "$(body_file "<!-- agent-review -->
### Independent review: $([ "$status" = approve ] && echo approved || echo changes requested)
_Reviewed $SHA · ${run}_

$summary${gathered:+
<!-- eddie-gathered: $gathered -->}")" >/dev/null
    # Approved means Eddie's points are done too; the next comment from him sets it again.
    if [ "$status" = approve ]; then gh pr edit "$NUMBER" -R "$R" --remove-label eddie >/dev/null || true; fi ;;

  arbitrate:merge|arbitrate:fix)
    clear_tries pr
    state=success; [ "$status" = merge ] || state=failure
    gh api "repos/$R/statuses/$SHA" -f state="$state" -f context=agent-arbiter \
      -f description="Arbiter: $status" -f target_url="$RUN_URL" >/dev/null
    gh pr comment "$NUMBER" -R "$R" --body-file "$(body_file "<!-- agent-arbiter -->
### Arbiter: $([ "$status" = merge ] && echo "merge, with the open findings parked" || echo "one final fix round")
_Ruled on $SHA · ${run}_

$summary")" >/dev/null
    # Parked findings worth doing later become follow-up issues, with no milestone, so they
    # never hold up a milestone's release. The arbiter wrote them, so they're cleaned first:
    # no mentions, and no HTML comments that could carry a marker the pipeline reads.
    gh label create follow-up -R "$R" --color C5DEF5 --description "Worth doing; built like a chunk, with no milestone" --force >/dev/null
    jq -c '.followups // [] | .[]' <<<"$json" | while read -r f; do
      ftitle=$(jq -r .title <<<"$f" | python3 -I "$HERE/sanitize.py")
      fbody=$(jq -r .body <<<"$f" | python3 -I "$HERE/sanitize.py")
      gh issue create -R "$R" --title "$ftitle" --label follow-up --label ready --label kind:chunk \
        --body-file "$(body_file "$fbody

_Parked from #$NUMBER by the arbiter ($run)._")" >/dev/null
    done
    if [ "$status" = merge ]; then
      # The arbiter's ruling stands in for the review on this commit.
      gh api "repos/$R/statuses/$SHA" -f state=success -f context=agent-review \
        -f description="Approved by the arbiter with parked findings" -f target_url="$RUN_URL" >/dev/null
    fi ;;

  arbitrate:needs_approval)
    ask_owner "$NUMBER" "Needs your call on a disputed review" "$question" ;;

  fix:done)
    # The marker tells later runs which of Eddie's comments this round already handled.
    marker=""
    if [ "${HAS_EDDIE_SECTION:-}" = true ]; then
      marker="
<!-- eddie-done: ${EDDIE_CUTOFF:-$(date -u +%Y-%m-%dT%H:%M:%SZ)} -->"
    fi
    # The correction is handled if this round's brief carried it, and the next review checks
    # the whole PR against it. It's also done when the brief found no correction merged after
    # the hold, or the round would be dispatched forever.
    corrected=false
    if [ "${HAS_CORRECTION_SECTION:-}" = true ]; then
      corrected=true
      marker="$marker
<!-- correction-done -->"
    elif [ "${CORRECTION_NONE:-}" = true ]; then
      corrected=true
    fi
    gh pr comment "$NUMBER" -R "$R" --body-file "$(body_file "**Fix round** · $run

$summary$marker")" >/dev/null
    # The label stays on through the run because the brief is built from it.
    if [ "$corrected" = true ]; then gh pr edit "$NUMBER" -R "$R" --remove-label correction >/dev/null 2>&1 || true; fi
    head=$(gh api "repos/$R/branches/$BRANCH" --jq .commit.sha)
    if [ "$head" = "$SHA" ]; then
      # No new commit: the fix run disputed the findings instead. The review status
      # is keyed on the commit, so mark it for a re-review or the dispute is never read.
      gh api "repos/$R/statuses/$SHA" -f state=pending -f context=agent-review \
        -f description="Findings disputed without new commits; re-review needed" -f target_url="$RUN_URL" >/dev/null
    else
      gh workflow run ci.yml -R "$R" --ref "$BRANCH"
    fi ;;

  verify:pass)
    clear_tries issue; clear_waits
    for l in $(gh issue view "$NUMBER" -R "$R" --json labels | jq -r '.labels[].name | select(startswith("vfail-"))'); do
      gh issue edit "$NUMBER" -R "$R" --remove-label "$l" >/dev/null || true
    done
    gh issue comment "$NUMBER" -R "$R" --body-file "$(body_file "### Verified on staging ($SHA) · $run

$summary")" >/dev/null
    gh issue edit "$NUMBER" -R "$R" --remove-label verifying >/dev/null
    gh issue close "$NUMBER" -R "$R" --reason completed >/dev/null ;;

  verify:fail)
    # Builds that open a PR or find nothing to change give back their attempts, so this
    # count is what stops verify-fail, build, verify-fail from going round for ever. From
    # the third failure on, Eddie is asked each time; his reply lets the build go ahead.
    clear_tries issue; clear_waits
    vfails=$(gh issue view "$NUMBER" -R "$R" --json labels | jq '[.labels[].name | select(startswith("vfail-"))] | length')
    vfails=$((vfails + 1))
    gh label create "vfail-$vfails" -R "$R" --color EDEDED --force >/dev/null || true
    gh issue comment "$NUMBER" -R "$R" --body-file "$(body_file "### Verification failed on staging ($SHA) · $run

$summary

Re-queued as a bug. The next build run reads this report.")" >/dev/null
    gh issue edit "$NUMBER" -R "$R" --remove-label verifying --add-label bug --add-label ready --add-label "vfail-$vfails" >/dev/null
    if [ "$vfails" -ge "$MAX_VFAILS" ]; then
      ask_owner "$NUMBER" "Verification failed $vfails times" "The fix for this issue has failed verification on staging $vfails times, so it's parked before another build. The latest report is above. Reply with how to proceed, and the build goes ahead with your reply."
    fi ;;

  verify:wait)
    # Not checkable yet (a scheduled job hasn't fired, say). Stay in verification and
    # look again after retry_after, instead of re-queueing a bug with nothing to fix.
    clear_tries issue
    waits=$(gh issue view "$NUMBER" -R "$R" --json labels --jq '[.labels[].name | select(startswith("wait-"))] | length')
    if [ "$waits" -ge 3 ]; then   # Eddie's reply clears the wait-N labels and needs-human
      ask_owner "$NUMBER" "Verification is still waiting after 3 tries" "$summary

The verifier keeps saying it can't check this yet. Reply with how to proceed, for example which criterion to drop or how else to check it, and it will be verified again."
      exit 0
    fi
    after=$(date -u -d "$(field retry_after)" +%s 2>/dev/null || true)
    now=$(date -u +%s)
    # Unparseable or in the past: an hour. Further than a week out: a week.
    if [ -z "$after" ] || [ "$after" -le "$now" ]; then after=$(( now + 3600 )); fi
    if [ "$after" -gt $(( now + 7 * 86400 )) ]; then after=$(( now + 7 * 86400 )); fi
    # A deploy fix in verification holds up all new builds, so it never waits long:
    # after a few short waits Eddie is asked instead.
    if gh issue view "$NUMBER" -R "$R" --json labels | jq -e '[.labels[].name] | index("deploy-failure")' >/dev/null &&
       [ "$after" -gt $(( now + 6 * 3600 )) ]; then
      after=$(( now + 6 * 3600 ))
    fi
    gh label create "wait-$((waits + 1))" -R "$R" --color EDEDED --force >/dev/null
    gh issue edit "$NUMBER" -R "$R" --add-label "wait-$((waits + 1))" >/dev/null
    gh issue comment "$NUMBER" -R "$R" --body-file "$(body_file "### Not verifiable yet on staging ($SHA) · $run

$summary

It will be verified again after $(date -u -d "@$after" '+%H:%M UTC on %a %d %b').
<!-- verify-after: $after -->")" >/dev/null ;;

  triage:done)
    # apply-triage.py checks the result against the items the brief gave (TRIAGE_ITEMS,
    # from brief's outputs, passed through as it is: empty means none, and only unset means
    # the tracker as it is now), creates the issues, ticks the tracker and comments the
    # table. A rejected result is commented on the tracker and counts as a try.
    result=$(mktemp)
    printf '%s' "$json" > "$result"
    python3 -I "$HERE/apply-triage.py" "$result" "$NUMBER" "$RUN_URL"
    clear_tries issue ;;

  human:done)
    clear_tries issue
    gh issue comment "$NUMBER" -R "$R" --body-file "$(body_file "### Done, going by your replies · $run

$summary")" >/dev/null
    gh issue edit "$NUMBER" -R "$R" --remove-label needs-human >/dev/null || true
    gh issue close "$NUMBER" -R "$R" --reason completed >/dev/null || true ;;

  human:incomplete)
    # The issue already carries needs-human, so this only asks him again, with an email.
    clear_tries issue
    text="$summary"
    [ -n "${text//[[:space:]]/}" ] || text="$question"
    [ -n "${text//[[:space:]]/}" ] || text="The agent gave no details. Its run log is linked above."
    gh issue comment "$NUMBER" -R "$R" --body-file "$(body_file "@$OWNER **Not done yet** · $run

$text

_Reply here when it's sorted. Your reply is read again._")" >/dev/null ;;

  *)
    echo "::error::unexpected result '$status' for mode $MODE"; exit 1 ;;
esac
