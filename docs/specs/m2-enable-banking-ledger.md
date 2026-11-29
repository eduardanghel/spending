# M2 design: BankSync + the core ledger

Status: design for the M2 plan (#51), 2026-11-28. Binding with `docs/architecture.md` and
`docs/plans/m2-enable-banking-ledger.md`. Research and sources:
`docs/research/m2-enable-banking-ledger.md` (cited below as R§n).

The GitHub milestone is still called "M2 Enable Banking + ledger". Eddie moved the 10
UK/EU banks to BankSync on #1, so this milestone builds a BankSync connector. The file
names keep the milestone's slug so the pipeline can find them.

## Correction #101: nothing is hardcoded (binding, overrides anything below)

Eddie, on #101: this design took the spec too literally and was hardcoding merchants,
cities, currencies and Eddie's own context. He may move, travel or add an account in a
currency the app hasn't seen. `docs/architecture.md` section 4a is the rule. For M2 it
means:

- **Merchant** = the provider's `merchantName` when present, else its description, with
  whitespace collapsed and nothing else changed. No lists of processor prefixes, bank
  boilerplate, brands or cities, and no title-casing rules. Renames are Eddie's rules
  (M4). `ledger/domain/merchant.py` shrinks to that, or goes.
- **Country** = the provider's own structured location field, if the payload has one,
  normalised to ISO 3166 alpha-2 with `pycountry` (`countries.lookup`, which takes codes
  and names); an unrecognised value is blank. With no such field the country is **blank**:
  no descriptor-token parsing and no institution-country fallback, because a guess would
  put foreign spend at home. BankSync documents no location field today (R§1), so its rows
  will mostly be blank, and the code must work unchanged if BankSync adds one.
  `ledger/domain/country.py` keeps no tables of its own.
- **Currencies** come from the `iso4217` package through `spending.money` (already on
  `staging`). Any currency a bank sends works; one outside ISO 4217 is rejected as
  `bad_currency`, never guessed.
- **Reporting currency** is `settings.REPORTING_CURRENCY` (GBP today). Everything this
  document calls `amount_gbp`, "GBP", "pence" or `to_gbp` means `amount_reporting` with
  `reporting_currency`, the reporting currency and its minor units, and
  `spending.money.convert(money, rate, settings.REPORTING_CURRENCY)`. Those are on
  `staging` already (#101). Rows already in the reporting currency convert at once. Rates
  are stored as `FxRate(date, currency, quote_currency=REPORTING_CURRENCY, rate)`, derived
  from Frankfurter's EUR-based ECB rates the same way, with the reporting currency in
  place of GBP. A row whose `reporting_currency` isn't the current setting is converted
  again.
- **Local dates** ("the London day", "today", "06:30 London") use `settings.TIME_ZONE`
  (`timezone.localdate()`), and the scheduler uses the Terraform `time_zone` variable.
- **Tests and the synthetic scenario** may use any synthetic descriptors and currencies,
  but expected merchants and countries follow the rules above, and at least one case runs
  with a reporting currency other than GBP.

## 1. Why this milestone exists

M1 built an empty pipeline on a working staging stack. M2 is where the first correct
number appears: what Eddie spent last month, in GBP, across the 10 UK and EU banks, with
money moving between his own accounts cancelled out. Everything later (categories,
budgets, the iPhone app) multiplies whatever this milestone gets wrong, so M2 is mostly
about trusting the totals.

**Goals**

- Every BankSync-linked bank syncs every 6 hours. Raw payloads are stored before
  anything is derived from them, and every stage can be re-run from what's stored.
- Each new account backfills 12 months, or as far back as the bank allows, and says which.
- Every transaction has a signed minor-unit amount, a cleaned merchant, a country and,
  once the ECB has published, an exact `amount_gbp`.
- Transfers and card repayments between Eddie's own accounts pair up and drop out of
  spend. Anything the matcher isn't sure about is flagged for review, never guessed.
- A reconciliation page in the admin shows, for any date range, each account's spend,
  income, transfers and balance drift, so Eddie can hold the numbers against a statement.

**Exit criterion (spec):** the month's spend total reconciles with statements to within
£5. Section 8 says which parts of that staging can prove and which only Eddie can check,
after the prod release, against real statements.

**Non-goals**

- Categories, rules, the LLM, the review inbox UI, refund netting, subscriptions, trips,
  budgets, net worth (M4). M2 sets `needs_review` and a reason. M4 builds the inbox.
- Any HTTP API (`/api/v1` arrives with auth in M5). M2 adds no public route.
- Linking or re-consenting banks. That happens in BankSync's own app (decisions, #1).
- Push delivery (M5). M2 queues `Notification` rows; nothing sends them yet.
- Trading 212, Schwab, file imports (M3). Amex US and HSBC US also move to BankSync
  (Eddie on #2, spec amendment), but confirming them is M3's job.

**Anti-goals** (failures even if everything "works")

- A total that silently includes a wrong transfer pair, a pending row next to its posted
  twin, or a row whose sign was guessed.
- A number that changes when nothing changed: re-running any stage over the same data
  must give the same rows.
- A merchant, amount or description in a log line at INFO or above, including inside an
  exception message.
- Any BankSync call that could change something at BankSync or at a bank.

## 2. What already exists (M1)

- Models for everything in this milestone, with strong constraints (`ledger/models.py`,
  `connections/models.py`). `Transaction.dedupe_hash` is the single upsert key
  (`ledger/domain/dedupe.py`). Check constraints refuse a GBP row whose `amount_gbp`
  differs from `amount`, a converted row with no rate, and a sign flip.
- `spending.money`: `Money`, `minor_exponent`, `to_gbp` (the one rounding point).
- `ledger.pipeline`: `Stage`, `StageContext(connection_ids, since, until)`,
  `StageResult(name, ok, counts)`, `run_stages` (stops on an exception, continues on
  `ok=False`). `ops.services.run_job` records a `JobRun`. `ops/stages.py` holds empty
  `SYNC_STAGES` and `DAILY_TASKS`. Scheduler starts `sync` every 6 hours (timeout 30
  minutes) and `daily` at 06:30 London.
- `connections.secrets.SecretStore`. The `banksync-api-key` container exists and holds
  the staging key (#1). Jobs reach the internet directly (`PRIVATE_RANGES_ONLY` egress).
- Acceptance tests run as a staging job against the staging database, and can call
  management commands and app code (`tests/acceptance/test_jobs.py`). Only
  `tests/acceptance/` ships in the image (`.dockerignore`), so acceptance fixtures live
  under `tests/acceptance/fixtures/`.

## 3. Approaches considered

**Where the upsert happens.** The spec puts "upsert" inside ingest. (a) Fetch and upsert
in one stage: fewer moving parts, but fixing a parsing bug then needs the network and
the bank's history, which may have moved on. (b) Ingest only fetches and stores raw
payloads; normalise turns stored payloads into transactions. **Chosen: (b).** It's the
only way "each stage can be re-run on its own" holds for the parser, and the raw data is
already there for exactly this. The spec text is amended to say so.

**How backfill is triggered.** (a) A separate `backfill` command someone must run: on
staging agents have read-only GCP credentials and can't start it, and on prod it's one
more manual step. (b) Ingest backfills an account automatically until it has covered 12
months, resuming where it stopped. **Chosen: (b),** with `sync --since` kept for a manual
re-fetch. The draft issue's `backfill` command is dropped.

**How transfers are matched.** (a) Greedy: take the closest candidate for each outflow
in date order. Simple, but it pairs the wrong leg whenever two legs compete, and the
error is invisible. (b) Optimal assignment (Hungarian): always pairs something, even
when the data can't tell. (c) Pair only *mutually unique best* matches, repeat until
nothing changes, and send every leg that still has a candidate to review. **Chosen: (c).**
It never makes a confident guess, and the cases it refuses are exactly the ones a person
should look at. Interchangeable legs (same account, date, amount) are paired in id order,
because swapping them can't change a total.

**Where the reconciliation report lives.** (a) A management command that prints: on
Cloud Run, stdout becomes log lines, which would put account totals in Cloud Logging,
and Eddie would need `gcloud` to run it. (b) A read-only page in the IAP-protected admin.
**Chosen: (b),** backed by a selector the acceptance tests call directly.

## 4. Design

### 4.1 The sync, stage by stage

```
Scheduler ─► sync job ─► run_job("sync") holding the sync lock
   1 ingest      BankSync ─► RawRecord (accounts, transactions windows, balances); Account upsert
   2 normalise   RawRecord(transactions) ─► Transaction upsert, pending replacement, merchant, country
   3 balances    RawRecord(balances) ─► BalanceSnapshot (one per account per London day)
   4 fx          Frankfurter (only for missing days) ─► FxRate; amount_gbp on transactions + snapshots
   5 transfers   booked legs ─► TransferPair (auto) or needs_review
   6 flow_kind   every booked row ─► flow_kind
daily job:  fx_rates (keep the last 10 business days of ECB rates cached)
```

Each stage is an object in `ledger/stages.py` (the stage wrappers need `ledger.pipeline`,
which `connections` can't import). `ops/stages.py` lists them in order. Stages 2 to 6
read only the database, except FX's rate fetch, as architecture section 5 requires.

**Windows.** A scheduled sync re-reads the last 14 days (`SYNC_LOOKBACK_DAYS`), which
covers late postings and pending rows that post days later. `sync --since D` widens every
stage's window to start at D. Stages 2, 3 and 6 work on rows whose source changed since
they last ran (a `normalised_at` marker on `RawRecord`, or rows with a NULL derived
column) unless `--since` is given, in which case they reprocess the whole window.
Transfers always rework the window padded by 5 days each side.

**Isolation.** Ingest runs once per connection. It commits each step (the account list,
each window, each balance) in its own `transaction.atomic()`, so a long backfill keeps
what it has fetched when a later step fails. A failure marks that `Connection` `error` (or `expired` for `reauth_required`), writes a
non-sensitive `last_error` code, logs at ERROR, queues a `sync_issue` notification and
moves on. `connections` may not import `notify` (architecture section 2), so
`connections.services.ingest` returns a list of per-connection outcomes and the
`IngestStage` wrapper in `ledger/stages.py` records the failures and queues the
notifications. The stage returns `ok=False`, so the run is `failed` and the job exits 1, but
other banks still sync. Stages 2 to 6 work across accounts, so they run in one
transaction each and a failure there stops the run (that's a bug, not a bank outage).
A normalise rejection of one connection's payload still marks that connection, as in
ingest. This departs from architecture section 5, which says every stage commits per
connection, so plan task 1.4 amends section 5 with a decision record.

**Run lock.** Two syncs at once (scheduled, acceptance, manual) would race on the same
rows. `run_job` takes a Postgres advisory lock named after the job, waiting up to
`--lock-wait` seconds (default 0). If it can't get it, it records a `JobRun` with status
`skipped`, logs a WARNING and exits 0. The acceptance scenario takes the same lock.

### 4.2 Schema changes (all expand-only)

| Change | Why |
| --- | --- |
| `ConnectorType.ENABLE_BANKING` becomes `BANKSYNC = "banksync"`; a data migration moves every institution whose `connector_type` is `enable_banking` or `simplefin` to `banksync`, selecting by type and never by name | Eddie's switch (#1, #2). Choices aren't a DB constraint, so the previous release keeps working. Providers are data (#91), so the migration names no provider; on a fresh database it touches nothing. |
| `Institution.external_id` (CharField, blank, `db_default=""`), unique on (`connector_type`, `external_id`) when non-blank; `Institution.country` may be blank (check becomes `^([A-Z]{2})?$`); `Institution.is_investing` (Boolean, `db_default=False`), edited in the admin. Added in M2-2. | Discovery creates institutions from BankSync's data (4.3). BankSync's `institutionId` tells HSBC UK from HSBC US where the names may match, and BankSync reports no country, so it stays blank until Eddie sets it in the admin. `is_investing` lets Eddie mark a broker or fund as an investing destination before its accounts are synced (4.7). All three changes only loosen or add, so the previous release keeps working. |
| `Connection.external_id` (CharField, blank), unique on (`institution`, `external_id`) when non-blank | The BankSync bank id (`bid`). |
| `Account.history_start` (DateField, null) | The earliest date ingest has fully fetched. Drives the automatic backfill. |
| `RawRecord.normalised_at` (DateTimeField, null), indexed with `kind` | Marks which raw records a derived stage has processed. |
| `Transaction.review_reason` (CharField, blank, choices `transfer_ambiguous`, `transfer_unmatched`) | `needs_review` alone can't tell M4's inbox why. Each stage sets and clears only its own reasons. |
| `Transaction.flow_kind_locked` (Boolean, default False) | An admin (later an app) correction must survive re-runs. |
| `JobRun.Status.SKIPPED` | The run lock (4.1). |

No column is dropped or tightened in M2.

### 4.3 The BankSync connector

Files: `connections/connectors/base.py` (protocols, `RawPayload`, `ConnectorError`),
`connections/connectors/banksync.py` (HTTP client + connector),
`connections/connectors/registry.py`, `connections/domain/banksync.py` (pure parsing),
`connections/services/ingest.py`.

**The key.** `settings.BANKSYNC_SECRET_REF` defaults to
`projects/<GCP_PROJECT>/secrets/banksync-api-key` (env `BANKSYNC_SECRET_REF` overrides).
Ingest reads it once per run, before discovery, because discovery is what creates the
Connections. Every BankSync Connection stores that same ref as its `secret_ref`.

**Client.** `httpx.Client(base_url="https://api.banksync.io", timeout=httpx.Timeout(30, connect=10))`,
header `X-API-Key`, and nothing else. All bodies are parsed with
`json.loads(text, parse_float=Decimal)`. Before a payload is stored, every `Decimal` is
turned back into its exact string (`str(d)`), because `RawRecord.payload` must be
JSON-safe (architecture section 6). The parser accepts that string form, so re-parsing a
stored payload gives the same minor units. The client exposes only
four `GET` methods (`banks`, `accounts`, `transactions`, `balances`) plus `whoami`. A unit
test asserts that every request the connector can make is a `GET` to one of five path
patterns, so a write endpoint can't be added by accident.

**Rate limiting.** One client per sync run, shared across connections. It spaces requests
at least `60 / BANKSYNC_REQUESTS_PER_MINUTE × 1.1` seconds apart (setting from env; prod
18, staging 8, so staging can't starve a shared workspace). On 429 it sleeps
`Retry-After` (capped at 120 s) and retries the same request, up to 3 times, then raises
`ConnectorError("rate_limited")`. The clock and sleep are injected, so tests don't wait.

**Error mapping** (to `ConnectorError.code`, which becomes `Connection.last_error`):

| Response | Code | Effect |
| --- | --- | --- |
| 401, 403 | `auth_failed` | connection `error`; all connections will fail the same way |
| 409 `recovery.action=reconnect` / `code=reauth_required` | `reauth_required` | connection `expired`; `reconnectUrl` is not stored (it's BankSync's app, Eddie knows it) |
| 409 `restart_pagination` | (none) | restart this window once, then `pagination_failed` |
| 423 | `provider_restricted` | connection `error` |
| 425 | (none) | this account is skipped this run, counted as `not_ready`; `history_start` doesn't move |
| 501 on balances | (none) | no balance for this account, counted `no_balance` |
| 429 after retries | `rate_limited` | connection `error`, retried next sync |
| 5xx, timeout, connect error | `provider_unavailable` | connection `error` |
| 2xx that doesn't match the expected shape | `bad_response` | connection `error` |

Error messages and logs carry the status code, BankSync's `code` and `referenceId`, never
the body.

**Not configured.** If the secret has no version (`SecretNotFound`), ingest logs one
WARNING "BankSync not configured", returns `ok=True` with `skipped_unconfigured=1`, and
touches nothing. That keeps local runs, CI and a fresh environment green.

**Discovery** (start of ingest, one call). `GET /v1/banks` lists the workspace's banks.
Providers are data (architecture section 6, #91): there is no table of bank names in
code, and every bank BankSync lists is synced, whatever it's called. For each bank, find
the `Connection` with that `external_id`. If there is none, find its institution, in
order:
1. the `banksync` institution whose `external_id` is the bank's `institutionId`;
2. else a `banksync` institution with a blank `external_id` whose name equals the bank's
   `name`, ignoring case (the lowest id, if several do). It's adopted: its `external_id` becomes the `institutionId`.
   That lets rows Eddie created by hand, or ones an older database already holds, be
   reused;
3. else a new `Institution(connector_type="banksync", name=<bank name>,
   external_id=<institutionId or "">, country="")`. If the name is taken, the
   `institutionId` (or the bank's `id` when there's none) is appended in brackets, with
   the name cut so the whole fits `max_length`. It's logged at WARNING with its id and name
   (bank names aren't transaction data), counted `institutions_created`, and Eddie sets
   its country in the admin. Until then its transactions get no fallback country.

When `institutionId` is missing, steps 2 and 3 run by name alone. Then discovery creates
an `active` Connection with `secret_ref` set to the key's ref. `connectionStatus`
updates the Connection: `connected=false` gives `error` (or `expired` when its
`errorCode` says reauth) with `last_error="banksync:<errorCode>"`, cut to 64 safe
characters. A Connection whose bank is no longer listed becomes `revoked`. Nothing is
deleted, and it becomes `active` again if the bank reappears.

**Accounts.** `GET /v1/banks/{bid}/accounts` is stored as a `RawRecord(kind=accounts)`
and upserted by (`connection`, `external_id=id`). New accounts get `name=accountName`,
`currency`, and `type` from a table (`checking`/`current` → current, `savings` →
savings, `credit`/`credit card`/`credit_card` → card, `loan`/`mortgage` → loan,
`investment`/`brokerage` → broker). An unknown `accountType` creates the account with
`is_active=False` and a WARNING naming the type, so it can't be mis-summed as a current
account. Eddie sets the type in the admin and ticks active. Later syncs never overwrite
`type` or `is_active`. `accountNumber` is never stored.

**Transactions.** For each active account, ingest fetches date windows with `from`/`to`
and follows `cursor` until `hasMore` is false, keeping `from`/`to` on every page (R§1).
All pages of one window become **one** `RawRecord(kind=transactions)` whose payload is an
envelope:
`{"source": "banksync", "bank_id", "account_id", "from", "to", "content_hash", "pages": [<data arrays>], "cache": [...], "age": [...]}`.
One record per complete window is what lets normalise sweep vanished pending rows safely
(4.4).

**When a read is stored.** `content_hash` is the SHA-256 of the canonical JSON (sorted
keys, no spaces) of everything except `cache` and `age`. A new record is stored unless
its `content_hash` equals that of the newest record of the same kind for the same
account and, for transactions, the same window (the envelope's `from` and `to`), fetched
on the same London day. `RawRecord.hash` is the SHA-256 of the account id, `content_hash`
and `fetched_at`, so the unique constraint never blocks a legitimate repeat. This keeps
storage to changes (and at most one unchanged record per account and window per day),
gives an unchanged balance its daily snapshot, and still records the sequence A, B,
A in order, so the newest state always wins.

- **Incremental:** one window, `[max(today − 14, history_start or today − 14), today]`.
- **Backfill:** while `history_start` is NULL or later than `today − 365 days`, fetch
  90-day windows going backwards from `history_start` (or today), and set `history_start`
  to each window's `from` after it's stored. A timeout or failure resumes from there on
  the next run. A window that comes back empty, once a row has been seen for the account
  (in this run or in any stored read), is older than the oldest row. It stops the
  backfill and records `history_start` at the target anyway, with the count
  `history_short=1`, because the bank has no more to give. An account with no rows yet
  keeps walking back to the target.
- **`--since D`:** one window `[D, today]`, regardless of `history_start`.

**Balances.** `GET .../balances` per active account, stored as `RawRecord(kind=balances)`.

### 4.4 Normalise

`connections/domain/banksync.py` maps one stored window to a list of
`NormalisedTransaction` (frozen dataclass: `external_id`, `booked_on`, `amount` (int
minor), `currency`, `description`, `merchant_raw`, `pending`, `pending_of`) plus a list of
`Rejected(index, reason)`. It's pure, and it's tested against synthetic fixtures in
`tests/fixtures/banksync/`.

- **Direction, not trust.** `debitAmount` and `creditAmount` are both required. Exactly
  one of them must be non-zero. The sign comes from which one (debit is negative), and
  `abs(amount)` must equal it. Both non-zero gives `ambiguous_direction`; a mismatch gives
  `amount_mismatch`; both zero gives a zero amount. This works whatever sign convention
  the upstream uses (R§1), and it fails loudly if BankSync ever changes it.
- **Minor units.** `Decimal` to `int` by the currency's exponent. A value with more
  decimal places than the currency allows (after dropping trailing zeros) is rejected as
  `bad_precision`, never rounded. Non-finite values are rejected.
- **Dates.** `booked_on` is `date`'s calendar date as BankSync sends it, never shifted
  by time zone. `value_on` and `mcc` stay empty (BankSync has neither).
- **Text.** `description` = `originalDescription` or `description`. `merchant_raw` =
  `merchantName` or `description`.

`ledger/services/normalise.py` then, per window record in `fetched_at` order:

1. Upserts each row with `bulk_create(update_conflicts=True, unique_fields=["account",
   "dedupe_hash"], update_fields=["external_id", "booked_on", "amount", "currency",
   "description", "merchant", "country", "status"])`, `dedupe_hash(external_id=id)`.
   BankSync always sends an id, so the content-hash path (and its `occurrence` ordinal)
   isn't used here. `merchant` and `country` are this stage's own output, so an admin
   edit to them is overwritten; M4's rules are the place for merchant renames.
2. For rows whose `amount`, `currency` or `booked_on` changed, clears `amount_gbp`,
   `fx_rate` and `fx_source` and deletes their `auto` transfer pair, so later stages redo
   them. That applies even to `flow_kind_locked` rows, because a stale `amount_gbp` would
   break the money invariant; manual pairs are never deleted. Other derived columns
   (`flow_kind`, `category`, `trip`, `needs_review`, `review_reason`) are never touched
   here.
3. **Pending replacement.** A booked row with `pending_of=X` deletes the account's pending
   row with `external_id=X`.
4. **Pending sweep.** Deletes the account's pending rows booked inside the record's
   `[from, to]` whose ids aren't in the record. A booked row is never swept.
5. Sets `merchant` = `ledger.domain.merchant.clean(merchant_raw)` and `country` (below).
6. Sets the record's `normalised_at`.

Rejected rows are counted by reason and logged at WARNING with the raw record id and row
index only. Any rejection marks the connection `error` with `last_error="normalise:<reason>"`,
because the totals are now incomplete, but the good rows are still stored.

**Merchant** (`ledger/domain/merchant.py`, pure). The provider's `merchantName`, else its
description, with whitespace collapsed. Never empty for non-blank input. No processor,
boilerplate, brand or city lists (correction #101).

**Country** (`ledger/domain/country.py`, pure). The provider's structured location
field, when the payload has one, normalised with `pycountry` to ISO 3166 alpha-2; else
blank (correction #101). BankSync documents none today, so its rows are blank until it
sends one, and then a normalise re-run fills them in. This replaces both the spec's
"from the currency" and the earlier descriptor-token rule with institution fallback,
which guessed. It matters for M4's trip detection, and the risk is in section 9.

**Balances stage** (`ledger/services/balances.py`). Each unprocessed balances record
becomes a `BalanceSnapshot` for the local date (`settings.TIME_ZONE`) of `balanceAsOf`, else of `retrievedAt`,
else of `fetched_at`; the newest record for a day wins. `amount` is the reported current
balance. For `card` and `loan` accounts it's stored as `−abs(amount)`, so owed money is
negative everywhere, like a transaction. A snapshot already in the reporting currency gets `amount_reporting = amount`.

### 4.5 FX

The rate client is `connections/connectors/frankfurter.py`, because architecture section 3
puts every HTTP adapter in `connections/connectors/`. It takes an injected `httpx.Client`
like BankSync's. The FX logic is pure, in `ledger/domain/fx.py`.

- **Fetch.** `GET https://api.frankfurter.dev/v2/rates?from=A&to=B&base=EUR&providers=ecb`,
  parsed with `parse_float=Decimal`. Each day's rows become `FxRate(date, currency,
  rate_to_gbp)` where `rate_to_gbp(EUR) = EURGBP` and `rate_to_gbp(X) = EURGBP / EURX`,
  computed in a 50-digit `Decimal` context and quantised to 10 places, half-even. (A rate
  isn't money, so this doesn't break "round once": the one money rounding is still
  `to_gbp`.) Days the ECB didn't publish simply have no rows (R§4). Upserts are
  idempotent.
- **When to fetch.** The FX stage fetches only the dates it needs that aren't cached
  (padded 7 days back). The daily `fx_rates` task fetches the last 14 days, so a quiet day
  still keeps the cache warm.
- **Which rate.** A row booked on day D uses the newest `FxRate` for its currency dated on
  or before D, but only once the ECB has published that currency for some day on or after
  D, and only if that rate is at most 7 days older than D. A currency the ECB doesn't
  publish stays unconverted for good, counted `no_rate` in every run; the stage stays
  `ok`, and the count is the signal (no M2 bank account is in such a currency). So a weekend purchase waits for Monday's rates and then uses
  Friday's, and a converted row never changes later. Before that, `amount_gbp` stays NULL
  and totals report it as unconverted (architecture section 4).
- **Conversion.** GBP rows are converted at once, without waiting for the ECB:
  `amount_gbp = amount`, `fx_source = none`, no rate. Others:
  `to_gbp(Money(amount, currency), rate)`, `fx_rate = rate`, `fx_source = ecb`. Balance
  snapshots are converted the same way.
- **Card rate.** BankSync gives no original amount or card FX rate (R§1). A purchase in
  dollars on a GBP card arrives as GBP at the card's own rate, which is the number on the
  statement. So the `card` source stays unused in M2, and the spec says so.
- The M1 follow-ups for the rounding point: `convert` (which replaced `to_gbp`, #101)
  already multiplies in a context wide enough to be exact, so nothing rounds before the
  final `quantize`. M2-4 adds the other one: it refuses a same-currency conversion at
  any rate other than 1.

A Frankfurter failure logs at ERROR (status only), leaves rows unconverted and returns
`ok=False`; the next sync retries.

### 4.6 Transfer matching

Pure, in `ledger/domain/transfers.py`:

```python
@dataclass(frozen=True, slots=True)
class Leg:
    id: int
    account_id: int
    account_type: str
    booked_on: date
    amount: int
    currency: str
    amount_gbp: int


@dataclass(frozen=True, slots=True)
class Match:
    out_id: int
    in_id: int
    confidence: Decimal


@dataclass(frozen=True, slots=True)
class MatchResult:
    pairs: list[Match]
    ambiguous: set[int]


def match_transfers(legs: Sequence[Leg]) -> MatchResult: ...
```

**Eligible legs:** booked, non-zero, converted (`amount_gbp` not NULL), on an active
account, not already in a pair (manual pairs and still-valid auto pairs are kept and
excluded), and `flow_kind_locked` false.

**A candidate edge** joins an outflow O and an inflow I when:
- they're on different accounts;
- `abs(I.booked_on − O.booked_on) ≤ 5` days (either order: the receiving bank can book
  first);
- same currency: `I.amount == −O.amount` exactly. Different currencies:
  `50 × abs(abs(O.amount_gbp) − I.amount_gbp) ≤ max(abs(O.amount_gbp), I.amount_gbp)`,
  which is "within 2%" in integers.

Same-currency pairs must match to the penny. The spec's 2% band is for FX, and a
same-currency transfer that loses money on the way is a fee the user should see, not a
transfer to hide. This is stricter than the spec and is a Ruling.

**Scoring:** an edge's score is `(relative GBP gap, day gap)`, lower is better.

**Algorithm:** repeat until nothing changes: an edge is accepted when it is the strictly
best edge for its outflow *and* for its inflow. Accept every such edge, drop their legs,
recompute. Before comparing, legs that are interchangeable (same account, date, amount
and currency) are grouped: ties caused only by interchangeable legs are broken by id,
because which of two identical £50 transfers pairs with which can't change any total.
Every leg left with at least one edge is `ambiguous`.

**Confidence:** `1.000 − 0.050 × day gap − 10 × relative GBP gap`, floored at `0.500`,
three decimal places, as `Decimal`.

**The stage** (`ledger/services/transfers.py`): loads legs in the window ±5 days,
re-validates existing auto pairs (deleting ones where either leg is no longer eligible,
for example because its `amount_gbp` went back to NULL), runs the matcher, writes
`TransferPair(method=auto)`, sets `needs_review=True, review_reason=transfer_ambiguous`
on ambiguous legs, and clears that reason from legs that are now paired or no longer
ambiguous. Manual pairs are never touched, and `TransferPair.clean()` gains no amount
rule, because a manual pair is Eddie's call.

**Who owns `review_reason`.** It's one column. The transfers stage owns
`transfer_ambiguous`, the flow-kind stage owns `transfer_unmatched`, and
`transfer_ambiguous` takes precedence: the flow-kind stage never overwrites it. A stage
clears `needs_review` only when it clears a reason it owns, so it never wipes a flag
someone else set. M4 may replace the column with a table when the inbox gains more
reasons.

`TransferPair.clean()` and `RefundLink.clean()` return a `ValidationError` instead of
`RelatedObjectDoesNotExist` for a dangling id (M1 follow-up).

### 4.7 Flow kind

Pure, in `ledger/domain/flow.py`: `classify(row, pair, hints) -> (FlowKind, review_reason)`.
The stage applies it to booked rows in the window, skipping `flow_kind_locked`. 
**Correction #101.** Rules 2 to 4 below used keyword lists of bank wording in English,
French and Romanian. Those lists are withdrawn: they break for any bank or language not
on them. Instead:
- **Structured hints only.** A hint comes from the provider's own structured fields (for
  BankSync, `category`, `type` and `providerCategory`), mapped in that connector's
  `connections/domain/<connector>.py` using only values its provider documents, and
  passed to the classifier as a provider-neutral hint (`interest`, `fee`,
  `repayment`, `transfer`, `refund`). Undocumented values give no hint. The M2-5 build
  researches BankSync's documented values and records what it found in
  `docs/research/`. It found (R§6) that BankSync documents values only for `type`
  (`debit`, `credit`, `transfer`, `fee`), so its rows can carry only the `transfer` and
  `fee` hints. The hint is stored on `Transaction.flow_hint`, written by normalise.
- **Investing destinations** still come from Eddie's own institutions' names (data, rule
  2's second half). That part is unchanged.
- **No hint, no guess.** An unpaired credit on a card or loan with no hint is
  `debt_repayment` with `transfer_unmatched`, not `refund`. A repayment from an account
  we don't see would otherwise hide spend, and M4's refund netting links real refunds by
  merchant. Everything else falls to rule 5, by sign.
- The scenario's descriptors stop deciding kinds. Rows that need a hint carry a
  synthetic structured field instead, and any total that changes says which row and why.

The original rules, for the record (rules 2 to 4 are superseded as above). In order:

1. **Paired.** If the inflow is on a `card` or `loan` account: `debt_repayment` on both
   legs. If the inflow is on `savings`, `broker` or `pension`: `saving_investing` on both.
   Otherwise `transfer` on both.
2. **Keyword hints** (`ledger/domain/flow_hints.py`, whole-word, case-folded, with EN, FR
   and RO terms): interest (`INTEREST`, `INTERETS`, `DOBANDA`) gives `interest`; fees
   (`FEE`, `CHARGE`, `COMMISSION`, `FRAIS`, `COMISION`) give `fee`; an outflow whose
   descriptor contains the name of one of Eddie's own investing institutions gives
   `saving_investing`. An investing institution is one Eddie has marked `is_investing`
   in the admin, or one with at least one active account where every active account is
   `broker` or `pension`. An unmarked institution with no active accounts never counts,
   so the account-less rows that staging and prod kept from the old seed can't hide spend.
   An unmarked bank that also holds a current, card, savings or loan account never
   counts, because its name turns up in card repayments and ordinary payments; a broker
   that also issues a card counts once Eddie marks it. The row's own institution never
   counts. The names are read from the database when the stage starts and passed in as
   `investing_names`. Savings moves
   are caught by pairing (rule 1), not by name. No broker or
   fund is named in code (#91), and M4's rules can mark any other destination. Whole
   words only, so `COFFEE` is never a fee.
3. **Unpaired credit on a card or loan.** With a repayment hint (`PAYMENT RECEIVED`,
   `THANK YOU`, `DIRECT DEBIT`): `debt_repayment` plus `review_reason=transfer_unmatched`,
   because the money came from an account we don't see. Otherwise `refund`.
4. **Unpaired transfer hint** (`TRANSFER`, `VIREMENT`, `TRANSFER CATRE`, `FPO`, `FPI`
   when the counterpart isn't found): kind by sign below, plus `transfer_unmatched`.
5. **Otherwise** by sign: negative (or zero) is `spend`, positive is `income`.

Pending rows get no flow kind and never count. A row with a review reason still counts
by its kind; review is a prompt to fix it, not an exclusion. That's deliberate: hiding
unreviewed rows would make totals swing as Eddie works through the inbox.

### 4.8 Totals and reconciliation

`ledger/domain/totals.py` (pure) defines the money that the exit criterion is about:

- **Spend** = `−Σ amount_gbp` over booked rows whose kind is `spend`, `fee` or `refund`,
  plus `interest` rows with a negative amount. Refunds are positive, so they reduce
  spend.
- **Income** = `Σ amount_gbp` over `income` rows and positive `interest` rows.
- **Moved** = transfers, debt repayments and saving/investing, each signed, shown
  separately and never in spend.
- Every total comes with `unconverted` (rows with NULL `amount_gbp`), `pending_excluded`
  and `needs_review` counts. NULL is never zero.

`ledger/selectors.py: reconcile(start, end) -> Reconciliation` returns, per account and
overall: those totals in GBP and in the account currency, the opening snapshot
(the newest dated before the range, else the first inside it) and the closing snapshot
(the newest on or before its end), the **balance drift** (`closing − opening −
Σ booked amounts` between them, in account minor units), `history_start`, and the
connection's status. A date range, not a month, because card statements don't follow
calendar months.

The admin gets a read-only **Reconciliation** page (`/admin/ledger/transaction/reconciliation/?from=&to=`)
rendering it. It's behind IAP and the `ADMIN_EMAILS` allowlist like the rest of the admin.

### 4.9 Logging, errors and notifications

- **Exception messages are redacted in JSON logs.** M1's `JsonFormatter` puts the full
  traceback in `stack_trace`. A Postgres constraint error's message includes "Failing row
  contains (...)", every column of the row, merchant and amount included. From M2 the
  formatter keeps the frames but replaces each exception's message with `<redacted>`,
  unless the exception is a `spending.errors.SafeError`, whose subclasses promise their
  message holds only ids, codes and counts (`ConnectorError`, `NormaliseError`,
  `StageError`). Error Reporting still groups by type and frame. Architecture section 10
  is amended in the chunk that does this.
- `Connection.last_error` holds only a code such as `reauth_required` or
  `normalise:amount_mismatch`.
- A failed connection queues `Notification(type=sync_issue)` with `dedupe_key =
  "sync_issue:<connection id>:<code>:<London date>"` and payload `{connection_id,
  institution, code}`, so it's at most one per connection, code and day. M5 delivers.
- Stage counts (`fetched`, `stored`, `upserted`, `rejected_<reason>`, `pairs`,
  `ambiguous`, `unconverted` and so on) go into `JobRun.stages`. They're numbers only.

## 5. Error handling summary

| Situation | What happens | Visible as |
| --- | --- | --- |
| No BankSync key yet | Ingest skips, run OK | `skipped_unconfigured=1` |
| Key revoked or wrong | Each connection `error`, `auth_failed` | failed JobRun, ERROR log, notification |
| One bank needs re-consent | That connection `expired`, others sync | JobRun failed, notification |
| BankSync 429 | Wait `Retry-After`, retry 3 times | `rate_limited` only if it persists |
| History not ready (425) | Account skipped, retried next sync | `not_ready` count |
| Bad row in a window | Row rejected, others stored, connection `error` | `rejected_<reason>`, `last_error` |
| Frankfurter down | Rows stay unconverted, run failed | `unconverted` count, ERROR |
| Two syncs overlap | Second one records `skipped` | JobRun `skipped` |
| Job killed mid-backfill | `history_start` marks progress; next run resumes | JobRun stays `running` (M1 follow-up: health checks filter on `ok`) |

## 6. Edge cases the tests must cover

- A pending row posts with `pendingTransactionId`; a pending row posts *without* it (the
  pending one must vanish via the sweep); a pending row is re-read after its posted twin
  (raw re-run order).
- The same window fetched twice with identical data stores one raw record.
- A row's amount changes between reads: `amount_gbp` and its auto pair are redone.
- `amount` sign disagrees with `debitAmount`; both debit and credit set; `19.999` in GBP;
  `1500` in JPY; a three-decimal `KWD` amount.
- Transfers: two outflows competing for one inflow; two identical £50 transfers on the
  same day (interchangeable); a same-amount coincidence 6 days apart; a cross-currency
  pair at 1.99% and at 2.01%; a same-currency pair a penny out; a partial card repayment;
  a refund on a card that looks like a repayment; re-running the stage; a manual pair
  that the matcher would have paired differently.
- FX: a Saturday booking; a booking today before the ECB publishes; a currency the ECB
  doesn't publish; a 10-day gap in rates; negative half-pence ties.
- Merchant: a blank `merchantName` falls back to the description. Country: a location
  given as a code, as an alpha-3 code or as a name all give the same alpha-2; an
  unrecognised one gives blank; no location gives blank.
- Reporting currency: the same rows converted with `REPORTING_CURRENCY=EUR` give exact EUR
  amounts, and rows already in EUR convert without a rate.
- Logging: a constraint error on a row whose merchant is a canary string must not put the
  canary in any log line.

## 7. Test strategy

- **Unit, pure** (`tests/<app>/domain/`): parsing, merchant, country, FX derivation and
  selection, matcher, classifier, totals. Table-driven and adversarial. No database.
  The float-scanner from M1 covers every new `domain/` package.
- **Unit, DB** (pytest-django on Postgres): services and stages: upsert, pending
  replacement and sweep, re-runs, isolation, the lock, the admin page.
- **Connector tests**: `httpx.MockTransport` serving synthetic fixtures from
  `tests/fixtures/banksync/` and `tests/fixtures/frankfurter/`. No network. Fixtures are
  invented: no real names, IBANs, account numbers or transactions.
- **Acceptance on staging** (`tests/acceptance/`):
  - *Live*: the staging key and the one account Eddie linked (decisions, #1). Tests
    assert on shapes and counts only, never on merchants or amounts.
  - *Synthetic scenario*: `tests/acceptance/fixtures/banksync_month/` describes five
    accounts and a month of transactions with hand-computed expected results. A test
    takes the sync lock, creates throwaway synthetic Institution, Connection and Account
    rows (it never relies on any provider being in the database), runs the real
    stages with the BankSync connector on a mock transport serving that scenario (and
    seeded FX rates for a 2010 month no real data can touch), checks every expected
    number exactly, and deletes everything it created. This proves the deployed code on
    the real Postgres, migrations included.
- **Verifier checks** (read-only `gcloud`): JobRun rows, Cloud Logging searches for the
  canary.

## 8. Acceptance criteria

CI = unit tests and lint on the merge commit. AT = acceptance test on staging. V =
verifier check with read-only credentials. Each chunk's issue carries its own list; this
is the milestone view.

**M2-1 pipeline groundwork**
- [ ] CI: an exception whose message holds a canary logs `<redacted>` in `stack_trace`;
  a `SafeError` keeps its message. A Postgres constraint error is redacted.
- [ ] CI: a second `sync` while the lock is held records `skipped` and exits 0.
- [ ] CI: a failing connection doesn't stop the next one; it's marked `error`, gets one
  `sync_issue` notification per day, and the job exits 1.
- [ ] AT: `SYNC_STAGES` on staging is `ingest, normalise, balances, fx, transfers,
  flow_kind` (some may be placeholders in this chunk) and a sync runs `ok`.
- [ ] AT: no institution has `connector_type` `enable_banking` or `simplefin`. The check
  names no provider (#91).
- [ ] AT + V: the acceptance job logs an exception containing a canary. The verifier finds
  the entry with its `stack_trace` and no canary in any log entry.
- [ ] CI: `spending.jobrun pytest ...` returns pytest's non-zero code when a test fails
  (the M1 verifier once saw `1 failed` with exit 0).
- [ ] V: staging start-up no longer logs gunicorn's `Control server error` at ERROR.

**M2-2 BankSync connector**
- [ ] CI: every request the connector can make is a GET on the five allowed paths.
- [ ] CI: throttling, 429 with `Retry-After`, each error-mapping row, pagination restart,
  `SecretNotFound` skip, backfill resume and the short-history stop.
- [ ] AT: `whoami` with the staging key reports `apiKey` auth, holds `banks:read`, holds
  no scope outside BankSync's documented list, and reports an API-capable plan. Write
  scopes are allowed: none of BankSync's scopes can move money (Eddie, #20).
- [ ] CI: discovery syncs a bank whose name the code has never seen, creating its
  institution with a blank country. Two banks with the same name and different
  `institutionId`s get two institutions. A blank-id institution with the same name is
  adopted, and a second run creates nothing.
- [ ] AT: a sync creates or finds at least one active BankSync Connection with accounts,
  stores transaction and balance raw records, and leaves each active account with
  `history_start` set.
- [ ] V: the newest scheduled sync on staging is `ok` and its ingest counts show requests
  stayed under the staging rate (no `rate_limited`).

**M2-3 normalise and balances**
- [ ] CI: the parser cases in section 6, the merchant and country rules of correction
  #101 (no lists of cities, merchants or prefixes in the code), upsert idempotence, pending replacement and sweep in both orders.
- [ ] AT: after a sync, the live account has transactions and no `rejected_*` counts in
  the newest JobRun; no pending row shares a posted row's id.
- [ ] AT: the synthetic scenario's normalised rows (amounts, signs, pending handling,
  merchants) match the expected file exactly.
- [ ] AT: each active live account has a `BalanceSnapshot` for today or yesterday, by the
  local date in `settings.TIME_ZONE`.

**Correction #101 for #17's issue text.** #17 already had a branch and PR (#102) when
#101 landed, so its issue body couldn't be rewritten from a corrections file. Where #17's
criteria disagree with this list, this list binds its build, review and verification:
- Merchant is the provider's `merchantName`, else its description, with whitespace
  collapsed and nothing else. "At least 30 synthetic descriptors clean as pinned" is
  withdrawn, and a CI check shows the code holds no list of merchants, cities, brands or
  descriptor words.
- Country comes from a structured location field the provider documents, normalised with
  `pycountry`, else blank. The descriptor-token rule, the institution fallback and the
  `PIZZA TO GO` case are withdrawn. BankSync rows are blank.
- "A changed amount clears `amount_gbp`" reads "clears `amount_reporting` and
  `reporting_currency`". "(London)" reads "by the local date in `settings.TIME_ZONE`".
- The scenario's expected merchants and countries follow these rules (plan task 3.5).

**M2-4 FX**
- [ ] CI: EUR-based derivation, weekend and "not yet published" selection, the 7-day
  cap, unknown currencies, `convert`'s same-currency rate check, and a second reporting
  currency (EUR) giving exact results.
- [ ] AT: after `daily`, staging has ECB rates for EUR, RON, USD and CHF for each of the
  last 5 business days before today.
- [ ] AT: the synthetic scenario's `amount_gbp` values match the expected file exactly.
- [ ] AT: every live booked row older than 4 days, in GBP or an ECB currency, has
  `amount_gbp` set.

**M2-5 transfers and flow kind**
- [ ] CI: every transfer case in section 6, the classifier table, re-run idempotence.
- [ ] AT: in the synthetic scenario the expected pairs (and only those) exist with the
  expected kinds, the expected rows are flagged for review, and a second run changes
  nothing.

**M2-6 reconciliation**
- [ ] CI: the totals rules in 4.8, including refunds and negative interest, and that
  NULL `amount_gbp` is counted, not zeroed. The admin page renders for a staff user and
  404s on the `api` role.
- [ ] AT: the synthetic scenario's spend, income and moved totals and per-account balance
  drift equal the expected file to the penny.
- [ ] AT: `reconcile()` runs over the last full month of live staging data without error
  and reports zero unconverted rows older than 4 days.
- [ ] V: no canary from the synthetic scenario appears in staging logs.

**What staging can't prove, and Eddie checks after the prod release** (issue M2-H2): that
the real spend for a full statement period, at each of the 10 banks, is within £5 of the
statement; that each bank's history reaches back 12 months (or what it does reach); and
that real transfers between his banks pair up. Staging sees one low-traffic account, so
it can't show cross-bank transfers on real data, and only the real statements are the
ground truth.

## 9. Risks

| # | Risk | Mitigation |
| --- | --- | --- |
| K1 | BankSync's sign convention differs by upstream, or changes | Direction from `debitAmount`/`creditAmount`, cross-checked against `amount`; any disagreement rejects the row and marks the connection |
| K2 | A bank returns less than 12 months | Backfill records `history_short`; the reconciliation page shows `history_start`; statement imports (M3) fill gaps |
| K3 | BankSync serves 6-hour-old cached data | Cache headers kept in raw payloads; the 14-day re-read catches anything late |
| K4 | No country from BankSync, so its rows have a blank country | Blank is honest (correction #101). If BankSync adds a location field, a normalise re-run fills it in. M4's trip detection needs another signal for BankSync cards (for example Eddie tagging a trip in the app), never a city list. Recorded for the M4 planner. |
| K5 | No original amount for foreign card spend | The statement shows the GBP figure we store, so totals are right. The spec's "original currency on tap" is only partly met for BankSync cards; raw payloads are kept, so if BankSync adds the fields, a normalise re-run fills them in. |
| K6 | Staging and prod keys share a workspace rate budget | Staging rate set to 8 a minute. If they share a workspace, prod gets 12 at worst, which still syncs in under 4 minutes. |
| K7 | A newly discovered bank has no country yet, or BankSync renames a bank | It's synced at once and logged with `institutions_created`. Its rows get no fallback country until Eddie sets one in the admin, then a normalise re-run fills it in. A rename keeps the same `institutionId`, so nothing is duplicated. On a database that already holds old rows, a row whose name differs from BankSync's (say "Amex UK" against "American Express") isn't adopted; a new institution is made and the old one sits unused until Eddie deletes it in the admin. |
| K8 | The scheduled sync and a deploy overlap | Existing M1 note: one run may fail; the next tick works. The run lock prevents double runs. |

## 10. Rulings

Each is `decision - why - cost if wrong`.

1. **BankSync instead of Enable Banking, files keep the old slug** - Eddie's decision on #1; the pipeline finds plan files by milestone slug - a confusing name, nothing else.
2. **Ingest fetches; normalise upserts** - the parser can be re-run without the network - none found; one more stage boundary.
3. **Automatic, resumable backfill instead of a `backfill` command** - agents can't start jobs on staging and it's one less prod step - a slow first sync (about 10 minutes, inside the 30-minute timeout).
4. **Direction from debit/credit fields, never from `amount`'s sign alone** - the docs don't define the sign - if BankSync leaves both at zero for real rows, those rows become zero amounts; the parser tests and the live acceptance check would show it at once.
5. **Same-currency transfers must match exactly; 2% applies only across currencies** - a lossy same-currency transfer is a fee worth seeing - some real transfers go to review instead of pairing; Eddie confirms them in M4's inbox.
6. **Mutually-unique matching, ambiguous legs to review** - never a confident wrong pair - more review items when several transfers of one amount happen in a week.
7. **Rows under review still count by their kind** - totals shouldn't move as the inbox is worked - a wrong unpaired transfer counts as spend until reviewed, and the review count is shown next to every total.
8. **A weekend or same-day row waits for the next ECB publication** - a converted amount never changes later - month-end totals are briefly incomplete, shown as `unconverted`.
9. **FX rates fetched EUR-based and derived to the reporting currency (GBP today) in `Decimal`** - GBP-based Frankfurter rates are pre-rounded - none; one division per currency per day.
10. **Superseded by correction #101: country from the provider's location field, else blank.** Was: country from descriptor token, else institution country - "from the currency" can't tell FR from RO, or a foreign purchase on a GBP card - weak trip detection in M4 if descriptors rarely carry codes (K4).
11. **Card and loan balances stored as `−abs(reported)`** - owed money is negative everywhere - a card in credit shows as owed; the balance drift on the reconciliation page would show it.
12. **Unknown BankSync account types are created inactive** - a card summed as a current account breaks transfers silently - Eddie has to tick one box in the admin.
13. **Reconciliation is an admin page, not a printing command** - keeps account totals out of Cloud Logging and needs no `gcloud` - one admin view to maintain.
14. **JSON logs redact exception messages unless the type is a `SafeError`** - Postgres errors quote whole rows - debugging needs the database row id, which our own errors carry.
15. **Staging rate 8 a minute, prod 18** - leaves headroom in a shared or Standard workspace - a slower staging sync.
16. **The empty `enable-banking-key` secret container stays** - deleting a secret is irreversible (CLAUDE.md category 5), and it costs nothing - none; Eddie can approve its removal on the plan PR.
17. **Providers are data (#91)** - Eddie's providers change over time, so discovery creates institutions from BankSync's own data instead of an alias table, the data migration selects by type, investing hints come from institutions Eddie marks `is_investing` in the admin plus his own institutions whose active accounts are all broker or pension, and the scenario brings its own institutions - a new bank's transactions have no fallback country until Eddie sets it. In M2 no broker is synced, so the spec's "never as spend" for investing holds only for destinations Eddie has marked: he marks his brokers and funds (Trading 212, Schwab and the fund today) when he links the staging and prod banks (M2-H1, M2-H2). That needs no deploy. An unmarked destination counts as spend until it's marked or an M4 rule says otherwise, and an unmarked institution with no active accounts never counts, so the rule errs towards too much spend, never hidden spend.
18. **Nothing about the world or Eddie is hardcoded (#101)** - Eddie may move, travel or add a new currency, and hand-written lists are never complete - BankSync rows get a blank country and merchants keep the bank's wording until M4's rules rename them; the totals don't change.

## 11. Deferred follow-ups

These M1 follow-ups aren't M2 work. They're recorded here so the next planners find them.

- **M4:** admin action for `Category.set_branch_is_spend()` with a row lock (#56, #65).
- **M5:** before `/api/v1` adds routes, filter gunicorn's "Error handling request" line and
  Django's "Not Found: <path>" lines (#69); confirm Cloud Run keeps `traceparent` (#69);
  `TraceMiddleware` writes nothing if an exception escapes (#69); the `django.request`
  path logging (#69).
- **M6:** IAP cert re-fetch on unknown `kid` and stale-cache fallback; the inactive-user
  redirect loop; the `get_or_create` race; `var.env` validation; tighter
  `test_infra_run.py`; cookie `Secure` flags and `ALLOWED_HOSTS` (#75). Cloud SQL grant
  hardening: REFERENCES/TRIGGER/sequence checks, revoking stray grants, `django_migrations`
  DML, instance-scoped IAM conditions, teardown `deletion_policy` (#72). Error Reporting
  alert on repeated secret-prune failures (#77). Budget alert thresholds and confirming
  Cloud SQL and Secret Manager prices from billing (#56). Proxy metrics permission
  (#79, #81). Scheduler `retry_config` drift (#79). A prerequisite note in `infra/app/iap.tf`
  pointing at the OAuth-client decision row, and clearer wording in that row (the
  `CLIENT_ID` placeholder, Testing versus published consent screen) (#81).
- **Prod release (M1 and M2):** set up the prod IAP OAuth client first (#79, #81); its
  steps are in `docs/decisions.md`.
