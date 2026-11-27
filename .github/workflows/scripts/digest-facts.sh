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
  echo "## In flight"
  gh issue list -R "$R" --state open --limit 100 --json number,title,labels \
    --jq '.[] | select([.labels[].name] | (index("in-progress") or index("verifying"))) | "- #\(.number) \(.title) [\([.labels[].name] | join(", "))]"'
  gh pr list -R "$R" --label agent-pr --state open --json number,title,labels --jq '.[] | "- PR #\(.number) \(.title) [\([.labels[].name] | join(", "))]"'
  echo
  echo "## Decision log and spec changes (git, main)"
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
  mins=$(jq '[.[] | select(.status == "completed") | ((.updatedAt | fromdate) - (.createdAt | fromdate))] | add // 0 | . / 60 | floor' .agent/runs.json)
  echo "Approximate Actions wall-clock minutes: $mins"
  echo
  echo "## Staging"
  gh run list -R "$R" --workflow deploy-staging.yml --limit 1 --json conclusion,headSha,createdAt --jq '.[] | "Last deploy: \(.conclusion) at \(.headSha[:7]) (\(.createdAt))"'
  echo "Health: $(curl -s --max-time 10 "${STAGING_API_URL}/health" || echo unreachable)"
  echo
  echo "## Pipeline paused: ${AGENTS_PAUSED:-false}"
} > .agent/facts.md
