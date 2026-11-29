#!/usr/bin/env bash
# Stateless reconciler for the agent pipeline (CLAUDE.md "How work flows").
# Each pass reads GitHub state and takes at most one step forward. Strictly one
# thing at a time: one agent run, one deploy, one open agent PR.
# orchestrate-loop.sh runs passes until one exits 0. Exit codes:
#   0 = something in flight will wake us (or Eddie was asked, or nothing to do),
#   10 = state changed and nothing else will notice: look again now,
#   11 = waiting on something short that can't wake us: look again soon.
#
#   1. Something running (agent run or staging deploy)        -> wait
#   2. Release work blocked by a pipeline bug that has since closed, or whose fix merged.
#      Agent PR: conflicts with staging -> rebase (twice at most, then Eddie)
#                CI red -> fix | CI green, unreviewed -> review (scoped on re-review)
#                review rejected -> fix | approved -> merge + deploy staging
#      A PR labelled eddie-new (he commented) or correction gets a fix run first,
#      outside the fix-N cap. While Eddie's priority issue is open, hold.py labels the
#      other agent PRs and partial builds held, and held PRs take no steps.
#      After 3 fix rounds: an arbiter parks open findings (merge) or orders one
#      final fix. Eddie is asked only if that fails, or if CI won't go green.
#      A review, fix or arbiter run that ends without a result 3 times files a pipeline
#      bug (pipeline_bug.py) and the PR waits on it, labelled blocked-by-pipeline.
#   3. Merged plan PR not yet applied                           -> create/rewrite issues
#      (and Eddie's merged correction: its corrections file, if it has one)
#   4. Last staging deploy failed                               -> file a bug
#      (a deploy fix in verification: no deploy since -> redeploy; it failed again -> rebuild)
#   5. Issue merged + deployed, awaiting verification           -> verify
#      (unless its verifier said "not yet" and that time hasn't come)
#   6. Milestone finished                                       -> release email
#      Eddie's reply on a human-task issue (human-reply)            -> human (part of 7, below)
#   7. Otherwise                                                -> next ready issue (plan or build)
#      (a pipeline bug goes first after a deploy fix, even while parked or holding)
#
# Side steps (the corrections apply, follow-up collection, the release email) file a
# pipeline bug when they fail, and are skipped while a pipeline bug for them is open.
#
# Labels: ready, in-progress, verifying, agent-pr, kind:plan, kind:chunk, bug,
#         deploy-failure, needs-human, human-task, human-reply (he replied on one), hold, draft, release, cooldown,
#         eddie (he has commented on the PR), eddie-new (not yet handed to a fix run),
#         priority (Eddie's correction: goes first), held (waiting for it to land),
#         correction (released after it merged: bring in line with it),
#         fix-N (rounds on a PR), rebase-N (conflict rebases on a PR), attempt-N (runs on an issue),
#         try-N (review/verify runs that ended without a result),
#         wait-N (verify runs that said "not checkable yet"; the time is in a comment),
#         arbitrated, final-fix, follow-up, tracker (per-milestone follow-up list),
#         pipeline (a bug in the pipeline itself), blocked-by-pipeline (waits on one).
set -euo pipefail
AGAIN=10
POLL=11
# Set by dispatch_capped and apply_plan when they filed a pipeline bug or asked Eddie
# instead of acting. These functions are never called from if/||/&&, because bash turns off
# set -e inside them there.
asked=false

R="${GITHUB_REPOSITORY:?}"
OWNER="${OWNER:-eduardanghel}"
HERE="$(cd "$(dirname "$0")" && pwd)"
# Protected scripts (they guard the security model) stay in .github/workflows/scripts. Agent
# runs copy them next to this script; everywhere else they're at the repo root. The protected
# copy is looked for first, so a pipeline/ script of the same name can never stand in for it.
protected() {
  local p="$HERE/../../.github/workflows/scripts/$1"
  if [ -x "$p" ]; then echo "$p"; else echo "$HERE/$1"; fi
}
MAX_FIX=3
MAX_ATTEMPTS=3
DRY_RUN="${DRY_RUN:-false}"

log() { echo "orchestrator: $*"; }
act() { log "→ $*"; [ "$DRY_RUN" = true ] || "$@"; }
count_labels() { jq -r --arg p "$1" '[.labels[].name | select(startswith($p))] | length'; }
has_label() { jq -e --arg l "$1" '[.labels[].name] | index($l) != null' >/dev/null; }
# gh workflow run returns before the run is listed. Wait until it is, or an orchestrator
# run queued behind this one would see nothing running and dispatch the same thing again.
await_run() {  # $1 = workflow file
  [ "$DRY_RUN" = true ] && return 0
  for _ in $(seq 20); do
    [ "$(gh run list -R "$R" --workflow "$1" --limit 10 --json status --jq '[.[] | select(.status != "completed")] | length')" -gt 0 ] && return 0
    sleep 3
  done
  log "warning: the $1 run didn't show up within a minute"
}
dispatch() { act gh workflow run agent.yml -R "$R" --ref staging -f mode="$1" -f number="$2"; await_run agent.yml; }
deploy() { act gh workflow run deploy-staging.yml -R "$R" --ref staging; await_run deploy-staging.yml; }
ensure_label() { act gh label create "$1" -R "$R" --color "${2:-EDEDED}" --force >/dev/null; }
RUN_URL="${GITHUB_SERVER_URL:-https://github.com}/$R/actions/runs/${GITHUB_RUN_ID:-local}"
# File a pipeline bug, or find the open one with the same signature, and print its number.
# The error file's first line is the signature, so it must not change between repeats of
# the same failure: no times, run IDs or SHAs. With $4, that issue or PR waits on the bug.
# pipeline_bug.py honours DRY_RUN itself (it prints 0), so this doesn't go through act.
file_bug() {  # $1 = step, $2 = error file, $3 = log file, $4 = related number (optional)
  DRY_RUN="$DRY_RUN" python3 -I "$HERE/pipeline_bug.py" --step "$1" --error-file "$2" \
    --log-file "$3" --run-url "$RUN_URL" ${4:+--related "$4"}
}
# The steps that have an open pipeline bug, read once in step 2. A side step that failed
# is skipped until its bug closes.
open_steps=""
side_step_ok() { ! grep -qxF "$1" <<<"$open_steps"; }

