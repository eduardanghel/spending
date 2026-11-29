# Design: BankSync pushes data to us, and we still pull (#162)

Eddie asked on #162 whether BankSync data only arrives when we poll, whether BankSync can
push it, and, if both exist, to allow both: data that arrives on its own, plus a way to
fetch the latest by hand. Rate limits and the time of the last pull have to be part of it.
The research is in `docs/research/banksync-push.md`. This design is built as four chunks
plus one human task, listed in `docs/plans/banksync-push.md`.

## 1. Why

Today the `sync` job polls BankSync's REST API every 6 hours. BankSync's docs say a REST
read "never asks the bank for new data". Only a BankSync **feed** run asks the bank, and
for UK and European banks at most once every 6 hours per connection. Without a feed, a
bank's data refreshes when the provider decides to, about once a day. So polling more often
buys nothing.

A feed with a **webhook destination** does both jobs. On an hourly schedule it asks the bank
for fresh data as often as BankSync allows, and it POSTs whatever is new to our URL a few
minutes later. Scheduled feed runs don't use our API budget. It's included in BankSync
Professional, which we already pay for.

## 2. Goals, non-goals, anti-goals

**Goals**
- New BankSync transactions and balances reach the ledger, fully processed (FX, transfers,
  categories, alerts), within about 15 minutes of BankSync's feed run, without our poll.
- The 6-hourly pull keeps running and stays the source of truth for discovery, connection
  status, consent problems and the pending-row sweep. If pushes stop, nothing is lost: the
  next pull catches up.
- The app can still refresh by hand (`POST /sync`), and it can show when data last arrived
  by each route and when the next manual refresh is allowed.
- Rate limits are respected on every path (§4.6).

**Non-goals**
- Holdings, trades, orders and loans feeds. We don't use those data types today.
- Calling `POST /v1/feeds/{fid}/sync` from our code (Ruling 3).
- Creating or editing feeds from our code. Eddie sets them up in BankSync's app.

**Anti-goals** (failures even if it "works")
- A transaction counted twice because the push and the pull disagree on its id.
- A forged or replayed request writing rows.
- A slow or failing receiver making BankSync auto-disable the endpoint.
- Transaction contents in logs.

## 3. Approaches considered

1. **Doorbell.** The webhook only tells us "something changed", and we start a normal pull.
   It needs no new parsing or normalising, since the data path stays the same. But every push
   costs a full pull (about 41 requests, 2 minutes of our 20-a-minute budget), up to dozens
   of times a day. It also trusts that the REST read already shows what the feed just
   fetched, which BankSync describes only loosely ("once it lands").
2. **Ingest the pushed rows (chosen).** Store each verified delivery untouched, turn it into
   raw records, and run the pipeline on them with no network call at all. It needs a
   receiver, a parser for the push format and an upsert-only normalise path. It costs no
   API budget and doesn't depend on REST freshness.
3. **Replace polling with push.** Not taken. A feed doesn't learn about newly linked banks,
   says nothing about reauth before a run fails, and never tells us a pending row vanished.
   An auto-disabled endpoint would silently stop all data.

Approach 2 is the design, with the pull from approach 1 kept as the 6-hour reconciler.

## 4. Design

### 4.1 Setup in BankSync (human task)

Per environment, Eddie creates in BankSync's app:
- one **webhook endpoint** with URL `https://<api host>/callbacks/banksync`, and puts its
  `whsec_` secret in Secret Manager (`banksync-webhook-secret`; the exact `gcloud` command
  is in the human task);
- one **transactions feed** to that endpoint: every account of every linked bank, Hourly,
  pending handling **Sync all transactions** (the pull sees pending rows too, so both routes
  agree);
- one **balances feed** to that endpoint: the same accounts, Hourly.

