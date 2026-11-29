#!/usr/bin/env bash
# Whether an agent PR's head contains the current staging. Prints "current" or "behind".
# Commits on staging that change only .github/workflows/ don't count: they can't change what
# the app does, and the workflow token can't push a rebase that brings them in. GitHub's
# merge makes its own merge commit, so they still land.
# Usage: behind.sh HEAD_SHA, from a full clone whose origin is GitHub. It fetches staging and
# the head itself, so a stale checkout can't answer "current". Any error exits non-zero
# with nothing printed.
set -euo pipefail
head="${1:?usage: behind.sh HEAD_SHA}"
staging=refs/remotes/origin/staging
# The branch's own .gitattributes must not steer git here: merge=union would hide a
# conflict, -diff would make every patch compare equal, and a filter would run a driver.
# info/attributes outranks every .gitattributes, and attr.tree (git 2.46+) points the
# in-tree lookup at the empty tree.
info="$(git rev-parse --git-common-dir)/info"
mkdir -p "$info"
echo '* diff merge=text !filter -text !eol !working-tree-encoding -ident' > "$info/attributes"
git fetch --quiet origin "+refs/heads/staging:$staging" "$head"
if git merge-base --is-ancestor "$staging" "$head"; then echo current; exit 0; fi
# What staging's tree has gained since the head forked from it, as a tree diff from their
# merge base. A commit log would miss changes a merge commit makes itself, and rename
# detection would hide an app file moved into .github/workflows/, so neither is used.
# NUL-separated and unquoted, so an odd name can't hide its directory. Captured first:
# awk quitting early in a pipe would fail git diff under pipefail.
changed=$(git -c core.quotePath=false -c attr.tree=4b825dc642cb6eb9a060e54bf8d69288fbee4904 diff -z --no-renames --name-only "$head...$staging" | tr '\0' '\n')
if awk 'NF && !/^\.github\/workflows\// { found = 1 } END { exit !found }' <<<"$changed"; then
  echo behind
else
  echo current
fi
