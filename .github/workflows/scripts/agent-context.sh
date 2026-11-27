#!/usr/bin/env bash
# Prepare the brief for one agent run. Writes .agent/* and GITHUB_OUTPUT keys:
#   branch, checkout, sha, milestone, mslug, model, max_turns
# Env: MODE (plan|build|review|fix|verify), NUMBER, GITHUB_REPOSITORY, GH_TOKEN
set -euo pipefail
R="$GITHUB_REPOSITORY"
mkdir -p .agent
out() { echo "$1=$2" >> "$GITHUB_OUTPUT"; }

linked_issue() {  # issue number from a claude/issue-N branch
  [[ "$1" =~ ^claude/issue-([0-9]+)$ ]] && echo "${BASH_REMATCH[1]}" || true
}

case "$MODE" in
  plan|build)
    gh issue view "$NUMBER" -R "$R" --json number,title,body,labels,milestone,comments > .agent/task.json
    branch="claude/issue-$NUMBER"
    out branch "$branch"
    if gh api "repos/$R/branches/$branch" --silent 2>/dev/null; then out checkout "$branch"; else out checkout main; fi
    ms=$(jq -r '.milestone.title // ""' .agent/task.json)
    out milestone "$ms"
    out mslug "$(echo "${ms%% *}" | tr '[:upper:]' '[:lower:]')-$(echo "${ms#* }" | tr '[:upper:]' '[:lower:]' | tr -cs 'a-z0-9' '-' | sed 's/-$//')"
    if [ "$MODE" = plan ]; then
      gh issue list -R "$R" --milestone "$ms" --state open --limit 200 \
        --json number,title,body,labels > .agent/milestone-issues.json
      out model claude-opus-5-5; out max_turns 400
    else
      out model claude-opus-5-5; out max_turns 600
    fi
    ;;
  review|fix)
    gh pr view "$NUMBER" -R "$R" --json number,title,body,headRefName,headRefOid,labels,comments,reviews,commits > .agent/pr.json
    branch=$(jq -r .headRefName .agent/pr.json); sha=$(jq -r .headRefOid .agent/pr.json)
    out branch "$branch"; out checkout "$branch"; out sha "$sha"
    issue=$(linked_issue "$branch")
    if [ -n "$issue" ]; then
      gh issue view "$issue" -R "$R" --json number,title,body,milestone,comments > .agent/issue.json
    else
      echo '{}' > .agent/issue.json
    fi
    jq -s '{pr: .[0], issue: .[1]}' .agent/pr.json .agent/issue.json > .agent/task.json
    if [ "$MODE" = review ]; then
      gh pr diff "$NUMBER" -R "$R" > .agent/review.diff
      out model claude-opus-5-5; out max_turns 150
    else
      { echo "# Why this PR is blocked (head $sha)"; echo; } > .agent/failures.md
      for id in $(gh run list -R "$R" --commit "$sha" --status failure --json databaseId --jq '.[].databaseId'); do
        { echo "## Failed CI run $id"; echo '```'; gh run view "$id" -R "$R" --log-failed | tail -n 300; echo '```'; echo; } >> .agent/failures.md
      done
      review=$(gh api "repos/$R/issues/$NUMBER/comments" --paginate \
        --jq '[.[] | select(.body | startswith("<!-- agent-review -->"))] | last | .body // empty')
      if [ -n "$review" ]; then { echo "## Latest independent review"; echo; echo "$review"; } >> .agent/failures.md; fi
      out model claude-opus-5-5; out max_turns 400
    fi
    ;;
  verify)
    gh issue view "$NUMBER" -R "$R" --json number,title,body,labels,milestone,comments > .agent/task.json
    out branch main; out checkout main
    out sha "$(gh run list -R "$R" --workflow deploy-staging.yml --branch main --status success --limit 1 --json headSha --jq '.[0].headSha')"
    out model claude-opus-5-5; out max_turns 150
    ;;
  *) echo "unknown mode $MODE" >&2; exit 1 ;;
esac
