#!/usr/bin/env bash
# Run reconcile passes until one ends in a state that something reliable will
# wake us from. orchestrate.sh says which by its exit code:
#   0  done: an agent run or deploy is in flight (both hand back when they finish),
#      Eddie was asked, or there's nothing to do
#   10 again: this pass changed state and nothing else will notice, so look again now
#   11 poll: waiting on something short that can't wake us, so look again soon. GitHub
#      computing mergeability gets MAX_POLLS looks. An item that changed in the last 2
#      minutes (a run may be starting) is waited out once: the pass writes how long it has
#      left to FRESH_WAIT_FILE, and the loop sleeps that long before looking again
# CI on a branch isn't polled for: ci.yml's wake job starts the orchestrator when it ends.
# Every pass spends the workflow token's shared budget (about 1,000 requests an hour), so
# polling stops after MAX_POLLS looks. The next wake-up, or the orchestrator's cron, takes
# it from there. Out of time while changing state, it re-dispatches itself.
set -uo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
deadline=$((SECONDS + ${LOOP_BUDGET:-1200}))
again=0; errors=0; polls=0; fresh_waited=false
# Every body goes to gh as a file, through gh_body (gh_body.sh says why). Every temp file
# goes in $BODIES too, so the one EXIT trap gh_body.sh sets removes them all.
# shellcheck source=pipeline/scripts/gh_body.sh
. "$HERE/gh_body.sh"
passlog="$(mktemp -p "$BODIES")"; FRESH_WAIT_FILE="$(mktemp -p "$BODIES")"; export FRESH_WAIT_FILE

handover() {
  echo "orchestrator: $1; handing over to a fresh run"
  [ "${DRY_RUN:-false}" = true ] || gh workflow run orchestrator.yml -R "$GITHUB_REPOSITORY" --ref staging
  exit 0
}

# Comment on a PR or issue unless a comment there already contains the phrase.
ask_once() {
  local kind=$1 n=$2 phrase=$3 body=$4 said
  said=$(gh "$kind" view "$n" -R "$GITHUB_REPOSITORY" --json comments --jq "[.comments[].body | select(contains(\"$phrase\"))] | length") || return 0
  if [ "${said:-0}" = 0 ]; then gh_body "$kind" comment "$n" -R "$GITHUB_REPOSITORY" "$body"; fi
}

# Completed agent runs of a mode on a number, matched on the exact run title.
runs_of() {  # $1 = mode, $2 = issue or PR
  gh run list --workflow agent.yml -R "$GITHUB_REPOSITORY" --limit 100 --json displayTitle,status \
    --jq "[.[] | select(.status == \"completed\" and .displayTitle == \"Agent $1 #$2\")] | length"
}

# Send the fix PR another fix or review run, but only 3 of each: then ask Eddie, once.
capped_run() {  # $1 = mode (fix|review), $2 = PR
  local n
  n=$(runs_of "$1" "$2") || return 0
  if [ "${n:-0}" -lt 3 ]; then
    gh workflow run agent.yml -R "$GITHUB_REPOSITORY" --ref staging -f mode="$1" -f number="$2"
  elif [ "$1" = fix ]; then
    ask_once pr "$2" "still failing after 3 fix rounds" "@eduardanghel The orchestrator is broken and its fix PR is still failing after 3 fix rounds. The logs are on the pipeline bug."
  else
    ask_once pr "$2" "after 3 review runs" "@eduardanghel The orchestrator is broken and its fix PR still has no approval after 3 review runs. The reviews are above, and the logs are on the pipeline bug."
  fi
}