if [ "${AGENTS_PAUSED:-false}" = true ]; then log "paused (repo variable AGENTS_PAUSED=true)"; exit 0; fi

# The run that woke us did so from its last step, so it still shows as in progress.
# Give it a few minutes to finish, or we'd see it, wait, and nothing would wake us again.
if [ -n "${FINISHED_RUN:-}" ]; then
  for _ in $(seq 60); do
    [ "$(gh run view "$FINISHED_RUN" -R "$R" --json status --jq .status)" = completed ] && break
    sleep 5
  done
fi

# --- The pass's state, read once ------------------------------------------------------
# The workflow token shares about 1,000 requests an hour across every run in the repo, so
# the state comes from a few batch calls (snapshot.py), not a call per PR or issue. Reads
# that need data the snapshot doesn't carry (comments, timelines, files, closed items)
# still go to gh. Below MIN_BUDGET requests left, the pass starts and merges nothing: the
# 3-hourly cron and the next run's wake-up pick things up after the reset.
MIN_BUDGET=200
SNAP_FILE=$(mktemp)
take_snapshot() {
  python3 -I "$HERE/snapshot.py" --stop-below "$MIN_BUDGET" > "$SNAP_FILE" ||
    { log "couldn't read the pipeline state"; exit 1; }
}
snap() { jq -r "$@" < "$SNAP_FILE"; }
# The open issues carrying every label given, as a JSON array.
issues_with() { snap --args '[.issues[] | select([.labels[].name] as $have | all($ARGS.positional[]; . as $l | $have | index($l)))]' "$@"; }
guard_budget() {
  local left reset at
  left=$(snap .rate_remaining); reset=$(snap .rate_reset)
  if [ "$left" -lt "$MIN_BUDGET" ]; then
    at=$(date -u -d "@$reset" +%H:%MZ 2>/dev/null) || at="epoch $reset"
    log "API budget low ($left left), resuming after $at"; exit 0
  fi
}
take_snapshot
guard_budget

# --- 0. Usage-limit cooldown (set by agent-report.sh) ---------------------------------
cool=$(issues_with cooldown | jq '.[0] // empty')
if [ -n "$cool" ]; then
  until_ts=$(jq -r .body <<<"$cool" | sed -n 's/.*<!-- until: \([0-9]*\) -->.*/\1/p' | head -1)
  if [ -n "$until_ts" ] && [ "$(date +%s)" -lt "$until_ts" ]; then
    log "cooling down after a usage limit until $(date -u -d "@$until_ts" +%H:%MZ)"; exit 0
  fi
  act gh issue close "$(jq -r .number <<<"$cool")" -R "$R" --reason completed --comment "Limit window passed; resuming."
fi

# An agent run that keeps ending without a result may be the pipeline's fault or the
# agent's. Either way it becomes a pipeline bug carrying the last runs' logs, and the item
# waits on it (blocked-by-pipeline) instead of looping. The fix agent works out the cause.
file_capped() {  # $1 = mode, $2 = issue or PR, $3 = runs so far
  local err logs id url bug jobs jid jname
  err=$(mktemp); logs=$(mktemp)
  echo "agent-$1 run ended without a result $3 times for #$2" > "$err"
  gh run list -R "$R" --workflow agent.yml --limit 100 --json databaseId,displayTitle,url |
    jq -r --arg t "Agent $1 #$2" '[.[] | select(.displayTitle == $t)][:3][] | "\(.databaseId) \(.url)"' |
    while read -r id url; do
      # Each failed job gets its own tail. Tailing the whole run showed only publish's
      # Report, which comes last and buried the work job's error.
      jobs=$(gh run view "$id" -R "$R" --json jobs </dev/null 2>/dev/null \
               --jq '.jobs[] | select(.conclusion == "failure" or .conclusion == "timed_out" or .conclusion == "cancelled") | "\(.databaseId) \(.name)"') || jobs=""
      if [ -z "$jobs" ]; then
        echo "=== $url (last 50 lines of the failed steps)"
        { gh run view "$id" -R "$R" --log-failed </dev/null 2>/dev/null || true; } | tail -n 50 | cut -c1-300
        continue
      fi
      while read -r jid jname; do
        echo "=== $url, job $jname (last 50 lines of its failed steps)"
        { gh run view --job "$jid" -R "$R" --log-failed </dev/null 2>/dev/null || true; } | tail -n 50 | cut -c1-300
      done <<<"$jobs"
    done > "$logs"
  bug=$(file_bug "agent-$1" "$err" "$logs" "$2")
  log "#$2: the $1 agent ended without a result $3 times; it waits on pipeline bug #$bug"
}

# Whether an issue, or a PR's issue, is a pipeline bug. Its own runs hitting the cap go to
# Eddie: filing a pipeline bug about the pipeline bug's fix would only go round in circles.
is_pipeline_work() {  # $1 = number, $2 = pr|issue
  local n="$1"
  if [ "$2" = pr ]; then
    [[ "$(gh pr view "$1" -R "$R" --json headRefName --jq .headRefName)" =~ ^claude/issue-([0-9]+)$ ]] || return 1
    n="${BASH_REMATCH[1]}"
  fi
  gh issue view "$n" -R "$R" --json labels | has_label pipeline
}

