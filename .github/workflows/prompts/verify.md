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
