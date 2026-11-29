#!/usr/bin/env bash
# Lists untracked entries in the repo root that .gitignore doesn't cover, one per line,
# shell-quoted so a name with a newline or a space is readable. Exits 1 if there are any.
# Agents run it before their final `git add -A`, so a junk file left by a tool is caught
# instead of committed. New files inside an app's directories aren't listed: that's work.
# Usage: stray-files.sh, from anywhere in the checkout.
set -euo pipefail
cd "$(git rev-parse --show-toplevel)"
# Listed to a file first: a failure inside < <(...) would escape set -e and read as clean.
# Empty directories and ones holding only ignored files can't be committed, so they're left out.
list=$(mktemp)
trap 'rm -f "$list"' EXIT
git -c core.quotePath=false ls-files -z --others --exclude-standard --directory --no-empty-directory >"$list"
found=0
while IFS= read -r -d '' name; do
  # A wholly untracked directory comes back once, as "dir/"; anything deeper isn't root.
  [[ "${name%/}" == */* ]] && continue
  printf '%q\n' "$name"
  found=1
done <"$list"
if [ "$found" = 1 ]; then
  echo "stray-files: untracked files in the repo root. Delete them, or gitignore or commit them on purpose." >&2
  exit 1
fi
