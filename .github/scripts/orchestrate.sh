#!/usr/bin/env bash
# Stateless reconciler for the agent work queue. Safe to run at any time;
# every run looks at GitHub state and takes at most one step forward.
#
# Work is serial: one agent run / one agent PR / one deploy at a time.
#   1. Something running (agent or staging deploy)  -> wait
#   2. Agent PR with green CI                        -> squash-merge, deploy staging
#      Agent PR with red CI                          -> dispatch a fix (max 3), then needs-human
#   3. Last staging deploy failed                    -> file a `bug` issue (picked first)
#   4. Otherwise                                     -> dispatch the next `ready` issue
#
# Labels: ready, in-progress, agent-pr, needs-human, hold, bug, deploy-failure,
#         fix-N (fix attempts on a PR), attempt-N (agent runs on an issue).
set -euo pipefail

R="${GITHUB_REPOSITORY:?}"
MAX_FIX=3
MAX_ATTEMPTS=3
DRY_RUN="${DRY_RUN:-false}"

log() { echo "orchestrator: $*"; }
act() { log "→ $*"; [ "$DRY_RUN" = true ] || "$@"; }
count_labels() { jq -r --arg p "$1" '[.labels[].name | select(startswith($p))] | length'; }
has_label() { jq -e --arg l "$1" '[.labels[].name] | index($l) != null' >/dev/null; }

if [ "${AGENTS_PAUSED:-false}" = true ]; then log "paused (repo variable AGENTS_PAUSED=true)"; exit 0; fi

active_runs() {
  gh run list -R "$R" --workflow "$1" --limit 30 --json status \
    --jq '[.[] | select(.status != "completed")] | length'
}

# --- 1. Anything in flight? ---------------------------------------------------
if [ "$(active_runs agent.yml)" -gt 0 ]; then log "agent run in progress; waiting"; exit 0; fi
if [ "$(active_runs deploy-staging.yml)" -gt 0 ]; then log "staging deploy in progress; waiting"; exit 0; fi

# --- 2. Agent PRs ---------------------------------------------------------------
busy=false
for pr in $(gh pr list -R "$R" --label agent-pr --state open --json number --jq '.[].number'); do
  info=$(gh pr view "$pr" -R "$R" --json headRefOid,headRefName,mergeable,labels)
  if has_label needs-human <<<"$info" || has_label hold <<<"$info"; then
    log "PR #$pr parked (needs-human/hold)"; continue
  fi
  busy=true
  sha=$(jq -r .headRefOid <<<"$info")
  ci=$(gh run list -R "$R" --workflow ci.yml --commit "$sha" --json status,conclusion,event,databaseId \
        --jq '[.[] | select(.event == "push")][0] // empty')
  if [ -z "$ci" ]; then log "PR #$pr: CI not started for $sha"; continue; fi
  status=$(jq -r .status <<<"$ci"); conclusion=$(jq -r .conclusion <<<"$ci")
  if [ "$status" != completed ]; then log "PR #$pr: CI $status"; continue; fi

  case "$conclusion" in
    success)
      case "$(jq -r .mergeable <<<"$info")" in
        MERGEABLE)
          act gh pr merge "$pr" -R "$R" --squash --delete-branch --match-head-commit "$sha"
          # "Closes #n" doesn't fire for merges made with GITHUB_TOKEN; close explicitly.
          branch=$(jq -r .headRefName <<<"$info")
          if [[ "$branch" =~ ^claude/issue-([0-9]+)$ ]]; then
            act gh issue close "${BASH_REMATCH[1]}" -R "$R" --reason completed --comment "Done in #$pr."
          fi
          act gh workflow run deploy-staging.yml -R "$R" --ref main
          exit 0 ;;
        CONFLICTING)
          act gh pr edit "$pr" -R "$R" --add-label needs-human
          act gh pr comment "$pr" -R "$R" --body "Merge conflict with main. Resolve it (or close this PR and remove \`attempt-*\` labels on the issue to redo it), then remove \`needs-human\`." ;;
        *) log "PR #$pr: mergeability unknown; will retry" ;;
      esac ;;
    cancelled)
      act gh run rerun "$(jq -r .databaseId <<<"$ci")" -R "$R" ;;
    *)
      n=$(count_labels fix- <<<"$info")
      if [ "$n" -lt "$MAX_FIX" ]; then
        act gh label create "fix-$((n + 1))" -R "$R" --color BFD4F2 --force
        act gh pr edit "$pr" -R "$R" --add-label "fix-$((n + 1))"
        act gh workflow run agent.yml -R "$R" --ref main -f mode=fix -f number="$pr"
      else
        act gh pr edit "$pr" -R "$R" --add-label needs-human
        act gh pr comment "$pr" -R "$R" --body "CI still failing after $MAX_FIX agent fix attempts. Needs a human look."
      fi
      exit 0 ;;
  esac
