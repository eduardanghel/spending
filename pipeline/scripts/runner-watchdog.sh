#!/usr/bin/env bash
# Tells Eddie when a pool of the runner box has stopped taking jobs. It runs on GitHub's own
# runners (runner-watchdog.yml), because the pipeline can't report its own runners being gone.
#
# Listing runners needs repo admin, which the workflow token doesn't have, so this reads the
# queue instead, one pool at a time (control, general, ci). A pool counts as down when one
# of its jobs has been queued for over THRESHOLD seconds (2 hours) and none of its jobs is
# running. A busy pool still has jobs in progress, and a dead one has none: GitHub fails a
# vanished runner's jobs within about 10 minutes. Checking each pool on its own means one
# long agent run on general can't hide a dead control pool.
#
# A self-hosted job whose labels match no pool is never picked up by any runner. It isn't
# an outage, so it's only logged here.
#
# It reports each outage once, named by its pool and oldest stuck job: one comment on an
# open `pipeline` issue (the "Runner box is down" one if there is one), or a new issue if
# there isn't any. Env: GITHUB_REPOSITORY; NOW and THRESHOLD for tests.
set -euo pipefail
R="${GITHUB_REPOSITORY:?}"
# Bodies go to gh as files, through gh_body (gh_body.sh says why).
# shellcheck source=pipeline/scripts/gh_body.sh
. "$(dirname "$0")/gh_body.sh"
now="${NOW:-$(date -u +%s)}"
threshold="${THRESHOLD:-7200}"
cutoff=$((now - threshold))
cutoff_iso=$(jq -rn --argjson t "$cutoff" '$t | todate')
title="Runner box is down"
pools=(control general ci)

# A job stuck that long sits in a run created before the cutoff. A run that's in progress
# can hold queued jobs too (work waiting after brief ran), so those are all read.
runs=$(
  gh api --paginate "repos/$R/actions/runs?status=in_progress&per_page=100" --jq '.workflow_runs[].id'
  gh api --paginate "repos/$R/actions/runs?status=queued&created=%3C$cutoff_iso&per_page=100" \
    --jq '.workflow_runs[].id'
)

# One line per self-hosted job: pool (or "none"), status, created (epoch), id, URL. A job
# belongs to a pool when it asks for spending and exactly one pool label.
jobs=""
while read -r id; do
  [ -n "$id" ] || continue
  # shellcheck disable=SC2016  # $p and $pool are jq variables
  jobs+=$(gh api --paginate "repos/$R/actions/runs/$id/jobs?filter=latest&per_page=100" \
    --jq '.jobs[] | select(.labels | index("self-hosted"))
          | ([.labels[] | select(. == "control" or . == "general" or . == "ci")]) as $p
          | (if ($p | length) == 1 and (.labels | index("spending")) then $p[0] else "none" end) as $pool
          | [$pool, .status, (.created_at | fromdateiso8601), .id, .html_url] | @tsv')$'\n'
done < <(sort -u <<<"$runs")

awk -F'\t' '$1 == "none" && $2 == "queued" { print "No runner has the labels of " $5 ", so it waits for ever." }' <<<"$jobs"

# One line per pool that's down: pool, since (epoch), job id, URL.
down=""
for pool in "${pools[@]}"; do
  if awk -F'\t' -v p="$pool" '$1 == p && $2 == "in_progress" { found = 1 } END { exit !found }' <<<"$jobs"; then
    echo "$pool: a job is running, so the pool is up."; continue
  fi
  # The oldest queued job from before the cutoff, found in one pass (no head to cut a pipe).
  oldest=$(awk -F'\t' -v p="$pool" -v c="$cutoff" \
    '$1 == p && $2 == "queued" && $3 < c && (best == "" || $3 < min) { min = $3; best = $4 "\t" $5 }
     END { if (best != "") print min "\t" best }' <<<"$jobs")
  if [ -z "$oldest" ]; then
    echo "$pool: no job has waited over $((threshold / 60)) minutes."; continue
  fi
  echo "$pool: down, with nothing running and a job queued over $((threshold / 60)) minutes."
  down+="$pool"$'\t'"$oldest"$'\n'
done
[ -n "$down" ] || exit 0

n=$(gh issue list -R "$R" --label pipeline --state open --limit 100 --json number,title \
  --jq "([.[] | select(.title == \"$title\")] + .)[0].number // empty")
seen=""
if [ -n "$n" ]; then
  seen=$(gh issue view "$n" -R "$R" --json body,comments --jq '[.body, .comments[].body] | join("\n")')
fi

lines="" markers=""
while IFS=$'\t' read -r pool since job url; do
  [ -n "$pool" ] || continue
  marker="<!-- runner-down: $pool $job -->"
  if grep -qF "$marker" <<<"$seen"; then echo "$pool: already reported on #$n."; continue; fi
  lines+="- **$pool**: nothing running, and [this job]($url) has been queued since $(jq -rn --argjson t "$since" '$t | todate')."$'\n'
  markers+="$marker"$'\n'
done <<<"$down"
[ -n "$lines" ] || exit 0

body="@eduardanghel The runner box looks down. These pools have taken no job for over $((threshold / 3600)) hours:

$lines
The box is the OVH dedicated server at 54.39.28.209. On it, check \`sudo systemctl status spending-runner\` and \`journalctl -u spending-runner\`. If you can't reach it, check the server in the OVH control panel. Queued jobs wait up to 24 hours, then GitHub cancels them.

$markers"

if [ -z "$n" ]; then
  for l in pipeline needs-human; do gh label create "$l" -R "$R" >/dev/null 2>&1 || true; done
  gh_body issue create -R "$R" --title "$title" --label pipeline --label needs-human "$body"
else
  gh_body issue comment "$n" -R "$R" "$body"
fi
