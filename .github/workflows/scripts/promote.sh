#!/usr/bin/env bash
# Fast-forward main to the last successful staging deploy, then deploy prod.
# Run from the repo root (make promote). Needs your own git and gh logins:
# the prod gate only accepts a dispatch by the owner on main.
# The push uses your own git credentials, which must be able to push workflow changes (SSH, or a token with `workflow` scope).
# Env: DRY_RUN=true prints without pushing or dispatching; PROMOTE_YES=1 skips the prompt;
# PROMOTE_WAIT is how many seconds to look for the new run before giving its URL (default 30).
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
repo="${GITHUB_REPOSITORY:-$(gh repo view --json nameWithOwner --jq .nameWithOwner)}"

confirm() {
  if [ "${PROMOTE_YES:-}" = "1" ]; then
    return 0
  fi
  if [ ! -t 0 ]; then
    echo "Not a terminal and PROMOTE_YES is not set, so I won't promote." >&2
    exit 1
  fi
  read -r -p "$1 [y/N] " answer
  case "$answer" in
    y | Y | yes | YES) ;;
    *) echo "Cancelled."; exit 1 ;;
  esac
}

# Start Deploy prod on main and print the new run's URL once GitHub lists it.
dispatch_prod() {
  local since url="" waited=0 wait="${PROMOTE_WAIT:-30}"
  since=$(date -u +%Y-%m-%dT%H:%M:%SZ)
  gh workflow run deploy-prod.yml --ref main
  while :; do
    url=$(gh run list --workflow deploy-prod.yml --branch main --event workflow_dispatch \
      --limit 5 --json url,createdAt \
      --jq "map(select(.createdAt >= \"$since\")) | .[0].url // empty")
    if [ -n "$url" ] || [ "$waited" -ge "$wait" ]; then
      break
    fi
    sleep 3
    waited=$((waited + 3))
  done
  if [ -n "$url" ]; then
    echo "$url"
  else
    echo "Started Deploy prod. Find the run at https://github.com/$repo/actions/workflows/deploy-prod.yml"
  fi
}

sha=$(gh run list --workflow deploy-staging.yml --branch staging --status success \
  --limit 1 --json headSha --jq '.[0].headSha // empty')
if [ -z "$sha" ]; then
  echo "Found no successful staging deploy, so there's nothing to promote." >&2
  exit 1
fi

git fetch --quiet origin main staging
if ! git cat-file -e "$sha^{commit}" 2>/dev/null; then
  echo "staging's deployed commit $sha isn't on origin." >&2
  exit 1
fi

if git merge-base --is-ancestor "$sha" origin/main; then
  main=$(git rev-parse origin/main)
  prod=$(gh run list --workflow deploy-prod.yml --branch main --status success \
    --limit 1 --json headSha --jq '.[0].headSha // empty')
  if [ "$prod" = "$main" ]; then
    echo "Nothing new: $sha is already in prod (main)."
    exit 0
  fi
  echo "Nothing new on staging, but main is ahead of prod: main is $main, prod last deployed ${prod:-nothing}."
  if [ "${DRY_RUN:-}" = "true" ]; then
    echo "DRY_RUN: not dispatching."
    exit 0
  fi
  confirm "Redeploy main to prod?"
  dispatch_prod
  exit 0
fi
if ! git merge-base --is-ancestor origin/main "$sha"; then
  echo "I can't fast-forward main to $sha: main has commits it lacks. Sort that out on staging first." >&2
  exit 1
fi

echo "Promoting $sha. New since main:"
"$here/release-contents.sh" "$sha" || echo "(couldn't list the PRs)"

if [ "${DRY_RUN:-}" = "true" ]; then
  echo "DRY_RUN: not pushing or dispatching."
  exit 0
fi

confirm "Promote these to prod?"
git push origin "$sha:refs/heads/main"
dispatch_prod
