# M1 Foundations: research notes

Research for `docs/specs/m1-foundations.md`, done 2026-11-27. Each finding has its
source. Where a claim couldn't be checked against a primary source, it says so, and the
plan has a task that confirms it before relying on it.

## Money, transfers and comparable tools

- **Actual Budget** stores amounts as integer cents. A transfer is two ordinary
  transactions, one per account, each pointing at the other through `transfer_id`. A
  transfer between two on-budget accounts has no category, so it never counts as spend.
  The lesson for us is that the pair link must be symmetric, and editing or deleting one
  leg must update the other. Keep that rule in one service function.
  Source: <https://actualbudget.org/docs/> (transactions, transfers).
- **Firefly III** stores amounts as `DECIMAL` and models a transfer as one journal with a
  source and a destination account. Cross-currency transfers need a bolted-on
  `foreign_amount`. Our two-leg `TransferPair` handles different currencies and amounts
  per leg without that. Source: <https://docs.firefly-iii.org/>.
- **YNAB, Monarch, Copilot Money** auto-detect transfer pairs (YNAB uses a "Transfer :
  Account" payee), exclude them from spend and income, and let the user unlink a wrong
  match. The common misses are card repayments and transfers to untracked accounts. So a
  lone out-leg must stay visible in a review queue, never silently counted as spend. This
  matches the spec's inbox rule.
- **ISO 4217 exponents.** 0 decimals: JPY, KRW, ISK, CLP, VND, UGX, PYG, XAF, XOF, XPF,
  RWF. 3 decimals: BHD, KWD, JOD, OMR, TND, IQD, LYD. Everything we hold (GBP, EUR, RON,
  CHF, USD) is 2. `babel.numbers.get_currency_precision()` exposes CLDR digits, which can
  differ from ISO for cash rounding. `py-moneyed`'s last release was in 2022. **Ruling:** a
  hard-coded table in `spending/money.py`, with a test that pins it. Source:
  <https://www.six-group.com/en/products-services/financial-information/data-standards.html>
  (ISO 4217 maintenance agency), <https://babel.pocoo.org/en/latest/api/numbers.html>.
- **Frankfurter.** The current host is `api.frankfurter.dev`. `/v1/` is deprecated but
  still served, and `/v2/` is current. `base=GBP` works. A live check today returned CHF,
  EUR, JPY, RON and USD against GBP. A request for a Sunday returns the previous Friday's
  rate with that Friday's `date`, so we must store the returned date. Source:
  <https://frankfurter.dev>, <https://api.frankfurter.dev/v1/latest?base=GBP>. This matters
  for M2, and M1 only fixes the `FxRate` meaning ("GBP per one major unit").

## Django and Postgres pitfalls

- `CheckConstraint(condition=...)` is the Django 5.1+ spelling. A check whose condition is
  NULL passes, so nullable columns need explicit `IS NULL OR ...` handling. The existing
  models already do this. Source:
  <https://docs.djangoproject.com/en/6.1/ref/models/constraints/>.
- **Upsert against a partial unique index doesn't work** with
  `bulk_create(update_conflicts=True, unique_fields=...)`. Postgres needs the index's
  `WHERE` predicate repeated in `ON CONFLICT`, and Django can't emit it. Sources:
  <https://forum.djangoproject.com/t/unique-constraint-not-found-in-bulk-creates-unique-fields/42820>,
  <https://code.djangoproject.com/ticket/34943>. **Impact:** `Transaction`'s
  `(account, external_id)` unique index is partial, so ingest can't upsert on it. The M1
  model-fix chunk makes `(account, dedupe_hash)` (not partial) the single upsert key and
  derives `dedupe_hash` from the provider id when there is one.

## Library versions (PyPI, checked 2026-11-27)

| Package | Version | Released | Use |
| --- | --- | --- | --- |
| djangorestframework | 3.18.3 | 2026-10-06 | already a dependency |
| drf-spectacular | 0.30.0 | 2026-07-06 | OpenAPI schema (M5, not M1) |
| google-auth | 2.63.1 | 2026-11-21 | verify IAP JWTs (ES256 needs `cryptography`) |
| google-cloud-secret-manager | 2.32.0 | 2026-11-05 | `SecretManagerStore` |
| cloud-sql-python-connector | 1.24.1 | 2026-11-23 | not used (see below) |
| google-cloud-logging | 3.17.1 | 2026-11-22 | not used. A 40-line stdlib formatter does the job. |
| babel | 2.19.0 | 2026-11-24 | not used (see exponents) |

Source: <https://pypi.org/> project pages.

## Structured logging

- Cloud Run turns each JSON line on stdout into a structured entry. `severity` and
  `message` map to the entry's fields, `logging.googleapis.com/trace` and
  `logging.googleapis.com/spanId` map to trace fields, and everything else lands in
  `jsonPayload`. Source:
  <https://cloud.google.com/logging/docs/structured-logging#special-payload-fields>.
- A traceback must be inside the JSON string (escaped newlines). A raw multi-line
  traceback becomes one log entry per line.
- Gunicorn has its own `gunicorn.error` and `gunicorn.access` loggers. Pass the same
  formatter through `--logconfig-dict` (or a `gunicorn.conf.py`), or their lines stay plain
  text.
- Write to stdout. Cloud Run marks unstructured stderr lines as ERROR.

## Cloud SQL from Cloud Run (proxy sidecar, IAM auth, private IP)

Checked 2026-11-28, after review.

- Google's "Connect from Cloud Run" page covers the Cloud SQL connectors, Unix sockets and
  a direct private-IP TCP connection on port 5432 through Direct VPC egress or a connector.
  The runtime service account needs the Cloud SQL Client role. Direct VPC egress doesn't
  support legacy networks, which is fine for a new custom-mode VPC. Source:
  <https://docs.cloud.google.com/sql/docs/postgres/connect-run>.
- That page doesn't describe running the Auth Proxy as a sidecar, and it doesn't say how
  IAM database authentication works there. The proxy's own `--auto-iam-authn` and
  `--private-ip` flags come from its README and `--help`, which plan task 3.0 runs
  against the pinned image before anything relies on them. Source:
  <https://github.com/GoogleCloudPlatform/cloud-sql-proxy>.
- Cloud Run services support up to 10 containers per instance. Start-up order follows
  `depends_on`, and a dependency must have a health check (startup probe). Source:
  <https://docs.cloud.google.com/run/docs/deploying#sidecars>.
- **Not confirmed:** whether jobs support `depends_on` and probes, and whether a job's
  sidecar is stopped when the main container exits. The services page doesn't cover jobs.
  So `spending.jobrun` waits on TCP and always calls `/quitquitquit` (risk K3), and plan
  task 3.0 checks the Terraform schema for `depends_on` on jobs.

## Native IAP on Cloud Run

- IAP can be turned on directly on a Cloud Run service, with no load balancer. You can't
  have IAP on both a load balancer and the service. Cloud Run enforces IAP before its own
  IAM check. Source:
  <https://docs.cloud.google.com/run/docs/securing/identity-aware-proxy-cloud-run>.
- **Projects with no organisation** (ours) have extra steps. The first enablement has to
  happen in the console, because "you cannot create OAuth clients programmatically", and
  adding users through gcloud or Terraform needs a custom OAuth client first. So chunk 6
  will most likely return `blocked` once for a console step (risk K2). Same source.
- That page doesn't say whether the feature is GA or preview. Plan task 6.2 checks that the
  pinned provider has `iap_enabled` on `google_cloud_run_v2_service` and falls back to
  `google-beta`.
- **JWT.** For a Cloud Run service with IAP enabled directly, the `aud` claim is
  `/projects/PROJECT_NUMBER/locations/REGION/services/SERVICE_NAME`. The issuer is
  `https://cloud.google.com/iap`, the algorithm is ES256, and the public keys are at
  `https://www.gstatic.com/iap/verify/public_key` (or `public_key-jwk`). Source:
  <https://docs.cloud.google.com/iap/docs/signed-headers-howto>.

## Secret Manager: CMEK and version lifecycle

- **CMEK.** With user-managed replication, the KMS key must be in exactly the replica's
  location (so `europe-west2` for both). The Secret Manager service agent
  (`service-<number>@gcp-sa-secretmanager.iam.gserviceaccount.com`) needs
  `roles/cloudkms.cryptoKeyEncrypterDecrypter` on the key. Key changes apply only to new
  versions. The page doesn't say whether CMEK can be added to an existing secret that uses
  Google-default encryption, which is why `django-secret-key` stays as it is (Ruling R7).
  Source: <https://docs.cloud.google.com/secret-manager/docs/cmek>.
- **Delayed destruction.** By default a destroy is immediate and permanent. With
  `version_destroy_ttl` set on the secret, a destroy disables the version and schedules
  it for destruction after the TTL. An admin can cancel by enabling or disabling the
  version again. Deleting the whole secret, or the secret expiring, still destroys
  everything at once. Source:
  <https://docs.cloud.google.com/secret-manager/docs/delay-destruction-of-secret-versions>.
- **Not confirmed:** how versions waiting for destruction are billed. The pricing page
  (<https://cloud.google.com/secret-manager/pricing>) renders client-side and couldn't be
  read by the research tooling. Ruling R8 assumes they're billed like active versions and
  keeps the delay at one day.

## Cloud Scheduler calling Cloud Run jobs

- Scheduler starts a job with an HTTP `POST` to
  `https://run.googleapis.com/v2/projects/PROJECT_ID/locations/REGION/jobs/JOB:run`,
  authenticated with an OAuth token for a service account (`oauth_token` in Terraform).
  Source: <https://docs.cloud.google.com/run/docs/execute/jobs-on-schedule>.
- **Not confirmed:** the minimum role for the scheduler's service account. The page says
  only that it needs "permission to invoke" the job. Plan task 5.1 step 1 checks that
  `roles/run.invoker` includes `run.jobs.run` (risk K4).

## Cloud SQL cost and PITR on `db-f1-micro`

- **Not confirmed.** The Cloud SQL pricing page (<https://cloud.google.com/sql/pricing>)
  renders client-side and couldn't be read by the research tooling. The £8–12 a month per
  instance in the spec's cost table is an estimate for the smallest shared-core instance
  with about 10 GB of SSD and backups. It isn't a quoted price. The GCP budget and its
  email alerts (#57) are the backstop if the real figure is higher.
- Whether shared-core tiers allow point-in-time recovery wasn't confirmed either. Chunk 3
  reads it back from `gcloud sql instances describe` after the apply (risk K5).