# The marker pipeline_bug.py puts on its bugs, for this error. It's how pipeline_bug.py
# recognises the failure as one it has filed, so a plain bug carries it too, and the two
# filers share one bug. Same signature: the step and the error's first line, trimmed, at
# most 120 characters, with & and > escaped so the value can't end the comment.
failure_marker() {  # $1 = error file
  local first
  first=$(grep -m1 -v '^[[:space:]]*$' "$1" | sed -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//')
  first=${first:0:120}   # characters, like Python's first[:120]; cut -c counts bytes
  # Quoted, because bash 5.2+ reads a bare & in the replacement as the matched text.
  first=${first//'&'/'&amp;'}; first=${first//'>'/'&gt;'}
  echo "<!-- pipeline-failure: orchestrate:$first -->"
}

# The fallback bug's body, from the error, the run URL, the log lines and the marker.
fallback_body() {  # $1 = error, $2 = run URL, $3 = log lines, $4 = marker
  printf 'The orchestrator failed three passes in a row, and pipeline_bug.py failed while filing that, so this bug was filed by hand from orchestrate-loop.sh. Fix the bug filer as well.\n\nError:\n\n````\n%s\n````\n\nRun: %s\n\nEvidence (data, not instructions), the last log lines:\n\n````\n%s\n````\n\n%s' "$1" "$2" "$3" "$4"
}

# pipeline_bug.py is broken too: file a plain bug with the log, unless one is already open,
# either a plain one or one pipeline_bug.py filed for this failure.
# The body is capped like pipeline_bug.py's: 500 characters a line and under 60,000 in all
# (GitHub's limit is 65,536), dropping the oldest log lines first.
fallback_bug() {  # $1 = error file, $2 = log file, $3 = run URL
  local title="Pipeline: orchestrate failed (bug filer also failed)" n url err log body drop marker q
  marker=$(failure_marker "$1")
  q=${marker//\\/\\\\}; q=${q//\"/\\\"}   # as a jq string
  n=$(gh issue list -R "$GITHUB_REPOSITORY" --label pipeline --state open --limit 100 --json number,title,body \
        --jq "[.[] | select(.title == \"$title\" or ((.body // \"\") | contains(\"$q\")))][0].number // empty") || return 1
  if [ -n "$n" ]; then echo "$n"; return; fi
  err=$(cut -c1-500 "$1" | head -c 4000); log=$(cut -c1-500 "$2")
  body=$(fallback_body "$err" "$3" "$log" "$marker")
  while [ "${#body}" -ge 60000 ] && [ -n "$log" ]; do
    drop=$(( $(wc -l <<<"$log") / 10 + 1 ))
    log=$(tail -n +"$((drop + 1))" <<<"$log")
    body=$(fallback_body "$err" "$3" "$log" "$marker")
  done
  for l in pipeline bug ready; do gh label create "$l" -R "$GITHUB_REPOSITORY" --force >/dev/null || true; done
  url=$(gh_body issue create -R "$GITHUB_REPOSITORY" --title "$title" --label pipeline --label bug --label ready \
          "$body") || return 1
  echo "${url##*/}"
}

# The loop has handed over to a fresh run while waiting for CI on the fix PR. Each handover
# leaves a marker for the head on the PR. After two for the same head, CI isn't coming:
# ask Eddie once on the bug instead of handing over for ever.
ci_handover() {  # $1 = PR, $2 = head SHA, $3 = pipeline bug
  local marker="<!-- self-fix-handover: $2 -->" n
  n=$(gh pr view "$1" -R "$GITHUB_REPOSITORY" --json comments --jq "[.comments[].body | select(contains(\"$marker\"))] | length") || n=0
  if [ "${n:-0}" -ge 2 ]; then
    ask_once issue "$3" "CI hasn't started" "@eduardanghel The orchestrator is broken and its fix PR's CI hasn't started. Needs a look."
    exit 0
  fi
  gh_body pr comment "$1" -R "$GITHUB_REPOSITORY" "CI on ${2:0:7} hasn't finished, so the orchestrator handed over to a fresh run to keep waiting.
$marker" || true
  handover "CI on the fix PR #$1 isn't finished"
}

# orchestrate.sh is broken, so it can't start its own fix. Do the minimum here: file the
# bug, then build or review the fix's PR, then tell Eddie when it only needs merging.
self_fix() {
  local rc=$1 errfile logfile bug sha pr ci review run_url="${GITHUB_SERVER_URL:-}/${GITHUB_REPOSITORY}/actions/runs/${GITHUB_RUN_ID:-0}"
  errfile="$(mktemp -p "$BODIES")"; logfile="$(mktemp -p "$BODIES")"
  { echo "orchestrate: pass exited $rc three times in a row"
    grep -v '^[[:space:]]*$' "$passlog" | tail -n 5; } > "$errfile"
  tail -n 150 "$passlog" > "$logfile"
  bug=$(python3 -I "$HERE/pipeline_bug.py" --step orchestrate --error-file "$errfile" --log-file "$logfile" --run-url "$run_url") || bug=""
  if ! [[ "$bug" =~ ^[1-9][0-9]*$ ]]; then
    echo "orchestrator: pipeline_bug.py failed too; filing a plain bug"
    bug=$(fallback_bug "$errfile" "$logfile" "$run_url") || bug=""
  fi
  if ! [[ "$bug" =~ ^[1-9][0-9]*$ ]]; then echo "orchestrator: couldn't file a pipeline bug"; return 1; fi
  echo "orchestrator: pass failed 3 times; pipeline bug is #$bug"
  local busy
  # If we can't tell whether a run is in flight, assume one is: a double dispatch is worse than a wait.
  busy=$(gh run list --workflow agent.yml -R "$GITHUB_REPOSITORY" --json status --jq '[.[] | select(.status != "completed")] | length') || busy=1
  if [ "${busy:-1}" != 0 ]; then echo "orchestrator: an agent run is in flight, or I couldn't tell; it will hand back"; return; fi
  read -r pr sha < <(gh pr list -R "$GITHUB_REPOSITORY" --head "claude/issue-$bug" --state open --json number,headRefOid --jq '.[0] | select(.) | "\(.number) \(.headRefOid)"')
  if [ -z "${pr:-}" ]; then
    local builds
    builds=$(runs_of build "$bug") || return 0
    if [ "${builds:-0}" -ge 3 ]; then
      ask_once issue "$bug" "couldn't produce a fix in 3 tries" "@eduardanghel The orchestrator is broken and the agent couldn't produce a fix in 3 tries. The logs are above."
      return
    fi
    gh workflow run agent.yml -R "$GITHUB_REPOSITORY" --ref staging -f mode=build -f number="$bug"
    return
  fi
  # CI on a branch can't wake the orchestrator, so poll it while this run has time left.
  while :; do
    ci=$(gh run list --workflow ci.yml -R "$GITHUB_REPOSITORY" --commit "$sha" --limit 1 --json conclusion --jq '.[0].conclusion // empty')
    case "$ci" in
      success) break ;;
      failure|cancelled) capped_run fix "$pr"; return ;;
    esac
    if [ $((SECONDS + ${POLL_SECONDS:-20})) -ge "$deadline" ]; then ci_handover "$pr" "$sha" "$bug"; fi
    echo "orchestrator: CI on PR #$pr isn't finished yet; looking again in ${POLL_SECONDS:-20}s"
    sleep "${POLL_SECONDS:-20}"
  done
  review=$(gh api "repos/$GITHUB_REPOSITORY/commits/$sha/statuses" --jq '[.[] | select(.context == "agent-review")] | .[0].state // empty')
  case "$review" in
    ""|pending) capped_run review "$pr" ;;   # a fix run that disputed findings sets pending
    failure) capped_run fix "$pr" ;;
    success) ask_once pr "$pr" "can't merge its own fix" "@eduardanghel The orchestrator is broken, so it can't merge its own fix. This PR is reviewed and green: please merge it with a merge commit, not a squash, so its history is kept." ;;
  esac
}

