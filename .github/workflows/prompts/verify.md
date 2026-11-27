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

Go through every criterion: **met** (cite the evidence), **not met** (what you observed),
or **unverifiable** (why, and what test would make it verifiable). Return `pass` only if
every criterion is met. Unverifiable counts as a fail unless the criterion can't be checked
on staging by nature, for example because it needs real bank data. Say so explicitly in that case.
`summary` is the verification report in markdown.
