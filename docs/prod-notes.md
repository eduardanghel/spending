# Prod notes

Things Eddie has to do or know around the next prod deploy, because the deploy can't do
them itself. A PR that needs a manual prod step adds an entry under Pending, headed
`### <what to do> (#<PR>)`. The orchestrator puts the Pending section into each new release
issue under "Before you deploy", and comments it on the newest open release issue whenever
it changes. Once a step is done, move its entry under Done.

## Pending

### Turn on push delivery in `prod.tfvars` (PR for issue #308)

Pushes are sent only when `apns_key_id`, `apns_team_id` and `apns_topic` are all set. The topic
is already in `infra/envs/prod.tfvars`. Once M5-H1 has made the APNs key, add its key id and
your team id to `infra/envs/prod.tfvars`, on `staging` and deployed there first:

```hcl
apns_key_id  = "<key id>"
apns_team_id = "<team id>"
```

Then add the key's contents as the `apns-key` secret in prod (the container already exists):

```bash
gcloud secrets versions add apns-key --project spending-prd-b7e4 --data-file=AuthKey_<key id>.p8
```

Until both are done, queued pushes stay pending and the sender logs one warning.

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

### Run `clear_pair_refund_links` once after the deploy (#301)

Transfer pairs made before #299 can still carry auto refund links on their legs. A leg like
that keeps a refund's copied category, can net a transfer down as if it were a purchase,
and uses up a real purchase's refund room. Syncs now clear the pairs their window covers,
and this one-off clears the rest of history. Run it once the deploy has finished:

```bash
gcloud run jobs execute migrate --project spending-prd-b7e4 --region europe-west2 --wait --container=app --args=clear_pair_refund_links
```

The `migrate` job only lends its image and database access here. With `--args` on its `app`
container it runs this command and not the migrations. The logs show one line of counts, such as
`pairs=3 links_removed=4 skipped=0`, and nothing else. If it fails with "a sync holds the
sync lock", run it again a minute later. Running it twice is harmless: the second run prints
`nothing to clear`. A non-zero `skipped` counts pairs with a refund link you made by hand, or
a leg whose kind you locked. Those are left for you to settle in the admin.

## Done

Nothing yet.
