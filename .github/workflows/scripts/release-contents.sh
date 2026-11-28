#!/usr/bin/env bash
# Usage: release-contents.sh <sha>
# One markdown line per PR merged in main..<sha>:
#   - #<pr> <title> (issue #<n>: verified | verifying | open | closed (<reason>))
# "closed (not planned)" and the like mean the issue was closed without being verified.
# Env: GITHUB_REPOSITORY (owner/name); derived from `gh repo view` if unset.
set -euo pipefail

sha="${1:?usage: release-contents.sh <sha>}"
repo="${GITHUB_REPOSITORY:-$(gh repo view --json nameWithOwner --jq .nameWithOwner)}"

subjects=$(gh api --paginate "repos/$repo/compare/main...$sha" \
  --jq '.commits[] | select(.parents | length > 1) | .commit.message | split("\n")[0]')

while IFS= read -r subject; do
  [ -n "$subject" ] || continue
  if [[ "$subject" =~ \(#([0-9]+)\)$ ]]; then
    pr="${BASH_REMATCH[1]}"
  elif [[ "$subject" =~ ^Merge\ pull\ request\ \#([0-9]+) ]]; then
    pr="${BASH_REMATCH[1]}"
  else
    continue
  fi
  IFS=$'\t' read -r branch title < <(gh pr view "$pr" -R "$repo" --json title,headRefName \
    --jq '.headRefName + "\t" + .title')
  line="- #$pr $title"
  if [[ "$branch" =~ ^claude/issue-([0-9]+) ]]; then
    issue="${BASH_REMATCH[1]}"
    state=$(gh issue view "$issue" -R "$repo" --json state,stateReason,labels \
      --jq 'if .state == "CLOSED" then
              (if (.stateReason // "") == "" or .stateReason == "COMPLETED" then "verified"
               else "closed (" + (.stateReason | ascii_downcase | gsub("_"; " ")) + ")" end)
            elif any(.labels[]; .name == "verifying") then "verifying"
            else "open" end')
    line="$line (issue #$issue: $state)"
  fi
  echo "$line"
done <<< "$subjects"
