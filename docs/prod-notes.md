# Prod notes

Things Eddie has to do or know around the next prod deploy, because the deploy can't do
them itself. A PR that needs a manual prod step adds an entry under Pending, headed
`### <what to do> (#<PR>)`. The orchestrator puts the Pending section into each new release
issue under "Before you deploy", and comments it on the newest open release issue whenever
it changes. Once a step is done, move its entry under Done.

## Pending

### Add the admin's older URL to `prod.tfvars` (#258)

From the next prod deploy, the prod admin answers only on
`admin-<project number>.europe-west2.run.app`. Its older `admin-…-nw.a.run.app` URL, which
you may have bookmarked, returns 400 until it's listed in `admin_extra_hosts`. Terraform
can't work that host out, so it has to be added by hand (decision records for #223 and #253
in `docs/decisions.md`).

Get the older URL:

```bash
gcloud run services describe admin --project spending-prd-b7e4 --region europe-west2 --format='value(status.url)'
```

It prints `https://admin-<hash>-nw.a.run.app`. Add this line to `infra/envs/prod.tfvars`,
with that host and no `https://`:

```hcl
admin_extra_hosts = ["admin-<hash>-nw.a.run.app"]
```

Prod deploys the commit `make promote` picks, the last one staging deployed, so the line
has to be on `staging` and deployed there first. Commit it yourself, or open an issue with
the host and an agent will add it. Staging's line is
`admin_extra_hosts = ["admin-vlrumuabwq-nw.a.run.app"]`, for comparison. If you only ever
use the `admin-<project number>` URL, you can skip this.

## Done

Nothing yet.