# Review, verify and fix runs get the same retry cap as builds.
dispatch_capped() {  # $1 = mode, $2 = number, $3 = pr|issue
  local tries item
  item=$(snap --arg k "$3" --argjson n "$2" '[(if $k == "pr" then .prs else .issues end)[] | select(.number == $n)][0] // empty')
  [ -n "$item" ] || item=$(gh "$3" view "$2" -R "$R" --json labels)
  tries=$(count_labels try- <<<"$item")
  if [ "$tries" -ge "$MAX_ATTEMPTS" ]; then
    if is_pipeline_work "$2" "$3"; then
      act gh "$3" edit "$2" -R "$R" --add-label needs-human
      act gh "$3" comment "$2" -R "$R" --body "@$OWNER The $1 agent failed $MAX_ATTEMPTS times in a row without a result on this pipeline fix, so it's parked. The run logs are in the Actions tab. Reply here to retry."
    else
      file_capped "$1" "$2" "$tries"
    fi
    asked=true
    return
  fi
  ensure_label "try-$((tries + 1))"
  act gh "$3" edit "$2" -R "$R" --add-label "try-$((tries + 1))"
  dispatch "$1" "$2"
}

ask_pr() {  # $1 = PR, $2 = why Eddie is needed
  act gh pr edit "$1" -R "$R" --add-label needs-human
  act gh pr comment "$1" -R "$R" --body "@$OWNER $2 Reply here with how to proceed, and your reply re-queues it."
}

active_runs() { snap '[.runs[] | select(.event == "workflow_dispatch")] | length'; }
deploy_running() { snap 'if .deploys.running or .deploys.pending then 1 else 0 end'; }

# $1 = plan issue number, $2 = merged PR number, $3 = keep-open for Eddie's correction: it
# applies docs/plans/corrections/*.issues.json, leaves the issue open for verification, and
# closes the open PRs of issues the correction retired.
apply_plan() {
  local f files tmp n p
  if [ "${3:-}" = keep-open ]; then
    files=$(gh pr view "$2" -R "$R" --json files --jq '.files[].path | select(startswith("docs/plans/corrections/") and endswith(".issues.json"))')
  else
    files=$(gh pr view "$2" -R "$R" --json files --jq '.files[].path | select(endswith(".issues.json"))' | head -1)
  fi
  if [ -z "$files" ]; then
    act gh issue comment "$1" -R "$R" --body "@$OWNER The plan PR #$2 merged without a \`docs/plans/*.issues.json\` file, so no issues were created. Needs a look."
    act gh issue edit "$1" -R "$R" --add-label needs-human
    asked=true
    return
  fi
  for f in $files; do
    tmp=$(mktemp)
    gh api "repos/$R/contents/$f?ref=staging" -H "Accept: application/vnd.github.raw" > "$tmp"
    if [ "$DRY_RUN" = true ]; then log "→ apply $f"; else PLAN_ISSUE="$1" python3 -I "$HERE/apply-plan.py" "$tmp"; fi
    if [ "${3:-}" != keep-open ]; then
      act gh issue close "$1" -R "$R" --reason completed --comment "Plan merged in #$2 and applied: issues created or rewritten from \`$f\`."
      return
    fi
    for n in $(jq -r '.retire[]?.issue | tostring | ltrimstr("#")' "$tmp"); do
      [ "$n" = "$1" ] && continue
      for p in $(gh pr list -R "$R" --label agent-pr --state open --head "claude/issue-$n" --json number --jq '.[].number'); do
        act gh pr close "$p" -R "$R" --comment "Closed: #$n was retired by Eddie's correction in #$2. The branch is kept."
      done
    done
  done
}

# --- 1. Anything in flight? ---------------------------------------------------
if [ "$(active_runs)" -gt 0 ]; then log "agent run in progress; waiting"; exit 0; fi
if [ "$(deploy_running)" -gt 0 ]; then log "staging deploy in progress; waiting"; exit 0; fi