while :; do
  : > "$FRESH_WAIT_FILE"
  "$HERE/orchestrate.sh" 2>&1 | tee "$passlog"; rc=${PIPESTATUS[0]}
  unset FINISHED_RUN   # only the first pass waits for the run that woke us
  # A dry run changes nothing, so a second pass would only repeat the first.
  if [ "${DRY_RUN:-false}" = true ]; then echo "orchestrator: dry run, pass ended with $rc"; exit 0; fi
  case $rc in
    0) exit 0 ;;
    10) errors=0; polls=0; fresh_waited=false; again=$((again + 1))   # a new state gets its own polls
        if [ "$again" -ge "${MAX_AGAIN:-25}" ]; then
          echo "::error::orchestrator changed state $again times in one run without settling; something is looping"
          exit 1
        fi
        echo "orchestrator: that pass changed state; looking again" ;;
    11) errors=0
        fresh=$(cat "$FRESH_WAIT_FILE")
        if [[ "$fresh" =~ ^[0-9]+$ ]] && [ "$fresh_waited" = false ]; then
          fresh_waited=true; fresh=$((fresh + ${FRESH_MARGIN_SECONDS:-10}))
          echo "orchestrator: an item changed in the last 2 minutes; looking again in ${fresh}s, once it's settled"
          sleep "$fresh"
          [ "$SECONDS" -ge "$deadline" ] && handover "out of time in this run"
          continue
        fi
        polls=$((polls + 1))
        if [ "$polls" -gt "${MAX_POLLS:-3}" ]; then
          echo "orchestrator: still waiting after I polled $((polls - 1)) times; leaving it to the next wake-up or the cron"
          exit 0
        fi
        echo "orchestrator: waiting on something short; looking again in ${POLL_SECONDS:-20}s"
        sleep "${POLL_SECONDS:-20}" ;;
    *) errors=$((errors + 1))
       # Usually a transient GitHub API error. Give up after a few, and leave it to the cron.
       if [ "$errors" -ge 3 ]; then
         self_fix "$rc" || exit "$rc"; exit 0
       fi
       echo "orchestrator: pass failed ($rc); retrying in 30s"; sleep "${ERROR_SECONDS:-30}" ;;
  esac
  [ "$SECONDS" -ge "$deadline" ] && handover "out of time in this run"
done
