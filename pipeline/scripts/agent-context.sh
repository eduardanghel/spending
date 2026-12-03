#!/usr/bin/env bash
# Prepare the brief for one agent run. Writes .agent/* and GITHUB_OUTPUT keys:
#   branch, checkout, sha, milestone, mslug, model, max_turns, and the markers that
#   agent-report.sh acts on: eddie_gathered, eddie_cutoff, has_eddie_section,
#   has_correction_section, correction_none, correction_error. The markers are outputs, not
#   only files, because the agent can rewrite files (and failures.md quotes CI logs).
# Env: MODE (plan|build|review|fix|arbitrate|rebase|verify|human|triage), NUMBER, GITHUB_REPOSITORY, GH_TOKEN
# Runs from a staging checkout with full history (all branches fetched).
set -euo pipefail
R="$GITHUB_REPOSITORY"
HERE="$(cd "$(dirname "$0")" && pwd)"
# Protected scripts (they guard the security model) stay in .github/workflows/scripts. Agent
# runs copy them next to this script; everywhere else they're at the repo root. The protected
# copy is looked for first, so a pipeline/ script of the same name can never stand in for it.
protected() {
  local p="$HERE/../../.github/workflows/scripts/$1"
  if [ -x "$p" ]; then echo "$p"; else echo "$HERE/$1"; fi
}
mkdir -p .agent
out() { echo "$1=$2" >> "$GITHUB_OUTPUT"; }

linked_issue() {  # issue number from a claude/issue-N branch
  [[ "$1" =~ ^claude/issue-([0-9]+)$ ]] && echo "${BASH_REMATCH[1]}" || true
}