Staging gets its own endpoint and feeds covering only the one low-traffic account the
staging key already sees (#1). When a bank is linked later, its accounts must be added to
both feeds. The app warns when they haven't been (§4.7).

### 4.2 The receiver: `POST /callbacks/banksync` on `api`

It goes under `/callbacks/`, which is already the one unauthenticated prefix
(architecture §8), and on the `api` role only. The view is thin. It calls
`connections/services/webhooks.py:receive(headers, body, now)`, which:

1. Refuses a body over 25 MB (Cloud Run's request limit is 32 MiB) with 413, an ERROR log
   (Django's `DATA_UPLOAD_MAX_MEMORY_SIZE`, 2.5 MB by default, is raised to match for this
   view only, so a large delivery isn't refused with a 400)
   and one `sync_issue` notification a day. BankSync doesn't retry a 413, so the pull is the
   recovery.
2. Verifies the Standard Webhooks signature with the secret named by
   `settings.BANKSYNC_WEBHOOK_SECRET_REF`. It accepts any of the space-separated `v1,`
   signatures, compares in constant time, and refuses a `webhook-timestamp` more than 5
   minutes from `now`. A missing header, a bad signature or a stale timestamp gets **400**
   with no body echo and a WARNING naming only the reason. If the secret itself can't be
   read (Secret Manager down), the answer is **503** with an ERROR log, so BankSync retries
   it. A 400 isn't retried by BankSync,
   which is right for a forgery. The builder picks a maintained verifier package or the
   stdlib `hmac` and records why (architecture §12). Verification is a pure function in
   `connections/domain/webhooks.py`.
3. Parses the JSON (`parse_float=Decimal`). Malformed JSON after a valid signature gets 400.
4. Writes one `WebhookDelivery` row, keyed by `webhook-id`. A duplicate gets **200** and
   changes nothing. That's how at-least-once delivery becomes exactly-once for us.
5. For `sync.completed`, asks for a push run (§4.4). A failure to start one doesn't fail the
   delivery: it's logged and the next delivery or the pull picks the rows up.
6. Returns **200**. A database error returns **503**, so BankSync retries it.

The receiver doesn't map rows to accounts or write ledger rows. Keeping it this small keeps
it fast (BankSync times out at 30 s) and means it almost never fails, so BankSync never
auto-disables the endpoint.

**`connections.WebhookDelivery`** (new model):
`delivery_id` (unique), `event_type`, `api_version`, `workspace_id`, `feed_id`, `job_id`, `job_trigger`,
`batch_sequence` (nullable), `payload` (JSONB, Decimals stored as strings as `RawRecord`
does), `received_at`, `status` (`pending`, `applied`, `ignored`, `unmatched`, `rejected`),
`applied_at`, `detail` (a short safe code, never row contents).
- `endpoint.test`, `job.trigger == "test"`, and data types we don't use (holdings, trades,
  orders, loans) are stored as `ignored`.
- An `apiVersion` other than the one the parser knows (`2026-06-01`) is stored as
  `rejected` with detail `api_version`, logged at ERROR, and queues one `sync_issue`
  notification a day. The pull carries on, so nothing is lost while someone updates the
  parser.

### 4.3 Turning deliveries into ledger rows: the `ingest` stage

The ingest stage gets a first step, `apply_deliveries`, which runs in every `sync` run (push
or pull) before any network read. It makes no network calls. Under the `sync` job lock it
reads `pending` and `unmatched` deliveries in `received_at` order:

- **`transactions.delta`.** Rows are grouped by (`bankId`, `accountId`). `bankId` is the
  BankSync `Connection.external_id` (as discovery stores it from `/v1/banks`) and
  `accountId` is that connection's `Account.external_id` (as stored from
  `/v1/banks/{bid}/accounts`). Each group whose account exists, on an active BankSync
  connection, becomes one
  `RawRecord(kind="transactions_delta")` holding those rows and the envelope's
  `delivery_id` and `createdAt`. A group whose account we don't know yet (a bank linked
  since the last pull) leaves the delivery `unmatched`. The next pull's discovery creates
  the account, and the next `apply_deliveries` applies it. Re-applying a delivery whose other
  groups were already applied is harmless: `RawRecord`'s unique hash makes the same group a
  no-op. A delivery still unmatched after
  7 days becomes `ignored` with detail `unknown_account`, since the pull will have read those
  rows by then.
