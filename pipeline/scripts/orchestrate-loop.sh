#!/usr/bin/env bash
# Run reconcile passes until one ends in a state that something reliable will
# wake us from. orchestrate.sh says which by its exit code:
#   0  done: an agent run or deploy is in flight (both hand back when they finish),
#      Eddie was asked, or there's nothing to do
#   10 again: this pass changed state and nothing else will notice, so look again now
#   11 poll: waiting on something short that can't wake us (CI on a branch, which runs
#      that branch's copy of ci.yml; GitHub computing mergeability), so look again soon
# Out of time while still polling, it re-dispatches itself instead of dropping the thread.
set -uo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
deadline=$((SECONDS + ${LOOP_BUDGET:-1200}))
again=0; errors=0

handover() {
  echo "orchestrator: $1; handing over to a fresh run"
  [ "${DRY_RUN:-false}" = true ] || gh workflow run orchestrator.yml -R "$GITHUB_REPOSITORY" --ref staging
  exit 0
}

while :; do
  "$HERE/orchestrate.sh"; rc=$?
  unset FINISHED_RUN   # only the first pass waits for the run that woke us
  # A dry run changes nothing, so a second pass would only repeat the first.
  if [ "${DRY_RUN:-false}" = true ]; then echo "orchestrator: dry run, pass ended with $rc"; exit 0; fi
  case $rc in
    0) exit 0 ;;
    10) errors=0; again=$((again + 1))
        if [ "$again" -ge "${MAX_AGAIN:-25}" ]; then
          echo "::error::orchestrator changed state $again times in one run without settling; something is looping"
          exit 1
        fi
        echo "orchestrator: that pass changed state; looking again" ;;
    11) errors=0
        echo "orchestrator: waiting on something short; looking again in ${POLL_SECONDS:-20}s"
        sleep "${POLL_SECONDS:-20}" ;;
    *) errors=$((errors + 1))
       # Usually a transient GitHub API error. Give up after a few, and leave it to the cron.
       [ "$errors" -ge 3 ] && exit "$rc"
       echo "orchestrator: pass failed ($rc); retrying in 30s"; sleep "${ERROR_SECONDS:-30}" ;;
  esac
  [ "$SECONDS" -ge "$deadline" ] && handover "out of time in this run"
done
