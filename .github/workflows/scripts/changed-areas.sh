#!/usr/bin/env bash
# Which parts of the repo changed, for CI job gating. Writes app=… and infra=…
# to GITHUB_OUTPUT.
#   docs-only (docs/**, *.md)  -> nothing runs
#   infra/**                   -> terraform plans
#   .github/** or unknown base -> everything (workflow changes can affect anything)
#   anything else              -> python checks + docker build
set -euo pipefail
out() { echo "$1=$2" >> "$GITHUB_OUTPUT"; echo "$1=$2"; }

if [ "${GITHUB_REF:-}" = refs/heads/staging ] || [ "${GITHUB_REF:-}" = refs/heads/main ]; then
  base="${BEFORE:-}"
else
  base=$(git merge-base origin/staging HEAD 2>/dev/null || true)
fi
if [ -z "$base" ] || [ "$base" = 0000000000000000000000000000000000000000 ] || ! git cat-file -e "$base" 2>/dev/null; then
  out app true; out infra true; exit 0
fi

files=$(git diff --name-only "$base" HEAD)
echo "changed files:"; awk '{print "  " $0}' <<<"$files"
app=false; infra=false
while IFS= read -r f; do
  [ -n "$f" ] || continue
  case "$f" in
    docs/*|*.md) ;;
    infra/*) infra=true ;;
    .github/*) app=true; infra=true ;;
    *) app=true ;;
  esac
done <<<"$files"
out app "$app"; out infra "$infra"