done
if [ "$busy" = true ]; then exit 0; fi

# --- 3. Broken staging? -----------------------------------------------------------
last=$(gh run list -R "$R" --workflow deploy-staging.yml --branch main --limit 1 \
        --json conclusion,headSha,databaseId,url --jq '.[0] // empty')
if [ -n "$last" ] && [ "$(jq -r .conclusion <<<"$last")" = failure ]; then
  open=$(gh issue list -R "$R" --label deploy-failure --state open --json number --jq 'length')
  if [ "$open" = 0 ]; then
    sha=$(jq -r .headSha <<<"$last"); url=$(jq -r .url <<<"$last"); id=$(jq -r .databaseId <<<"$last")
    logs=$(gh run view "$id" -R "$R" --log-failed 2>/dev/null | tail -n 150 | cut -c1-300 || true)
    # shellcheck disable=SC2016
    act gh issue create -R "$R" --label ready --label bug --label deploy-failure \
      --title "Staging deploy failed at ${sha:0:7}" \
      --body "$(printf 'The staging deploy of %s failed: %s\n\nFind the root cause and fix it. Use `gcloud logging read` / Error Reporting on the staging project if the failure is at runtime.\n\n<details><summary>Failed step log (tail)</summary>\n\n```\n%s\n```\n</details>' "$sha" "$url" "$logs")"
  fi
fi

# --- 4. Next issue ---------------------------------------------------------------
issues=$(gh issue list -R "$R" --label ready --state open --limit 300 \
          --json number,labels,body,milestone)

# Release issues whose agent run died without cleaning up (nothing is running now).
for n in $(jq -r '.[] | select([.labels[].name] | index("in-progress")) | .number' <<<"$issues"); do
  act gh issue edit "$n" -R "$R" --remove-label in-progress
done

candidates=$(jq -r '
  [ .[] | select([.labels[].name] | (index("needs-human") or index("hold")) | not) ]
  | sort_by(([.labels[].name] | index("bug") | not), (.milestone.title // "~"), .number)
  | .[].number' <<<"$issues")

for n in $candidates; do
  issue=$(jq --argjson n "$n" '.[] | select(.number == $n)' <<<"$issues")
  deps=$(jq -r '.body // ""' <<<"$issue" | grep -iE '^\s*depends on' | grep -oE '#[0-9]+' | tr -d '#' || true)
  blocked=false
  for d in $deps; do
    [ "$(gh issue view "$d" -R "$R" --json state --jq .state)" = CLOSED ] || { blocked=true; break; }
  done
  if [ "$blocked" = true ]; then continue; fi

  a=$(count_labels attempt- <<<"$issue")
  if [ "$a" -ge "$MAX_ATTEMPTS" ]; then
    act gh issue edit "$n" -R "$R" --add-label needs-human
    act gh issue comment "$n" -R "$R" --body "Agent tried $MAX_ATTEMPTS times without producing a PR. Remove \`needs-human\` and the \`attempt-*\` labels to retry."
    continue
  fi
  act gh label create "attempt-$((a + 1))" -R "$R" --color EDEDED --force
  act gh issue edit "$n" -R "$R" --add-label in-progress --add-label "attempt-$((a + 1))"
  act gh workflow run agent.yml -R "$R" --ref main -f mode=issue -f number="$n"
  exit 0
done

log "nothing to do"
