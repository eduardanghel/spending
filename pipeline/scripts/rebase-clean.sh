#!/usr/bin/env bash
# Rebases an agent PR's branch onto the current staging, for rebase.yml's trusted job.
# Usage: rebase-clean.sh BRANCH EXPECTED_HEAD, from a clone whose origin is GitHub. It
# fetches staging and the branch, checks out a detached HEAD there and rebases it. It never
# pushes: the workflow does, leased against EXPECTED_HEAD. Exit codes:
#   0 = rebased; the new head is printed
#   3 = it doesn't rebase cleanly (conflict, or merge commits on the branch); aborted
#   4 = already on top of staging; nothing printed
#   5 = the branch's own commits change .github/workflows/, which the token can't push
#   6 = the branch isn't at EXPECTED_HEAD any more (someone pushed since it was asked)
# Anything else is an error. The rebase runs no code from the branch: hooks are off, and
# it's the plain, fold-free rebase, so every commit stays as the review read it.
set -euo pipefail
branch="${1:?usage: rebase-clean.sh BRANCH EXPECTED_HEAD}"
expected="${2:?usage: rebase-clean.sh BRANCH EXPECTED_HEAD}"
if [[ ! "$branch" =~ ^claude/issue-[0-9]+$ ]]; then
  echo "rebase-clean: refusing '$branch': only claude/issue-<n> is rebased here" >&2; exit 2
fi
if [[ ! "$expected" =~ ^[0-9a-f]{40}$ ]]; then
  echo "rebase-clean: '$expected' isn't a full commit SHA" >&2; exit 2
fi
# The branch's own .gitattributes must not steer git here: merge=union would hide a
# conflict, -diff would make every patch compare equal, and a filter would run a driver.
# info/attributes outranks every .gitattributes, and attr.tree (git 2.46+) points the
# in-tree lookup at the empty tree.
info="$(git rev-parse --git-common-dir)/info"
mkdir -p "$info"
echo '* diff merge=text !filter -text !eol !working-tree-encoding -ident' > "$info/attributes"
# Hooks and signing come from config, which this job controls; a branch can't set them.
# Paths are printed raw, so a quoted one can't hide its directory.
g() {
  git -c core.hooksPath=/dev/null -c commit.gpgSign=false -c rebase.autoSquash=false \
    -c rebase.updateRefs=false -c rebase.autoStash=false -c core.quotePath=false \
    -c attr.tree=4b825dc642cb6eb9a060e54bf8d69288fbee4904 "$@"
}
staging=refs/remotes/origin/staging
g fetch --quiet --no-tags origin "+refs/heads/staging:$staging" "+refs/heads/$branch:refs/remotes/origin/$branch"
tip=$(g rev-parse "refs/remotes/origin/$branch^{commit}")
if [ "$tip" != "$expected" ]; then
  echo "rebase-clean: $branch is at $tip, not $expected" >&2; exit 6
fi
if g merge-base --is-ancestor "$staging" "$expected"; then exit 4; fi
base=$(g merge-base "$staging" "$expected")
# A plain rebase flattens merges, which changes what was reviewed. The agent path handles it.
if [ -n "$(g rev-list --merges "$base..$expected")" ]; then
  echo "rebase-clean: $branch has merge commits, so it isn't rebased mechanically" >&2; exit 3
fi
g checkout --quiet --detach "$expected"
if ! g rebase --quiet --no-autosquash --onto "$staging" "$base" >&2; then
  g rebase --abort >&2 || true
  g checkout --quiet --detach "$expected" >&2 || true
  echo "rebase-clean: $branch doesn't rebase cleanly onto staging" >&2; exit 3
fi
new=$(g rev-parse HEAD)
# What the branch itself changes, compared with staging. Renames aren't followed, so a
# file moved into .github/workflows/ counts. NUL-separated and unquoted, so an odd name
# can't hide its directory. Captured first, so awk can't break a pipe.
changed=$(g diff -z --no-renames --name-only "$staging...$new" | tr '\0' '\n')
wf=$(awk '/^\.github\/workflows\// { print }' <<<"$changed")
if [ -n "$wf" ]; then
  echo "rebase-clean: $branch changes workflow files, which this job can't push: $(tr '\n' ' ' <<<"$wf")" >&2
  exit 5
fi
echo "$new"
