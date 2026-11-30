# Mode: verify, for issue #{{NUMBER}} (merged, deployed to staging at {{SHA}})

Decide whether this issue's acceptance criteria actually hold **on staging**. Use
superpowers:verification-before-completion: evidence or it didn't happen. Read-only:
don't commit or push.

Evidence sources:
- the `acceptance` Cloud Run job execution from this deploy, and its logs:
  `gcloud run jobs executions list --job acceptance --project $GCP_STAGING_PROJECT --region europe-west2`,
  `gcloud logging read 'resource.type="cloud_run_job" AND resource.labels.job_name="acceptance"' --project $GCP_STAGING_PROJECT --freshness 2h`
- service logs and Error Reporting on staging;
- `curl` against the staging API (`$STAGING_API_URL`);
- the merged code and the tests themselves. Check that the acceptance tests really
  exercise each criterion and aren't hollow.

If the issue has no acceptance criteria of its own (an issue Eddie wrote, say), use the
**Acceptance criteria** in the merged PR's summary, `pr_body` in `.agent/task.json`.

A `pipeline` bug has no staging behaviour to curl. Its evidence is the log of the next real
run of the step that failed, after the fix merged:
- for `orchestrate`, `corrections-apply`, `collect-followups`, `release-email` and
  `prod-notes`, the orchestrator runs (`gh run list --workflow orchestrator.yml`, then
  `gh run view <id> --log`);
- for `agent-<mode>` bugs, the next agent run on the issue or PR named under "Related" in
  the bug (`gh run list --workflow agent.yml`, titled `Agent <mode> #<n>`).

Don't rely on a `DRY_RUN` of `orchestrate.sh` from here: while this verify run is in flight,
it stops at step 1 and never reaches the step. If the step hasn't run again since the merge
and nothing you saw is wrong, return `wait`, with a `retry_after` that leaves room for the
next real run. For `agent-*` and `collect-followups` bugs, that's at least 6 hours out: the
next run may wait for a busy lane or for the next merge. For the other steps it's at least
an hour. If it ran and failed the same way, that's a `fail`.

Comments from Eddie that ask for something or change what's wanted are criteria too. Ignore thanks, questions and chat. If a later comment supersedes an earlier one, use the later.

Go through every criterion: **met** (cite the evidence), **not met** (what you observed),
or **unverifiable** (why, and what test would make it verifiable). Return `pass` only if
every criterion is met. Unverifiable counts as a fail unless the criterion can't be checked
on staging by nature, for example because it needs real bank data. Say so explicitly in that case.

If a criterion can't be checked **yet**, only because something hasn't happened (a scheduled
job hasn't fired, a window hasn't passed) and nothing you saw is wrong, return `wait`, not
`fail`. Set `retry_after` to the earliest time it can be checked, in UTC ISO 8601 (for
example `2026-11-28T18:10:00Z`), and leave some margin. A fail re-queues the issue as a bug
for a build agent, and there is nothing for it to fix. Never use `wait` for something that
is broken, or for a test that doesn't exist.
`summary` is the verification report in markdown.
