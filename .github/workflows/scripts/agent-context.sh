#!/usr/bin/env bash
# Prepare the brief for one agent run. Writes .agent/* and GITHUB_OUTPUT keys:
#   branch, checkout, sha, milestone, mslug, model, max_turns
# Env: MODE (plan|build|review|fix|arbitrate|rebase|verify), NUMBER, GITHUB_REPOSITORY, GH_TOKEN
# Runs from a staging checkout with full history (all branches fetched).
set -euo pipefail
R="$GITHUB_REPOSITORY"
HERE="$(cd "$(dirname "$0")" && pwd)"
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
    if gh api "repos/$R/branches/$branch" --silent 2>/dev/null; then out checkout "$branch"; else out checkout staging; fi
    ms=$(jq -r '.milestone.title // ""' .agent/task.json)
    out milestone "$ms"
    out mslug "$(echo "${ms%% *}" | tr '[:upper:]' '[:lower:]')-$(echo "${ms#* }" | tr '[:upper:]' '[:lower:]' | tr -cs 'a-z0-9' '-' | sed 's/-$//')"
    if [ "$MODE" = plan ]; then
      gh issue list -R "$R" --milestone "$ms" --state open --limit 200 \
        --json number,title,body,labels \
        --jq '[.[] | select([.labels[].name] | (index("tracker") or index("kind:plan")) | not)]' > .agent/milestone-issues.json
      gh issue list -R "$R" --label tracker --state open --limit 50 \
        --json number,title,body,milestone > .agent/followups.json
      out model claude-opus-5-5; out max_turns 400
    else
      out model claude-opus-5-5; out max_turns 600
    fi
    ;;
  review|fix|arbitrate|rebase)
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
    comments=$(gh api "repos/$R/issues/$NUMBER/comments" --paginate --jq '[.[] | {created_at, body}]' | jq -s 'add // []')
    if [ "$MODE" = review ] || [ "$MODE" = fix ] || [ "$MODE" = arbitrate ]; then
      # Taken before reading anything, so a comment that lands mid-run is newer than it.
      gathered_at=$(date -u +%Y-%m-%dT%H:%M:%SZ)
      # A review stamps this time on its comment, so the orchestrator can tell, just before
      # merging, whether anything from Eddie landed after this run read his feedback.
      echo "$gathered_at" > .agent/eddie-gathered
      "$HERE/owner-feedback.sh" "$NUMBER" "$issue" > .agent/eddie.json
      # The marker carries the time its brief was gathered. A bare marker (older runs) falls
      # back to when the comment was posted.
      done_at=$(jq -r '[.[] | select(.body | test("<!-- eddie-done(: [^ ]+)? -->")) |
          (.body | capture("<!-- eddie-done: (?<t>[^ ]+) -->").t // null) // .created_at] | max // ""' <<<"$comments")
      # Quote each item. A line comment names its file and line.
      eddie_md() {  # $1 = jq filter on each item (.at is its time, $t the cut-off)
        jq -r --arg t "$done_at" '[.[] | select('"$1"')] | .[] |
          "> " + (.body | gsub("\r?\n"; "\n> ")) + "\n>\n> [link](" + .url + ")" + (if .where != "" then " (" + .where + ")" else "" end) + "\n"' .agent/eddie.json
      }
      if [ "$MODE" != fix ] && [ "$(jq length .agent/eddie.json)" -gt 0 ]; then
        { echo "# Eddie's feedback on this PR. Each point not yet done is a blocking finding."; echo
          echo "## New since the last fix round"; echo; eddie_md '$t == "" or .at > $t'
          echo "## Earlier rounds (check they're still done)"; echo; eddie_md '$t != "" and .at <= $t'; } > .agent/eddie.md
      fi
    fi
    if [ "$MODE" = review ]; then
      gh pr diff "$NUMBER" -R "$R" > .agent/review.diff
      prior=$(jq '[.[] | select(.body | startswith("<!-- agent-review -->"))] | last // empty' <<<"$comments")
      if [ -n "$prior" ]; then   # scoped re-review: previous findings + only what changed since
        jq -r .body <<<"$prior" > .agent/prior-review.md
        since=$(jq -r .created_at <<<"$prior")
        jq -r --arg t "$since" '.[] | select(.created_at > $t and ((.body | startswith("**Fix round**")) or (.body | startswith("<!-- agent-arbiter -->")))) | .body + "\n"' \
          <<<"$comments" > .agent/fix-report.md
        prev_sha=$(grep -oE '_Reviewed [0-9a-f]{40}' .agent/prior-review.md | grep -oE '[0-9a-f]{40}' | head -1 || true)
        # Fix runs fold their changes into earlier commits and force-push, so the reviewed
        # commit may be on no branch any more. GitHub still serves it by SHA.
        if [ -n "$prev_sha" ] && ! git cat-file -e "$prev_sha^{commit}" 2>/dev/null; then
          git fetch -q origin "$prev_sha" 2>/dev/null || echo "couldn't fetch reviewed commit $prev_sha" >&2
        fi
        if [ -n "$prev_sha" ] && git cat-file -e "$prev_sha" 2>/dev/null &&
           [ "$(git merge-base "$prev_sha" origin/staging)" != "$(git merge-base "$sha" origin/staging)" ]; then
          # Rebased onto a newer staging: a tree diff would include staging's own changes, so
          # compare the branch's commits before and after instead.
          { echo "# The branch was rebased onto a newer staging since your last review. This is a"
            echo "# commit-by-commit comparison of the branch before and after (git range-diff):"
            echo "# lines marked +/- inside a commit are what changed in that commit, including"
            echo "# conflict resolutions. Staging's own changes are not part of this PR."
            git range-diff --creation-factor=100 "$(git merge-base "$prev_sha" origin/staging)..$prev_sha" \
              "$(git merge-base "$sha" origin/staging)..$sha" ||
              { echo "# range-diff failed, so this is the WHOLE PR diff instead."; cat .agent/review.diff; }
          } > .agent/fix.diff
          cp .agent/fix.diff .agent/history.range-diff
        elif [ -n "$prev_sha" ] && git cat-file -e "$prev_sha" 2>/dev/null; then
          git diff "$prev_sha" "$sha" > .agent/fix.diff   # trees, so a rewritten history doesn't matter
          # Commit by commit: which commits are new or changed since the last review.
          git range-diff --creation-factor=100 "$(git merge-base "$prev_sha" origin/staging)..$prev_sha" \
            "$(git merge-base "$sha" origin/staging)..$sha" > .agent/history.range-diff 2>/dev/null || true
        else
          { echo "# The previously reviewed commit couldn't be found, so this is the WHOLE PR diff,"
            echo "# not just the changes since the last review. Use fix-report.md to see what changed."
            cat .agent/review.diff; } > .agent/fix.diff
        fi
      fi
      out model claude-opus-5-5; out max_turns 150
    elif [ "$MODE" = arbitrate ]; then
      gh pr diff "$NUMBER" -R "$R" > .agent/review.diff
      jq -r '.[] | select((.body | startswith("<!-- agent-review -->")) or (.body | startswith("**Fix round**")) or (.body | startswith("<!-- agent-arbiter -->"))) | "---\n_\(.created_at)_\n\n\(.body)\n"' \
        <<<"$comments" > .agent/history.md
      out model claude-opus-5-5; out max_turns 100
    elif [ "$MODE" = rebase ]; then
      out model claude-opus-5-5; out max_turns 150
    else
      : > .agent/failures.md
      if [ -n "$(eddie_md '$t == "" or .at > $t')" ]; then
        { echo "## Eddie's feedback (do all of it; not up for dispute)"; echo; eddie_md '$t == "" or .at > $t'; } >> .agent/failures.md
        echo "$gathered_at" > .agent/eddie-cutoff
      fi
      { echo "# Why this PR is blocked (head $sha)"; echo; } >> .agent/failures.md
      for id in $(gh run list -R "$R" --commit "$sha" --status failure --json databaseId --jq '.[].databaseId'); do
        { echo "## Failed CI run $id"; echo '```'; gh run view "$id" -R "$R" --log-failed | tail -n 300; echo '```'; echo; } >> .agent/failures.md
      done
      review=$(jq -r '[.[] | select(.body | startswith("<!-- agent-review -->"))] | last | .body // empty' <<<"$comments")
      if [ -n "$review" ]; then { echo "## Latest independent review"; echo; echo "$review"; } >> .agent/failures.md; fi
      arbiter=$(jq -r '[.[] | select(.body | startswith("<!-- agent-arbiter -->"))] | last | .body // empty' <<<"$comments")
      if [ -n "$arbiter" ]; then
        { echo; echo "## Arbiter's ruling (this is the final round: fix exactly the 'fix now' items)"; echo; echo "$arbiter"; } >> .agent/failures.md
      fi
      out model claude-opus-5-5; out max_turns 400
    fi
    ;;
  verify)
    gh issue view "$NUMBER" -R "$R" --json number,title,body,labels,milestone,comments > .agent/task.json
    out branch staging; out checkout staging
    out sha "$(gh run list -R "$R" --workflow deploy-staging.yml --branch staging --status success --limit 1 --json headSha --jq '.[0].headSha')"
    out model claude-opus-5-5; out max_turns 150
    ;;
  *) echo "unknown mode $MODE" >&2; exit 1 ;;
esac
