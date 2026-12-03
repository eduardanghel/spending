#!/usr/bin/env bash
# Gather the last 24h of pipeline facts for the daily summary (.agent/facts.md).
set -euo pipefail
R="$GITHUB_REPOSITORY"
HERE="$(cd "$(dirname "$0")" && pwd)"
since=$(date -u -d '24 hours ago' +%Y-%m-%dT%H:%M:%SZ)
# Merged agent PRs whose merge commit the last successful staging deploy doesn't have: the
# orchestrator's merge gate, which stops merging at 10. Counted by its rule
# (count_undeployed in orchestrate.sh), so change both together: staging's first-parent
# merges since that deploy, each "(#N)" merge the merge step wrote and each "Merge pull
# request #N" unless N is a merged PR known not to be an agent PR, skipping docs-only
# merges, which never deploy. Whatever it can't tell, it says "unknown", never 0.
undeployed() {
  local good merges others h subj files n=0
  local ours='\(#([0-9]+)\)$' github='^Merge pull request #([0-9]+) '
  good=$(gh run list -R "$R" --workflow deploy-staging.yml --branch staging --status success --limit 1 \
           --json headSha --jq '.[0].headSha // empty') || { echo unknown; return; }
  [ -n "$good" ] || { echo unknown; return; }
  if ! git fetch --quiet origin "+refs/heads/staging:refs/remotes/origin/staging" 2>/dev/null ||
     ! git cat-file -e "$good^{commit}" 2>/dev/null ||
     ! merges=$(git log --merges --first-parent --format='%H %s' "$good..refs/remotes/origin/staging"); then
    echo unknown; return
  fi
  others=$(gh pr list -R "$R" --state merged --limit 100 --json number,headRefName |
             jq -c '[.[] | select(.headRefName | test("^claude/issue-[0-9]+$") | not) | .number]') || { echo unknown; return; }
  while read -r h subj; do
    [ -n "$h" ] || continue
    if [[ "$subj" =~ $ours ]]; then :
    elif [[ "$subj" =~ $github ]]; then
      if jq -e --argjson n "${BASH_REMATCH[1]}" 'index($n) != null' <<<"$others" >/dev/null; then continue; fi
    else continue
    fi
    files=$(git -c core.quotePath=false diff -z --no-renames --name-only "$h^1" "$h" | tr '\0' '\n') || { echo unknown; return; }
    if awk 'NF && !/^docs\// && !/\.md$/ { f = 1 } END { exit !f }' <<<"$files"; then n=$((n + 1)); fi
  done <<<"$merges"
  echo "$n"
}
# The Follow-ups tracker past tracker.py's WARN bytes, which collect-followups.py warns
# about on each merge too. Change the number in both together.
tracker_warning() {
  jq -r '
    def commas: tostring | gsub("(?<=\\d)(?=(\\d{3})+$)"; ",");
    .[] | select(.title == "Follow-ups") | (.body // "" | utf8bytelength) as $n | select($n > 60000)
    | "Warning: the tracker #\(.number) is \($n | commas) bytes, past the 60,000 warning level. "
      + "Rotation moves only ticked lines, and GitHub caps an issue body at 65,536 characters, "
      + "so triage the backlog down before merges stop writing to it."' "$1"
}
mkdir -p .agent
{
  echo "# Facts for the 24 hours since $since (UTC)"
  echo
  echo "## Waiting on Eddie (open, labelled needs-human)"
  gh issue list -R "$R" --label needs-human --state open --limit 50 --json number,title,url,labels,updatedAt \
    --jq '.[] | "- #\(.number) \(.title) [\([.labels[].name] | join(", "))] \(.url)"'
  gh pr list -R "$R" --label needs-human --state open --json number,title,url --jq '.[] | "- PR #\(.number) \(.title) \(.url)"'
  echo
  echo "## Steering"
  echo "Priority issues:"
  gh issue list -R "$R" --label priority --state open --json number,title --jq 'if length == 0 then "- none" else .[] | "- #\(.number) \(.title)" end'
  echo "Held PRs:"
  gh pr list -R "$R" --label held --state open --json number,title --jq 'if length == 0 then "- none" else .[] | "- #\(.number) \(.title)" end'
  echo "PRs with Eddie's feedback:"
  gh pr list -R "$R" --label eddie --state open --json number,title --jq 'if length == 0 then "- none" else .[] | "- #\(.number) \(.title)" end'
  echo
  echo "## Release issues open"
  gh issue list -R "$R" --label release --state open --json number,title,url --jq '.[] | "- #\(.number) \(.title) \(.url)"'
  echo
  echo "## Issues closed (verified or retired)"
  # Follow-ups archives are closed as soon as they're made. They're bookkeeping, not work.
  gh issue list -R "$R" --state closed --search "closed:>=$since -label:tracker-archive" --limit 100 --json number,title,stateReason,url \
    --jq '.[] | "- #\(.number) \(.title) (\(.stateReason)) \(.url)"'
  echo
  echo "## PRs merged"
  gh pr list -R "$R" --state merged --search "merged:>=$since" --limit 50 --json number,title,url,body \
    --jq '.[] | "### PR #\(.number) \(.title) \(.url)\n\(.body | split("\n") | map(select(test("Ruling"; "i"))) | join("\n"))\n"'
  echo
  echo "## Follow-ups"
  gh issue list -R "$R" --label tracker --state open --json number,title,body,url > .agent/tracker.json
  gh issue list -R "$R" --label follow-up --state open --limit 200 --json labels > .agent/follow-ups.json
  unticked=$(jq '[.[] | select(.title == "Follow-ups") | .body | split("\n")[] | select(test("^[ \\t]*[-*+][ \\t]+\\[ \\][ \\t]+"))] | length' .agent/tracker.json)
  echo "Open follow-ups: $((unticked + $(jq length .agent/follow-ups.json))) ($unticked unticked on the tracker, $(jq length .agent/follow-ups.json) open issues)"
  jq -r '.[] | select(.title == "Follow-ups") | "Tracker #\(.number): \(.url)"' .agent/tracker.json
  tracker_warning .agent/tracker.json
  echo "Open follow-up issues by state:"
  jq -r 'def state: [.labels[].name] | if index("verifying") then "verifying" elif index("needs-human") then "waiting on Eddie"
            elif index("in-progress") then "being built" elif index("ready") then "ready" else "other" end;
          if length == 0 then "- none" else map(state) | group_by(.) | .[] | "- \(.[0]): \(length)" end' .agent/follow-ups.json
  echo "Follow-up issues closed in the period:"
  gh issue list -R "$R" --label follow-up --state closed --search "closed:>=$since" --limit 100 --json number,title,stateReason \
    --jq 'if length == 0 then "- none" else .[] | "- #\(.number) \(.title) (\(.stateReason))" end'
  echo
  echo "## In flight"
  gh issue list -R "$R" --state open --limit 100 --json number,title,labels \
    --jq '.[] | select([.labels[].name] | (index("in-progress") or index("verifying"))) | "- #\(.number) \(.title) [\([.labels[].name] | join(", "))]"'
  gh pr list -R "$R" --label agent-pr --state open --json number,title,labels --jq '.[] | "- PR #\(.number) \(.title) [\([.labels[].name] | join(", "))]"'
  echo
  echo "## Decision log and spec changes (git, staging)"
  git log --since="$since" --format='- %h %s' -- docs/decisions.md docs/spec.md docs/architecture.md || true
  echo
  echo "## Workflow runs"
  gh run list -R "$R" --limit 200 --created ">=$since" --json workflowName,displayTitle,conclusion,status,createdAt,updatedAt,url \
    > .agent/runs.json
  jq -r 'group_by(.workflowName)[] | "- \(.[0].workflowName): \(length) runs, \([.[] | select(.conclusion == "failure")] | length) failed"' .agent/runs.json
  echo
  echo "Failed runs:"
  jq -r '.[] | select(.conclusion == "failure") | "- \(.workflowName): \(.displayTitle) \(.url)"' .agent/runs.json
  echo
  # Agent runs get their own listing, so the other workflows' runs can't crowd them out.
  gh run list -R "$R" --workflow agent.yml --limit 1000 --created ">=$since" --json createdAt,updatedAt,status \
    | python3 -I "$HERE/peak-runs.py"
  echo
  # GitHub bills each job rounded up to a whole minute. Workflows can't read the billing
  # API, so: count the last 24h job by job, and keep a running month total on the
  # Daily summary issue (marker <!-- mtd: YYYY-MM N -->, updated by digest.yml).
  day=0
  for id in $(jq -r '.[] | select(.status == "completed") | .url | split("/") | last' .agent/runs.json); do
    m=$(gh api "repos/$R/actions/runs/$id/jobs" --jq '[.jobs[] | select(.completed_at and .started_at) | (((.completed_at | fromdate) - (.started_at | fromdate)) / 60 | ceil)] | add // 0')
    day=$((day + m))
  done
  month=$(date -u +%Y-%m)
  prev=$(gh issue list -R "$R" --label digest --state open --json body \
    --jq '.[0].body // ""' | sed -n "s/.*<!-- mtd: $month \([0-9]*\) -->.*/\1/p" | head -1)
  mtd=$(( ${prev:-0} + day ))
  echo "$month $mtd" > .agent/mtd
  echo "Actions minutes in the last 24h: $day (billed per job, rounded up)"
  echo "Actions minutes this month (running total): $mtd of the 2,000 free on private repos ($((mtd * 100 / 2000))%). When they run out, every workflow stops until the 1st, this email included."
  echo
  echo "## Staging"
  gh run list -R "$R" --workflow deploy-staging.yml --limit 1 --json conclusion,headSha,createdAt --jq '.[] | "Last deploy: \(.conclusion) at \(.headSha[:7]) (\(.createdAt))"'
  echo "Merged agent PRs waiting for a deploy: $(undeployed)"
  echo "Health: $(curl -s --max-time 30 --retry 2 --retry-all-errors "${STAGING_API_URL}/health" || echo unreachable)"
  echo
  echo "## Pipeline paused: ${AGENTS_PAUSED:-false}"
} > .agent/facts.md
