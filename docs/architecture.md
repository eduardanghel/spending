# Architecture

This document is binding. Every PR is reviewed against it. To change it, add a decision
record to `docs/decisions.md` in the same PR that edits this file.

`docs/spec.md` says *what* the system does. This file says *where code goes* and *which
rules it follows*, so that six milestones of unattended agents build one coherent codebase
instead of six.

## 1. Shape of the system

One Django codebase, one container image, four ways to run it:

| Workload | Cloud Run kind | `SERVICE_ROLE` | Serves / does |
| --- | --- | --- | --- |
| `api` | service, public | `api` | `/health`, `/ready`, `/api/v1/*`, `/callbacks/*`. Never `/admin`. |
| `admin` | service, IAP-protected | `admin` | `/admin/*`, `/static/*`, `/health`, `/ready`. Nothing else. |
| `sync`, `sync-scheduled`, `sync-push`, `daily`, `migrate` | jobs | `job` | Management commands. No HTTP. `sync-push` is `sync --push-only` (section 5a). `sync-scheduled` is `sync --trigger scheduler`, the copy Cloud Scheduler starts, so only scheduled runs carry that label. |
| `acceptance` | job, staging only | `job` | `pytest tests/acceptance` against the deployed services. |

`spending/urls.py` builds its URL list from `settings.SERVICE_ROLE`. A route that isn't in
the list for a role returns Django's 404, so the public `api` service can't serve the
admin even if someone finds a way to reach it. When `SERVICE_ROLE` is unset it defaults
to `api`, the least privileged web role. The one exception is `ENVIRONMENT` `local` or
`ci`, where it defaults to `admin` so a developer can open the admin. Any other value
stops the process at start-up.

All workloads share one Cloud SQL Postgres 16 instance on a private IP. Services and jobs
reach it through the Cloud SQL Auth Proxy sidecar with IAM database authentication, so no
database password exists anywhere.

## 2. Module boundaries

```
spending/      project glue: settings, urls, money, logging, health, IAP auth. No domain logic.
connections/   providers, links, accounts, balances, raw payloads, connectors, secrets
ledger/        transactions, categories, rules, FX, transfers, refunds, trips, the pipeline
insights/      budgets, subscriptions, valuations, debt terms, net worth, summaries
notify/        devices and push delivery
identity/      API sign-in (Sign in with Apple), access and refresh tokens
ops/           job runs, the `sync` and `daily` commands, and the ordered stage lists
```

