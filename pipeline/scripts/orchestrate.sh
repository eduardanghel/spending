#!/usr/bin/env bash
# Stateless reconciler for the agent pipeline (CLAUDE.md "How work flows"). Many things run
# at once: up to MAX_RUNS agent runs and any number of open PRs. Merges and staging deploys
# stay one at a time, and one item (an issue or a PR) never has more than one run.
# orchestrator.yml's concurrency group runs one pass at a time, so passes never race.
#
# A pass, in order:
#
# The state, read once. Unless AGENTS_PAUSED is set, the pass first waits for the run that
# woke it (FINISHED_RUN) to finish. snapshot.py then reads open PRs and issues, recently
# merged PRs, milestones, agent runs in flight, the deploys and the API rate limit in a few
# batch calls. The workflow token shares about 1,000 requests an hour across the repo, so
# below MIN_BUDGET requests left the pass starts and merges nothing, and exits 0 with the
# reset time. The 3-hourly cron and the next wake-up take it from there. A new run also
# needs RUN_BUDGET (30) more per run in flight, so the runs already going can report. If
# a page of the run listing comes back full, the count can't be trusted: nothing starts.
#
# The shared one-at-a-time steps. Each may end the pass, as noted.
#   0. A usage-limit cooldown (the cooldown issue)                 -> stop until it ends
#   1. A staging deploy running or queued       -> no merge, verify or bug filing this pass
#      (a rebase of the next PR in line still goes out, so it's ready when the deploy ends)
#   2. Release work blocked by a pipeline bug that has since closed, or whose fix merged.
#      Collect the follow-ups of merged PRs labelled followups-pending, which a merge
#      skipped or failed to collect, once that step has no open bug and no deploy is in
#      flight (a failure would file a bug, which step 1 rules out). Hold or release work
#      around Eddie's priority issue (hold.py): held PRs and partial builds take no steps,
#      and items whose run was in flight when the hold began are held too. Then each agent
#      PR's next step is worked out, and at most one PR merges: the oldest approved one
#      that's ready (merge_next). Ready means CI green on its head,
#      agent-review success, mergeable, no unread feedback from Eddie, not held, staging not
#      broken, fewer than MAX_UNDEPLOYED merged PRs waiting for a deploy (none at all for a
#      migration, which deploys on its own), and on top of the current staging (behind.sh,
#      which ignores staging commits that touch only .github/workflows/). Only the deploy
#      fix and pipeline fixes merge while staging is broken, and only pipeline fixes while
#      the deploy fix waits for verification. A PR a gate has held for over an hour is
#      reported to Eddie once, so a gate that never opens can't stall things unnoticed. An
#      approved PR that's behind is sent to rebase.yml, a trusted job that rebases it when
#      that's clean, and nothing else merges that pass. If it couldn't, the agent's rebase
#      run does it. A merge deploys staging and ends the pass. Merges wait out each deploy,
#      so normally at most one merged PR waits for a deploy and merges go about as fast as
#      deploys do. MAX_UNDEPLOYED is a ceiling for when that breaks down, not a working depth.
#   3. A merged plan PR not yet applied                            -> create/rewrite issues
#      (and Eddie's merged correction: its corrections file, if it has one)
#   4. The last decisive staging deploy failed      -> file a bug listing what it took
#      (a deploy fix in verification: no deploy since -> redeploy; it failed again -> rebuild)
#   5. A milestone finished                                        -> release email
#      (the newest open release issue gets docs/prod-notes.md's pending steps when they change)
#   6. An issue whose PR Eddie merged by hand                      -> verification
#   Then in-progress issues with no run in flight lose the label.
#
# The start list, in priority order:
#   1. deploy-failure fixes   2. pipeline bugs   3. Eddie's priority issues
#   4. agent PRs labelled eddie-new (he commented) or correction (released after his
#      correction merged): a fix run outside the fix-N cap
#   5. Eddie's replies on human-task issues (human-reply)
#   6. the other agent PRs, oldest first: conflicts with staging -> rebase (twice at most,
#      then Eddie) | no CI -> start it | CI red -> fix | CI green, unreviewed -> review |
#      review rejected -> fix. After 3 fix rounds an arbiter parks open findings or orders
#      one final fix. Eddie is asked only if that fails, or if CI won't go green.
#   7. issues awaiting verification whose merge commit is in the last good deploy, while no
#      deploy is in flight and staging is green (unless the verifier said "not yet")
#   8. builds, then plans (just in time, once the previous milestone is finished), in the
#      order bug, eddie, milestone, number. Last, follow-up triage on the Follow-ups tracker:
#      when it has unticked items the last triage didn't leave for later (or that triage
#      was a day ago), fewer than FOLLOWUP_BACKLOG unparked follow-up issues are being
#      built or ready to start (their dependencies closed), and no triage, plan run or plan
#      PR is in flight. FOLLOWUP_BACKLOG is MAX_RUNS minus URGENT_RESERVE, the ordinary run
#      slots, so it is 8 with the default MAX_RUNS of 10.
# Runs start down the list until MAX_RUNS (10) are in flight, counting every agent.yml run
# whatever its mode. Items 5-8 leave the last URGENT_RESERVE (2) of them free, so items 1-4
# can always start. An item is skipped when it has a run in flight or one this pass started,
# or when it's parked: held, needs-human, hold, blocked-by-pipeline, or a dependency still
# open. While a priority issue holds the pipeline, or a deploy fix waits for verification,
# only urgent work starts. A run takes a few seconds to be listed, so the pass remembers
# what it started, and waits up to a minute for those runs to show up before it ends.
# A review, fix, verify or build that ends without a result 3 times files a pipeline bug
# (pipeline_bug.py), and the item waits on it, labelled blocked-by-pipeline. That bug is per
# mode, not per item, and while it's open the mode starts nothing except pipeline work.
# Side steps (the corrections apply, follow-up collection, the release email, the prod notes)
# also file a pipeline bug when they fail, and are skipped while it's open.
#
# Exit codes, read by orchestrate-loop.sh, which runs passes until one exits 0:
#   0  = something in flight will wake us (an agent run or a deploy), Eddie was asked,
#        the pipeline is paused, cooling down or low on API budget, or there's nothing to do
#   10 = state changed and nothing else will notice: look again now
#   11 = waiting on something short that can't wake us: GitHub computing mergeability (the
#        loop looks at most 3 times), or an item that changed in the last 2 minutes and may
#        have a run starting (the loop waits that out once)
#   other = an error, such as a state it couldn't read: the loop retries, and
#        after three in a row it files a pipeline bug
# Nothing polls for CI. ci.yml's wake job starts the orchestrator when an agent branch's CI
# finishes, and agent runs, rebase.yml and deploys hand back the same way.
#
# Labels: ready, in-progress, verifying, agent-pr, kind:plan, kind:chunk, bug,
#         deploy-failure, needs-human, human-task, human-reply (he replied on one), hold, draft, release, cooldown,
#         eddie (he has commented on the PR), eddie-new (not yet handed to a fix run),
#         priority (Eddie's correction: goes first), held (waiting for it to land),
#         correction (released after it merged: bring in line with it),
#         fix-N (rounds on a PR), rebase-N (conflict rebases on a PR), attempt-N (runs on an issue),
#         try-N (review/verify runs that ended without a result),
#         wait-N (verify runs that said "not checkable yet"; the time is in a comment),
#         vfail-N (failed verifications; from the third, Eddie is asked before each rebuild),
#         gate-held (Eddie was told a gate has held this approved PR for over an hour),
#         arbitrated, final-fix, follow-up, tracker (the rolling Follow-ups list),
#         pipeline (a bug in the pipeline itself), blocked-by-pipeline (waits on one).
set -euo pipefail
AGAIN=10
POLL=11
# Set by file_capped, dispatch_capped, apply_plan, ask_pr and the start list when they filed a pipeline
# bug or asked Eddie instead of acting. These functions are never called from if/||/&&, because bash turns off
# set -e inside them there.
asked=false

R="${GITHUB_REPOSITORY:?}"
OWNER="${OWNER:-eduardanghel}"
HERE="$(cd "$(dirname "$0")" && pwd)"
# Every body goes to gh as a file, through gh_body: a deploy failure's log tail, for one,
# is untrusted and can be long (gh_body.sh says why). Every temp file goes in $BODIES too,
# so the EXIT trap gh_body.sh sets removes them all.
# shellcheck source=pipeline/scripts/gh_body.sh
. "$HERE/gh_body.sh"
# Protected scripts (they guard the security model) stay in .github/workflows/scripts. Agent
# runs copy them next to this script; everywhere else they're at the repo root. The protected
# copy is looked for first, so a pipeline/ script of the same name can never stand in for it.
protected() {
  local p="$HERE/../../.github/workflows/scripts/$1"
  if [ -x "$p" ]; then echo "$p"; else echo "$HERE/$1"; fi
}
MAX_FIX=3
MAX_ATTEMPTS=3
# Agent runs in flight at most, and how many of them only urgent work (start-list items 1-4)
# may take. The MAX_RUNS repo variable (or a test's env) may lower it. Nothing can raise it
# past 10 or change the reserve, and a value that isn't a whole number falls back to 10.
URGENT_RESERVE=2
MAX_RUNS="${MAX_RUNS:-10}"
if ! [[ "$MAX_RUNS" =~ ^[0-9]+$ ]] || [ "$MAX_RUNS" -gt 10 ] || [ "$MAX_RUNS" -le "$URGENT_RESERVE" ]; then
  MAX_RUNS=10
fi
# Triage starts while fewer follow-up issues than this are ready to start or being built, so
# there's always follow-up work for the ordinary run slots without issues piling up.
FOLLOWUP_BACKLOG=$((MAX_RUNS - URGENT_RESERVE))
DRY_RUN="${DRY_RUN:-false}"

