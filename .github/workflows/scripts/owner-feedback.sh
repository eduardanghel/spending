#!/usr/bin/env bash
# Everything Eddie (the repo owner) has asked for on an agent PR: his comments, review
# bodies and line comments on it, and his comments on its linked issue. Prints a JSON array,
# oldest first, of {at, url, where, body}; `where` names the file and line of a line comment.
# What counts matches owner_event.py: text from the owner, or a review requesting changes,
# and not a comment or line comment that mentions @claude (claude-mention.yml answers those).
# Usage: owner-feedback.sh PR [ISSUE]. Env: GITHUB_REPOSITORY, GH_TOKEN.
set -euo pipefail
R="$GITHUB_REPOSITORY"
pr="$1"; issue="${2:-}"
defs='def owner: .author_association == "OWNER";
      def text: (.body // "") | test("\\S");
      def mention: (.body // "") | ascii_downcase | contains("@claude");'
comments="$defs"' .[] | select(owner and text and (mention | not)) | {at: .created_at, url: .html_url, where: "", body}'
{ if [ -n "$issue" ]; then gh api "repos/$R/issues/$issue/comments" --paginate --jq "$comments"; fi
  gh api "repos/$R/issues/$pr/comments" --paginate --jq "$comments"
  gh api "repos/$R/pulls/$pr/reviews" --paginate --jq "$defs"' .[] | select(owner and (text or .state == "CHANGES_REQUESTED")) |
    {at: .submitted_at, url: .html_url, where: "", body: (if text then .body else "(changes requested, no text)" end)}'
  gh api "repos/$R/pulls/$pr/comments" --paginate --jq "$defs"' .[] | select(owner and text and (mention | not)) |
    {at: .created_at, url: .html_url, where: "\(.path):\(.line // .original_line // "?")", body}'
} | jq -s 'sort_by(.at)'