# --- 2. Agent PRs ---------------------------------------------------------------
# First, work that waited on a pipeline bug gets a fresh start once the bug is closed, or
# once its fix has merged (verifying): the label comes off, and so do its attempt-N/try-N
# counters. A verifying bug is only verified by its step running again, so the work behind
# it has to go. If the same failure comes back, pipeline_bug.py sends the bug back to ready
# and blocks the work again.
release_blocked() {
  local kind n labels bug args l landed
  for kind in issue pr; do
    while read -r n labels; do
      [ -n "$n" ] || continue
      bug=$(gh api "repos/$R/issues/$n/comments" --paginate --jq '.[].body' |
        sed -n 's/.*Waiting on pipeline bug #\([0-9][0-9]*\)\..*/\1/p' | tail -1)
      if [ -z "$bug" ]; then log "#$n is blocked-by-pipeline, but no comment names the bug; leaving it"; continue; fi
      # The snapshot has every open issue, so a bug that isn't in it has closed.
      landed=$(snap --argjson b "$bug" '[.issues[] | select(.number == $b)][0] |
                 . == null or ([.labels[].name] | index("verifying") != null)')
      [ "$landed" = true ] || continue
      args=(--remove-label blocked-by-pipeline)
      for l in ${labels//,/ }; do args+=(--remove-label "$l"); done
      log "#$n: pipeline bug #$bug is closed or its fix has merged; releasing it"
      act gh "$kind" edit "$n" -R "$R" "${args[@]}"
      stale=true
    done < <(snap --arg k "$kind" '(if $k == "pr" then .prs else .issues end)[]
               | select([.labels[].name] | index("blocked-by-pipeline"))
               | "\(.number) \([.labels[].name | select(startswith("attempt-") or startswith("try-"))] | join(","))"')
  done
}
stale=false
release_blocked
# If the bug filer itself is broken, skip nothing: a side step that fails again only tries
# to file its bug again. Stopping here would stop every pass, fix included.
open_steps=$(python3 -I "$HERE/pipeline_bug.py" --open-steps) ||
  { log "couldn't read the open pipeline bugs, so no side step is skipped"; open_steps=""; }
if [ -n "$open_steps" ]; then log "open pipeline bugs for: $(tr '\n' ' ' <<<"$open_steps")"; fi

# Hold or release work around Eddie's priority issue first, so the loop below sees the
# labels it set. It prints what it does, and only prints in a dry run. It also writes the
# priority issues holding the pipeline, which step 7 reads, and the merged corrections still
# to apply, which step 3 reads.
hold_file=$(mktemp); corrections_file=$(mktemp)
# tee streams what it does to the log as it goes, so a failure part-way still shows it.
hold_log=$(mktemp)
DRY_RUN="$DRY_RUN" HOLD_ACTIVE_FILE="$hold_file" HOLD_CORRECTIONS_FILE="$corrections_file" python3 -I "$HERE/hold.py" | tee "$hold_log"
if grep -q "→ hold:" "$hold_log"; then stale=true; fi
holding=$(cat "$hold_file")
# Releases and holds change labels the steps below read, so read the state again after them.
# A dry run changed nothing, so its snapshot still holds.
if [ "$stale" = true ] && [ "$DRY_RUN" != true ]; then take_snapshot; guard_budget; fi
busy=false
parked=false
# An agent status on the PR's head. The snapshot has none when it couldn't tie the
# branch's tip to the head, and then they're read for the exact head.
head_status() {  # $1 = context; uses $info and $sha
  if [ "$(jq '.statuses == null' <<<"$info")" = true ]; then
    gh api "repos/$R/commits/$sha/statuses" --jq "[.[] | select(.context == \"$1\")][0].state // empty"
  else
    jq -r --arg c "$1" '.statuses[$c] // empty' <<<"$info"
  fi
}
for pr in $(snap '.prs[] | select([.labels[].name] | index("agent-pr")) | .number'); do
  info=$(snap --argjson n "$pr" '.prs[] | select(.number == $n)')
  # Held for Eddie's correction: no steps, and it doesn't keep the priority issue waiting.
  if has_label held <<<"$info"; then log "PR #$pr held for Eddie's priority issue"; continue; fi
  if has_label needs-human <<<"$info" || has_label hold <<<"$info" || has_label blocked-by-pipeline <<<"$info"; then
    log "PR #$pr parked (needs-human/hold/blocked-by-pipeline)"; parked=true; continue
  fi
  busy=true
  sha=$(jq -r .headRefOid <<<"$info")

  # Staging moved on and the PR conflicts: rebase it first. CI and review on a conflicting
  # head would be wasted, because the rebase makes a new head that needs both again.
  if [ "$(jq -r .mergeable <<<"$info")" = CONFLICTING ]; then
    n=$(count_labels rebase- <<<"$info")
    if [ "$n" -lt 2 ]; then
      log "PR #$pr conflicts with staging; dispatching a rebase"
      ensure_label "rebase-$((n + 1))" BFD4F2
      act gh pr edit "$pr" -R "$R" --add-label "rebase-$((n + 1))"
      dispatch rebase "$pr"
      exit 0
    fi
    ask_pr "$pr" "This PR still conflicts with staging after two rebase runs in a row. Their summaries are above. It needs a manual rebase, or closing so the issue can be redone."
    exit $AGAIN
  fi
  # Eddie commented on the PR: do what he asked now, whatever CI or the review say. This
  # isn't a numbered fix round, so it doesn't count towards the cap. The label is removed in
  # the same pass, or the next pass would dispatch the same fix again.
  if has_label eddie-new <<<"$info"; then
    log "PR #$pr: Eddie commented; dispatching a fix for his feedback"
    # Whatever the fix run does, this head needs a fresh review that reads his points. Without
    # this, an approved head could merge if the fix run died without pushing.
    act gh api "repos/$R/statuses/$sha" -f state=pending -f context=agent-review \
      -f description="Eddie left feedback; re-review needed" --silent
    dispatch fix "$pr"
    act gh pr edit "$pr" -R "$R" --remove-label eddie-new
    exit 0
  fi
  # Released after Eddie's correction merged: bring the PR in line with it, also outside the
  # cap. agent-report.sh removes the label when the fix is done, because the run reads it.
  # Until then a run that dies is retried here, so it goes through the try-N cap.
  if has_label correction <<<"$info"; then
    log "PR #$pr: Eddie's correction merged; dispatching a fix to bring it in line"
    dispatch_capped fix "$pr" pr
    [ "$asked" = true ] && exit $AGAIN
    exit 0
  fi
  # The snapshot lists the latest 100 CI runs. A head whose run is older than those is
  # looked up on its own, so it isn't mistaken for a head with no run.
  ci=$(jq '.ci // empty' <<<"$info")
  if [ -z "$ci" ]; then
    ci=$(gh run list -R "$R" --workflow ci.yml --commit "$sha" --json status,conclusion,event,databaseId,startedAt \
          --jq '[.[] | select(.event == "push" or .event == "workflow_dispatch")][0] // empty')
  fi
  if [ -z "$ci" ]; then
    log "PR #$pr: no CI run for ${sha:0:7}; starting one"
    act gh workflow run ci.yml -R "$R" --ref "$(jq -r .headRefName <<<"$info")"
    exit $POLL
  fi
  if [ "$(jq -r .status <<<"$ci")" != completed ]; then
    age=$(( $(date +%s) - $(date -d "$(jq -r .startedAt <<<"$ci")" +%s) ))   # a rerun resets startedAt
    if [ "$age" -gt 3600 ]; then
      ask_pr "$pr" "CI on ${sha:0:7} has been running for over an hour, so it looks stuck. Cancel or re-run it."
      exit $AGAIN
    fi
    log "PR #$pr: CI running"; exit $POLL
  fi
  conclusion=$(jq -r .conclusion <<<"$ci")
  review=$(head_status agent-review)

  blocked_reason=""
  case "$conclusion" in
    success) ;;
    cancelled) act gh run rerun "$(jq -r .databaseId <<<"$ci")" -R "$R"; exit $POLL ;;
    *) blocked_reason="CI failed" ;;
  esac
  if [ -z "$blocked_reason" ]; then
    case "$review" in
      ""|pending) log "PR #$pr: CI green, dispatching independent review"; dispatch_capped review "$pr" pr; [ "$asked" = true ] && exit $AGAIN; exit 0 ;;
      failure) blocked_reason="the independent review requested changes" ;;
      success) ;;
      *) log "PR #$pr: review status '$review'"; continue ;;
    esac
  fi

  if [ -n "$blocked_reason" ]; then
    n=$(count_labels fix- <<<"$info")
    if [ "$n" -lt "$MAX_FIX" ]; then
      ensure_label "fix-$((n + 1))" BFD4F2
      act gh pr edit "$pr" -R "$R" --add-label "fix-$((n + 1))"
      dispatch fix "$pr"
    elif [ "$blocked_reason" = "CI failed" ]; then
      ask_pr "$pr" "CI is still failing after $MAX_FIX fix rounds. A failing build can't be parked, so it needs your judgement."
    else
      # The review still objects after the cap: an arbiter rules instead of asking Eddie.
      arbiter=$(head_status agent-arbiter)
      if [ "$arbiter" = failure ]; then
        if has_label final-fix <<<"$info"; then
          ask_pr "$pr" "The arbiter asked for one final fix, but no new commit came of it. Needs your judgement."
        else
          ensure_label final-fix B60205
          act gh pr edit "$pr" -R "$R" --add-label final-fix
          dispatch fix "$pr"
        fi
      elif has_label arbitrated <<<"$info"; then
        ask_pr "$pr" "The review still finds blocking problems after the arbiter ruled. The arbiter's ruling and the latest review are above."
      else
        ensure_label arbitrated 5319E7
        act gh pr edit "$pr" -R "$R" --add-label arbitrated
        dispatch_capped arbitrate "$pr" pr   # if capped, it filed a pipeline bug (checked below)
      fi
    fi
    if [ "$asked" = true ] || has_label needs-human <<<"$(gh pr view "$pr" -R "$R" --json labels)"; then exit $AGAIN; fi
    exit 0
  fi

  # CI green + review approved.
  case "$(jq -r .mergeable <<<"$info")" in
    MERGEABLE)
      # Feedback from Eddie that no review has read yet: it landed after the last review
      # gathered his comments, before the owner job labelled it, or that job failed. Hand it
      # to a fix round instead of merging. The labels' own events don't wake us. A comment in
      # the same second as the review's stamp counts as unread: a spare fix round is cheap.
      seen=$(gh api "repos/$R/issues/$pr/comments" --paginate --jq '.[].body | select(startswith("<!-- agent-review -->"))' |
        sed -n 's/^<!-- eddie-gathered: \([^ ]*\) -->$/\1/p' | sort | tail -1)
      linked=""; [[ "$(jq -r .headRefName <<<"$info")" =~ ^claude/issue-([0-9]+)$ ]] && linked="${BASH_REMATCH[1]}"
      unread=$("$(protected owner-feedback.sh)" "$pr" "$linked" | jq --arg t "$seen" '[.[] | select(.at >= $t)] | length')
      if [ "$unread" -gt 0 ]; then
        log "PR #$pr: Eddie commented since the last review; not merging"
        act gh pr edit "$pr" -R "$R" --add-label eddie --add-label eddie-new
        exit $AGAIN
      fi
      title=$(jq -r .title <<<"$info")
      why=$(jq -r .body <<<"$info" | sed -n 's/^<!-- why: \(.*\) -->$/\1/p' | head -1)
      act gh pr merge "$pr" -R "$R" --merge --delete-branch --match-head-commit "$sha" \
        --subject "$title (#$pr)" --body "${why:-Merged after CI and an independent agent review.}"
      # The merge has happened, so nothing here may stop the pass before the deploy.
      if ! side_step_ok collect-followups; then
        log "not collecting follow-ups from #$pr while its pipeline bug is open"
      elif [ "$DRY_RUN" != true ]; then
        err=$(mktemp)
        if ! python3 -I "$HERE/collect-followups.py" "$pr" 2>"$err"; then
          cat "$err" >&2
          { echo "collect-followups: collect-followups.py failed"; echo; cat "$err"; } > "$err.error"
          bug=$(file_bug collect-followups "$err.error" "$err") || bug="(couldn't file one)"
          log "couldn't collect follow-ups from #$pr; pipeline bug #$bug"
        fi
      fi
      branch=$(jq -r .headRefName <<<"$info")
      if [[ "$branch" =~ ^claude/issue-([0-9]+)$ ]]; then
        issue="${BASH_REMATCH[1]}"
        if has_label kind:plan <<<"$info"; then
          apply_plan "$issue" "$pr"   # if it asked Eddie, step 3 now skips the issue
        else
          act gh issue edit "$issue" -R "$R" --add-label verifying --remove-label ready
          act gh issue comment "$issue" -R "$R" --body "Merged in #$pr. It will be verified on staging after the deploy."
          # A corrections file in Eddie's correction is applied by step 3 on a later pass.
        fi
      fi
      # Docs-only merges (plans, spec amendments) ship nothing, so skip the deploy.
      files=$(gh pr view "$pr" -R "$R" --json files --jq '.files[].path')
      if grep -qvE '^docs/|\.md$' <<<"$files"; then
        deploy
      else
        log "PR #$pr changed docs only; no deploy needed"
        exit $AGAIN   # no deploy will wake us, and plan merges are always docs-only
      fi
      exit 0 ;;
    *) log "PR #$pr: mergeability unknown; GitHub is still computing it"; exit $POLL ;;
  esac
