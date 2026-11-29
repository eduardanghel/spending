# Plan: BankSync push alongside the pull (#162)

Design: `docs/specs/banksync-push.md`. Research: `docs/research/banksync-push.md`.

Four build chunks and one human task. They go through the follow-up lane (design Ruling
9), so each is listed under Follow-ups in the summary of #162's PR for triage to turn into an
issue. Chunk 3 needs M4's `POST /sync` and `SyncRequest` (#143) merged first. Chunk 4 needs
`GET /connections` (#35) and #143. Each chunk is one PR, tests first (CLAUDE.md), with a
fresh implementer per task.

## Chunk 1: Receive and store signed BankSync deliveries

Design §4.2 and §4.8.

- [ ] `connections/domain/webhooks.py`: `verify` and `Envelope`, with the pure tests in
  design §7. Record a Ruling for the verifier choice (package or stdlib `hmac`).
- [ ] `WebhookDelivery` model and migration (the spec's data model table already lists it).
- [ ] `connections/services/webhooks.py:receive` and the `/callbacks/banksync` route on the
  `api` role only: the size cap, verify, parse, store or ignore, and 200, 400, 413 or 503.
- [ ] Terraform: the `banksync-webhook-secret` container, `BANKSYNC_WEBHOOK_SECRET_REF` in
  the shared env, and `secretAccessor` for `api-runtime` on that secret only. For the
  acceptance job to sign test events, `jobs-runtime` may read the same secret on staging
  only (a variable, not a fork). Return `blocked` with the exact
  `gcloud secrets versions add` command if the staging value isn't there yet.
- [ ] Acceptance tests (`tests/acceptance/`): no signature gets 400, a wrong signature gets
  400, a stale timestamp gets 400, and nothing is stored for any of them. A signed
  `endpoint.test` gets 200 and is stored as `ignored`. The same delivery id sent twice
  stores one row.

Acceptance criteria: the five acceptance checks above pass on staging. No log line at INFO
or above carries a request body.

## Chunk 2: Turn pushed rows into transactions and balances

Design §4.3, §4.4 and §4.5. Depends on chunk 1.

- [ ] `parse_delta` and `parse_pushed_balance` in `connections/domain/banksync.py`, sharing
  `_parse_row`. Synthetic delivery fixtures in `tests/fixtures/banksync/`.
- [ ] `RawRecord.Kind.TRANSACTIONS_DELTA`. `Transaction.ingest_source` (nullable, with a data
  migration that sets `pull` or `file` from each row's raw record; expand only), `pushed_at`
  and `push_unconfirmed`.
- [ ] `BANKSYNC_PUSH_ENABLED` (Terraform variable, default false) gating `apply_deliveries`.
- [ ] `apply_deliveries` as the first step of the ingest stage, with unmatched accounts,
  balance snapshots held until their `sync.completed`, and the 7-day give-up.
- [ ] Normalise for deltas: upsert and pending replacement, never a sweep. The
  `push_unconfirmed` guard on pull windows (24-hour grace, clearing on confirmation), with
  its notification. Balance records apply only when newer than the last applied one.
- [ ] Totals: `unconfirmed_excluded` in `ledger/domain/totals.py`, and the review inbox's
  keep (`ingest_source="confirmed"`) or delete for `push_unconfirmed` rows.
- [ ] `sync --push-only` (every stage, ingest without network), recorded as
  `JobRun(name="sync_push")` while taking the `sync` lock (`run_job` gains a separate lock
  name, with a test that a push run waits for or skips a pull holding it), and the 3-round
  loop.
- [ ] Adversarial tests: push then pull, and pull then push, sum once. A different id is
  flagged and excluded from spend.
- [ ] Acceptance tests: (a) the id check from design §4.5.1, including a pending-to-posted
  row, which is skipped with a stated reason until the staging feed has delivered; (b) a signed synthetic
  `transactions.delta` plus `sync.completed` for a synthetic account, then
  `apply_deliveries` and the push stages run in the test process with the flag forced on for
  that synthetic delivery only (real staging deliveries stay untouched until (a) passes), give the transactions with `amount_reporting`
  filled, and the run makes no BankSync request (asserted with a client that refuses every
  call).

Acceptance criteria: both acceptance tests pass on staging, or (a) is skipped with its
reason until the human task is done. `make check` covers the adversarial tests.

## Chunk 3: Start a push run when BankSync finishes a feed run

Design §4.6. Depends on chunk 2 and #143.

- [ ] `SyncRequest.source` (`app`, `webhook`; default `app`), expand only. `POST /sync`'s
  limits count only `app` requests and `sync` `JobRun`s, never `sync_push` ones.
- [ ] The `sync-push` Cloud Run job (same image, fixed args) and `roles/run.invoker` for
  `api-runtime` on that job only.
- [ ] `request_push_run(now)`: one push run at a time and 72 starts a day, under the same
  advisory lock. `SyncRequest.status` gains `finished`, and the run marks itself finished
  before its last check for pending deliveries. Called by `receive` on a `sync.completed` whose `rowsDelivered` is above 0. A refused
  or failed start leaves deliveries pending and never fails the delivery.
- [ ] Acceptance test: a signed synthetic `sync.completed` with rows starts one `sync-push`
  execution, and a second one sent while it runs starts none, but its rows are applied by the
  first run's next round.

Acceptance criteria: the acceptance test passes on staging, and a manual `POST /sync` is
still accepted after push runs (they don't use its allowance).

## Chunk 4: Show data freshness and warn when pushes stop

Design §4.7. Depends on chunk 2, #35 and #143.

- [ ] `Connection.last_pulled_at` and `last_pushed_at`, set by ingest and `apply_deliveries`.
- [ ] `GET /connections`: the new fields, `in_push_feed` per account, and the top-level
  `sync` object. The `openapi.yaml` diff is committed.
- [ ] `POST /sync` 429: the `Retry-After` header and `manual_available_at`.
- [ ] The two `daily` checks, on only when `BANKSYNC_PUSH_ENABLED` is true: no delivery in 26
  hours (first check on staging that an empty feed run sends `sync.completed`; design §4.7),
  and an account missing from the balances feed for 2 days.
- [ ] Acceptance tests: `GET /connections` returns the fields with the right types, and a
  refused `POST /sync` carries `Retry-After` and `manual_available_at`.

Acceptance criteria: the acceptance tests pass on staging.

## Human task: Point BankSync's feeds at the app

For Eddie, once chunk 1 is on staging (staging) and released (prod). Design §4.1.

1. In BankSync's app, Integrations → Add Connection → Webhooks. URL: the environment's `api`
   URL plus `/callbacks/banksync`. Copy the `whsec_` secret.
2. `printf '%s' 'whsec_...' | gcloud secrets versions add banksync-webhook-secret --data-file=- --project <project>`
3. Create a transactions feed to that endpoint (all accounts; staging: only the staging
   account), Hourly, pending handling "Sync all transactions". Create a balances feed with
   the same accounts, Hourly.
4. Click "Send test event" and check it shows 200.
5. Turning pushes on: only after the chunk 2 id check (a) has passed on staging. An agent PR
   sets `banksync_push_enabled = true` in the staging tfvars and cites the passing run. For
   prod, Eddie sets it in the prod tfvars with his release. Until then, deliveries are
   stored and nothing is applied.