**Dependency direction is one way:** `spending` ← `connections` ← `ledger` ← `insights` ←
`ops`. `notify` may be imported by `ledger`, `insights` and `ops`, and imports no other
app. `identity` imports only `spending`, and nothing reaches it except `spending/urls.py`,
`spending/settings.py` (which names its DRF authentication class) and `spending/api_urls.py`
(which mounts `identity.api.urls` through a string `include`, so import-linter can't see it). Nothing imports "upwards" (`connections` never imports `ledger`). Model FKs follow the
same direction. `ops` sits at the top because the pipeline mixes stages from `ledger` and
`insights`, so only an app above both can list them in order. This is enforced by
`import-linter` contracts in `pyproject.toml`, run by `make check`.

`spending/` may be imported by every app. It must not import any app, except
`spending/urls.py` and `spending/settings.py`, which wire them together.

## 3. Inside an app

Each app uses the same layout. Create a file only when something goes in it.

| File / package | Holds | May import |
| --- | --- | --- |
| `models.py` | Schema and database-level invariants (constraints, `clean()` for single-row rules). No business workflows. | Django, `spending.money`, `spending.constraints`, its own app's `domain/` (for enums and constants the schema shares) |
| `domain/` | **Pure** domain logic: plain functions and frozen dataclasses. Transfer matching, FX conversion, rule evaluation, trip detection and so on live here. | stdlib, `spending.money`, `spending.errors`, `connections.connectors.base` (the connector contract's dataclasses and `ConnectorError`), other `domain/` packages lower in the dependency order, and pure reference-data packages (section 4a). **Never** Django, the ORM, settings or network clients. |
| `services.py` (or `services/`) | Use cases. Load rows, call `domain/`, write rows, inside `transaction.atomic()`. The only place that writes models outside migrations, the admin, and the IAP middleware's get-or-create of an admin `User` (section 9). | models, `domain/`, adapters, its own app's `selectors.py` (reads it then writes from) |
| `selectors.py` | Read queries returned as dataclasses or querysets for the API and admin. Totals are computed here or in `domain/`, never in serializers or views. | models, `domain/` |
| `api/` | DRF views, serializers and URL patterns for `/api/v1`. Thin: validate input, call a service or selector, serialise the result. | services, selectors |
| `admin.py` | Django admin registrations. | models, services |
| `management/commands/` | Thin wrappers that parse arguments and call a service. | services |
| `forms.py` | Django forms for admin pages, such as the statement upload: fields, input validation and the choices offered. Saving calls a service. | Django forms and settings, models (for choices and querysets), `domain/` (for its error types), services |
| `connectors/` (`connections` only) | One module per connector, each serving any number of institutions. An aggregator or provider API connector maps responses to raw payloads (contract: `connectors/base.py`). A file importer in `connectors/files/` parses an uploaded file into a `Statement` (contract: `connectors/files/base.py`). | `connections.domain`, `connections.models`, `connections.secrets`, `spending.money`, `spending.errors`, `django.utils.timezone`, HTTP clients, file-parsing libraries. `connectors/base.py` itself imports only the stdlib and `spending.errors`, because `domain/` imports it; import-linter enforces this. |

Why this split: the numbers in the app (spend totals, transfer matches, currency conversions)
are decided by pure functions that can be tested exhaustively and adversarially without a
database. The ORM layer is then just plumbing, tested with a smaller number of DB tests.

## 4. Money

Money is always an `int` of minor units plus an ISO 4217 code. Never `float`.

- **In the database:** a `BigIntegerField` of minor units (signed, negative means money
  out) next to a `CharField(max_length=3)` currency with the `currency_check()` constraint
  from `spending/constraints.py`. A converted amount is `amount_reporting`, in minor units
  of the row's own `reporting_currency` (section 4a). The two are set together, and
  `reporting_amount_checks()` enforces it. The columns are still called `amount_gbp`
  (`db_column`) until a contract migration renames them.
- **`spending/money.py` is pure.** It imports the standard library and the `iso4217`
  package and nothing else, because every `domain/` package imports it and domain code
  never imports Django (section 3). Helpers that build Django objects, such as
  `currency_check()`, live in `spending/constraints.py`.
- **In Python:** `spending.money.Money`, a frozen dataclass `Money(minor: int, currency: str)`.
  Its constructor rejects non-`int` amounts (including `bool` and `float`) and codes that
  aren't ISO 4217 currencies with a minor unit. `==` between two currencies is just False,
  and ordering (`<`, `>`) isn't defined. Adding or subtracting two `Money` values with
  different currencies raises `CurrencyMismatch`.
- **Minor-unit exponents** come from `spending.money.minor_exponent(currency)`, which reads
  the ISO 4217 list shipped by the `iso4217` package: 0 for JPY, 3 for KWD, 4 for CLF, 2 for
  GBP. There is no table of our own, and a code that isn't in the list is refused, never
  guessed. A `Transaction.amount` in JPY is whole yen.
- **FX rates** are `Decimal`, stored as `DecimalField(20, 10)`. `FxRate(date, currency,
  quote_currency, rate)` means "one *major* unit of `currency` buys `rate` of
  `quote_currency`". The FX stage fetches rates quoted in the reporting currency.
- **Conversion** happens in exactly one function: `spending.money.convert(money, rate, to)
  -> Money`. It computes `minor × rate × 10^(exponent(to) − exponent(from))` in a `Decimal`
  context wide enough to be exact, and rounds once, with `ROUND_HALF_EVEN`, to whole minor
  units of `to`. Nothing else multiplies money by a rate. Totals add up already-rounded
  `amount_reporting` values, so a total always equals the sum of its rows.
- **A card's own amount wins.** When a provider reports the purchase in its own currency
  (`Transaction.original_amount` + `original_currency`) and that currency is the
  reporting currency, the FX stage takes `original_amount` as `amount_reporting`, with
  `fx_source="card"`. That isn't a conversion, so nothing multiplies; the implied rate is
  stored for display only.
- `amount_reporting` NULL means "not converted yet". The FX stage fills it on every row,
  including rows already in the reporting currency (where it equals `amount`). A row whose
  `reporting_currency` isn't the current setting counts as not converted, so changing the
  setting makes the FX stage convert everything again. A selector that totals
  `amount_reporting` also returns how many rows in its window are still unconverted. It
  never treats NULL as zero, and it never falls back to `amount`.
- `float` is banned in `spending/money.py`, every `domain/` package and every money column. A
  unit test scans those modules' AST for `float` and float literals.

## 4a. Reference data and Eddie's context are never hardcoded

Eddie may move country, travel, or open an account in a currency the app has never seen
(#101). The spec describes his situation today, not limits on the code.

- **Facts about the world come from maintained packages**, never from tables, lists or
  regexes of our own: currencies and their minor units (`iso4217`), countries and their
  codes and names (`pycountry`), time zones (`zoneinfo` with `tzdata`). Before writing
  logic that normalises or recognises real-world data, look for a package that does it, and
  record the choice as a Ruling. These packages are pure data, so `domain/` may import them.
- **Eddie's context is configuration.** The reporting currency (`REPORTING_CURRENCY`) and
  his time zone (`TIME_ZONE`) are settings, fed from the Terraform variables
  `reporting_currency` and `time_zone`, with today's values (GBP, `Europe/London`) as
  defaults. Code reads `settings.REPORTING_CURRENCY`; it never writes `"GBP"` or
  `"Europe/London"`. Where he lives over time (for trips) is data with dates, not a
  constant. Any new fact like this (a home country, a large-transaction threshold) is a
  setting or a row, never a literal.
- **Trust structured provider data.** A provider's own fields (a merchant name, a location,
  a category) are used as sent, normalised by a package where needed. When a field is
  missing, the value is left blank and shown as nothing. Code doesn't guess it from lists of
  cities, merchants, brands or descriptor prefixes.
- **No code names a merchant, city or brand**, just as none names a provider (section 6).
  Per-merchant behaviour (a rename, a category) comes from Eddie's rules or the categoriser,
  which are data.
- Tests and fixtures may use any synthetic values they like, as long as the code under
  test doesn't depend on them.

## 5. The sync pipeline

The spec's ten stages (ingest → normalise → FX → transfers → flow kind → categorise →
refunds → subscriptions → trips → budgets and alerts) run through the generic runner in
`ledger/pipeline.py`. The ordered lists live in `ops/stages.py` (`SYNC_STAGES`,
`DAILY_TASKS`), and each stage's code lives in the app that owns its data.

- A stage is an object with a `name` and a `run(ctx: StageContext) -> StageResult`
  method. `StageContext` carries the connection ids and the date window (`since`, `until`)
  that the stage should (re)process. `StageResult` carries counts only, never transaction
  contents, so it's safe to log.
- `STAGES` is the ordered list. The `sync` command runs them in order, and
  `manage.py sync --stage <name> --since YYYY-MM-DD` re-runs a single stage. That's how
  "each stage can be re-run on its own" from the spec is met.
- **Every stage is idempotent.** Running it twice over the same window leaves the same rows.
  Stages derive from stored data (raw records, earlier stages' columns), never from the
  network, except ingest (connectors) and FX (rate fetch, cached in `FxRate`).
- Ingest commits per connection, step by step: the account list, each transaction
  window and each balance get their own `transaction.atomic()`, so a long backfill keeps
  what it fetched when a later step fails. One connection failing (an expired consent, a
  provider 500) marks that `Connection` `error` (or `expired` for `reauth_required`) with
  a non-sensitive `last_error`, logs at ERROR (which reaches Error Reporting), queues a
  `sync_issue` notification, and the run moves on to the next connection. The stage then
  returns `ok=False`, so the job exits 1 and the failure shows in Cloud Run job history.
- Stages that work across accounts (FX, transfers, flow kind) run in one
  `transaction.atomic()` each, and a failure there stops the run, because it's a bug, not
  a bank outage. A normalise rejection of one connection's payload still marks that
  connection, as ingest does (decision #16).
- Every `sync` or `daily` run writes an `ops.JobRun` row with per-stage counts, so
  "when did this last succeed" is a query, not a log search.
- Jobs run as `python -m spending.jobrun <command>`, which waits for the Cloud SQL proxy
  sidecar, runs the command, then tells the sidecar to quit if the command succeeded. On a
  failure it doesn't, so the app is the first container to exit and Cloud Run fails the task.
- The `daily` command runs its own list of tasks (FX fetch, subscription refresh,
  digests, consent and valuation reminders, the 24-hour health check). Balance snapshots
  are the `balances` sync stage, made from the balance reads ingest stores, and the
  `valuations` stage, made from manual valuations. Both write through
  `ledger/services/snapshots.py`.
- **File imports** enter the pipeline as ingest does: an upload stores the file untouched
  as a `RawRecord(kind="file")`, and the `normalise` stage parses it. The import service
  (`ledger/services/imports.py`) normalises its own record at once when the `sync` lock
  is free, and otherwise leaves it to the sync. FX, transfers and flow kind run at the
  next sync. `job_lock` lives in `spending/locks.py` so any app can take it.

## 5a. BankSync pushes

BankSync also pushes data: hourly feeds POST signed deliveries to `/callbacks/banksync`
(design: `docs/specs/banksync-push.md`). The rules:

- **The receiver only verifies and stores.** `connections/services/webhooks.py` checks the
  Standard Webhooks signature (a pure function in `connections/domain/webhooks.py`), refuses
  timestamps more than 5 minutes off, and writes one `WebhookDelivery` row per delivery id.
  It never maps rows to accounts or writes ledger rows, and it sends nothing to BankSync.
- **Deliveries enter the pipeline as raw records**, like everything else. The ingest stage's
  first step, `apply_deliveries`, turns stored deliveries into `RawRecord`s with no network
  call, in every `sync` run. A `transactions_delta` record is upserted by `normalise` and
  never sweeps pending rows, because it isn't a full read of a window. Only pull windows
  sweep.
- **Push runs are a separate job**, `sync-push`, with fixed args, started by the API under
  its own limit. It takes the same `sync` job lock, so it never overlaps a pull.
- **The pull stays.** The 6-hourly `sync` run is the reconciler: discovery, connection
  status, the pending sweep, and the `push_unconfirmed` guard. That guard flags pushed rows
  no later pull has confirmed. It's its own boolean, separate from `needs_review`, set and
  cleared by `normalise` and cleared by Eddie's review. Totals leave flagged rows out.

M1 ships the runner, the command wiring and an empty stage list. Each later milestone
adds stages. After M4 the sync order is ingest, normalise, balances, valuations, fx,
transfers, flow_kind, categorise, refunds, subscriptions, trips, alerts.

- **Column owners.** Each derived column has one writing stage: `flow_kind` (flow-kind
  stage, which also applies rules' flow kinds; the refunds stage sets `refund` on a row it
  links, the kind the flow-kind stage gives every linked row), `category` (categorise,
  except `category_source=refund`, which the refunds stage writes), `trip` (trips). A value whose
  source is `manual`, or a row that's `flow_kind_locked` or `trip_locked`, is never
  overwritten by a stage. Review services (`ledger/services/review.py`) are how Eddie's
  choices are written, in the API and the admin alike. A category he picks is `manual`, on
  a refund too, so no stage replaces it. When he recategorises a purchase, the review
  service also gives its linked refunds the new category with `category_source=refund`,
  through `refunds.follow_purchases`, so they move at once instead of after the next sync.
  That is the review services' one write of `refund` outside the stage, and it uses the
  stage's own code. Anything that makes a transfer pair (`pair_with`, the admin's pair
  form, the transfers stage) is the other: it drops the auto refund links on the legs, so
  it clears the copied refund category through the refunds stage's `unlink_from` and
  `unlink_refunds`, and gives the legs, the refunds it unlinked and the purchases it freed
  their kinds at once through `flow.reclassify`. Those rows may lie outside the writer's
  own window, such as a purchase months older than the credit it was linked to. The
  transfers stage does the same for the pairs it keeps in its window, and the
  `clear_pair_refund_links` command for every pair, since pairs made before #299 kept
  their links. Deleting a pair in the admin (`legs.release_pairs`) likewise gives both
  legs their kinds at once through `flow.reclassify`.
- **Row locks.** Anything that locks transaction rows takes debits before credits, each in
  id order (`DEBITS_FIRST` in `ledger/locking.py`), and takes every row it will write in
  one statement, before it writes. Two statements can't keep that order between them,
  because the second may need a debit after the first took credits. So a writer reads
  first without locks, works out every row it may change, locks them together, and then
  decides again from what it holds. A row that only qualifies after the lock is left for
  the next run rather than locked late. The refunds stage locks its purchases and its
  candidates, linked refunds and copied categories in one statement; `set_category` locks
  the edited row, the similar rows and their refunds in one; the categorise stage's rules
  step locks the rows it applies rules to and the moved rows it clears in one; `pair_with`
  locks both legs and their auto-linked refunds in one, and refuses as stale if a refund
  was linked after its read, since leaving that link could outlast every later run. A stage
  that reads without locks, as the flow-kind stage does, locks only the rows it is about
  to write and decides them again, so a pairing or link committed after its read stands.
  A second statement may lock again rows already held, which never waits. Locking a
  single row by id needs no order, and an edit to a purchase may lock it alone and then its
  refunds (`edit_transaction`), because a debit followed by credits keeps the order.
  A plain `UPDATE` or `DELETE` locks rows in whatever order Postgres reaches them, so one
  only ever names rows the writer already holds. The FX stage locks every row it may
  convert, normalise locks every stored row a record may change or delete across all of a
  file's accounts, and the trips stage locks the rows it tags or untags with those on the
  trips it deletes, each in one statement before its first write. The transfers and
  flow-kind stages' updates already name only rows they hold. Two writes can still reach a
  row after the lock, and only one another writer committed in between: normalise's upsert
  updates a row stored under one of the record's keys after its lock, and deleting an auto
  trip clears the trip of a row pointed at it after the stage's lock. A deadlock there
  rolls one side back whole, and the next run does it again.
  Refund links are locked after the transaction rows they join, never before: the refunds
  stage locks its rows, then the auto links it decides again, and the admin's link form
  locks the link's rows, then the link (`hold_for_link`). Anything that makes a transfer
  pair (`pair_with`, the admin's pair form, the transfers stage) locks its legs with their
  auto links' refunds and purchases in one statement and drops those links, and leaves
  alone a leg Eddie linked by hand (`ledger/services/legs.py`). The transfers stage locks
  the rows it flags or unflags, and the legs of kept pairs that still carry links, in that
  same statement. Transfer pairs are locked after their legs, never before: the stage
  locks the legs of the stale pairs it deletes in that statement and deletes only those
  whose legs are still the ones it read, the admin's pair form locks the pair after its
  legs and refuses if they differ from what the form showed, and deleting a pair in the
  admin locks its legs, then the pair. If an edit moved a leg in between, the delete rolls
  back to a savepoint, which lets go of both locks, and reads again. Only if edits keep
  moving the legs through three tries does it lock the newest legs late, after the pair;
  a deadlock that could cause rolls one side back whole. One known exception:
  `remove_copies`
  (`ledger/services/copies.py`) locks the copies it deletes, then runs the transfers,
  flow-kind and refunds stages again in the same transaction, which lock more rows. It
  runs under the sync lock, by hand and rarely, and the rows it holds are deleted ones, so
  only an edit that locks a copy along with other rows could deadlock with it. Postgres
  would then roll one side back, and it can be run again.
- **External model calls** (the categoriser) are the one cross-account stage that doesn't stop
  the run on failure: a provider outage isn't a bug. The rows wait for the next run.

## 6. Connectors

A connector maps one API or file format to raw payloads. It knows nothing about
transactions as the ledger sees them.

**Providers are data, not code.** Eddie's providers change over time (a bank added to
BankSync, a card closed), and none of that may need a code change.
- An `Institution` row is created when an aggregator's sync discovers a newly linked bank
  (using the name the aggregator reports), or by Eddie in the admin. No migration seeds
  providers, and a fresh database starts with none.
- Code is written per *connector type* (`ConnectorType`): BankSync, a broker's API, a
  file format, manual entry. A connector serves every institution of its type.
- No code outside a connector's own module, its fixtures and its `ConnectorType` label
  names a provider, and no code looks an `Institution` up by a name written in the code.
  Lookups go by id, by `connector_type`, by the provider's own external id, or by a name
  the provider itself reported.
- Anything per provider that the code needs (country, account types, how a descriptor
  names a destination) comes from the provider's data, the institution row, the account
  rows or Eddie's rules, never from a table of provider names in code.
- Tests and acceptance scenarios create their own synthetic institutions.

```python
# connections/connectors/base.py
class Connector(Protocol):
    def list_accounts(self) -> tuple[RawPayload, list[AccountInfo]]: ...
    def fetch_transactions(
        self, account_external_id: str, since: date, until: date
    ) -> RawPayload: ...
    def fetch_balance(self, account_external_id: str) -> RawPayload | None: ...


class FileImporter(Protocol):  # connections/connectors/files/base.py
    format: str

    def detect(self, filename: str, head: bytes) -> bool: ...
    def parse(self, data: bytes) -> Statement: ...  # connections.domain.statements
```

File importers live in `connections/connectors/files/`, one module per file format, and
may use parsing libraries (`mt-940`, `pdfplumber`, `csv`). `parse` is deterministic and
does no I/O, so normalise can re-run it on a stored file. The checks and mappings that
decide numbers (signs, balance checks, account keys, occurrence numbers) are pure
functions in `connections/domain/statements.py`. A file whose balances don't add up is
refused whole and nothing is stored. A file account's `external_id` is a hash of the
file's own account identifier, never the identifier itself.

Transactions are fetched per account and date window, because backfill needs windows.
Balances are fetched per account. A connector raises `ConnectorError` (a `SafeError` with a
code, an optional HTTP status and a provider reference) when a call fails, and `SkipAccount`
when one account should be skipped this run. Factories are registered by connector type in
`connections/connectors/registry.py`.

- `RawPayload` is a frozen dataclass: `kind` (a `RawRecord.Kind`), `payload` (JSON-safe
  `dict`), `fetched_at` and `account_external_id` (empty for
  connection-level payloads). Ingest stores each one as a `RawRecord` **before** anything is
  normalised.
- Normalisation from raw payload to a typed `NormalisedTransaction` is a pure function per
  connector in `connections/domain/<connector>.py`, which also parses accounts and balances.
  It's tested against synthetic fixtures in `tests/fixtures/<connector>/`.
- Connectors get credentials from `connections.secrets.SecretStore` using the connection's
  `secret_ref`. BankSync discovery runs before any `Connection` exists, so it reads the key
  from `settings.BANKSYNC_SECRET_REF` instead. Connectors never read environment variables
  or Secret Manager directly.
- Connectors are **read-only**. They never call payment, transfer or order endpoints, and
  they never request write scopes. Reviewers reject any URL or scope that could move money.
  BankSync's key is issued by Eddie in BankSync's app, not requested by us, and may hold
  BankSync's write scopes, which manage the workspace and bank links but can't move money
  (`docs/decisions.md`, #20). The connector still only sends GETs to five paths.
- Unit tests never touch the network. Each connector takes an injected HTTP client
  (`httpx.Client`), and tests pass one backed by `httpx.MockTransport` and fixtures.

## 7. Secrets

`connections/secrets.py` defines `SecretStore` (`read(ref) -> str`, `write(ref, value) -> str`, the new version name)
with two implementations: `SecretManagerStore` (Google Secret Manager, CMEK-encrypted) and
`InMemorySecretStore` for tests and local runs. `settings.SECRET_STORE` picks one. The
database only ever holds `secret_ref`, which is the secret's resource name.

Secret *containers* are Terraform resources. Secret *values* never go in Terraform, code,
fixtures or logs.

## 8. HTTP API

- DRF under `/api/v1/`. Each app's routes live in `<app>/api/urls.py`. `spending/api_urls.py`
  includes them.
- Views are thin (see section 3). The server computes every total. Serializers format
  values that selectors and services have already computed.
- Every response that shows money shows both `amount_reporting` and `reporting_currency`
  and the original `amount` + `currency`, in minor units. Clients format it, the API never sends float money.
  Every amount goes out as `{amount, currency, exponent}`, with `exponent` from
  `spending.money.minor_exponent`, so a client needs no currency table.
- The OpenAPI schema comes from drf-spectacular and is the contract for the Swift client.
- Every operation has a `summary` and a `description` in its `extend_schema`; a test fails
  otherwise. Endpoints the spec plans but the code doesn't serve yet are described by hand in
  `openapi.planned.yaml`. A test fails when a spec endpoint is in neither file, or when a
  shipped endpoint is still in the planned one, so a PR that adds an endpoint deletes its
  planned entry. Nothing generates code from the planned file.
- The API docs page is Swagger UI at `/admin/api/docs/` on the `admin` service only, behind
  IAP and the admin's staff check (`spending/api_docs.py`). It shows `openapi.yaml` merged
  with the planned file, with "Try it out" off. Its assets come from
  `drf-spectacular-sidecar`, served by WhiteNoise from the image on the deployed `admin`
  service only, never from a CDN. WhiteNoise runs after the in-app IAP check, so `/static/*`
  needs a verified IAP JWT like every other admin path (section 9). The `api` service keeps `/api/v1/schema` behind the
  access token.
- Auth is Apple-verified sign-in exchanged for our own short-lived JWT (milestone 4,
  `identity` app). `/api/v1` is mounted only for `SERVICE_ROLE=api`, never on `admin` or
  `job`; a developer sets `SERVICE_ROLE=api` locally to reach it. Every route needs a valid
  access token except `POST /api/v1/auth/apple`, `/auth/refresh` and `/auth/logout`, which
  take the Apple token or the refresh token as their credential instead.
- Money in responses goes through one serializer field in `spending/api.py`, so no view
  formats money itself.
- Outside the access-token rule, the only routes that take no access token are `/callbacks/*`
  and the three auth routes above, which carry their own credential. Each callback proves its
  sender: an OAuth callback by `state` and nonce, `/callbacks/banksync` by its webhook
  signature (section 5a).

## 9. Admin

The Django admin runs only on the `admin` service, which is behind Google IAP. Django
trusts identity only from a **verified** IAP JWT (`X-Goog-IAP-JWT-Assertion`: signature,
issuer and audience). It never trusts the plain email header. An email that's in
`settings.ADMIN_EMAILS` is mapped to a Django superuser automatically. Any other identity
gets a 403, even if IAP let it through. There is no password login.

## 10. Logging and errors

- `spending/logging.py` formats every log record as one JSON line on stdout that Cloud
  Logging understands: `severity`, `message`, `logger`, the trace field when there's a
  request trace header, and `stack_trace` for exceptions so Error Reporting groups them.
- **Never log transaction contents** (merchant, amount, description, counterparty, IBAN,
  account numbers) at INFO or above. Log ids and counts. `Transaction.__str__` deliberately
  shows neither merchant nor amount. Keep it that way.
- Log provider errors by status code and a provider error code. Never log the full response
  body, because it can hold account data.
- JSON logs redact exception messages. Our own exceptions subclass
  `spending.errors.SafeError` and carry only ids, codes and counts.

## 11. Data and migrations

- Database invariants go in Postgres (check and unique constraints) when they can, so a
  buggy stage fails loudly instead of writing a wrong number.
- Migrations are **expand, then contract**. New code goes live about a minute before its
  migrations finish, and prod lags staging. So a migration must work with the code from
  the previous release: add a nullable column first, backfill, then tighten in a later PR.
- Data migrations are idempotent (`update_or_create`) and have a reverse.
- `migrate` runs as the `jobs-runtime` IAM user, which owns the tables. The other runtime
  roles get only the privileges they need (section 13).

## 12. Typing, style and dependencies

- `mypy --strict` passes. `Any` is allowed only at I/O boundaries (raw JSON payloads, DRF
  internals). Every `# type: ignore[code]` names its code and has a reason comment.
- Domain dataclasses are `frozen=True, slots=True`. Enums are `StrEnum` or Django
  `TextChoices`.
- Dates of transactions (`booked_on`, `value_on`) are `date`, the provider's booking date,
  not converted. Datetimes are timezone-aware and stored in UTC. "Today" and month
  boundaries are computed in `settings.TIME_ZONE` (`timezone.localdate()`).
- Don't reinvent what a maintained package already does (section 4a). Use the standard
  library where it's enough. A new runtime dependency needs a Ruling in the PR summary
  (why, alternatives, maintenance status) and goes in `uv.lock`. Google client libraries
  are imported only by adapters (`connections/secrets.py`, `spending/iap.py`,
  `ledger/categoriser.py` and similar), never by `domain/`.
- HTTP clients are `httpx` with explicit timeouts. No `requests`. Glue in `spending/` may use stdlib `urllib` for a single fixed URL
  (see `decisions.md`).

## 13. Infrastructure

- `infra/app/` is split by concern: `main.tf` (providers, locals), `iam.tf` (service
  accounts), `network.tf`, `sql.tf`, `secrets.tf`, `run.tf` (services and jobs),
  `scheduler.tf`, `iap.tf`. Shared container settings (env, proxy sidecar, secret env)
  are defined once in `locals` and reused, so the services and jobs can't drift.
- Service accounts and what they can reach:

  | Identity | Used by | Database | Secrets |
  | --- | --- | --- | --- |
  | `api-runtime` | `api`, `admin` services | DML on app tables | Django key; provider secrets only where a callback writes them; the BankSync webhook secret (read). Can start the `sync` and `sync-push` jobs only |
  | `jobs-runtime` | `migrate`, `sync`, `sync-scheduled`, `sync-push`, `daily`, `acceptance` | owner (DDL + DML) | Django key; provider secrets (read + add, list and destroy versions); on staging only, the BankSync webhook secret (read), so acceptance tests can sign deliveries; Vertex AI (`roles/aiplatform.user`), to call Gemini for categorisation |
  | `scheduler` | Cloud Scheduler | none | none. Can only start the `sync-scheduled` and `daily` jobs. |
  | `ci-deployer` / `ci-reader` | GitHub Actions | none | none (bootstrap layer) |

- Every image change goes through `terraform apply -var image=…`, so a service and its
  config roll out together. All jobs use `var.image`, so a deploy updates them all.
- Staging and prod are separate projects with the same Terraform and different tfvars.
  Anything that differs between them is a variable, never a fork in the code.