done
if [ "$busy" = true ]; then exit 0; fi

# --- 3. Merged plans not yet applied (e.g. a previous apply failed) ---------------
for n in $(issues_with kind:plan | jq '.[] | select([.labels[].name] | (index("needs-human") or index("hold")) | not) | .number'); do
  merged=$(gh pr list -R "$R" --head "claude/issue-$n" --state merged --json number --jq '.[0].number // empty')
  if [ -n "$merged" ]; then apply_plan "$n" "$merged"; exit $AGAIN; fi
done
# Eddie's merged correction whose corrections file isn't applied yet (hold.py found it, and
# keeps the hold up until it is). If it fails, it becomes a pipeline bug that the priority
# issue waits on, and it's retried once that bug closes. Pipeline bugs start while holding.
# The subshell has set -e on, so any failing step stops it and lands here.
while read -r n merged; do
  [ -n "$n" ] || continue
  if ! side_step_ok corrections-apply; then
    log "#$n: not applying the corrections file from #$merged while its pipeline bug is open"; continue
  fi
  log "#$n: applying the corrections file from #$merged"
  out=$(mktemp); err=$(mktemp)
  set +e; (set -e; apply_plan "$n" "$merged" keep-open) >"$out" 2>"$err"; rc=$?; set -e
  cat "$out"; cat "$err" >&2
  if [ "$rc" = 0 ]; then
    act gh issue comment "$n" -R "$R" --body "Applied the corrections file from #$merged: the issues it rewrote or retired are updated.
