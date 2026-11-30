# M1 Foundations: milestone spec

Status: planned 2026-11-28 · Plan: `docs/plans/m1-foundations.md` · Research:
`docs/research/m1-foundations.md` · Architecture: `docs/architecture.md` (binding)

## Why this milestone exists

M2 is where the first real GBP spend figure appears. Before that can be trusted, three
things must be true. The data model must refuse to store a wrong number. The app must run
on staging against a real Postgres, with the same identities, network and secrets that
prod will use. And an agent debugging a failed sync must be able to see what happened in
the logs without the logs leaking transactions.

M1 delivers that foundation. At the end of it, nothing user-visible exists except the Django
admin behind IAP. But every later milestone builds on infrastructure that's already been
deployed, migrated and acceptance-tested on staging.

## What already exists

- The Django project, four apps and 18 models (merged in #46 for issue #10), with database
  constraints, seeds for the 19 institutions and the category tree, and admin registrations.
- `infra/app`: the `api` service (public, `/health` only), the `migrate` job (skips while
  `DATABASE_URL` is unset), the staging-only `acceptance` job, the runtime service
  accounts and the Django secret key.
- CI (ruff, mypy, pytest against Postgres 16, a migrations drift check, Docker build,
  `terraform plan` on both environments) and the deploy workflow: apply, migrate, smoke,
  acceptance.
- `infra/bootstrap` already enables every API M1 needs (Cloud SQL Admin, Service
  Networking, Compute, KMS, Secret Manager, IAP, Scheduler, Error Reporting). **M1 needs no
  bootstrap change.**

## Goals

1. **The model can't hold a wrong number.** Review the merged models against the spec and
   the new architecture, and fix what would let a bad total through (section 3).
2. **A real database on staging.** Cloud SQL Postgres 16 on a private IP with IAM auth and
   no passwords. Migrations run in every deploy, and `/ready` proves the API can reach it.
3. **Logs an agent can debug from**: structured JSON with trace correlation, errors grouped
   in Error Reporting, and no transaction contents at INFO or above.
4. **Somewhere safe for provider credentials**: Secret Manager under a KMS key, behind a
   small typed interface with a fake for tests.
5. **The two scheduled jobs**, `sync` (every 6 hours) and `daily`, running a pipeline
   runner with no stages yet, so M2 only has to add stages.
6. **The admin behind IAP**, reachable only by Eddie's Google account. The public `api`
   service never serves it.

## Non-goals

- Any connector, ingest or pipeline stage (M2).
- `/api/v1`, Sign in with Apple and JWT (M5). `/api/v1` doesn't exist in M1.
- The weekly `pg_dump` to a locked GCS bucket. It's built in M6, next to the restore
  drill (see "Spec amendments").
- A custom domain. Everything runs on `*.run.app` URLs.
- Anything in prod beyond what Eddie's manual deploy applies from the same Terraform.

## Anti-goals (would make M1 a failure even if it "works")

- A database password, service-account key or secret value in Terraform state, the repo,
  logs or env vars.
- The `api` service answering `/admin` with anything other than 404.
- Trusting the `X-Goog-Authenticated-User-Email` header without verifying the IAP JWT.
- A log line at INFO or above containing a merchant, amount or description.
- A migration that breaks the previous release's code (expand, then contract).

## 1. Approaches considered

### Database connection

| Option | Trade-off |
| --- | --- |
| **A. Cloud SQL Auth Proxy sidecar** with `--private-ip --auto-iam-authn` | **Chosen.** The spec names it. The proxy handles IAM tokens and TLS, so Django sees a plain local Postgres with no password. The cost is one extra container per service and job, and jobs must stop the sidecar when they finish (section 4.3). |
| B. Cloud SQL Python Connector | Supports psycopg according to its README, but Django would need a custom backend to use a connector-produced connection. More code and less common than the proxy. |
| C. Direct private-IP connection, IAM token as the password | No sidecar, but the token lasts an hour, so every new connection needs a fresh one (custom backend). Without the proxy's mTLS we'd also have to pin the server CA ourselves. Rejected, because it departs from the spec's security design for little gain. |

### Admin protection

| Option | Trade-off |
| --- | --- |
| **A. Separate `admin` Cloud Run service with native IAP** (`iap_enabled = true`) | **Chosen.** Native IAP on Cloud Run is documented by Google (the page doesn't say GA or preview, research notes), works on the `*.run.app` URL and needs no load balancer. That saves the forwarding rule (about £15 a month) and a lot of Terraform. Same image, `SERVICE_ROLE=admin`. |
| B. HTTPS load balancer + serverless NEG + IAP (the spec's original design) | Works, but costs more than the rest of the stack combined and needs a domain for a managed certificate. Rejected, and the spec is amended. |
| C. IAP on the single `api` service | Impossible. IAP covers the whole service, so the iOS app couldn't reach `/api`. |

### Where the job orchestration lives

| Option | Trade-off |
| --- | --- |
| **A. New top-level `ops` app** owning `JobRun`, the `sync`/`daily` commands and the stage list | **Chosen.** The pipeline has stages from `ledger` and `insights`, and the daily tasks also touch `notify`. Only an app at the top of the dependency order can import all of them without breaking the one-way rule. |
| B. Stage list in settings as dotted paths | Avoids the import, but loses type checking and hides the order in config. |
| C. Put it in `insights` | Makes `insights` the de-facto orchestrator, which it isn't. |

## 2. Data flows after M1

```
Cloud Scheduler ──OAuth──► run.googleapis.com …/jobs/{sync|daily}:run
                                  │
                                  ▼
             Cloud Run job (jobs-runtime) ── proxy sidecar ──► Cloud SQL (private IP)
                 python -m spending.jobrun <command>               ▲
                    └─ ops: JobRun row, stages (none yet)            │
                                                                     │
 iPhone (M5) ──► api service (api-runtime, public) ─ proxy ─────────┤
                   /health (no DB) · /ready (SELECT 1)               │
                                                                     │
 Eddie's browser ──► IAP ──► admin service (api-runtime) ─ proxy ────┘
                             verify IAP JWT → superuser → /admin

 Every workload ──stdout JSON──► Cloud Logging ──(stack_trace)──► Error Reporting
 jobs-runtime ──► Secret Manager (CMEK via KMS key `secrets`) — provider credentials
```

## 3. Model review (#46) and the fixes

I reviewed every model against `docs/spec.md` and `docs/architecture.md`. The schema is
sound: integer money everywhere, currency checks, sensible uniqueness and PROTECT
deletes. These are the gaps, fixed in chunk 1 **before anything builds on the models**:

1. **Ingest can't upsert on the partial unique index.** `Transaction(account, external_id)`
   is unique only where `external_id IS NOT NULL`. Django's
   `bulk_create(update_conflicts=True)` can't target a partial index on Postgres (research
   notes). **Fix:** `dedupe_hash` becomes the single upsert key, always derived by one pure
   function `ledger.domain.dedupe.dedupe_hash()`. That's `sha256("id:" + external_id)`
   when the provider gives an id, else `sha256("content:" + booked_on | amount | currency
   | normalised description | occurrence)`. `occurrence` is the row's position among
   rows with identical content in one fetch or file, so two real £3.20 coffees on the
   same day from an importer without ids stay two rows. The partial index on `external_id`
   stays as a second guard. A Postgres test proves the upsert works. This keeps the spec's
   rule ("by provider id, else by a hash of date, amount and description").
2. **Nothing stops an inconsistent GBP amount.** Add check constraints on `Transaction`:
   - a GBP row has `amount_gbp` NULL or equal to `amount`, and `fx_source` blank or `none`;
   - `fx_source = none` only for GBP rows, with no `fx_rate`;
   - a non-GBP row with `amount_gbp` must have an `fx_rate` and an `fx_source` of `ecb` or `card`;
   - `amount_gbp` never has the opposite sign to `amount`. Zero is allowed, because a tiny
     amount can round to 0p.

   `BalanceSnapshot` gets the GBP-equals-amount rule.
3. **No Python money type.** `spending/money.py` gains `Money`, `minor_exponent()`,
   `to_gbp()` and `CurrencyMismatch` (architecture section 4). Every later stage converts
   through `to_gbp()` and nothing else. A test scans `spending/money.py` and every
   `domain/` package for floats.
4. **Category spend-ness can drift.** The decision log says children inherit `is_spend`,
   but nothing enforces it. A child with a different `is_spend` from its parent would
   silently count a transfer as spend. **Fix:** `Category.clean()` rejects it from both
   sides: a child that differs from its parent, and a parent whose `is_spend` changes
   while its children still have the old value. The admin uses `clean()`. A test checks
   the seeded tree.
5. **A manual transfer pair can pair nonsense.** `TransferPair.clean()` requires the legs to
   be on different accounts, the out-leg negative and the in-leg positive. That also makes
   it impossible for one transaction to be an out-leg in one pair and an in-leg in another.
   `RefundLink.clean()` requires a positive refund and a negative original. These are
   cross-row rules that Postgres can't check, so `clean()` guards the admin, and the M2/M4
   services call the same validators.
6. **Country codes are unchecked.** Add `^[A-Z]{2}$` checks on `Institution.country`, and
   blank-or-two-letters on `Transaction.country`.
7. **The dependency rule isn't enforced.** Add `import-linter` with contracts for the app
   order and for "`domain/` packages never import Django". It runs in `make check`.

All the constraint changes are additive (expand only). Staging has no rows yet, so no
backfill is needed. The prod database doesn't exist yet.

Deliberately **not** changed: `RawRecord` → `Transaction` lineage (re-running a stage
re-upserts by `dedupe_hash`, so no FK is needed); pending-to-posted replacement (an M2 ingest
concern); `Notification.payload` contents (an M5 concern).

## 4. Components

### 4.1 Structured logging (`spending/logging.py`)

- `JsonFormatter` emits one line per record: `severity` (Python level mapped to the Cloud
  Logging name), `message`, `logger`, `time`, and `serviceContext`
  (`{service: K_SERVICE or CLOUD_RUN_JOB or "local", version: APP_VERSION}`). It adds
  `logging.googleapis.com/trace` (`projects/<GOOGLE_CLOUD_PROJECT>/traces/<id>`) and
  `logging.googleapis.com/spanId` when the current request has a trace. Exceptions add
  `stack_trace` (the formatted traceback) and set `@type` to the Error Reporting
  `ReportedErrorEvent` type, so they're grouped.
- `TraceMiddleware` reads W3C `traceparent` first, then the legacy
  `X-Cloud-Trace-Context`, into a `contextvars.ContextVar`. It also logs one INFO
  `request` line per request: method, the **resolved route pattern** (not the raw path or
  query string, which could contain a search term), status and duration in ms.
- Locally (`ENVIRONMENT=local`) the formatter can be swapped for plain text with
  `LOG_FORMAT=text`.
- Gunicorn uses the same dictConfig through `gunicorn.conf.py`, so its error log is JSON
  too. Its access log is off, because `TraceMiddleware` covers it.
- Errors: an unhandled view exception goes through `django.request` at ERROR with
  `stack_trace`. A job that raises logs at ERROR before exiting 1.

### 4.2 Cloud SQL (`infra/app/network.tf`, `sql.tf`)

- VPC `spending` (custom mode), subnet `run-europe-west2` /24 for Direct VPC egress, and a
  /20 private services access range with `google_service_networking_connection`.
- Instance `spending-pg16`: `POSTGRES_16`, `edition = "ENTERPRISE"` (PG16 defaults to
  Enterprise Plus, which has no shared-core tiers), `db-f1-micro`, private IP only
  (`ipv4_enabled = false`), `ssl_mode = "ENCRYPTED_ONLY"`, flag
  `cloudsql.iam_authentication = on`, automated backups with
  `point_in_time_recovery_enabled = true` and 7 days of log retention, a Sunday
  maintenance window. `deletion_protection` (both the Terraform argument and the API
  setting) is on in prod and off in staging.
- Database `spending`. IAM users: `jobs-runtime` with `database_roles =
  ["cloudsqlsuperuser"]` (it owns the schema and runs migrations), and `api-runtime` with
  no roles. `api-runtime` gets DML only, through `grant_db_access`.
- Project IAM: `roles/cloudsql.client` and `roles/cloudsql.instanceUser` for both runtime
  service accounts.
- **Proxy sidecar** (`gcr.io/cloud-sql-connectors/cloud-sql-proxy:2.28.x`, exact tag pinned
  in Terraform) with `--private-ip --auto-iam-authn --health-check --http-address=0.0.0.0
  --quitquitquit <connection name>`. It's defined once in a local and used by every service
  and job. On services, the proxy has a startup probe (`/startup` on its HTTP port), and the
  app container `depends_on` it. Cloud Run jobs may not support probes or container
  dependencies (plan task 3.0 checks), so jobs rely on `jobrun`'s TCP wait instead.
- `DATABASE_URL` is `postgres://<iam user, url-encoded>@127.0.0.1:5432/spending`. That isn't a
  secret, so it's a plain env var built in Terraform per service account.
- Direct VPC egress (`vpc_access.network_interfaces`, `egress = PRIVATE_RANGES_ONLY`) on
  every service and job.

### 4.3 Running jobs with a sidecar (`spending/jobrun.py`)

The research couldn't confirm whether Cloud Run stops a job's sidecar when the main
container exits. So the main container never relies on it. Every job runs
`python -m spending.jobrun <manage.py args…>`, which:

1. waits up to 60 s for `127.0.0.1:5432` to accept TCP connections (exit 2 if not);
2. runs the management command in-process and captures its exit code;
3. always POSTs `http://127.0.0.1:9091/quitquitquit` (ignoring errors, 5 s timeout);
4. exits with the command's code.

`python -m spending.jobrun pytest <args…>` runs `pytest.main()` instead of a management
command. The `acceptance` job uses that, because it has the sidecar too. A bare `pytest`
there would leave the proxy running and hang the deploy until the job timeout.

The `migrate` job runs `deploy_migrate`, which is `migrate --noinput` followed by
`grant_db_access`. That command:
`GRANT USAGE ON SCHEMA public`, `SELECT, INSERT, UPDATE, DELETE ON ALL TABLES`,
`USAGE, SELECT ON ALL SEQUENCES` to the role in `DB_APP_ROLE`, plus matching
`ALTER DEFAULT PRIVILEGES`. It's idempotent, and a no-op when `DB_APP_ROLE` is unset
(local and CI). Role names are quoted with `psycopg.sql.Identifier`.

### 4.4 `/ready`

`GET /ready` runs `SELECT 1` with a 3-second statement timeout. It returns
`200 {"status": "ok", "db": "ok"}`, or `503 {"status": "unavailable", "db": "error"}` with
the exception class logged at WARNING. `/health` stays DB-free (deploy smoke and startup
probe).

### 4.5 Secrets (`infra/app/secrets.tf`, `connections/secrets.py`)

- KMS keyring `spending` and key `secrets` in `europe-west2`, rotating every 90 days, with
  `prevent_destroy`. The Secret Manager service agent (created with
  `google_project_service_identity`, `google-beta` provider) gets
  `roles/cloudkms.cryptoKeyEncrypterDecrypter` on the key.
- Secret containers, user-managed replication in `europe-west2` with that key:
  `enable-banking-key`, `simplefin-access-url`, `schwab-tokens`, `trading212-api-key`,
  `apns-key`, plus `acceptance-probe` in staging only. No values.
- `jobs-runtime` gets `roles/secretmanager.secretAccessor` and
  `roles/secretmanager.secretVersionManager` on each provider secret. `api-runtime` gets
  nothing yet (M2 decides when the Enable Banking callback lands). On `acceptance-probe`,
  `jobs-runtime` also gets `roles/secretmanager.viewer`, so the acceptance test can read
  the key name.
- `django-secret-key` stays on Google-managed encryption. Adding CMEK to an existing
  secret isn't documented, and it isn't a provider credential (Ruling R7).
- Provider secret containers set `version_destroy_ttl = "86400s"` (delayed destruction).
  A destroy then disables the version and schedules it for destruction a day later, and
  an admin can restore it until then. `acceptance-probe` has no delay, because its values
  are throwaway test data (Ruling R8).
- Python: `SecretStore` protocol (`read(ref) -> str`, `write(ref, value) -> str` returning
  the new version name). `SecretManagerStore.write` adds a version, then destroys
  `ENABLED` versions older than the previous one, so at most two versions are enabled.
  Active versions are billed, and a rotating token would otherwise pile them up. With the
  delay, a buggy refresh that writes a bad value twice still leaves the last good token
  recoverable for a day. `ref` is a
  full resource name `projects/<p>/secrets/<id>`. The store rejects anything else.
  `InMemorySecretStore` for tests. `settings.SECRET_STORE` selects one by dotted path:
  in-memory for local and CI, Secret Manager for staging and prod. Secret values never
  appear in logs, exceptions or `repr()`.

### 4.6 Jobs (`ops` app, `infra/app/run.tf`, `scheduler.tf`)

- New app `ops`, at the top of the dependency order. Model `JobRun`: `name`
  (`sync`/`daily`), `trigger` (`scheduler`/`manual`/`acceptance`), `started_at`,
  `finished_at`, `status` (`running`/`ok`/`failed`), `stages` (JSON list of
  `{name, ok, counts}`, never contents). That makes 19 models. It's a spec amendment.
- `ledger/pipeline.py`: `Stage` protocol, `StageContext`, `StageResult`, and
  `run_stages(stages, ctx) -> list[StageResult]`, which runs in order and stops at the first
  stage that raises. Per-connection isolation is each stage's job (architecture section 5).
- `ops/stages.py`: `SYNC_STAGES: list[Stage] = []` and `DAILY_TASKS: list[Stage] = []`.
- Commands: `sync [--stage NAME] [--since YYYY-MM-DD] [--trigger T]` and
  `daily [--trigger T]`. They write a `JobRun`, run the list, and exit 0 when every stage is
  ok, else 1. An unknown `--stage` exits 2 with the valid names.
- Terraform: jobs `sync` (timeout 1800 s) and `daily` (900 s), `max_retries = 0`, same image,
  `jobs-runtime`, proxy sidecar. A `scheduler` service account with `roles/run.invoker`
  on just those two jobs (chunk 5, task 1 checks that this role includes
  `run.jobs.run`). Two `google_cloud_scheduler_job`s with an HTTP target
  `POST https://run.googleapis.com/v2/projects/<p>/locations/europe-west2/jobs/<job>:run`,
  `oauth_token`, `time_zone = "Europe/London"`, `sync` on `0 */6 * * *` and `daily` on
  `30 6 * * *`. The scheduler sends an empty body, with no container overrides. The jobs'
  own args are `sync --trigger scheduler` and `daily --trigger scheduler`. A manual
  `gcloud run jobs execute` therefore also records `scheduler`, which is accepted. (Since
  #181 the scheduler starts a copy, `sync-scheduled`, and `sync`'s args are just `sync`, so
  on-demand and manual syncs record `manual`.) The deploy needs no workflow change, because every job takes `var.image`.

### 4.7 IAP admin (`infra/app/iap.tf`, `spending/iap.py`, `spending/urls.py`)

- `admin` Cloud Run service: same image and `api-runtime` SA, `SERVICE_ROLE=admin`,
  `iap_enabled = true`, `ingress = INGRESS_TRAFFIC_ALL` (IAP covers the run.app URL), max 1
  instance, proxy sidecar. No `allUsers` invoker. `roles/run.invoker` goes to the IAP
  service agent (`google_project_service_identity` for `iap.googleapis.com`).
  `roles/iap.httpsResourceAccessor` goes to each entry of the new variable
  `admin_members` (list, default `[]`), through `google_iap_web_cloud_run_service_iam_member`.
- `spending/urls.py` builds routes from `SERVICE_ROLE`: `api` → `/health`, `/ready`;
  `admin` → `/health`, `/ready`, `/admin/`; `job` → none. So `api` 404s on `/admin/`.
- `spending/iap.py` `IapAuthMiddleware` (admin role only): reads
  `X-Goog-IAP-JWT-Assertion`, verifies it with `google.oauth2.id_token.verify_token`
  against `https://www.gstatic.com/iap/verify/public_key`, with
  `audience=settings.IAP_AUDIENCE`
  (`/projects/<number>/locations/europe-west2/services/admin`, set by Terraform) and issuer
  `https://cloud.google.com/iap`. If the email claim is in `ADMIN_EMAILS` (derived in
  Terraform from `admin_members` `user:` entries), it gets or creates a superuser with that
  username and an unusable password, then logs them in. A missing or invalid JWT, or an
  email not on the list, gets 403. The admin login view redirects to `/admin/`, so there's
  no password form.
- New runtime dependency: `google-auth` with `cryptography` (ES256). Ruling R9.

## 5. Error handling and edge cases

| Situation | Behaviour |
| --- | --- |
| Proxy not up when a job starts | `jobrun` waits 60 s, then exits 2 with an ERROR log. The job execution fails visibly. |
| Proxy not up when the API starts | The container dependency holds the app until the proxy's startup probe passes. `/health` is DB-free anyway. |
| DB down at request time | `/ready` returns 503. Other views 500 with an ERROR log (Error Reporting). |
| First deploy of chunk 3: `api` is live before `deploy_migrate` has granted its role | `/ready` may return 503 for about a minute. The deploy smoke only calls `/health`, and the acceptance job runs after `migrate`. |
| New code live before migrations | Expand-only migrations. M1-1's new constraints hold on an empty DB, and code doesn't depend on them. |
| `admin_members` empty (#9 unanswered) | IAP admits nobody. The admin service still deploys. Acceptance checks only the denial path. |
| IAP JWT for an allowed Google account but email not in `ADMIN_EMAILS` | 403 (defence in depth, in case IAM and env drift apart). |
| Forged `X-Goog-Authenticated-User-Email` header | Ignored. Only the verified JWT counts. |
| Native IAP needs a manual OAuth step on an org-less project | The chunk returns `blocked` with exact console steps (risk K2). |
| Secret ref outside our project, or malformed | `SecretStore` raises `ValueError` before any API call. |
| Secret write when an old version is already destroyed or scheduled for destruction | Destroy only versions in state `ENABLED`. A disabled version (scheduled, or disabled by hand) is left alone. Idempotent. |
| A stage raises | Stops the run, `JobRun.status = failed`, ERROR log with the stack trace, exit 1. |
| Scheduler fires while a run is still going | Allowed in M1 (no stages, so the runs are instant). Locking is an M2 concern, noted in the plan. |
| Weekend or holiday FX dates | Not M1. The research notes record Frankfurter's previous-business-day behaviour for M2. |

## 6. Test strategy

- **Unit tests (CI, `make check`)**: money arithmetic and rounding (half-even ties, the
  exponents 0, 2 and 3, negatives, refusal of floats and bools), the float ban, the dedupe
  hash (stable, the id and content forms never collide, whitespace and case
  normalisation), every new constraint (the DB refuses the bad row), `clean()` validators,
  the upsert on `(account, dedupe_hash)`, the log format (JSON per line, severity mapping,
  trace parsing for both headers, `stack_trace` and `@type` on exceptions, route not raw
  path), `/ready` with the DB up and down, `grant_db_access` SQL (run against local Postgres
  with a throwaway role), `jobrun` (TCP wait, the quitquitquit call, exit-code
  passthrough, using a local socket server), `SecretStore` against a fake GAPIC client,
  the pipeline runner, the `sync`/`daily` commands, and the IAP middleware with an ES256
  key generated in the test (valid, expired, wrong audience, wrong issuer, unlisted
  email, header without JWT).
- **Infra**: `terraform fmt` and `terraform plan` on both environments in CI. Each infra
  chunk pastes the relevant plan summary in its PR.
- **Acceptance (staging, after every deploy)**: section 7. Acceptance tests that touch the
  DB use `django.setup()` with the deployed settings (no test database). They only read,
  or they write rows marked `trigger="acceptance"` and delete them afterwards.

## 7. Acceptance criteria (checked on staging)

Each line is checked by an acceptance test (**AT**) in `tests/acceptance/`, or by the
verifier agent (**V**) with its read-only credentials when the acceptance job's identity
can't see it. Every V line says why.

**Models (chunk 1)**
- AT: on the staging DB, migrations are fully applied, including the new constraints
  (`pg_constraint` contains the new names). (Checked once chunk 3 gives the acceptance job DB
  access. Until then the chunk's acceptance test is skipped with that reason.)
- V: CI passed on the merge commit, including `lint-imports` (it's a static property of the
  code, and staging can't add evidence).

**Logging (chunk 2)**
- AT: in the deployed image, the root handler's formatter is `JsonFormatter`, and a record
  formatted by it parses as JSON with `severity` and `serviceContext.version == APP_VERSION`.
- AT: the test sends `GET /health` with a known `traceparent` and logs an ERROR with an
  exception and a marker `acceptance-<APP_VERSION>`.
- V: `gcloud logging read` finds the `request` entry for that trace id with
  `trace = projects/<p>/traces/<id>`, and finds the marker entry with `stack_trace`. Error
  Reporting lists it. (The acceptance job has no `logging.viewer`, and granting it one just
  for a test isn't worth widening its role.)
- Not checked on staging in M1: "no merchant in INFO+ logs". No M1 code path carries a
  merchant, so a staging log search would find nothing whether or not the rule holds.
  M1 pins it in CI instead (only opt-in `fields` extras are emitted, and the request line
  logs the route, never the query). M2 adds the staging check once ingest handles
  synthetic sandbox merchants.

**Cloud SQL (chunk 3)**
- AT: `GET /ready` on `api` returns 200 `{"status":"ok","db":"ok"}`.
- AT: `GET <api>/admin/` is 404 (role-based routing lands here, Ruling R15).
- AT: from the acceptance job, `SELECT current_user` is the jobs IAM user (so it logged in
  without a password), `server_version_num` starts with 16, there are no unapplied
  migrations, and there are 19 institutions.
- AT: `has_table_privilege('<api role>', 'ledger_transaction', 'INSERT')` is true, and
  `has_schema_privilege('<api role>', 'public', 'CREATE')` is false.
- V: `gcloud sql instances describe spending-pg16` shows a private IP only, `ENCRYPTED_ONLY`,
  `cloudsql.iam_authentication=on`, backups and PITR enabled, and `POSTGRES_16`. (The
  acceptance job has no Cloud SQL Admin read role.)
- V: `gcloud run jobs executions list --job migrate` shows the last deploy's migrate
  execution succeeded, which means the sidecar exited.

**Secrets (chunk 4)**
- AT: `SecretManagerStore().write(<acceptance-probe>, random)` then `read()` round-trips. After
  three writes, at most two versions are `ENABLED`.
- AT: the probe secret's replica uses the KMS key `.../keyRings/spending/cryptoKeys/secrets`.
- V: `gcloud secrets list` shows the five provider containers with the same key and no
  versions, and `gcloud secrets describe` shows `versionDestroyTtl: 86400s` on each.

**Jobs (chunk 5)**
- AT: `call_command("sync", "--trigger", "acceptance")` and `daily` exit 0 and write ok
  `JobRun`s (deleted afterwards). An unknown `--stage` exits 2.
- AT: if any `JobRun` with `trigger="scheduler"` and `name="sync"` exists, the newest is
  under 7 hours old.
- V: `gcloud scheduler jobs describe sync` / `daily` show the schedules, `Europe/London`, and
  the `scheduler` service account. `gcloud run jobs executions list --job sync` shows a
  successful execution after the first scheduled tick. (Reading Scheduler config needs
  roles the acceptance job doesn't have.)

**Admin (chunk 6)**
- AT: `GET <admin>/admin/` without credentials (redirects not followed) is 302 to
  `accounts.google.com`, or 401/403, and the body never contains "Django administration".
- V: `gcloud run services describe admin` shows IAP enabled and no `allUsers` invoker.
- Human (#9): Eddie opens the admin URL, signs in with his Google account and sees the admin
  index as a superuser. This can't be automated without giving a robot identity admin
  access, which would weaken the security model.

## 8. Risks

Risks are numbered K1–K7 so they can't be confused with the Rulings (R1–R16) in section 9.

| # | Risk | Mitigation |
| --- | --- | --- |
| K1 | `terraform apply` of Cloud SQL and service networking takes 10–20 min, near the 30-minute deploy timeout | Chunk 3 adds the network and instance first, and wires services to them in the same apply. If the first apply times out, the next deploy resumes from state. Noted in the PR. |
| K2 | Native IAP on an org-less project needs a console-only OAuth step. **Likely**: Google's IAP-on-Cloud-Run page says a project without an organisation must enable IAP the first time in the console, because OAuth clients can't be created programmatically (research notes). | Chunk 6 tries Terraform first. If apply fails on OAuth or brand, it returns `blocked` with exact console steps. |
| K3 | Cloud Run might not stop the proxy sidecar when the job's main container exits | `jobrun` always calls `/quitquitquit`. V checks that migrate executions complete. |
| K4 | `roles/run.invoker` might not include `run.jobs.run` | Chunk 5 task 1 checks with `gcloud iam roles describe roles/run.invoker`, and falls back to `roles/run.developer` on the two jobs only. |
| K5 | `db-f1-micro` might not support PITR, or the price is above the spec's estimate | Chunk 3 checks the apply result and `gcloud sql instances describe`. If PITR is refused, keep daily backups, record a Ruling, and flag it in the PR. Moving to a paid tier would be a question for Eddie. |
| K6 | Staging doubles the Cloud SQL cost | Accepted: Eddie set up two projects and asked for Cloud SQL in #11. The spec's cost table now shows it. |
| K7 | The IAP JWT audience format for native Cloud Run differs from the documented one (`/projects/<number>/locations/<region>/services/<name>`, research notes) | Chunk 6 logs (at WARNING, without the token) the `aud` of any rejected JWT, so the verifier can see a mismatch. Eddie's manual login (#9) is the final check. |

## 9. Rulings made in this design

Format: decision - why - cost if wrong.

- **R1.** Use the Auth Proxy sidecar, not the Python Connector or raw IAM tokens - it's what the
  spec names, and it handles tokens and TLS - an extra container per workload. Switching
  later only touches `run.tf` and `DATABASE_URL`.
- **R2.** Native Cloud Run IAP on a separate `admin` service, not LB + NEG - documented, no LB
  cost, works on run.app - if IAP needs an org, fall back to the LB design (about a day
  of rework, plus about £15 a month).
- **R3.** New `ops` app owns `JobRun` and the job commands - the only place that can import
  every app without breaking the dependency direction - one more app. Easy to fold back.
- **R4.** `dedupe_hash` is the one upsert key, derived from the provider id when there is
  one - Django can't upsert on the partial index - if a provider reuses ids across
  accounts it's still per-account, so no extra risk.
- **R5.** The weekly `pg_dump` is built in M6, as the spec's milestone list already says - locking a GCS retention policy is
  irreversible (needs Eddie), and the restore drill is in M6 - until M6, recovery relies on
  Cloud SQL backups and 7-day PITR, and there's no real data before M2 anyway.
- **R6.** Staging gets its own `db-f1-micro` - acceptance tests need a real DB, and
  Eddie's #11 asks for it - about £8–12 a month extra (the spec's cost table). That puts
  the estimated total at £25–38 against the £40 budget, so the 90% alert (£36) may fire
  near the top of the range.
- **R7.** `django-secret-key` stays on Google-managed encryption, and only provider secrets
  use CMEK - adding CMEK to an existing secret isn't documented, and recreating it would
  rotate the Django key - low, because the key only signs sessions for the IAP-gated admin.
- **R8.** `write()` destroys enabled versions older than the previous one, and provider
  secrets delay destruction by one day - active versions cost money and old tokens are
  useless, but an immediate destroy can't be undone if a buggy refresh overwrites the good
  token twice - a day of pending versions. If Secret Manager bills those as active (the
  pricing page couldn't be read during research), a token rotated every sync adds about
  four billed versions, a few pence a month.
- **R9.** Add the `google-auth[cryptography]` and `google-cloud-secret-manager` runtime
  dependencies - official, maintained, and needed for ES256 JWTs and Secret Manager -
  small image growth.
- **R10.** `import-linter` (dev dependency) enforces the module boundaries - a reviewer
  can't reliably spot an upward import by eye - one dev dependency.
- **R11.** The acceptance job doesn't get Logging, Scheduler or Cloud SQL Admin read roles.
  The verifier checks those with its existing read-only identity - keeps `jobs-runtime`
  least-privileged - verification of those criteria happens outside the acceptance job.
- **R12.** `api-runtime` is shared by the `api` and `admin` services - both need the same
  DML, and a third IAM DB user adds grants for no isolation gain (same app, same tables) -
  if the admin needs to be split later, it's one SA and one grant.
- **R13.** A request log line records the route pattern, never the raw path or query -
  `?q=` would carry merchant search terms - slightly less detail when debugging.
- **R14.** Every M1 chunk depends on chunk 1, and chunks 4–6 depend on chunk 3 - the
  brief says the model fixes go first, and secrets, jobs and admin need the DB or its
  network - less parallelism, which doesn't matter with one agent PR at a time.
- **R15.** Role-based routing (`api` stops serving `/admin`) lands in chunk 3, not 6 - today
  the public `api` serves `/admin/`, and once Cloud SQL is wired it would be a working
  password login on a public URL - none.
- **R16.** `amount_gbp` NULL means "not converted yet". The FX stage (M2) fills it on every
  row, GBP included (`= amount`). Selectors that total `amount_gbp` also return the count of
  unconverted rows in their window, and the API shows a total as incomplete when that's
  above zero. They never `COALESCE` silently - a silently dropped row is a wrong total,
  which is worse than an incomplete one flagged as such.
