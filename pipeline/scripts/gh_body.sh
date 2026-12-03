# shellcheck shell=bash
# Sourced, never run. Every body goes to gh as a file: Linux refuses any one argument over
# 128 KiB, and an agent's summary or a failed deploy's log can be longer than that.
#
# `gh_body ARGS... TEXT` runs `gh ARGS... --body-file FILE`, FILE holding TEXT. If the file
# can't be made or written (a full disk, say), the script exits there, before gh runs, so a
# truncated body is never posted. It exits even when called from `if` or `||`, where set -e
# is off. The files live in $BODIES, which goes when the script exits. A script can keep its
# other temp files there too, with `mktemp -p "$BODIES"`.
BODIES=$(mktemp -d)
trap 'rm -rf "$BODIES"' EXIT
gh_body() {
  local f text="${!#}"
  if ! f=$(mktemp -p "$BODIES") || ! printf '%s' "$text" > "$f"; then
    echo "gh_body: couldn't write a body to $BODIES, so gh $1 ${2:-} was not run" >&2
    exit 1
  fi
  gh "${@:1:$#-1}" --body-file "$f"
}