<!-- corrections-applied: $merged -->"
  else
    { echo "corrections-apply: applying the corrections file from #$merged failed"; echo; cat "$err"; } > "$err.error"
    cat "$out" "$err" > "$out.log"
    bug=$(file_bug corrections-apply "$err.error" "$out.log" "$n")
    log "#$n: the corrections file from #$merged didn't apply; it waits on pipeline bug #$bug"
  fi
  exit $AGAIN
done < "$corrections_file"

# --- 4. Broken staging? -------------------------------------------------------------
# Step 1 waited out any deploy still running, so the newest one has finished.
last=$(snap '.deploys.last // empty')
last_ok=false
if [ -n "$last" ] && [ "$(jq -r .conclusion <<<"$last")" = success ]; then last_ok=true; fi
if [ -n "$last" ] && [ "$last_ok" = false ]; then
  conclusion=$(jq -r .conclusion <<<"$last")
  open=$(issues_with deploy-failure)
  # A deploy fix waiting for verification. If staging hasn't been deployed since it went
  # into verification (a docs-only merge, or a "nothing to fix" build), or that deploy
  # was cancelled, deploy now. If it failed, the fix didn't hold: back to a build.
  fixing=$(jq -r '[.[] | select([.labels[].name] | index("verifying") and (index("needs-human") or index("hold") or index("blocked-by-pipeline") | not))] | .[0].number // empty' <<<"$open")
  if [ -n "$fixing" ]; then
    since=$(gh api "repos/$R/issues/$fixing/timeline" --paginate \
      --jq '.[] | select(.event == "labeled" and .label.name == "verifying") | .created_at' | tail -1)
    # No label time found: assume a deploy since, so this can't redeploy forever.
    if [ "$conclusion" = cancelled ] || { [ -n "$since" ] && [[ ! "$(jq -r .createdAt <<<"$last")" > "$since" ]]; }; then
      log "#$fixing is waiting for a deploy to verify against"; deploy; exit 0
    fi
    for l in $(jq -r --argjson n "$fixing" '.[] | select(.number == $n) | .labels[].name | select(startswith("wait-"))' <<<"$open"); do
      act gh issue edit "$fixing" -R "$R" --remove-label "$l"
    done
    act gh issue edit "$fixing" -R "$R" --remove-label verifying --add-label ready
    act gh issue comment "$fixing" -R "$R" --body "The staging deploy failed again at $(jq -r '.headSha[:7]' <<<"$last") ($conclusion): $(jq -r .url <<<"$last"). Back to a build."
    exit $AGAIN
  fi
  if [ "$conclusion" = failure ] && [ "$(jq length <<<"$open")" = 0 ]; then
    sha=$(jq -r .headSha <<<"$last"); url=$(jq -r .url <<<"$last"); id=$(jq -r .databaseId <<<"$last")
    logs=$(gh run view "$id" -R "$R" --log-failed 2>/dev/null | tail -n 150 | cut -c1-300 || true)
    ms=$(gh api "repos/$R/milestones?state=open&sort=due_on" --jq 'sort_by(.title) | .[0].title // empty')
    # shellcheck disable=SC2016
    act gh issue create -R "$R" --label ready --label bug --label deploy-failure ${ms:+--milestone "$ms"} \
      --title "Staging deploy failed at ${sha:0:7}" \
      --body "$(printf 'The staging deploy of %s failed: %s\n\nThis includes the acceptance tests, which run after the deploy. Find the root cause and fix it. Use `gcloud logging read` and Error Reporting on the staging project if it fails at runtime.\n\n<details><summary>Failed step log (tail)</summary>\n\n```\n%s\n```\n</details>' "$sha" "$url" "$logs")"
    exit $AGAIN
  fi
fi

