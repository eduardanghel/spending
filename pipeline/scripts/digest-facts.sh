#!/usr/bin/env bash
# Gather the last 24h of pipeline facts for the daily summary (.agent/facts.md).
set -euo pipefail
R="$GITHUB_REPOSITORY"
since=$(date -u -d '24 hours ago' +%Y-%m-%dT%H:%M:%SZ)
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
  gh issue list -R "$R" --state closed --search "closed:>=$since" --limit 100 --json number,title,stateReason,url \
    --jq '.[] | "- #\(.number) \(.title) (\(.stateReason)) \(.url)"'
  echo
  echo "## PRs merged"
  gh pr list -R "$R" --state merged --search "merged:>=$since" --limit 50 --json number,title,url,body \
    --jq '.[] | "### PR #\(.number) \(.title) \(.url)\n\(.body | split("\n") | map(select(test("Ruling"; "i"))) | join("\n"))\n"'
  echo
  echo "## Follow-ups"
  gh issue list -R "$R" --label tracker --state open --json number,title,body,url \
    --jq '.[] | select(.title == "Follow-ups") | "Tracker #\(.number): \([.body | split("\n")[] | select(test("^[ \\t]*[-*+][ \\t]+\\[ \\][ \\t]+"))] | length) unticked items \(.url)"'
  echo "Open follow-up issues by state:"
  gh issue list -R "$R" --label follow-up --state open --limit 200 --json labels \
    --jq 'def state: [.labels[].name] | if index("verifying") then "verifying" elif index("needs-human") then "waiting on Eddie"
            elif index("in-progress") then "being built" elif index("ready") then "ready" else "other" end;
          if length == 0 then "- none" else map(state) | group_by(.) | .[] | "- \(.[0]): \(length)" end'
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
  echo "Health: $(curl -s --max-time 30 --retry 2 --retry-all-errors "${STAGING_API_URL}/health" || echo unreachable)"
  echo
  echo "## Pipeline paused: ${AGENTS_PAUSED:-false}"
} > .agent/facts.md