log() { echo "orchestrator: $*"; }
act() { log "→ $*"; [ "$DRY_RUN" = true ] || "$@"; }
# act for a gh call with a body, which goes as its last argument: gh_body hands it to gh as
# a file. The log shows the text where the file goes.
act_body() { log "→ gh ${*:1:$#-1} --body-file <<< ${!#}"; [ "$DRY_RUN" = true ] || gh_body "$@"; }
count_labels() { jq -r --arg p "$1" '[.labels[].name | select(startswith($p))] | length'; }
has_label() { jq -e --arg l "$1" '[.labels[].name] | index($l) != null' >/dev/null; }
# gh workflow run returns before the run is listed. Wait until it is, or an orchestrator
# run queued behind this one would see nothing running and deploy again.
await_run() {  # $1 = workflow file
  [ "$DRY_RUN" = true ] && return 0
  for _ in $(seq 20); do
    [ "$(gh run list -R "$R" --workflow "$1" --limit 10 --json status --jq '[.[] | select(.status != "completed")] | length')" -gt 0 ] && return 0
    sleep 3
  done
  log "warning: the $1 run didn't show up within a minute"
}
# What this pass started, keyed by issue or PR number (the value is the mode). A dispatched
# run takes a few seconds to be listed, so the pass never relies on the listing for what it
# has just started. agent.yml's per-number concurrency group is a second guard. Numbers are
# small, so an indexed array works as the map (macOS's bash 3.2 has no associative arrays).
started=()
dispatch() { act gh workflow run agent.yml -R "$R" --ref staging -f mode="$1" -f number="$2"; started[$2]=$1; }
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
# Whether issue $2 is the open pipeline bug for step $1. The marker that counts is the
# last one in the body, as in pipeline_bug.py: earlier ones can come from quoted logs.
own_bug() {  # $1 = step, $2 = issue number
  [ -n "$2" ] && snap -e --argjson n "$2" --arg s "$1" '
    [.issues[] | select(.number == $n and any(.labels[]; .name == "pipeline"))
     | [(.body // "") | scan("<!-- pipeline-failure: ([^:]*):")] | last | .[0]]
    | index($s) != null' >/dev/null
}

# Put a merged PR's follow-ups on the tracker. If that fails, file the step's pipeline bug
# and return 1. Only ever called after a merge, so it must not stop the pass itself.
# collect-followups.py honours DRY_RUN itself (it writes nothing), so a dry run still goes
# down the failure path when the script fails.
collect_followups() {  # $1 = PR
  local err rc bug
  if [ "$DRY_RUN" = true ]; then log "→ python3 collect-followups.py $1"; fi
  err=$(mktemp -p "$BODIES")
  rc=0; DRY_RUN="$DRY_RUN" python3 -I "$HERE/collect-followups.py" "$1" 2>"$err" || rc=$?
  cat "$err" >&2   # either way: a retry that then succeeded still says what failed
  if [ "$rc" -ne 0 ]; then
    { echo "collect-followups: collect-followups.py failed"; echo; cat "$err"; } > "$err.error"
    bug=$(file_bug collect-followups "$err.error" "$err") || bug="(couldn't file one)"
    log "couldn't collect follow-ups from #$1; pipeline bug #$bug"
    return 1
  fi
}
# A merged PR whose follow-ups weren't collected, so they aren't lost: step 2 of a later
# pass collects them once the step has no open bug, and only then takes the label off.
mark_followups_pending() {  # $1 = PR
  { ensure_label followups-pending C5DEF5 && act gh pr edit "$1" -R "$R" --add-label followups-pending; } ||
    log "couldn't label #$1 followups-pending; its follow-ups need collecting by hand"
}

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
SNAP_FILE=$(mktemp -p "$BODIES")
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
# When this pass began (epoch seconds), after the wait for the run that woke us. Only runs
# created since are the ones it started.
pass_start=$(date +%s)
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
# The signature names the mode but not the item: ten items failing the same way are one
# fault, so they share one bug, and each later item adds itself to it. The mode pauses at
# once, for the rest of this pass too.
file_capped() {  # $1 = mode, $2 = issue or PR
  local err logs id url status conclusion bug jobs jid jname runs live head
  # The last three runs, newest first. A run that has handed back no longer holds its item,
  # but may still be going: then --log-failed has nothing for it yet and the bug would be
  # empty. Its hand-back job wakes a pass that waits for it to finish, which files the bug.
  runs=$(gh run list -R "$R" --workflow agent.yml --limit 100 --json databaseId,displayTitle,url,status,conclusion |
    jq -r --arg t "Agent $1 #$2" '[.[] | select(.displayTitle == $t)][:3][] | "\(.databaseId) \(.url) \(.status) \(.conclusion // "none")"')
  live=$(awk 'NF && $3 != "completed" { print $1 " is still " $3; exit }' <<<"$runs")
  if [ -n "$live" ]; then
    log "#$2: the $1 agent hit its cap, but run $live; filing no pipeline bug until it ends"
    return
  fi
  err=$(mktemp -p "$BODIES"); logs=$(mktemp -p "$BODIES")
  echo "run ended without a result $MAX_ATTEMPTS times" > "$err"
  while read -r id url status conclusion; do
    [ -n "$id" ] || continue
    head="$url ($status, $conclusion"
    # Each failed job gets its own tail. Tailing the whole run showed only publish's
    # Report, which comes last and buried the work job's error.
    jobs=$(gh run view "$id" -R "$R" --json jobs </dev/null 2>/dev/null \
             --jq '.jobs[] | select(.conclusion == "failure" or .conclusion == "timed_out" or .conclusion == "cancelled") | "\(.databaseId) \(.name)"') || jobs=""
    if [ -z "$jobs" ]; then
      echo "=== $head; last 50 lines of the failed steps)"
      { gh run view "$id" -R "$R" --log-failed </dev/null 2>/dev/null || true; } | tail -n 50 | cut -c1-300
      continue
    fi
    while read -r jid jname; do
      echo "=== $head), job $jname (last 50 lines of its failed steps)"
      { gh run view --job "$jid" -R "$R" --log-failed </dev/null 2>/dev/null || true; } | tail -n 50 | cut -c1-300
    done <<<"$jobs"
  done <<<"$runs" > "$logs"
  bug=$(file_bug "agent-$1" "$err" "$logs" "$2")
  log "#$2: the $1 agent ended without a result $MAX_ATTEMPTS times; it waits on pipeline bug #$bug"
  open_steps=$(printf '%s\nagent-%s\n' "$open_steps" "$1" | sed '/^$/d' | sort -u)
  asked=true
}

# Whether an issue, or a PR's issue, is labelled pipeline, read from the snapshot.
is_pipeline_item() {  # $1 = number, $2 = pr|issue
  local n="$1"
  if [ "$2" = pr ]; then
    n=$(snap --argjson p "$1" '[.prs[] | select(.number == $p)][0].headRefName // ""
          | capture("^claude/issue-(?<n>[0-9]+)$").n // empty')
    [ -n "$n" ] || return 1
  fi
  [ "$(snap --argjson n "$n" '[.issues[] | select(.number == $n)][0].labels // [] | any(.name == "pipeline")')" = true ]
}

# An open pipeline bug for a mode (step agent-<mode>) pauses that mode for every item until
# it's fixed: there's one bug, so there's one fix, and runs that would fail the same way
# don't start. Pipeline work is exempt in every mode, or a paused build or review would
# stop the pipeline from fixing itself. Call it before an item's labels change.
mode_paused() {  # $1 = mode, $2 = number, $3 = pr|issue
  grep -qxF "agent-$1" <<<"$open_steps" || return 1
  if is_pipeline_item "$2" "$3"; then return 1; fi
  if [ "$3" = pr ]; then log "PR #$2: $1 runs are paused until the agent-$1 pipeline bug is fixed"
  else log "#$2: $1 runs are paused until the agent-$1 pipeline bug is fixed"; fi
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
      act_body "$3" comment "$2" -R "$R" "@$OWNER The $1 agent failed $MAX_ATTEMPTS times in a row without a result on this pipeline fix, so it's parked. The run logs are in the Actions tab. Reply here to retry."
      asked=true
    else
      file_capped "$1" "$2"
    fi
    return
  fi
  if mode_paused "$1" "$2" "$3"; then return; fi
  ensure_label "try-$((tries + 1))"
  act gh "$3" edit "$2" -R "$R" --add-label "try-$((tries + 1))"
  dispatch "$1" "$2"
}

ask_pr() {  # $1 = PR, $2 = why Eddie is needed
  act gh pr edit "$1" -R "$R" --add-label needs-human
  act_body pr comment "$1" -R "$R" "@$OWNER $2 Reply here with how to proceed, and your reply re-queues it."
  asked=true
}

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
    act_body issue comment "$1" -R "$R" "@$OWNER The plan PR #$2 merged without a \`docs/plans/*.issues.json\` file, so no issues were created. Needs a look."
    act gh issue edit "$1" -R "$R" --add-label needs-human
    asked=true
    return
  fi
  for f in $files; do
    tmp=$(mktemp -p "$BODIES")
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

# --- 1. A staging deploy in flight? ---------------------------------------------------
# It doesn't stop the pass: PR steps and builds go on, and the deploy wakes us when it ends.
# What reads how it ends waits for it. A verify would check a staging that's about to
# change, and a failure may yet be fixed by the deploy that's queued. Merges wait too: a
# merge's deploy would only queue behind this one, and while staging is in flux the safer
# call is to merge nothing. The next PR in line may still be rebased meanwhile.
deploy_busy=false
if [ "$(deploy_running)" -gt 0 ]; then
  deploy_busy=true
  log "a staging deploy is in flight; verifies wait for it"
fi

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

# Follow-ups that a merge didn't collect, because the step's bug was open or the step failed
# (merge_pr marked them). Once the step works again they're collected here. A failure files
# the bug again, so the rest wait for its fix. A pass during a deploy files no bugs (step
# 1), so they wait for that too: the deploy wakes the next pass, and nothing is lost.
if [ "$deploy_busy" = true ]; then
  if [ -n "$(snap '.followups_pending[]')" ]; then
    log "a staging deploy is in flight; pending follow-ups wait for it"
  fi
elif side_step_ok collect-followups; then
  # Their own search in the snapshot, not merged_prs: that's only the newest 100 merges.
  for pr in $(snap '.followups_pending[]'); do
    log "collecting follow-ups from #$pr, which its merge didn't"
    collect_followups "$pr" || break
    # Collecting twice adds nothing, so a label left on is retried harmlessly next pass.
    act gh pr edit "$pr" -R "$R" --remove-label followups-pending ||
      log "couldn't take followups-pending off #$pr"
  done
fi

# Hold or release work around Eddie's priority issue first, so the loop below sees the
# labels it set. It prints what it does, and only prints in a dry run. It also writes the
# priority issues holding the pipeline, which the start list reads, and the merged
# corrections still to apply, which step 3 reads. It's given the items with runs in flight
# (this pass hasn't started any yet): they're held too, and released once their runs end.
hold_file=$(mktemp -p "$BODIES"); corrections_file=$(mktemp -p "$BODIES")
# tee streams what it does to the log as it goes, so a failure part-way still shows it.
hold_log=$(mktemp -p "$BODIES")
in_flight=$(snap '[.runs[] | select(.number != null) | .number] | unique | map(tostring) | join(" ")')
DRY_RUN="$DRY_RUN" HOLD_ACTIVE_FILE="$hold_file" HOLD_CORRECTIONS_FILE="$corrections_file" HOLD_IN_FLIGHT="$in_flight" \
  python3 -I "$HERE/hold.py" | tee "$hold_log"
if grep -q "→ hold:" "$hold_log"; then stale=true; fi
holding=$(cat "$hold_file")
# Releases and holds change labels the steps below read, so read the state again after them.
# A dry run changed nothing, so its snapshot still holds.
if [ "$stale" = true ] && [ "$DRY_RUN" != true ]; then take_snapshot; guard_budget; fi
# Agent runs in flight, from the snapshot, keyed by issue or PR number (the value is the
# mode). A run whose publish job has finished has pushed and reported all it will, so it
# no longer blocks its item. It still counts towards the cap (n_runs) until it completes.
# Set when the pass is waiting on GitHub computing mergeability, or on a run that may be
# starting.
waiting=false
running=()
# Items whose listed run has finished publishing, with when that run last changed (epoch
# seconds). A change to the item up to then is the run's own hand-back. A later one may be
# a new run an earlier pass started that isn't listed yet, so it still counts as fresh.
listed_at=()
while read -r n m published at; do
  [ -n "$n" ] || continue
  if [ "$published" = true ]; then listed_at[$n]=$at; else running[$n]=$m; fi
done < <(snap '.runs[] | select(.number != null)
           | "\(.number) \(.mode) \(.publish_done) \(.updatedAt // "1970-01-01T00:00:00Z" | fromdateiso8601)"')
n_runs=$(snap '.runs | length')
# A full page of runs may hide more, and a run index that lags the newest runs misses
# them. Then the count, and which items have a run, can't be trusted: nothing starts, and
# no item loses its in-progress label for want of a listed run.
runs_complete=$(snap '.runs_complete')
if [ "$runs_complete" != true ]; then
  log "couldn't list every agent run in flight (a page came back full, or the run index is behind the newest runs); starting nothing this pass"
  [ "$n_runs" -ge "$MAX_RUNS" ] || n_runs=$MAX_RUNS
fi
# An item an earlier pass started may have a run that isn't listed yet. Its labels then
# changed in the last 2 minutes: an in-progress issue (a build), one with try-N (a verify,
# triage or human-task run), or
# any agent PR (try-N, fix-N, rebase-N). It counts as running, so it isn't freed, stepped or
# started again. The snapshot's updatedAt stands in for the label's time, which costs no
# calls. A change made before a run for the item (or a PR's issue) completed is that run's
# own hand-back, not a new start, so it doesn't count. Any other change, such as Eddie's
# comment, only delays the item by up to 2 minutes. The pass then polls, because a run that
# died at once wakes nobody. A fresh build or verify counts towards the cap, as it's most
# likely a real run; a fresh PR doesn't, as most are just a comment landing.
# Written to a file from a top-level call, so set -e holds.
fresh_file=$(mktemp -p "$BODIES")
snap -r --argjson cut "$((pass_start - 120))" '
  def t: (. // "1970-01-01T00:00:00Z") | fromdateiso8601;
  (.recent_runs // []) as $done
  | def fresh($nums): (.updatedAt | t) as $u
      | $u > $cut and ([$done[] | select(.number as $r | $nums | index($r)) | .updatedAt | t | select(. >= $u)] | length == 0);
    (.issues[] | select([.labels[].name] | (index("in-progress") or index("verifying") or any(startswith("try-"))))
       | select(fresh([.number])) | "issue \(.number) \(.updatedAt | t) \(.number)"),
    (.prs[] | select([.labels[].name] | index("agent-pr"))
       # A parked PR starts nothing, so a fresh change there (asking Eddie, a hold) is no run.
       | select([.labels[].name] | (index("needs-human") or index("held") or index("hold") or index("blocked-by-pipeline")) | not)
       # Nor does an approved PR a gate holds that Eddie was told about (gate-held): its
       # fresh change is that note. A comment from Eddie (eddie-new), a correction, a reset
       # review or a failed clean rebase would start a run, so any of those keeps it fresh.
       | select(([.labels[].name] | index("gate-held") and (index("eddie-new") or index("correction") | not))
                and .statuses != null and .statuses["agent-review"] == "success"
                and ((.statuses["rebase-clean"] // "") | IN("failure", "error") | not) | not)
       | ([.number] + [.headRefName | capture("^claude/issue-(?<n>[0-9]+)$").n | tonumber]) as $nums
       | select(fresh($nums)) | "pr \(.number) \(.updatedAt | t) \($nums | map(tostring) | join(" "))")' > "$fresh_file"
# When the youngest fresh item stops being fresh. A few quick polls can end inside its 2
# minutes, so the loop is told how long to wait (FRESH_WAIT_FILE) instead.
fresh_until=0
while read -r what n at nums; do
  [ -n "$n" ] || continue
  # Its run, or its issue's, is listed: the change is that run's, if the run is still
  # publishing or changed since.
  skip=false
  for m in $nums; do
    if [ -n "${running[$m]:-}" ]; then skip=true
    elif [ -n "${listed_at[$m]:-}" ] && [ "$at" -le "${listed_at[$m]}" ]; then skip=true
    fi
  done
  if [ "$skip" = true ]; then continue; fi
  running[$n]=fresh; waiting=true
  [ "$((at + 120))" -le "$fresh_until" ] || fresh_until=$((at + 120))
  if [ "$what" = issue ]; then
    log "#$n changed in the last 2 minutes; taking it as having a run that's starting"
    n_runs=$((n_runs + 1))
  fi
done < "$fresh_file"
# Whether an item has a run: one in flight, or one this pass started.
has_run() { [ -n "${running[$1]:-}" ] || [ -n "${started[$1]:-}" ]; }
# Whether another run may start. $1 = urgent (start-list items 1-4) or ordinary (5-8).
# Every run in flight, this pass's starts included, needs about RUN_BUDGET calls of the
# shared API budget to publish and hand back, so a new run starts only while that much is
# left over above MIN_BUDGET for each of them. Merges and side steps keep the plain floor.
RUN_BUDGET=30
budget_logged=false
room() {
  local limit="$MAX_RUNS" live need
  [ "$1" = urgent ] || limit=$((MAX_RUNS - URGENT_RESERVE))
  live=$((n_runs + ${#started[@]}))
  need=$((MIN_BUDGET + RUN_BUDGET * live))
  if [ "$(snap .rate_remaining)" -lt "$need" ]; then
    if [ "$budget_logged" = false ]; then
      log "API budget: $(snap .rate_remaining) left, and new runs need $need ($MIN_BUDGET + $RUN_BUDGET per run in flight); none start"
      budget_logged=true
    fi
    return 1
  fi
  [ "$live" -lt "$limit" ]
}

# An agent status on the PR's head. The snapshot has none when it couldn't tie the
# branch's tip to the head, and then they're read for the exact head.
head_status() {  # $1 = context; uses $info and $sha
  if [ "$(jq '.statuses == null' <<<"$info")" = true ]; then
    gh api "repos/$R/commits/$sha/statuses" --jq "[.[] | select(.context == \"$1\")][0].state // empty"
  else
    jq -r --arg c "$1" '.statuses[$c] // empty' <<<"$info"
  fi
}

# The next step each agent PR needs, worked out once: the merge below takes at most one,
# and the start list takes the rest. Parking is per PR, so one waiting on Eddie stops only
# itself. pr_ci holds the PR's CI run.
pr_step=(); pr_ci=()
classify_pr() {  # $1 = PR
  local pr="$1" info sha linked ci="" review s
  info=$(snap --argjson n "$pr" '.prs[] | select(.number == $n)')
  sha=$(jq -r .headRefOid <<<"$info")
  linked=$(jq -r '.headRefName | capture("^claude/issue-(?<n>[0-9]+)$").n' <<<"$info")
  if has_label held <<<"$info"; then
    # Held for Eddie's correction: no steps, and it doesn't keep the priority issue waiting.
    log "PR #$pr held for Eddie's priority issue"; s=held
  elif has_label needs-human <<<"$info" || has_label hold <<<"$info" || has_label blocked-by-pipeline <<<"$info"; then
    log "PR #$pr parked (needs-human/hold/blocked-by-pipeline)"; s=parked
  elif [ "${running[$pr]:-}" = fresh ]; then
    log "PR #$pr changed in the last 2 minutes; leaving it for now"; s=running
  elif has_run "$pr" || { [ -n "$linked" ] && has_run "$linked"; }; then
    # Its own run, or its issue's build still publishing: either may push a new head.
    log "PR #$pr has an agent run in flight"; s=running
  elif [ "$(jq -r .mergeable <<<"$info")" = CONFLICTING ]; then
    # Staging moved on and the PR conflicts: rebase it first. CI and review on a conflicting
    # head would be wasted, because the rebase makes a new head that needs both again.
    s=rebase
  elif has_label eddie-new <<<"$info"; then s=eddie-new
  elif has_label correction <<<"$info"; then s=correction
  else
    # The snapshot lists the latest 100 CI runs. A head whose run is older than those is
    # looked up on its own, so it isn't mistaken for a head with no run.
    ci=$(jq '.ci // empty' <<<"$info")
    if [ -z "$ci" ]; then
      ci=$(gh run list -R "$R" --workflow ci.yml --commit "$sha" --json status,conclusion,event,databaseId,startedAt \
            --jq '[.[] | select(.event == "push" or .event == "workflow_dispatch")][0] // empty')
    fi
    if [ -z "$ci" ]; then s="ci-start"
    elif [ "$(jq -r .status <<<"$ci")" != completed ]; then s="ci-running"
    else
      case "$(jq -r .conclusion <<<"$ci")" in
        success)
          review=$(head_status agent-review)
          case "$review" in
            ""|pending) s=review ;;
            failure) s=fix-review ;;
            success) if [ "$(jq -r .mergeable <<<"$info")" = MERGEABLE ]; then s=merge; else s=mergeability; fi ;;
            *) log "PR #$pr: review status '$review'"; s=none ;;
          esac ;;
        cancelled) s="ci-rerun" ;;
        *) s=fix-ci ;;
      esac
    fi
  fi
  pr_step[$pr]=$s; pr_ci[$pr]=$ci
}

# The merge queue picked this PR. Unless Eddie left feedback no review has read, it merges
# and deploys, and always ends the pass.
merge_pr() {  # $1 = PR, $2 = the files it changes
  local pr="$1" info sha seen linked unread title why branch issue
  info=$(snap --argjson n "$pr" '.prs[] | select(.number == $n)')
  sha=$(jq -r .headRefOid <<<"$info")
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
  act_body pr merge "$pr" -R "$R" --merge --delete-branch --match-head-commit "$sha" \
    --subject "$title (#$pr)" "${why:-Merged after CI and an independent agent review.}"
  # The merge has happened, so nothing here may stop the pass before the deploy.
  branch=$(jq -r .headRefName <<<"$info")
  if [[ "$branch" =~ ^claude/issue-([0-9]+)$ ]]; then
    issue="${BASH_REMATCH[1]}"
    if has_label kind:plan <<<"$info"; then
      apply_plan "$issue" "$pr"   # if it asked Eddie, step 3 now skips the issue
    else
      act gh issue edit "$issue" -R "$R" --add-label verifying --remove-label ready
      act_body issue comment "$issue" -R "$R" "Merged in #$pr. It will be verified on staging after the deploy."
      # A corrections file in Eddie's correction is applied by step 3 on a later pass.
    fi
  fi
  # After the verifying label, so a fix for this step that fails again reopens its bug.
  # The step's own fix runs it despite the open bug: its merge is the test of the fix.
  # A merge that doesn't collect marks the PR, and a later pass collects it (step 2).
  if ! side_step_ok collect-followups && ! own_bug collect-followups "${issue:-}"; then
    log "not collecting follow-ups from #$pr while its pipeline bug is open"
    mark_followups_pending "$pr"
  elif ! collect_followups "$pr"; then
    mark_followups_pending "$pr"
  fi
  # Docs-only merges (plans, spec amendments) ship nothing, so skip the deploy.
  if ships <<<"$2"; then
    deploy
  else
    log "PR #$pr changed docs only; no deploy needed"
    exit $AGAIN   # no deploy will wake us, and plan merges are always docs-only
  fi
  exit 0
}

# Whether a list of files, on stdin, changes anything a deploy ships.
ships() { awk 'NF && !/^docs\// && !/\.md$/ { f = 1 } END { exit !f }'; }

# The agent's rebase run, twice in a row at most, then Eddie. $info is the PR's snapshot.
dispatch_rebase() {  # $1 = PR
  local n
  if mode_paused rebase "$1" pr; then return; fi
  n=$(count_labels rebase- <<<"$info")
  if [ "$n" -lt 2 ]; then
    ensure_label "rebase-$((n + 1))" BFD4F2
    act gh pr edit "$1" -R "$R" --add-label "rebase-$((n + 1))"
    dispatch rebase "$1"
  else
    ask_pr "$1" "This PR still conflicts with staging after two rebase runs in a row. Their summaries are above. It needs a manual rebase, or closing so the issue can be redone."
  fi
}

# rebase.yml's trusted job brings an approved PR that's behind up to the current staging,
# when the rebase is clean. It hands back to us when it ends. If it couldn't (a conflict,
# workflow files, or an error), it marks that head rebase-clean: failure or error, and the
# agent's rebase run takes over under the rebase-N cap. A rebase already queued or running
# for the PR isn't asked for again: the next pass would only push a second one behind it.
request_rebase() {  # $1 = PR, $2 = urgent|ordinary; uses $info and $sha
  local pr="$1" clean busy
  clean=$(head_status rebase-clean)
  if [ "$clean" = failure ] || [ "$clean" = error ]; then
    if ! room "$2"; then log "PR #$pr is behind staging and needs a rebase run; it waits for a free run"; return; fi
    log "PR #$pr is behind staging, and the clean rebase couldn't bring it up ($clean); dispatching a rebase run"
    dispatch_rebase "$pr"
    return
  fi
  if ! busy=$(gh run list -R "$R" --workflow rebase.yml --limit 50 --json status,displayTitle \
                --jq "[.[] | select(.displayTitle == \"Rebase #$pr\" and .status != \"completed\")] | length"); then
    log "PR #$pr: couldn't tell whether a rebase is already running; not asking for one this pass"; return
  fi
  if [ "${busy:-0}" != 0 ]; then log "PR #$pr is behind staging; its rebase is already running"; return; fi
  # The job rebases this head only: the one CI and the review passed. If the branch moved
  # since, it does nothing, and the next pass looks at the new head.
  log "PR #$pr is behind staging; asking for a rebase before it merges"
  act gh workflow run rebase.yml -R "$R" --ref staging -f pr="$pr" -f head="$sha"
}

# Merged agent PRs that no successful deploy has taken yet, from staging's first-parent
# history since the last good deploy. Docs-only merges never deploy, so they don't count.
# Only merge_pr writes a "(#N)" subject, so each one counts. A "Merge pull request #N"
# (Eddie merging by hand) counts unless the snapshot knows N isn't an agent PR. When the
# history can't be read, the queue counts as full: nothing merges blind. queued_migration
# says whether one of them carries a migration, which has to deploy on its own.
MAX_UNDEPLOYED=10
STAGING=refs/remotes/origin/staging
undeployed=$MAX_UNDEPLOYED
queued_migration=false
# The files a diff changes, one per line. Unquoted and NUL-separated, so a non-ASCII or
# quoted name keeps its directory in front; pipefail makes a failing diff fail the call.
changed_files() { git -c core.quotePath=false diff -z --no-renames --name-only "$@" | tr '\0' '\n'; }
has_migration() { awk '/(^|\/)migrations\// { f = 1 } END { exit !f }'; }
count_undeployed() {
  local last merges others h subj n files
  local ours='\(#([0-9]+)\)$' github='^Merge pull request #([0-9]+) '
  undeployed=$MAX_UNDEPLOYED
  last=$(snap '.deploys.last_success_sha // empty')
  if [ -z "$last" ]; then log "no successful staging deploy found; counting the deploy queue as full"; return; fi
  if ! git fetch --quiet origin "+refs/heads/staging:$STAGING" || ! git cat-file -e "$last^{commit}" 2>/dev/null; then
    log "couldn't read staging's history since the last good deploy (${last:0:7}); counting the deploy queue as full"
    return
  fi
  # A file, not a pipe into the loop, so a failing git log stops the pass instead of counting 0.
  merges=$(mktemp -p "$BODIES")
  git log --merges --first-parent --format='%H %s' "$last..$STAGING" > "$merges"
  # Merged PRs the snapshot knows aren't agent PRs.
  others=$(snap -c '[.merged_prs[] | select(.headRefName | test("^claude/issue-[0-9]+$") | not) | .number]')
  undeployed=0
  while read -r h subj; do
    [ -n "$h" ] || continue
    if [[ "$subj" =~ $ours ]]; then :
    elif [[ "$subj" =~ $github ]]; then
      n="${BASH_REMATCH[1]}"
      if jq -e --argjson n "$n" 'index($n) != null' <<<"$others" >/dev/null; then continue; fi
    else continue
    fi
    files=$(changed_files "$h^1" "$h")
    if ships <<<"$files"; then
      undeployed=$((undeployed + 1))
      if has_migration <<<"$files"; then queued_migration=true; fi
    fi
  done < "$merges"
}

# An approved, green PR that a gate has held for over an hour (going by when the PR last
# changed, which a held PR rarely does) is reported to Eddie once. It isn't parked: it
# merges by itself once the gate opens. The note says why it waits, so a gate that never
# opens can't stall the pipeline without anyone hearing of it. The gate-held label marks
# a PR he was told about; it's in the snapshot, so nothing is read to find out, and a
# read that fails can't post twice. A failed comment is logged and tried next pass.
gate_held() {  # $1 = PR, $2 = why it waits; uses $info
  local age
  if has_label gate-held <<<"$info"; then return 0; fi
  age=$(jq -r '(now - ((.updatedAt // "1970-01-01T00:00:00Z") | fromdateiso8601)) | floor' <<<"$info")
  [ "$age" -gt 3600 ] || return 0
  if ! act_body pr comment "$1" -R "$R" "@$OWNER PR #$1 is approved and green, but it has waited over an hour to merge because $2. It merges by itself once that clears. If it never does, something needs a look."; then
    log "PR #$1: couldn't tell Eddie it's held; trying again next pass"; return 0
  fi
  if ! act gh label create gate-held -R "$R" --color EDEDED --force >/dev/null ||
     ! act gh pr edit "$1" -R "$R" --add-label gate-held; then
    log "PR #$1: couldn't mark it as reported; Eddie may hear of it again"
  fi
}

# At most one merge a pass: the oldest approved PR that's ready. The deploy fix is the only
# way staging gets unbroken, so it skips the gates that wait on a deploy. A pipeline fix
# skips the broken-staging and deploy-fix gates, or a pipeline bug that a deploy fix waits
# on could never merge, and nothing would move again. Anything that can't be checked stops
# the merge for this pass. A rebase may go out while a deploy runs, but the merge waits.
merge_next() {
  local approved="" pr info sha linked deploy_fix pipeline_fix gate broken="" queue="" verifying="" files where decisive
  for pr in $agent_prs; do
    if [ "${pr_step[$pr]}" = merge ]; then approved+="$pr "; fi
  done
  [ -n "$approved" ] || return 0
  # A deploy fix waiting on a pipeline bug isn't being verified, so it holds nothing up.
  if [ "$(issues_with deploy-failure verifying | jq '[.[] | select([.labels[].name] | index("blocked-by-pipeline") | not)] | length')" != 0 ]; then
    verifying="a deploy fix is waiting for verification"
  fi
  count_undeployed
  # Any ending but success breaks staging (a timeout too), and a cancelled or skipped deploy
  # since leaves it as broken as it was.
  decisive=$(snap '.deploys.last_decisive_conclusion // empty')
  if [ -n "$decisive" ] && [ "$decisive" != success ]; then
    broken="staging is broken (the last deploy ended in $decisive)"
  fi
  if [ "$undeployed" -ge "$MAX_UNDEPLOYED" ]; then
    queue="$undeployed merged PRs wait for a deploy"
  elif [ "$queued_migration" = true ]; then
    queue="a merged migration waits to deploy on its own"
  fi
  for pr in $approved; do
    info=$(snap --argjson n "$pr" '.prs[] | select(.number == $n)')
    sha=$(jq -r .headRefOid <<<"$info")
    linked=$(jq -r '.headRefName | capture("^claude/issue-(?<n>[0-9]+)$").n' <<<"$info")
    deploy_fix=false; pipeline_fix=false
    if [ -n "$linked" ] && [ "$(issues_with deploy-failure | jq --argjson n "$linked" '[.[] | select(.number == $n)] | length')" != 0 ]; then
      deploy_fix=true
    fi
    if [ -n "$linked" ] && [ "$(issues_with pipeline | jq --argjson n "$linked" '[.[] | select(.number == $n)] | length')" != 0 ]; then
      pipeline_fix=true
    fi
    if [ "$deploy_fix" = false ]; then
      gate="$queue"
      if [ "$pipeline_fix" = false ]; then gate="${verifying:-${broken:-$queue}}"; fi
      if [ -n "$gate" ]; then log "PR #$pr waits: $gate"; gate_held "$pr" "$gate"; continue; fi
    fi
    if ! git fetch --quiet origin "+refs/heads/staging:$STAGING" "$sha" || ! files=$(changed_files "$STAGING...$sha"); then
      log "PR #$pr: couldn't read what it changes; no merge this pass"; return 0
    fi
    # Expand, then contract in a later deploy: a migration goes out in a deploy of its own.
    if [ "$deploy_fix" = false ] && [ "$undeployed" -gt 0 ] && has_migration <<<"$files"; then
      log "PR #$pr adds a migration, so it waits until no merged PR is waiting to deploy ($undeployed are)"
      gate_held "$pr" "it adds a migration, which waits until no merged PR is waiting to deploy"; continue
    fi
    if ! where=$("$HERE/behind.sh" "$sha"); then
      log "PR #$pr: couldn't tell whether it's on top of staging; no merge this pass"; return 0
    fi
    # Merging it now would skip the checks against what staging has become.
    if [ "$where" = behind ]; then
      if [ "$deploy_fix" = true ]; then request_rebase "$pr" urgent; else request_rebase "$pr" ordinary; fi
      return 0
    fi
    if [ "$deploy_busy" = true ]; then
      log "a staging deploy is in flight; nothing merges until it ends"; return 0
    fi
    merge_pr "$pr" "$files"
  done
}

agent_prs=$(snap '[.prs[] | select([.labels[].name] | index("agent-pr"))] | sort_by(.number) | .[].number')
for pr in $agent_prs; do classify_pr "$pr"; done
merge_next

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
  out=$(mktemp -p "$BODIES"); err=$(mktemp -p "$BODIES")
  set +e; (set -e; apply_plan "$n" "$merged" keep-open) >"$out" 2>"$err"; rc=$?; set -e
  cat "$out"; cat "$err" >&2
  if [ "$rc" = 0 ]; then
    act_body issue comment "$n" -R "$R" "Applied the corrections file from #$merged: the issues it rewrote or retired are updated.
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
# A deploy still in flight may yet go green, or be the redeploy this step would ask for, so
# the step waits for it. Then the newest deploy has finished.
SERVER="${GITHUB_SERVER_URL:-https://github.com}"
# What the failed deploy took that the last good one didn't: staging's merges in between,
# each with its diff. Whatever it can't read, it says so and points at the run.
failed_batch() {  # $1 = the failed deploy's SHA, $2 = its run's URL
  local good list subj
  local ours='\(#([0-9]+)\)$' github='^Merge pull request #([0-9]+) '
  good=$(snap '.deploys.last_success_sha // empty')
  if [ -z "$good" ]; then
    echo "No staging deploy has succeeded on record, so the suspects are every merge since the last known good deploy (unknown). The failed run is $2."
    return
  fi
  list=$(mktemp -p "$BODIES")
  if ! git fetch --quiet origin "+refs/heads/staging:$STAGING" ||
     ! git log --merges --first-parent --format=%s "$good..$1" > "$list"; then
    echo "Couldn't read staging's history from ${good:0:7} to ${1:0:7}. The failed run is $2."
    return
  fi
  if [ ! -s "$list" ]; then
    echo "Nothing merged between the last good deploy (${good:0:7}) and this one, so the cause may be outside the code. The failed run is $2."
    return
  fi
  echo "Merged since the last good deploy (${good:0:7}):"
  # Agents write the titles, so each is code, which can't @-mention anyone or open an
  # HTML comment that hides the rest of the body.
  while IFS= read -r subj; do
    subj=${subj//\`/\'}
    if [[ "$subj" =~ $ours ]] || [[ "$subj" =~ $github ]]; then
      echo "- \`$subj\`: $SERVER/$R/pull/${BASH_REMATCH[1]}/files"
    else
      echo "- \`$subj\`"
    fi
  done < "$list"
}
last=$(snap '.deploys.last // empty')
last_ok=false
if [ -n "$last" ] && [ "$(jq -r .conclusion <<<"$last")" = success ]; then last_ok=true; fi
if [ "$deploy_busy" = false ] && [ -n "$last" ] && [ "$last_ok" = false ]; then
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
    # Its builds produced a fix that merged, so they don't count towards the attempt cap.
    back=(--remove-label verifying --add-label ready)
    for l in $(jq -r --argjson n "$fixing" '.[] | select(.number == $n) | .labels[].name | select(startswith("attempt-"))' <<<"$open"); do
      back+=(--remove-label "$l")
    done
    act gh issue edit "$fixing" -R "$R" "${back[@]}"
    act_body issue comment "$fixing" -R "$R" "The staging deploy failed again at $(jq -r '.headSha[:7]' <<<"$last") ($conclusion): $(jq -r .url <<<"$last"). Back to a build."
    exit $AGAIN
  fi
  # The newest decisive deploy ended in anything but success: the newest one, or one
  # before a cancelled or skipped deploy, which left staging as broken as it was.
  failed=$(snap '.deploys.last_decisive // empty')
  if [ -n "$failed" ] && [ "$(jq -r .conclusion <<<"$failed")" != success ] && [ "$(jq length <<<"$open")" = 0 ]; then
    sha=$(jq -r .headSha <<<"$failed"); url=$(jq -r .url <<<"$failed"); id=$(jq -r .databaseId <<<"$failed")
    batch=$(failed_batch "$sha" "$url")
    logs=$(gh run view "$id" -R "$R" --log-failed 2>/dev/null | tail -n 150 | cut -c1-300 || true)
    ms=$(gh api "repos/$R/milestones?state=open&sort=due_on" --jq 'sort_by(.title) | .[0].title // empty')
    # shellcheck disable=SC2016
    act_body issue create -R "$R" --label ready --label bug --label deploy-failure ${ms:+--milestone "$ms"} \
      --title "Staging deploy failed at ${sha:0:7}" \
      "$(printf 'The staging deploy of %s failed: %s\n\nThis includes the acceptance tests, which run after the deploy. Find the root cause and fix it. Use `gcloud logging read` and Error Reporting on the staging project if it fails at runtime.\n\n**What this deploy took**\n\n%s\n\n<details><summary>Failed step log (tail)</summary>\n\n```\n%s\n```\n</details>' "$sha" "$url" "$batch" "$logs")"
    exit $AGAIN
  fi
fi

# --- 5. Finished milestones -> release email -------------------------------------------
# docs/prod-notes.md lists the manual steps the next prod deploy needs, such as a tfvars line
# Terraform can't work out. Its Pending section goes into each new release issue, and onto
# the newest open one whenever it changes. The marker records which version an issue has.
PROD_NOTES="${PROD_NOTES:-$HERE/../../docs/prod-notes.md}"
pending_notes() {  # the Pending section's text, or nothing when it has no entries
  [ -f "$PROD_NOTES" ] || return 0
  # A `## ` line inside a code block is part of a snippet, not a new section, so fences
  # are tracked as CommonMark does: a fence is indented at most three spaces, it closes
  # only with a bare run of its own character at least as long, and ``` with another
  # backtick after it is inline code. Entries are the `### ` lines outside fences.
  # A fence left open in a Pending entry would swallow `## Done`, and a later fence pair
  # can even rebalance it, so the done steps would reach the release issue unnoticed.
  # Done always follows Pending, so in Pending a bare `## Done` ends the section even
  # inside a fence, and the log names the fence to close.
  awk -v file="${PROD_NOTES##*/}" '
    function unclosed() {
      printf "orchestrator: warning: %s has a code fence at line %d that never closes\n", \
        file, opened > "/dev/stderr"
    }
    match($0, /^ ? ? ?(```+|~~~+)/) {
      run = substr($0, RSTART, RLENGTH); sub(/^ */, "", run)
      rest = substr($0, RSTART + RLENGTH)
      if (fence == "") {
        if (!(run ~ /^`/ && index(rest, "`"))) { fence = run; opened = NR }
      } else if (substr(run, 1, 1) == substr(fence, 1, 1) && length(run) >= length(fence) \
                 && rest ~ /^[ \t]*$/) {
        fence = ""
      }
    }
    fence != "" && p && $0 == "## Done" { unclosed(); fence = "" }
    fence == "" && /^## / { p = ($0 == "## Pending"); next }
    fence == "" && p && /^### / { entries++ }
    p { out[++n] = $0 }
    END {
      if (fence != "") unclosed()
      if (!entries) exit
      for (i = 1; i <= n; i++) if (started || out[i] != "") { started = 1; print out[i] }
    }' "$PROD_NOTES"
}
notes=$(pending_notes)
notes_marker="<!-- prod-notes: $(cksum <<<"$notes" | cut -d' ' -f1) -->"
notes_section() {
  printf '**Before you deploy**\n\n%s\n\nOnce a step is done, it moves under Done in `docs/prod-notes.md`.\n' "$notes"
}
release_email() {  # $1 = milestone
  local ms="$1" list staging_sha everything listed before="" marker=""
  if [ -n "$notes" ]; then before="$(notes_section)

" marker="

$notes_marker"
  fi
  list=$(gh issue list -R "$R" --milestone "$ms" --state closed --label kind:chunk --limit 200 --json number,title --jq '.[] | "- #\(.number) \(.title)"')
  staging_sha=$(gh run list -R "$R" --workflow deploy-staging.yml --branch staging --status success --limit 1 --json headSha --jq '.[0].headSha // empty') || staging_sha=""
  everything="(couldn't list what a promotion would take)"
  if [ -n "$staging_sha" ]; then
    if listed=$(GITHUB_REPOSITORY="$R" "$(protected release-contents.sh)" "$staging_sha"); then
      everything="${listed:-(nothing new since main)}"
    fi
  fi
  ensure_label release 1D76DB
  act_body issue create -R "$R" --label release --milestone "$ms" --title "Release ${ms%% *} to prod" "@$OWNER **$ms** is complete and verified on staging. You can promote it to prod whenever you like.

$before**Deploy:** run \`make promote\` in the repo. It shows exactly what goes, asks you to confirm, fast-forwards \`main\` and starts *Deploy prod*.

**What's in it**
$list

**Everything a promotion would take right now**
$everything

Close this issue once it's deployed.$marker"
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
      err=$(mktemp -p "$BODIES")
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

# A release issue opened before the notes changed gets them as a comment, and its body the
# new marker, so later passes see it's been told without reading comments. Only the newest
# open one: a promotion takes everything, so that's the one Eddie deploys from.
post_notes() {  # $1 = issue number, $2 = its body
  local body
  body=$(jq -r '.body // "" | gsub("[\r\n]*<!-- prod-notes: [0-9]+ -->[\r\n]*"; "")' <<<"$2")
  act_body issue comment "$1" -R "$R" "@$OWNER the next prod deploy needs these steps.

$(notes_section)"
  act_body issue edit "$1" -R "$R" "$body

$notes_marker"
}
if [ -n "$notes" ]; then
  release=$(snap '[.issues[] | select([.labels[].name] | index("release"))] | max_by(.number) // empty')
  if [ -n "$release" ] && ! jq -e --arg m "$notes_marker" '.body // "" | contains($m)' <<<"$release" >/dev/null; then
    n=$(jq -r .number <<<"$release")
    if ! side_step_ok prod-notes; then
      log "not posting the prod notes on #$n while their pipeline bug is open"
    else
      err=$(mktemp -p "$BODIES")
      set +e; (set -e; post_notes "$n" "$release") 2>"$err"; rc=$?; set -e
      cat "$err" >&2
      if [ "$rc" != 0 ]; then
        { echo "prod-notes: posting the prod notes on the release issue failed"; echo; cat "$err"; } > "$err.error"
        bug=$(file_bug prod-notes "$err.error" "$err")
        log "posting the prod notes on #$n failed; pipeline bug #$bug"
      fi
    fi
  fi
fi

# --- 6. A fix Eddie merged by hand ------------------------------------------------------
issues=$(issues_with ready)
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
  act_body issue comment "$n" -R "$R" "Merged in #$p. It will be verified on staging after the deploy."
  moved=true
done < <(snap '.merged_prs[] | select(.headRefName | test("^claude/issue-[0-9]+$")) | "\(.headRefName | ltrimstr("claude/issue-")) \(.number)"' |
         awk '!seen[$1]++')
if [ "$moved" = true ]; then exit $AGAIN; fi

# Release issues whose agent run died without cleaning up: in progress, but no run listed.
# Only when the listing is complete: a run that's merely missing from it is still going.
if [ "$runs_complete" = true ]; then
  for n in $(jq -r '.[] | select([.labels[].name] | index("in-progress")) | .number' <<<"$issues"); do
    if has_run "$n"; then continue; fi
    act gh issue edit "$n" -R "$R" --remove-label in-progress
  done
fi

# --- The start list -------------------------------------------------------------------
# Each kind has its own function, which starts the item or skips it and says why. Each sets
# outcome to started or skipped. They keep the guards their step had when the pass took one
# step: the try-N and attempt-N caps, the rebase-N and fix-N rounds, the hold and the
# dependency gate.
outcome=skipped

# A new chunk's deploy failing while a deploy fix waits for verification would look like that
# fix failing again, so only deploy fixes, pipeline bugs and priority issues start then.
deploy_fix_waiting=false
if [ "$(issues_with deploy-failure verifying | jq length)" != 0 ]; then
  deploy_fix_waiting=true
  log "a deploy fix is waiting for verification; only deploy fixes, pipeline bugs and priority issues can start"
fi
if [ -n "$holding" ]; then log "holding for Eddie's priority issue(s) $holding; only they, deploy fixes and pipeline bugs can start"; fi
deploy_failure_open=$(issues_with deploy-failure | jq 'length > 0')
# Issues that already have an open agent PR (held, or waiting on Eddie) aren't started again.
with_pr=$(snap -c '[.prs[] | select([.labels[].name] | index("agent-pr")) | .headRefName | capture("^claude/issue-(?<n>[0-9]+)$").n | tonumber]')

# Ready issues as "urgent N" (deploy fix, pipeline bug, Eddie's priority issue) or
# "ordinary N" (builds, then plans). Within each: bugs, Eddie's other issues, then milestone
# and number. Work waiting on a pipeline bug doesn't start until it's released.
ready_issues=$(jq -r --argjson dfwait "$deploy_fix_waiting" --argjson dfopen "$deploy_failure_open" --argjson with_pr "$with_pr" \
               --argjson holding "$([ -n "$holding" ] && echo true || echo false)" '
  def urgent: [.labels[].name] | (index("deploy-failure") or index("pipeline") or index("priority"));
  def plan: [.labels[].name] | index("kind:plan");
  [ .[] | select([.labels[].name] | (index("needs-human") or index("hold") or index("held") or index("verifying") or index("human-task") or index("blocked-by-pipeline")) | not)
        | select(.number as $n | $with_pr | index($n) | not)
        | select(($holding | not) or ([.labels[].name] | (index("priority") or index("deploy-failure") or index("pipeline"))))
        | select(($dfwait | not) or ([.labels[].name] | (index("deploy-failure") or index("pipeline")))
                 or (([.labels[].name] | index("priority")) and ($dfopen | not))) ]
  | sort_by(([.labels[].name] | index("deploy-failure") | not),
            ([.labels[].name] | index("pipeline") | not),
            ([.labels[].name] | index("priority") | not),
            ([.labels[].name] | index("bug") | not),
            ([.labels[].name] | index("eddie") | not),
            (.milestone.title // "~"), .number)
  | (.[] | select(urgent) | "urgent \(.number)"),
    (.[] | select((urgent | not) and (plan | not)) | "ordinary \(.number)"),
    (.[] | select((urgent | not) and plan) | "ordinary \(.number)")' <<<"$issues")

prev_milestone_open() {  # open non-human issues in the milestone before $1
  local prev
  prev=$(awk -v m="$1" 'BEGIN{p=""} $0==m{print p; exit} {p=$0}' <<<"$milestones")
  [ -n "$prev" ] || { echo 0; return; }
  snap --arg ms "$prev" '[.issues[] | select(.milestone.title == $ms)
    | select([.labels[].name] | (index("human-task") or index("release") or index("tracker")) | not)] | length'
}

# Prints the first of an issue's "Depends on" issues that's still open, or nothing.
# The snapshot has every open issue and PR, so a dependency that isn't in it has closed.
open_dependency() {  # stdin = the issue
  local d
  for d in $(jq -r '.body // ""' | grep -iE '^\s*depends on' | grep -oE '#[0-9]+' | tr -d '#' || true); do
    if [ "$(snap --argjson d "$d" '[.issues[], .prs[] | select(.number == $d)] | length')" != 0 ]; then
      echo "$d"; return
    fi
  done
}

# Start-list items 1-3 and 8: build or plan a ready issue.
start_issue() {  # $1 = issue, $2 = urgent|ordinary
  local n="$1" issue mode ms blocked a
  outcome=skipped
  if has_run "$n"; then log "#$n has an agent run in flight"; return; fi
  issue=$(jq --argjson n "$n" '.[] | select(.number == $n)' <<<"$issues")
  mode=build
  if has_label kind:plan <<<"$issue"; then
    mode=plan
    ms=$(jq -r '.milestone.title // ""' <<<"$issue")
    if [ "$(prev_milestone_open "$ms")" != 0 ]; then return; fi  # plan just in time
  fi
  blocked=$(open_dependency <<<"$issue")
  if [ -n "$blocked" ]; then log "#$n waits on #$blocked"; return; fi

  a=$(count_labels attempt- <<<"$issue")
  if [ "$a" -ge "$MAX_ATTEMPTS" ]; then
    if has_label pipeline <<<"$issue"; then
      act gh issue edit "$n" -R "$R" --add-label needs-human
      act_body issue comment "$n" -R "$R" "@$OWNER The agent tried to fix this pipeline bug $MAX_ATTEMPTS times without producing a PR. The failure's logs are in the issue, and the run logs are linked in the comments above. Reply here with guidance and it will try again."
      return
    fi
    # The new pipeline bug goes first on the next pass.
    file_capped "$mode" "$n"
    return
  fi
  if mode_paused "$mode" "$n" issue; then return; fi
  if ! room "$2"; then log "#$n waits for a free run"; return; fi
  ensure_label "attempt-$((a + 1))"
  act gh issue edit "$n" -R "$R" --add-label in-progress --add-label "attempt-$((a + 1))"
  dispatch "$mode" "$n"
  outcome=started
}

# Start-list items 4 and 6: an agent PR's next step, as classify_pr found it.
start_pr() {  # $1 = PR, $2 = urgent|ordinary
  local pr="$1" info sha ci n age arbiter blocked_reason=""
  outcome=skipped
  if has_run "$pr"; then log "PR #$pr has an agent run in flight"; return; fi
  info=$(snap --argjson n "$pr" '.prs[] | select(.number == $n)')
  sha=$(jq -r .headRefOid <<<"$info")
  ci="${pr_ci[$pr]}"
  case "${pr_step[$pr]}" in
    rebase|eddie-new|correction|review|fix-ci|fix-review)
      if ! room "$2"; then log "PR #$pr waits for a free run"; return; fi ;;
  esac
  case "${pr_step[$pr]}" in
    rebase)
      log "PR #$pr conflicts with staging; dispatching a rebase"
      dispatch_rebase "$pr" ;;
    eddie-new)
      # Eddie commented on the PR: do what he asked now, whatever CI or the review say. This
      # isn't a numbered fix round, so it doesn't count towards the cap. The label is removed
      # in the same pass, or the next pass would dispatch the same fix again.
      if mode_paused fix "$pr" pr; then return; fi
      log "PR #$pr: Eddie commented; dispatching a fix for his feedback"
      # Whatever the fix run does, this head needs a fresh review that reads his points.
      # Without this, an approved head could merge if the fix run died without pushing.
      act gh api "repos/$R/statuses/$sha" -f state=pending -f context=agent-review \
        -f description="Eddie left feedback; re-review needed" --silent
      dispatch fix "$pr"
      act gh pr edit "$pr" -R "$R" --remove-label eddie-new ;;
    correction)
      # Released after Eddie's correction merged: bring the PR in line with it, also outside
      # the cap. agent-report.sh removes the label when the fix is done, because the run reads
      # it. Until then a run that dies is retried here, so it goes through the try-N cap.
      log "PR #$pr: Eddie's correction merged; dispatching a fix to bring it in line"
      dispatch_capped fix "$pr" pr ;;
    ci-start)
      log "PR #$pr: no CI run for ${sha:0:7}; starting one"
      # CI's wake job brings us back when it finishes, as it does for a re-run below.
      act gh workflow run ci.yml -R "$R" --ref "$(jq -r .headRefName <<<"$info")" ;;
    ci-running)
      age=$(jq -r '(now - (.startedAt | fromdateiso8601)) | floor' <<<"$ci")   # a rerun resets startedAt
      if [ "$age" -gt 3600 ]; then
        ask_pr "$pr" "CI on ${sha:0:7} has been running for over an hour, so it looks stuck. Cancel or re-run it."
      else
        log "PR #$pr: CI running"
      fi ;;
    ci-rerun)
      act gh run rerun "$(jq -r .databaseId <<<"$ci")" -R "$R" ;;
    review)
      log "PR #$pr: CI green, dispatching independent review"
      dispatch_capped review "$pr" pr ;;
    fix-ci|fix-review)
      blocked_reason="CI failed"
      [ "${pr_step[$pr]}" = fix-ci ] || blocked_reason="the independent review requested changes"
      n=$(count_labels fix- <<<"$info")
      if [ "$n" -lt "$MAX_FIX" ]; then
        if mode_paused fix "$pr" pr; then return; fi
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
            if mode_paused fix "$pr" pr; then return; fi
            ensure_label final-fix B60205
            act gh pr edit "$pr" -R "$R" --add-label final-fix
            dispatch fix "$pr"
          fi
        elif has_label arbitrated <<<"$info"; then
          ask_pr "$pr" "The review still finds blocking problems after the arbiter ruled. The arbiter's ruling and the latest review are above."
        else
          if mode_paused arbitrate "$pr" pr; then return; fi
          ensure_label arbitrated 5319E7
          act gh pr edit "$pr" -R "$R" --add-label arbitrated
          dispatch_capped arbitrate "$pr" pr
        fi
      fi ;;
    mergeability) log "PR #$pr: mergeability unknown; GitHub is still computing it"; waiting=true ;;
  esac
  if [ -n "${started[$pr]:-}" ]; then outcome=started; fi
}

# Start-list item 5: Eddie replied on a human task, and an agent reads it against the task's
# steps. It starts whatever `holding` says, since his reply may be what unblocks things.
# human-reply stays until a run is really starting. A capped item joins the pipeline bug
# with its reply unread, so the release after the fix brings it back to the start list.
start_human() {  # $1 = issue
  local tries
  outcome=skipped
  if has_run "$1"; then log "#$1 has an agent run in flight"; return; fi
  tries=$(snap --argjson n "$1" '[.issues[] | select(.number == $n)][0]' | count_labels try-)
  if [ "$tries" -ge "$MAX_ATTEMPTS" ]; then dispatch_capped human "$1" issue; return; fi
  if mode_paused human "$1" issue; then return; fi
  if ! room ordinary; then log "#$1 waits for a free run"; return; fi
  log "#$1: Eddie replied on a human task; reading it"
  act gh issue edit "$1" -R "$R" --remove-label human-reply
  dispatch_capped human "$1" issue
  if [ -n "${started[$1]:-}" ]; then outcome=started; fi
}

# Start-list item 7: verify merged work on staging, once a successful deploy has taken it:
# the merge commit of the issue's newest merged PR is an ancestor of the last good deploy.
# Whatever can't be told (no merge commit, no good deploy, history it can't read) waits. An
# issue with no merged PR (a bug the build found nothing to change in) needs only the
# newest deploy to be green, as before. An issue whose verifier said "not yet" waits for
# the time it gave. Nothing wakes us then except the cron, so it's verified on the first
# pass after that time.
staging_read=""
# Set by verify_deployed when it says no.
why_not=""
verify_deployed() {  # $1 = the merge commit; fails unless the last good deploy has it
  local good
  good=$(snap '.deploys.last_success_sha // empty')
  if [ -z "$good" ]; then why_not="no staging deploy has succeeded on record"; return 1; fi
  if [ -z "$staging_read" ]; then
    staging_read=ok
    git fetch --quiet origin "+refs/heads/staging:$STAGING" || staging_read=failed
  fi
  if [ "$staging_read" != ok ]; then why_not="couldn't read staging's history"; return 1; fi
  # 1 means it isn't an ancestor, and anything else an error: either way, not yet.
  local err rc=0
  err=$(mktemp -p "$BODIES")
  git merge-base --is-ancestor "$1" "$good" 2>"$err" || rc=$?
  if [ "$rc" = 1 ]; then why_not="its merge isn't deployed yet (${1:0:7} isn't in ${good:0:7})"
  elif [ "$rc" != 0 ]; then
    why_not="couldn't tell whether ${1:0:7} is in ${good:0:7} (git: $(head -c 300 "$err" | tr '\n' ' '))"
  fi
  [ "$rc" = 0 ]
}
verify_after() {  # $1 = issue: the latest "verify again after" epoch, or nothing
  gh api "repos/$R/issues/$1/comments" --paginate --jq '.[].body' |
    sed -n 's/.*<!-- verify-after: \([0-9]*\) -->.*/\1/p' | tail -1
}
start_verify() {  # $1 = issue, $2 = whether its verifier said "not yet"
  local after merged merge
  outcome=skipped
  if has_run "$1"; then log "#$1 has an agent run in flight"; return; fi
  merged=$(snap -c --arg b "claude/issue-$1" '[.merged_prs[] | select(.headRefName == $b)][0] // empty')
  if [ -z "$merged" ]; then
    if [ "$last_ok" != true ]; then log "#$1 has no merged PR, and the last deploy didn't go green; not verifying yet"; return; fi
  else
    merge=$(jq -r '.mergeCommit // empty' <<<"$merged")
    if [ -z "$merge" ]; then
      log "#$1: can't tell which commit merged PR #$(jq -r .number <<<"$merged"), so it isn't verified yet"; return
    fi
    if ! verify_deployed "$merge"; then log "#$1: $why_not; not verifying yet"; return; fi
  fi
  if [ "$2" = true ]; then
    after=$(verify_after "$1")
    if [ -n "$after" ] && [ "$(date +%s)" -lt "$after" ]; then
      log "#$1 can't be verified until $(date -u -d "@$after" +%H:%MZ)"; return
    fi
  fi
  if ! room ordinary; then log "#$1 waits for a free run"; return; fi
  dispatch_capped verify "$1" issue
  if [ -n "${started[$1]:-}" ]; then outcome=started; fi
}

# Start-list item 8, last: triage the Follow-ups tracker into at most 5 issues. It waits
# while FOLLOWUP_BACKLOG follow-up issues are ready or being built, so issues don't pile up
# faster than they're built but the ordinary run slots stay fed, and while a plan is in flight, so a planner and triage don't both act on
# the same notes. Like other ordinary work, it waits for a priority issue or a deploy fix.
start_triage() {  # $1 = the tracker issue
  local tracker m follow_ups parked waiting f backlog
  outcome=skipped
  if has_run "$1" || [ "$(snap '[.runs[] | select(.mode == "triage")] | length')" != 0 ]; then
    log "#$1: a triage run is in flight"; return
  fi
  tracker=$(snap --argjson n "$1" '.issues[] | select(.number == $n)')
  if [ "$(jq '[.labels[].name] | (index("needs-human") or index("hold") or index("held") or index("blocked-by-pipeline"))' <<<"$tracker")" = true ]; then
    log "#$1: the Follow-ups tracker is parked; not triaging"; return
  fi
  # The newest triage-later marker (apply-triage.py writes it after each triage) lists the
  # items left for later. Triage again only for an unticked item that isn't one of them, or
  # a day after that triage, when they're offered again. Otherwise a triage that left
  # everything for later would be started again by its own hand-back, forever. Items are
  # numbered as tracker.py does: by a line's `<!-- item: N -->` stamp, or else one past the
  # line before. Once a rotation has left its tracker-last-item marker, an unstamped line
  # goes past that, every stamp and every number above it.
  if [ "$(jq --argjson now "$(date +%s)" '
      def stamp: capture("<!-- item: (?<k>[0-9]+) -->[ \t]*$") | .k | tonumber;
      (.body // "" | split("\n") | map(sub("\r$"; ""))) as $all
      | ($all | [.[] | select(test("^[ \t]*[-*+][ \t]+\\[[ xX]\\][ \t]+"))]) as $lines
      | [$all[] | scan("<!-- tracker-last-item: ([0-9]+) -->") | .[0] | tonumber] as $marks
      | (if $marks == [] then null else [$marks[], ($lines[] | stamp)] | max end) as $floor
      | ($lines | reduce .[] as $l ({n: 0, top: 0, open: []};
            .n = (($l | stamp) // (if $floor == null then .n else [.top, $floor] | max end) + 1)
            | .top = ([.top, .n] | max)
            | if ($l | test("^[ \t]*[-*+][ \t]+\\[ \\]")) then .open += [.n] else . end)
        | .open) as $open
      | ([.body // "" | scan("<!-- triage-later: ([0-9,]*) at: ([0-9]+) -->")] | last) as $m
      | if $m == null then true
        else ($m[0] | split(",") | map(select(. != "") | tonumber)) as $later
          | ($open - $later | length > 0) or ($now - ($m[1] | tonumber) >= 86400)
        end' <<<"$tracker")" != true ]; then
    log "#$1: every unticked item was left for later by the last triage; it's offered again a day after it"; return
  fi
  # Parked follow-ups (waiting on Eddie or a pipeline bug) don't hold triage up.
  follow_ups=$(issues_with follow-up | jq -c '[.[] | select([.labels[].name] | (index("ready") or index("in-progress")))
    | {number, building: ([.labels[].name] | index("in-progress") != null),
       parked: ([.labels[].name] | (index("needs-human") or index("hold") or index("blocked-by-pipeline")))}]')
  parked=$(jq -r '[.[] | select(.parked) | "#\(.number)"] | join(", ")' <<<"$follow_ups")
  if [ -n "$parked" ]; then log "#$1: parked follow-up issues ($parked) don't hold up triage"; fi
  # Nor do ready ones that can't start yet because a dependency is still open (start_issue's
  # check). One already being built still counts.
  waiting=""
  while read -r f; do
    if [ -n "$(snap --argjson f "$f" '.issues[] | select(.number == $f)' | open_dependency)" ]; then
      waiting="$waiting $f"
    fi
  done < <(jq -r '.[] | select((.parked or .building) | not) | .number' <<<"$follow_ups")
  if [ -n "$waiting" ]; then
    log "#$1: follow-up issues waiting on open dependencies ($(sed -E 's/ /, #/g; s/^, //' <<<"$waiting")) don't hold up triage"
  fi
  backlog=$(jq --arg w "$waiting" '($w | split(" ") | map(select(. != "") | tonumber)) as $w
      | [.[] | select(.parked | not) | select(.number as $n | $w | index($n) | not)] | length' <<<"$follow_ups")
  if [ "$backlog" -ge "$FOLLOWUP_BACKLOG" ]; then
    log "#$1: $backlog follow-up issues are still waiting to be built (the backlog is $FOLLOWUP_BACKLOG); triage waits for them"; return
  fi
  for m in ${started[@]+"${started[@]}"}; do
    if [ "$m" = plan ]; then log "#$1: a plan started this pass; triage waits for it"; return; fi
  done
  if [ "$(snap '[.runs[] | select(.mode == "plan")] | length')" != 0 ] ||
     [ "$(issues_with kind:plan in-progress | jq length)" != 0 ] ||
     [ "$(snap '[.prs[] | select([.labels[].name] | index("kind:plan"))] | length')" != 0 ]; then
    log "#$1: a plan is in flight; triage waits for it"; return
  fi
  if [ -n "$holding" ] || [ "$deploy_fix_waiting" = true ]; then
    log "#$1: triage waits for the priority issue or the deploy fix"; return
  fi
  if ! room ordinary; then log "#$1 waits for a free run"; return; fi
  log "#$1: triaging the Follow-ups tracker"
  dispatch_capped triage "$1" issue
  if [ -n "${started[$1]:-}" ]; then outcome=started; fi
}

# The start list, in order, one "kind tier number [extra]" line per item.
build_start_list() {
  local pr info
  sed -n 's/^urgent /issue urgent /p' <<<"$ready_issues"
  for pr in $agent_prs; do
    case "${pr_step[$pr]}" in held|parked|running|none) continue ;; esac
    info=$(snap --argjson n "$pr" '.prs[] | select(.number == $n)')
    if has_label eddie-new <<<"$info" || has_label correction <<<"$info"; then echo "pr urgent $pr"; fi
  done
  issues_with human-task human-reply |
    jq -r '[.[] | select([.labels[].name] | (index("hold") or index("held") or index("blocked-by-pipeline")) | not)] | sort_by(.number) | .[] | "human ordinary \(.number)"'
  for pr in $agent_prs; do
    case "${pr_step[$pr]}" in held|parked|running|none) continue ;; esac
    info=$(snap --argjson n "$pr" '.prs[] | select(.number == $n)')
    if ! has_label eddie-new <<<"$info" && ! has_label correction <<<"$info"; then echo "pr ordinary $pr"; fi
  done
  # Not on a broken staging either: it isn't running the code the last good deploy had.
  if [ "$deploy_busy" = false ] && [ "$(snap '.deploys.last_decisive_conclusion // empty')" = success ]; then
    issues_with verifying | jq -r '[.[] | select([.labels[].name] | (index("needs-human") or index("hold") or index("blocked-by-pipeline")) | not)] | sort_by(.number)
      | .[] | "verify ordinary \(.number) \([.labels[].name | select(startswith("wait-"))] | length > 0)"'
  fi
  sed -n 's/^ordinary /issue ordinary /p' <<<"$ready_issues"
  # The tracker is the open issue titled exactly "Follow-ups" with the label tracker.
  # Its checklist pattern is apply-triage.py's.
  snap '[.issues[] | select(.title == "Follow-ups" and ([.labels[].name] | index("tracker")))
         | select(.body // "" | split("\n") | any(test("^[ \\t]*[-*+][ \\t]+\\[ \\][ \\t]+")))]
         | sort_by(.number) | .[:1][] | "triage ordinary \(.number)"'
}
# Written from a top-level call, not $( ), so set -e holds and a failing read stops the pass.
start_list=$(mktemp -p "$BODIES")
build_start_list > "$start_list"
# fd 3, so a gh call in a start function can't read the list from stdin.
n_started=0
while read -r kind tier n extra <&3; do
  [ -n "$kind" ] || continue
  case "$kind" in
    issue) start_issue "$n" "$tier" ;;
    pr) start_pr "$n" "$tier" ;;
    human) start_human "$n" ;;
    verify) start_verify "$n" "$extra" ;;
    triage) start_triage "$n" ;;
  esac
  if [ "$outcome" = started ]; then n_started=$((n_started + 1)); fi
done 3< "$start_list"

# The titles of runs this pass started that no run created since the pass began carries.
# Older runs share their titles (last round's review of the same PR), and a run that
# already failed is still listed, so status isn't looked at. 10 s allow for clock skew.
unlisted() {  # $1 = the agent.yml listing, as JSON with displayTitle and createdAt
  local want="" n
  for n in "${!started[@]}"; do want+="Agent ${started[$n]} #$n"$'\n'; done
  jq -r --arg want "$want" --argjson since "$((pass_start - 10))" '
    [.[] | select((.createdAt // "1970-01-01T00:00:00Z" | fromdateiso8601) >= $since) | .displayTitle] as $have
    | $want | split("\n")[] | select(. != "") | select(. as $t | $have | any(.[]; . == $t) | not)' <<<"$1"
}
# gh workflow run returns before the run is listed. Wait, briefly, until every run this pass
# started is, or the next pass could see an item with no run and start it again. One list
# call per poll. AWAIT_POLLS also turns it on in a dry run, for the tests.
await_timed_out=false
await_started() {
  local listing missing
  if [ "$DRY_RUN" = true ] && [ -z "${AWAIT_POLLS:-}" ]; then return 0; fi
  for _ in $(seq "${AWAIT_POLLS:-20}"); do
    listing=$(gh run list -R "$R" --workflow agent.yml --limit 50 --json displayTitle,createdAt) || listing="[]"
    missing=$(unlisted "$listing")
    [ -n "$missing" ] || return 0
    sleep "${AWAIT_SLEEP:-3}"
  done
  log "warning: these runs didn't show up within a minute: $(tr '\n' ',' <<<"$missing" | sed 's/,$//')"
  await_timed_out=true
}
if [ "$n_started" -gt 0 ]; then
  log "started $n_started run(s); $((n_runs + n_started)) in flight"
  await_started
fi
# A run that never showed up has no guard but its fresh labels, so no quick next pass: its
# own wake-up, when it does run, or the cron looks again.
if [ "$await_timed_out" = true ]; then exit 0; fi
# A pipeline bug filed or a question to Eddie changed the state, and only a new pass starts
# the bug's fix. Mergeability and a run that may be starting are short waits that nothing
# else wakes us for. CI and runs that started wake us when they finish.
if [ "$asked" = true ]; then exit $AGAIN; fi
if [ "$waiting" = true ]; then
  if [ "$fresh_until" -gt 0 ] && [ -n "${FRESH_WAIT_FILE:-}" ]; then
    left=$((fresh_until - $(date +%s))); [ "$left" -ge 1 ] || left=1
    echo "$left" > "$FRESH_WAIT_FILE"
  fi
  exit $POLL
fi
if [ "$n_started" -gt 0 ]; then exit 0; fi
if [ "$n_runs" -gt 0 ]; then log "nothing to do; $n_runs run(s) in flight"; else log "nothing to do"; fi