# --- 5. Verify merged work on staging ------------------------------------------------
# An issue whose verifier said "not yet" waits for the time it gave. Nothing wakes us
# then except the cron, so it's verified on the first pass after that time.
verify_after() {  # $1 = issue: the latest "verify again after" epoch, or nothing
  gh api "repos/$R/issues/$1/comments" --paginate --jq '.[].body' |
    sed -n 's/.*<!-- verify-after: \([0-9]*\) -->.*/\1/p' | tail -1
}
if [ "$last_ok" = true ]; then
  pending=$(issues_with verifying | jq -r '[.[] | select([.labels[].name] | (index("needs-human") or index("hold") or index("blocked-by-pipeline")) | not)] | sort_by(.number)
              | .[] | "\(.number) \([.labels[].name | select(startswith("wait-"))] | length > 0)"')
  v=""
  while read -r n waiting; do
    [ -n "$n" ] || continue
    if [ "$waiting" = true ]; then
      after=$(verify_after "$n")
      if [ -n "$after" ] && [ "$(date +%s)" -lt "$after" ]; then
        log "#$n can't be verified until $(date -u -d "@$after" +%H:%MZ)"; continue
      fi
    fi
    v="$n"; break
  done <<<"$pending"
  if [ -n "$v" ]; then dispatch_capped verify "$v" issue; [ "$asked" = true ] && exit $AGAIN; exit 0; fi
fi

# --- 6. Finished milestones -> release email -------------------------------------------
release_email() {  # $1 = milestone
  local ms="$1" list staging_sha everything listed
  list=$(gh issue list -R "$R" --milestone "$ms" --state closed --label kind:chunk --limit 200 --json number,title --jq '.[] | "- #\(.number) \(.title)"')
  staging_sha=$(gh run list -R "$R" --workflow deploy-staging.yml --branch staging --status success --limit 1 --json headSha --jq '.[0].headSha // empty') || staging_sha=""
  everything="(couldn't list what a promotion would take)"
  if [ -n "$staging_sha" ]; then
    if listed=$(GITHUB_REPOSITORY="$R" "$(protected release-contents.sh)" "$staging_sha"); then
      everything="${listed:-(nothing new since main)}"
    fi
  fi
  ensure_label release 1D76DB
  act gh issue create -R "$R" --label release --milestone "$ms" --title "Release ${ms%% *} to prod" --body "@$OWNER **$ms** is complete and verified on staging. You can promote it to prod whenever you like.

**Deploy:** run \`make promote\` in the repo. It shows exactly what goes, asks you to confirm, fast-forwards \`main\` and starts *Deploy prod*.

**What's in it**
$list

**Everything a promotion would take right now**
$everything

Close this issue once it's deployed."
}
milestones=$(snap '.milestones | sort_by(.title) | .[] | .title')
while IFS= read -r ms; do
  [ -n "$ms" ] || continue
  open_work=$(snap --arg ms "$ms" '[.issues[] | select(.milestone.title == $ms)
    | select([.labels[].name] | (index("human-task") or index("release") or index("tracker")) | not)] | length')
  # Closed issues aren't in the snapshot, so they're only counted for a milestone with no open work.
  [ "$open_work" = 0 ] || continue
  done_chunks=$(gh issue list -R "$R" --milestone "$ms" --state closed --label kind:chunk --limit 200 --json number --jq 'length')
  if [ "$done_chunks" -gt 0 ]; then
    if [ "$(gh issue list -R "$R" --label release --state all --limit 100 --json title | jq --arg t "Release ${ms%% *} to prod" '[.[] | select(.title == $t)] | length')" = 0 ]; then
      if ! side_step_ok release-email; then log "not sending the $ms release email while its pipeline bug is open"; continue; fi
      # The subshell has set -e on, so any failing step stops it and lands here.
      err=$(mktemp)
      set +e; (set -e; release_email "$ms") 2>"$err"; rc=$?; set -e
      cat "$err" >&2
      if [ "$rc" != 0 ]; then
        { echo "release-email: writing the release email for $ms failed"; echo; cat "$err"; } > "$err.error"
        bug=$(file_bug release-email "$err.error" "$err")
        log "the $ms release email failed; pipeline bug #$bug"
      fi
      exit $AGAIN
    fi
  fi
done <<<"$milestones"

# --- 7. Next issue -------------------------------------------------------------------
# Chunks build on each other, so nothing new starts while an agent PR waits on Eddie,
# except fixing a broken staging deploy, a pipeline bug (the waiting PR may be waiting on
# it), or Eddie's priority issue while staging isn't broken: a correction is how he
# unblocks things.
# Nor while a deploy fix waits for verification: a new chunk's deploy failing would look
# like that fix failing again.
if [ "$parked" = false ] && [ "$(issues_with deploy-failure verifying | jq length)" != 0 ]; then
  parked=true; log "a deploy fix is waiting for verification"
fi
if [ "$parked" = true ]; then log "an agent PR or a deploy fix is waiting; only deploy fixes, pipeline bugs and priority issues can start"; fi
if [ -n "$holding" ]; then log "holding for Eddie's priority issue(s) $holding; only they, deploy fixes and pipeline bugs can start"; fi
issues=$(issues_with ready)
deploy_failure_open=$(issues_with deploy-failure | jq 'length > 0')
# Issues that already have an open agent PR (held, or waiting on Eddie) aren't started again.
with_pr=$(snap -c '[.prs[] | select([.labels[].name] | index("agent-pr")) | .headRefName | capture("^claude/issue-(?<n>[0-9]+)$").n | tonumber]')

# A ready issue whose PR was merged by hand (Eddie merges the fix when the orchestrator is
# too broken to) goes to verification, as the merge step would have sent it. The merge step's
# comment marks the merges it saw, so an issue sent back to ready after a failed
# verification isn't moved again. Plans are applied by step 3 instead.
moved=false
while read -r n p; do
  [ -n "$n" ] || continue
  jq -e --argjson n "$n" '.[] | select(.number == $n and ([.labels[].name] | index("kind:plan") | not))' \
    <<<"$issues" >/dev/null || continue
  said=$(gh api "repos/$R/issues/$n/comments" --paginate --jq ".[].body | select(contains(\"Merged in #$p.\"))" | wc -l)
  [ "$said" -eq 0 ] || continue
  log "#$n: its PR #$p was merged by hand; sending it to verification"
  act gh issue edit "$n" -R "$R" --add-label verifying --remove-label ready
  act gh issue comment "$n" -R "$R" --body "Merged in #$p. It will be verified on staging after the deploy."
  moved=true
done < <(snap '.merged_prs[] | select(.headRefName | test("^claude/issue-[0-9]+$")) | "\(.headRefName | ltrimstr("claude/issue-")) \(.number)"' |
         awk '!seen[$1]++')
if [ "$moved" = true ]; then exit $AGAIN; fi

# Release issues whose agent run died without cleaning up (nothing is running now).
for n in $(jq -r '.[] | select([.labels[].name] | index("in-progress")) | .number' <<<"$issues"); do
  act gh issue edit "$n" -R "$R" --remove-label in-progress
done

# Order: deploy fix, pipeline bug, Eddie's priority issue, bugs, Eddie's other issues, then
# milestone and number. Work waiting on a pipeline bug doesn't start until it's released.
candidates=$(jq -r --argjson parked "$parked" --argjson dfopen "$deploy_failure_open" --argjson with_pr "$with_pr" \
               --argjson holding "$([ -n "$holding" ] && echo true || echo false)" '
  [ .[] | select([.labels[].name] | (index("needs-human") or index("hold") or index("held") or index("verifying") or index("human-task") or index("blocked-by-pipeline")) | not)
        | select(.number as $n | $with_pr | index($n) | not)
        | select(($holding | not) or ([.labels[].name] | (index("priority") or index("deploy-failure") or index("pipeline"))))
        | select(($parked | not) or ([.labels[].name] | (index("deploy-failure") or index("pipeline")))
                 or (([.labels[].name] | index("priority")) and ($dfopen | not))) ]
  | sort_by(([.labels[].name] | index("deploy-failure") | not),
            ([.labels[].name] | index("pipeline") | not),
            ([.labels[].name] | index("priority") | not),
            ([.labels[].name] | index("bug") | not),
            ([.labels[].name] | index("eddie") | not),
            (.milestone.title // "~"), .number)
  | .[].number' <<<"$issues")

prev_milestone_open() {  # open non-human issues in the milestone before $1
  local prev
  prev=$(awk -v m="$1" 'BEGIN{p=""} $0==m{print p; exit} {p=$0}' <<<"$milestones")
  [ -n "$prev" ] || { echo 0; return; }
  snap --arg ms "$prev" '[.issues[] | select(.milestone.title == $ms)
    | select([.labels[].name] | (index("human-task") or index("release") or index("tracker")) | not)] | length'
}

# Eddie replied on a human task: an agent reads it against the task's steps. Read-only and
# cheap, so it goes before ordinary builds. It runs whatever `holding` says, since his reply
# may be what unblocks things, but not while a deploy fix or pipeline bug is ready to start
# (the same exclusions as the candidates above, so one parked on Eddie doesn't block it). It
# still sits after step 2's open-PR busy exit: one thing at a time. A reply never holds or
# parks anything.
if ! jq -e '.[] | select([.labels[].name] | index("ready") and (index("deploy-failure") or index("pipeline")) and
     ((index("needs-human") or index("hold") or index("held") or index("blocked-by-pipeline")) | not))' <<<"$issues" >/dev/null; then
  reply=$(issues_with human-task human-reply | jq -r '[.[] | select([.labels[].name] | (index("hold") or index("held") or index("blocked-by-pipeline")) | not)] | sort_by(.number) | .[0].number // empty')
  if [ -n "$reply" ]; then
    log "#$reply: Eddie replied on a human task; reading it"
    act gh issue edit "$reply" -R "$R" --remove-label human-reply
    dispatch_capped human "$reply" issue
    [ "$asked" = true ] && exit $AGAIN
    exit 0
  fi
fi

for n in $candidates; do
  issue=$(jq --argjson n "$n" '.[] | select(.number == $n)' <<<"$issues")
  mode=build
  if has_label kind:plan <<<"$issue"; then
    mode=plan
    ms=$(jq -r '.milestone.title // ""' <<<"$issue")
    if [ "$(prev_milestone_open "$ms")" != 0 ]; then continue; fi  # plan just in time
  fi
  deps=$(jq -r '.body // ""' <<<"$issue" | grep -iE '^\s*depends on' | grep -oE '#[0-9]+' | tr -d '#' || true)
  blocked=false
  # The snapshot has every open issue and PR, so a dependency that isn't in it has closed.
  for d in $deps; do
    [ "$(snap --argjson d "$d" '[.issues[], .prs[] | select(.number == $d)] | length')" = 0 ] || { blocked=true; break; }
  done
  if [ "$blocked" = true ]; then continue; fi

  a=$(count_labels attempt- <<<"$issue")
  if [ "$a" -ge "$MAX_ATTEMPTS" ]; then
    if has_label pipeline <<<"$issue"; then
      act gh issue edit "$n" -R "$R" --add-label needs-human
      act gh issue comment "$n" -R "$R" --body "@$OWNER The agent tried to fix this pipeline bug $MAX_ATTEMPTS times without producing a PR. The failure's logs are in the issue, and the run logs are linked in the comments above. Reply here with guidance and it will try again."
      continue
    fi
    # The new pipeline bug goes first on the next pass.
    file_capped "$mode" "$n" "$a"
    exit $AGAIN
  fi
  ensure_label "attempt-$((a + 1))"
  act gh issue edit "$n" -R "$R" --add-label in-progress --add-label "attempt-$((a + 1))"
  dispatch "$mode" "$n"
  exit 0
done

log "nothing to do"