- **`balances.snapshot`.** BankSync sends a snapshot in one or more batches and marks it
  complete with `sync.completed`. Its rows are applied only once that job's
  `sync.completed` (same `feed.id` and `job.id`) is stored with `status: completed`. Each
  account's row becomes one `RawRecord(kind="balances")` whose payload is marked
  `"source": "push"`. The `balances` stage parses it with `parse_pushed_balance` and writes
  the snapshot through the same `ledger/services/snapshots.py` path as a pulled balance.
  The record's `fetched_at` is the row's `date` (BankSync's snapshot time). A balance
  record's freshness is that time for a push, and for a pull its `fetched_at` minus the
  response's `Age` (a cached read is older than when we fetched it). A record writes a
  snapshot only if it is fresher than the newest balance record already applied for that
  account and day. So a late retry of an old
  batch never overwrites a fresher balance. A `sync.failed` job's
  balance rows are `ignored`.
- **`sync.completed` and `sync.failed`** are marked `applied` once read. A `sync.failed`
  logs WARNING with its `errorCategory` and nothing else. Connection status stays the
  pull's job, because the pull reads `connectionStatus` and the 409 reauth signals.

The `StageContext` window for the rest of the run is the earliest booked date among the
applied rows minus 5 days (the transfer window), up to today. A delta can carry an old row
that the bank edited, which widens the window. That's safe because every stage is idempotent
over any window (architecture §5), as a `sync --stage transfers --since` re-run already is.

**Parsing** lives in `connections/domain/banksync.py`, next to `parse_window`:
`parse_delta(record) -> ParsedDelta` and `parse_pushed_balance(row)`. They share
`_parse_row`, so a pushed row and a pulled row become the same `NormalisedTransaction`:
direction from `debitAmount` and `creditAmount`, the `abs(amount)` check, ISO 4217 through
`spending.money`, the same flow hints. Fixtures in `tests/fixtures/banksync/` are synthetic
deliveries.

### 4.4 Normalise: upsert only, never sweep

`normalise` handles `transactions_delta` records with the same `_apply` path as windows,
with one difference: a delta is not a full read of a date range, so it **never sweeps**
pending rows that are absent from it. It upserts by `(account, external_id)`, and a posted
row whose `pendingTransactionId` names a pending row replaces it, as in a window. Pending
rows that vanish without a successor are still removed by the next pull's window sweep.

`Transaction` gains `ingest_source` (`pull`, `push`, `file`, `confirmed`; nullable first, filled by a
data migration, then tightened in a later PR, per architecture §11). A row first created
from a push is `push`. When a pull window later contains it, it becomes `pull`, meaning
"confirmed by a full read". A push never downgrades a row: an upsert from a push leaves a
`pull` or `confirmed` row's source alone. A posted row that replaces a pending row takes the
source of the record that brought the posted row, whatever created the pending one.
`Transaction` also gains `pushed_at` (nullable), the `createdAt` of the delivery that first
created the row by push. The guard below reads it, and only looks at posted rows.

### 4.5 The duplicate guard

The one thing that would make every number wrong is a pushed row and its pulled twin having
different ids. BankSync says both are the provider's stable id, but never says they are
equal (research §5). Two defences:

1. **Before anything is applied** (chunk 2 acceptance test, on staging): for the staging
   account, every transaction id in a real `transactions.delta` delivery must appear as a
   row id in a REST read of the same window. The test includes a row that went from pending
   to posted, because BankSync sends the posted row "again as a separate posted row" and
   REST might keep the pending row's id. `apply_deliveries` does nothing while
   `BANKSYNC_PUSH_ENABLED` is false: the receiver keeps storing, and nothing reaches the
   ledger. The flag goes on in an environment only after this test has passed on staging,
   and the PR that turns it on cites the passing run.
2. **Standing guard** in `normalise`: when a pull window covers a date range, any **posted**
   row in that range on that account that is still `ingest_source=push`, isn't in the
   window, and has a `pushed_at` more than 24 hours old is flagged `push_unconfirmed=True`, a
   new boolean on `Transaction` that only `normalise` writes. It's separate from
   `needs_review` and `review_reason`, which the transfer stages own (decision #53, and
   `ledger/services/flow.py` rewrites them), just as `category_review` is. The 24 hours spans four pulls, so a
   REST read that lags the feed by a few hours doesn't flag a good row. The count goes in the
   stage result, and a non-zero count queues one `sync_issue` notification.
   - A later pull window that does contain the row sets it to `pull` and clears the flag.
   - **Totals leave flagged rows out.** Today a `needs_review` row still counts in spend.
     `TotalRow` gains `push_unconfirmed`, and `ledger/domain/totals.py` gains an
     `unconfirmed_excluded` count, handled like `pending_excluded`: a flagged row adds to the
     count and to no total. A pushed row the bank's full read can't see is unconfirmed, just as a
     pending row is. This is a money rule, so it gets adversarial tests in chunk 2.
   - The review inbox lists flagged rows. Eddie either keeps one, which sets
     `ingest_source="confirmed"` and clears the flag so the guard never flags it again, or
     deletes it.
   - So an id mismatch shows up as review items, out of spend, about 24 hours after the push.
     Before then the duplicate counts. That's why the staging id check comes first.
   - Pending rows are left out, because the sweep already handles them.

### 4.6 Running the pipeline on a push, and every rate limit

The receiver starts a **push run** when it stores a `sync.completed` whose `rowsDelivered`
is above 0. A push run is a new Cloud Run job, `sync-push`, built from the same image and
running `python -m spending.jobrun sync --push-only`. `--push-only` runs every `SYNC_STAGES`
stage, but ingest only runs `apply_deliveries` and reads nothing from BankSync. It records
itself as `JobRun(name="sync_push")`, a new `JobRun.Name`, so the M4 §4.12 checks on `sync`
`JobRun`s (one an hour, 8 a day) don't count it. `ops.services.run_job` today uses one name
for both the lock and the `JobRun`, so it gains a separate lock name: a push run records
`sync_push` but takes the `sync` lock. A separate job
definition with fixed args means `api-runtime` needs only `roles/run.invoker` on that one job,
not permission to run with overrides. It takes the same `sync` job lock, so a push run and a
pull never overlap.

Limits on each path:

| Path | Limit | Where it's enforced |
| --- | --- | --- |
| Push runs (`sync-push`) | One at a time, and 72 starts a day (two feeds, hourly, with room for retries) | The receiver, with a `SyncRequest(source="webhook")` row under the same advisory lock `POST /sync` uses. It refuses a start while a push run is in flight: a webhook `SyncRequest` from the last 30 minutes that the job hasn't marked `finished`. A refused start isn't an error, because the run in flight picks the deliveries up (next row) |
| Deliveries that arrive mid-run | When its stages are done, a push run first marks its `SyncRequest` `finished`, then checks for `pending` deliveries. If there are any, it runs the stages again, up to 3 rounds | `sync --push-only` |
| Manual refresh (`POST /sync`) | Unchanged from M4 §4.12: one an hour, 4 on demand a day, 8 `sync` runs a day. Push runs count toward none of these: their `SyncRequest`s are `source="webhook"` and their `JobRun`s are `sync_push` | `SyncRequest(source="app")`, `JobRun(name="sync")` |
| Scheduled pull | Every 6 hours, unchanged | Cloud Scheduler |
| BankSync REST | 20 a minute on Professional | `BankSyncClient` spacing and `Retry-After` (unchanged). Push runs send it nothing |
| BankSync deliveries to us | None needed: we answer fast. On 503 BankSync backs off | §4.2 |

The order matters. The receiver stores the delivery before it asks for a run, and the run
marks itself finished before its last check. So either the receiver sees the run finished
and starts a new one, or the run's last check sees the delivery. When BankSync's two feeds
finish a minute apart, the second delivery lands in the first run's next round.
`SyncRequest.status` gains `finished`, and a webhook request that is still `started` after
30 minutes (a crashed run) no longer blocks.

A delivery that is left `pending` by a lock clash, the daily cap or a crash is applied by the
next push run or, at worst, the next 6-hourly pull. The pull also runs `apply_deliveries`
first.

### 4.7 Freshness, "fetch latest" and health

- **Times on each connection.** `Connection` gains `last_pulled_at` (the end of the last
  successful pull ingest for it) and `last_pushed_at` (the `createdAt` of the newest
  delivery applied to it). `last_synced_at` keeps its meaning.
- **`GET /connections`** adds `last_pulled_at`, `last_pushed_at`, `data_as_of` (the later of
  the two), and per account `in_push_feed` (true when the account appeared in the newest
  completed balances snapshot). It also returns a top-level `sync` object:
  `{last_pull_at, last_push_at, next_scheduled_pull_at, manual_available_at}`.
  `manual_available_at` is when `POST /sync` would next accept a call. It's null when it
  would accept one now.
- **`POST /sync`** (M4 #143) stays the app's "fetch latest". It re-reads everything BankSync
  holds and applies any pending deliveries. A 429 carries a `Retry-After` header and a
  `manual_available_at` field, so the app can say "next refresh at 14:05" instead of failing.
  The app should explain that BankSync itself fetches from each bank at most every 6 hours,
  so a manual refresh shows what BankSync has, not a live bank read.
- **Push health (`daily` task).** BankSync sends `sync.completed` after every hourly run,
  even an empty one, so silence is meaningful. With no delivery for 26 hours while
  `BANKSYNC_PUSH_ENABLED` is true, the daily task queues one `sync_issue` notification:
  "BankSync has stopped pushing; check the webhook endpoint in BankSync (it may be
  auto-disabled)". An active BankSync account missing from the newest completed balances
  snapshot for 2 days queues one notification naming the account, so Eddie can add it to the
  feeds.

`BANKSYNC_PUSH_ENABLED` (a setting from a Terraform variable, default false) gates
`apply_deliveries`, push runs and these health checks. The receiver always verifies and
stores, so the order of setup steps doesn't matter, and deliveries stored while the flag is
off are applied once it's on (the 7-day give-up still applies).

BankSync documents `sync.completed` as the end of every run, which should include runs that
found nothing. Chunk 4 checks on staging that an empty run sends one. If it doesn't, the
26-hour check counts only data deliveries and the threshold becomes 48 hours.

### 4.8 Security

- The route is unauthenticated by design ("verify the signature instead"), like every
  `/callbacks/*` route. It accepts only what passes a signature made with a secret only
  BankSync and our Secret Manager hold, inside a 5-minute window, and duplicates do nothing.
- A forged request at best causes a 400. A replay inside 5 minutes is a duplicate id. A
  valid delivery can only write rows into accounts we already hold, through the same parser
  and checks as the pull.
- `api-runtime` gets `secretAccessor` on `banksync-webhook-secret` only, and `run.invoker` on
  the `sync-push` job only. It still has no BankSync API key.
- On staging only, `jobs-runtime` may also read the webhook secret, so the acceptance job can
  sign synthetic deliveries. That lets anything running as `jobs-runtime` on staging forge
  a delivery, which is acceptable for staging data. Prod never gets the binding.
- Nothing about the connector's GET-only rule changes. The receiver is not a connector and
  sends nothing to BankSync.
- Logs carry the delivery id, event type, counts and reasons, never row contents or bodies.

## 5. Interfaces

```python
# connections/domain/webhooks.py   verify(secret, headers, body, now) -> None | raises BadSignature
#                                  Envelope (frozen): delivery_id, type, api_version, created_at,
#                                  feed_id, job_id, job_trigger, batch_sequence, rows
# connections/domain/banksync.py   parse_delta(payload) -> ParsedDelta; parse_pushed_balance(row)
# connections/services/webhooks.py receive(headers, body, now) -> Receipt(status_code, delivery_id)
# connections/services/ingest.py   apply_deliveries(now) -> Counter  (no network)
# connections/models.py            WebhookDelivery; RawRecord.Kind.TRANSACTIONS_DELTA
# ledger/models.py                 Transaction.ingest_source, pushed_at, push_unconfirmed
# ledger/domain/totals.py          TotalRow.push_unconfirmed; Totals.unconfirmed_excluded
# ops/models.py                    JobRun.Name.SYNC_PUSH
# ops: sync --push-only; SyncRequest.source (app | webhook); request_push_run(now)
```

## 6. Edge cases

- A delivery's batches arrive out of order, or a retry arrives after `sync.completed`:
  transactions are upserts, so order doesn't matter. A balance batch for a job already
  applied applies on its own the next time, and a later snapshot always wins by `date`.
- The same row arrives by push and pull in one run: one upsert key, one row.
- A row is edited at the bank (amount or description changes): it arrives again in a delta
  and is upserted, as a pull would.
- A delivery for a revoked connection: `ignored` with detail `connection_inactive`.
- The secret is rotated: BankSync signs with both for 24 hours. Eddie adds the new version in
  Secret Manager. The receiver reads the latest version, cached for at most 5 minutes, so the
  overlap covers the change.
- `workspaceId` is stored on each delivery for audit and not checked. Each environment's
  endpoint has its own secret, so a valid signature already proves it's our workspace.
- The endpoint is auto-disabled: pulls go on, and the 26-hour check tells Eddie.

## 7. Test strategy

- Pure tests for `verify`: a known-good vector from the Standard Webhooks spec, two
  signatures where only the second matches, a wrong secret, a tampered body, a timestamp 5
  minutes and 1 second old or in the future, missing headers, a `v2,` scheme.
- Pure tests for `parse_delta` sharing the adversarial row tests of `parse_window` (signs,
  currencies, malformed numbers), plus envelope tests (unknown version, a test event).
- DB tests: duplicate delivery ids, an unmatched account that later matches, balance
  snapshots waiting for `sync.completed`, normalise never sweeping on a delta, the
  `push_unconfirmed` guard (the 24-hour grace, surviving a flow-kind run, ignoring pending rows, clearing when a later
  window confirms, never flagging `confirmed` rows), a late balance batch not overwriting a
  newer one, push-run limits under concurrency, the finish-then-check order, and the
  3-round loop.
- Adversarial money tests: the same transaction by push then pull, and pull then push, sums
  once. A pushed row with a different id from its pulled twin is flagged after 24 hours and
  then left out of every total (`unconfirmed_excluded`). A confirmed row counts again.

## 8. Acceptance criteria (for the build chunks)

Each chunk carries its own in `docs/plans/banksync-push.md`. In short:
- An unsigned, wrongly signed or stale request to `/callbacks/banksync` on staging gets 400
  and stores nothing. A correctly signed `endpoint.test` gets 200, and resending it stores
  one row.
- On staging, a real delivery's transaction ids all appear in the REST read of the same
  window.
- After a signed synthetic `transactions.delta` and `sync.completed` for a synthetic account
  on staging, the transactions appear with `amount_reporting` filled within 15 minutes, and
  no BankSync REST request was made by that run.
- `GET /connections` shows `last_pulled_at`, `last_pushed_at` and `sync.manual_available_at`,
  and a refused `POST /sync` carries `Retry-After`.

## 9. Rulings

1. Ingest pushed rows rather than treating the webhook as a doorbell for a pull. A doorbell
   would spend a full pull's API budget per push and rely on REST reads being as fresh as
   the feed. If wrong, we can fall back to the doorbell by having the push run read REST
   instead, and the receiver doesn't change.
2. Keep the 6-hourly pull. Only the pull discovers banks, sees reauth, and sweeps vanished
   pending rows. It costs about 41 requests every 6 hours, as today. If wrong, it's wasted
   requests, nothing more.
3. We don't call `POST /v1/feeds/{fid}/sync`. With an hourly feed, BankSync already asks
   every connection to fetch as soon as its 6-hour limit allows, so a trigger from us would
   rarely get fresher data. Calling it would be the first non-GET request to BankSync, which
   `CLAUDE.md` rules out ("never request write scopes"). If Eddie wants it anyway, it needs
   his approval (approval category 3) and would be one more allowlisted path in the client.
4. The receiver sits under `/callbacks/` so the "only unauthenticated routes" rule stays one
   prefix. Each callback still proves its sender: by `state` and nonce for OAuth, by
   signature here. If wrong, it's a URL rename and a change in BankSync's app.
5. Push runs are their own Cloud Run job, `sync-push`, with fixed args. Running the `sync`
   job with overrides would need a broader IAM role for `api-runtime`. If wrong, it's one more
   job definition to maintain.
6. A push run doesn't count against the app's manual-refresh allowance. Eddie didn't ask for
   pushes to cost him refreshes, and push runs make no BankSync requests. If wrong, the cost is at most 72 short
   extra job executions a day, a few pence a month on Cloud Run.
7. Pushed rows that the next pull doesn't confirm go to review, not to spend. A guard that
   deletes or merges them would be fuzzy-merging booked rows, which M2 ruled out. If wrong,
   Eddie clears a few review items by hand.
8. The feeds are created by Eddie in BankSync's app, not by us over the API. Creating them
   needs `feeds:write`, a write scope. If wrong, it's a one-off manual step per environment.
9. This design is built through the follow-up lane, after #143 (`POST /sync` and
   `SyncRequest`) lands, not as part of a milestone. It's Eddie's own request, and M4's plan
   is already applied. If wrong, the chunks wait a bit longer.

## 10. Follow-ups this design leaves

- Holdings feeds for Trading 212 and Schwab, if the M3-H1 check finds the balance is cash
  only (spec risks).
- Tightening `Transaction.ingest_source` to non-null once the data migration has run on prod.