# Eddie's corrections that merged after $1 (a PR, or a partial build's issue) was held,
# oldest first: each priority issue and the PR that landed it. hold.py adds `correction` by
# the same rule. If the hold time can't be found, the newest one. Prints the brief section,
# or nothing if there's none. Returns non-zero if any gh call fails, so a caller can tell
# "none found" from "couldn't look". Callers use it under ||, where set -e is off, so every
# call is checked by hand. The header line is matched exactly by agent-report.sh, so change
# both together.
correction_md() {  # $1 = the held PR or issue
  local held_at listed merged="" at pr n is
  held_at=$(gh api "repos/$R/issues/$1/timeline" --paginate \
    --jq '.[] | select(.event == "labeled" and .label.name == "held") | .created_at' | tail -n 1) || return 1
  listed=$(gh pr list -R "$R" --state merged --label agent-pr --limit 50 --json number,headRefName,mergedAt \
             --jq '.[] | select(.headRefName | test("^claude/issue-[0-9]+$")) | "\(.mergedAt) \(.number) \(.headRefName | ltrimstr("claude/issue-"))"') || return 1
  while read -r at pr n; do
    [ -n "$n" ] || continue
    is=$(gh issue view "$n" -R "$R" --json labels --jq '[.labels[].name] | index("priority") != null' </dev/null) || return 1
    if [ "$is" = true ]; then merged+="$at $pr $n"$'\n'; fi
  done < <(sort <<<"$listed")
  if [ -n "$held_at" ]; then merged=$(awk -v t="$held_at" '$1 > t' <<<"$merged"); else merged=$(sed '/^$/d' <<<"$merged" | tail -n 1); fi
  [ -n "$merged" ] || return 0
  echo "## Correction (bring this PR in line with it)"
  echo
  echo "Eddie's correction landed after this work was started. Bring this work in line with it."
  echo "If there is more than one below, they are oldest first, and a later one wins."
  while read -r at pr n; do
    echo
    echo "### His issue, #$n"
    echo
    gh issue view "$n" -R "$R" --json title,body --jq '"**" + .title + "**\n\n" + .body' </dev/null || return 1
    echo
    echo "### The PR that landed it, #$pr"
    echo
    gh pr view "$pr" -R "$R" --json url,body --jq '.url + "\n\n" + .body' </dev/null || return 1
  done <<<"$merged"
  echo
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
    if [ "$MODE" = build ] && jq -e '[.labels[].name] | index("correction") != null' .agent/task.json >/dev/null; then
      # If gh failed, agent-report.sh sees correction-error and leaves the label on.
      if correction_md "$NUMBER" > .agent/correction.md; then
        [ -s .agent/correction.md ] || rm -f .agent/correction.md
      else
        rm -f .agent/correction.md; touch .agent/correction-error; out correction_error true
        echo "::warning::couldn't gather Eddie's correction; the correction label stays on" >&2
      fi
    fi
    if [ "$MODE" = plan ]; then
      gh issue list -R "$R" --milestone "$ms" --state open --limit 200 \
        --json number,title,body,labels \
        --jq '[.[] | select([.labels[].name] | (index("tracker") or index("kind:plan")) | not)]' > .agent/milestone-issues.json
      gh issue list -R "$R" --label follow-up --state open --limit 200 \
        --json number,title,body,labels > .agent/followup-issues.json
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
      echo "$gathered_at" > .agent/eddie-gathered; out eddie_gathered "$gathered_at"
      "$(protected owner-feedback.sh)" "$NUMBER" "$issue" > .agent/eddie.json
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
      # A fix round since the last review brought the PR in line with Eddie's correction: the
      # reviewer checks the whole PR against it, so it gets the same section the fix had.
      reviewed_at=$(jq -r '.created_at // ""' <<<"${prior:-null}")
      if jq -e --arg t "$reviewed_at" 'any(.[]; (.body | startswith("**Fix round**")) and (.body | contains("<!-- correction-done -->")) and .created_at > $t)' <<<"$comments" >/dev/null; then
        if correction_md "$NUMBER" > .agent/correction.md; then
          [ -s .agent/correction.md ] || rm -f .agent/correction.md
        else
          rm -f .agent/correction.md
          echo "::warning::couldn't gather Eddie's correction; this review won't check the PR against it" >&2
        fi
      fi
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
        out has_eddie_section true; out eddie_cutoff "$gathered_at"
      fi
      if jq -e '[.labels[].name] | index("correction") != null' .agent/pr.json >/dev/null; then
        # Nothing merged after it was held: agent-report.sh still clears the label, or the
        # orchestrator would dispatch this round again and again. If gh failed, neither file
        # is left, so the label stays and the round is retried with the correction.
        if correction_md "$NUMBER" > .agent/correction.md; then
          if [ -s .agent/correction.md ]; then
            cat .agent/correction.md >> .agent/failures.md; out has_correction_section true
          else
            rm -f .agent/correction.md; touch .agent/correction-none; out correction_none true
          fi
        else
          rm -f .agent/correction.md
          echo "::warning::couldn't gather Eddie's correction; the correction label stays on for a retry" >&2
        fi
      fi
      { echo "# Why this PR is blocked (head $sha)"; echo; } >> .agent/failures.md
      for id in $(gh run list -R "$R" --commit "$sha" --status failure --json databaseId --jq '.[].databaseId'); do
        { echo "## Failed CI run $id"; echo '```'; gh run view "$id" -R "$R" --log-failed | tail -n 300; echo '```'; echo; } >> .agent/failures.md
      done
      review=$(jq -r '[.[] | select(.body | startswith("<!-- agent-review -->"))] | last | .body // empty' <<<"$comments")
      if [ -n "$review" ]; then { echo "## Latest independent review"; echo; echo "$review"; } >> .agent/failures.md; fi
      arbiter=$(jq -r '[.[] | select(.body | startswith("<!-- agent-arbiter -->"))] | last | .body // empty' <<<"$comments")
      # Only the round the arbiter ordered works to its list; an Eddie or correction round doesn't.
      if [ -n "$arbiter" ] && jq -e '[.labels[].name] | index("final-fix") != null' .agent/pr.json >/dev/null; then
        { echo; echo "## Arbiter's ruling (this is the final round: fix exactly the 'fix now' items)"; echo; echo "$arbiter"; } >> .agent/failures.md
      fi
      out model claude-opus-5-5; out max_turns 400
    fi
    ;;
  triage)
    # The Follow-ups tracker. Its items are numbered as tracker.py numbers them: by the
    # `<!-- item: N -->` stamp at the end of a line, or else one past the line before (so
    # by position, where nothing is stamped). Once a rotation has left its
    # `<!-- tracker-last-item: N -->` marker, an unstamped line goes past that, every stamp
    # (floor) and every number above it (top). Change both together, and orchestrate.sh too.
    # The numbers go out as triage_items: the agent decides exactly these, and items
    # appended during the run wait for the next triage. At most 30 unticked items go to one
    # run, so a long backlog is worked through over several: the oldest that the last
    # triage didn't leave for later first. Items left for later (apply-triage.py's newest
    # triage-later marker) are offered again only a day after that triage, after the rest,
    # so they can't crowd newer items out.
    gh issue view "$NUMBER" -R "$R" --json number,title,body > .agent/task.json
    marker=$(jq -r '.body // ""' .agent/task.json | grep -oE '<!-- triage-later: [0-9,]* at: [0-9]+ -->' | tail -n 1 || true)
    later=$(sed -nE 's/^<!-- triage-later: ([0-9,]*) at: [0-9]+ -->$/\1/p' <<<"$marker" | tr ',' ' ')
    at=$(sed -nE 's/^<!-- triage-later: [0-9,]* at: ([0-9]+) -->$/\1/p' <<<"$marker")
    reoffer=false
    if [ -z "$at" ] || [ $(( $(date +%s) - at )) -ge 86400 ]; then reoffer=true; fi
    floor=$(jq -r '(.body // "" | split("\n") | map(sub("\r$"; ""))) as $l
      | [$l[] | scan("<!-- tracker-last-item: ([0-9]+) -->") | .[0] | tonumber] as $m
      | if $m == [] then "" else [$m[], ($l[] | select(test("^[ \t]*[-*+][ \t]+\\[[ xX]\\][ \t]+"))
          | capture("<!-- item: (?<k>[0-9]+) -->[ \t]*$") | .k | tonumber)] | max end' .agent/task.json)
    jq -r '.body // ""' .agent/task.json | awk -v later=" $later " -v reoffer="$reoffer" -v floor="$floor" '
      { sub(/\r$/, "") }
      /^[ \t]*[-*+][ \t]+\[[ xX]\][ \t]+/ {
        sub(/[ \t]+$/, "")
        if (match($0, /[ \t]*<!-- item: [0-9]+ -->$/)) {
          s = substr($0, RSTART, RLENGTH); $0 = substr($0, 1, RSTART - 1)
          gsub(/[^0-9]/, "", s); n = s + 0
        } else if (floor == "") n++
        else n = (top > floor + 0 ? top : floor + 0) + 1
        if (n > top) top = n
        if ($0 !~ /^[ \t]*[-*+][ \t]+\[ \]/) next
        sub(/^[ \t]*[-*+][ \t]+\[ \][ \t]*/, "")
        if (index(later, " " n " ")) { if (reoffer == "true") deferred[++d] = n ". " $0 }
        else if (++k <= 30) print n ". " $0
      }
      END { for (i = 1; i <= d && k < 30; i++) { print deferred[i]; k++ } }' > .agent/tracker.md
    out triage_items "$(cut -d. -f1 .agent/tracker.md | tr '\n' ' ' | sed 's/ $//')"
    gh issue list -R "$R" --label follow-up --state open --limit 200 \
      --json number,title,body,labels > .agent/followup-issues.json
    open_ms=$(gh api "repos/$R/milestones?state=open&per_page=100" --jq '[.[].title]')
    gh issue list -R "$R" --state open --limit 500 --json number,title,body,labels,milestone |
      jq --argjson ms "$open_ms" '[.[] | select(.milestone != null and (.milestone.title as $t | $ms | index($t)))
        | select([.labels[].name] | index("tracker") | not)]' > .agent/milestone-issues.json
    out branch staging; out checkout staging
    out model claude-opus-5-5; out max_turns 150
    ;;
  verify)
    gh issue view "$NUMBER" -R "$R" --json number,title,body,labels,milestone,comments > .agent/task.json
    # The merged PR's summary: an issue with no acceptance criteria of its own (one Eddie
    # wrote) is verified against the ones the build wrote there.
    pr_body=$(gh pr list -R "$R" --state merged --head "claude/issue-$NUMBER" --json body,mergedAt --jq 'sort_by(.mergedAt) | last | .body // ""')
    jq --arg b "$pr_body" '. + {pr_body: $b}' .agent/task.json > .agent/task.tmp && mv .agent/task.tmp .agent/task.json
    out branch staging; out checkout staging
    out sha "$(gh run list -R "$R" --workflow deploy-staging.yml --branch staging --status success --limit 1 --json headSha --jq '.[0].headSha')"
    out model claude-opus-5-5; out max_turns 150
    ;;
  human)
    # Eddie's reply on a human-task issue: the issue and every comment, nothing to push.
    gh issue view "$NUMBER" -R "$R" --json number,title,body,labels,milestone,comments > .agent/task.json
    out branch staging; out checkout staging
    out sha "$(gh run list -R "$R" --workflow deploy-staging.yml --branch staging --status success --limit 1 --json headSha --jq '.[0].headSha // empty')"
    out model claude-sonnet-5-5; out max_turns 40
    ;;
  *) echo "unknown mode $MODE" >&2; exit 1 ;;
esac
