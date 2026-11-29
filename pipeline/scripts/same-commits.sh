#!/usr/bin/env bash
# Whether a rebase left every commit's own change as it was, so the review of the old head
# still holds for the new one. Exits 0 only when both heads have the same number of commits
# beyond staging and git range-diff pairs each one with an identical patch and message.
# Usage: same-commits.sh OLD_HEAD NEW_HEAD, after rebase-clean.sh has fetched staging.
# Anything it can't check exits non-zero: the review then isn't carried.
set -euo pipefail
old="${1:?usage: same-commits.sh OLD_HEAD NEW_HEAD}"
new="${2:?usage: same-commits.sh OLD_HEAD NEW_HEAD}"
# The branch's own .gitattributes must not steer git here: merge=union would hide a
# conflict, -diff would make every patch compare equal, and a filter would run a driver.
# info/attributes outranks every .gitattributes, and attr.tree (git 2.46+) points the
# in-tree lookup at the empty tree.
info="$(git rev-parse --git-common-dir)/info"
mkdir -p "$info"
echo '* diff merge=text !filter -text !eol !working-tree-encoding -ident' > "$info/attributes"
g() { git -c core.hooksPath=/dev/null -c core.quotePath=false -c attr.tree=4b825dc642cb6eb9a060e54bf8d69288fbee4904 "$@"; }
staging=refs/remotes/origin/staging
old_base=$(g merge-base "$staging" "$old")
new_base=$(g merge-base "$staging" "$new")
n_old=$(g rev-list --count "$old_base..$old")
n_new=$(g rev-list --count "$new_base..$new")
if [ "$n_old" != "$n_new" ] || [ "$n_old" = 0 ]; then
  echo "same-commits: $n_old commits before, $n_new after" >&2; exit 1
fi
# One line per pair, like "1:  abc1234 = 1:  def5678 Subject". "=" is the only mark for an
# unchanged commit; "!" changed, and "<" or ">" lost its partner. Captured first, so a
# failing range-diff stops here under set -e.
pairs=$(g range-diff --no-color --no-patch "$old_base..$old" "$new_base..$new")
echo "$pairs" >&2
awk -v want="$n_old" '
  NF >= 3 { n++; if ($3 != "=") bad = 1 }
  END { exit (bad || n != want) }' <<<"$pairs"
