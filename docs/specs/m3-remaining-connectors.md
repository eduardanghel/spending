# M3 design: the remaining connectors

Status: design for the M3 plan (#52), 2026-11-29. Binding with `docs/architecture.md` and
`docs/plans/m3-remaining-connectors.md`. Research and sources:
`docs/research/m3-remaining-connectors.md` (cited as R§n).

## 1. Why, and what changed since the milestone was drafted

M3 exists so that every provider Eddie has today feeds the ledger, and the month's
spend and his net worth stop missing whole accounts. Without it, his Swiss cards (where a
lot of his London spending goes, R§6) and his brokers and pension aren't in any total.

The milestone was drafted when Trading 212 and Schwab had their own APIs and Amex US and
HSBC US went through SimpleFIN. Eddie has since moved all four to BankSync (#2, #4, #5,
R§1), and M2 built the BankSync connector with discovery, so those four need no new
connector. What's left is:

1. **BankSync, ready for four more banks.** Linking Trading 212, Schwab, Amex US and
   HSBC US in prod exercises discovery paths that M2's reviews flagged (a second bank
   with a taken name, an empty bank list). Fix those, plus the pipeline bugs that make
   staging verification unreliable.
2. **File imports** for the Swiss banks and Robinhood: UBS MT940 (current account), UBS
   card CSV, Swisscard CSV, Alpian PDF and Robinhood PDF statements, uploaded through the
   admin. Every format Eddie confirmed on #6.
3. **The purchase's own amount on card rows**, so a GBP coffee on a CHF card counts as
   exactly what he paid in GBP, not a round trip through the ECB rate.
4. **Manual valuations** for accounts with no API (Smart Pension today), turned into
   balance snapshots, with a monthly reminder queued.

## 2. Goals, non-goals, anti-goals

**Goals**

- Each of the five sample formats imports into the right account with no duplicates,
  however many overlapping exports Eddie uploads.
- Every file with balances in it (MT940, both PDFs) is checked against them, so a parser
  that misreads a statement refuses it instead of writing wrong numbers.
- Imported rows go through the same stages as BankSync rows (FX, transfers, flow kind),
  so a UBS card repayment from the UBS current account cancels out like any other.
- Broker, pension and Swiss balances land in `BalanceSnapshot`, ready for M4's net worth.

**Non-goals (M3)**

- `POST /api/v1/imports`. `/api/v1` doesn't exist on any environment until Apple auth
  in M5 (architecture §8), and an unauthenticated upload endpoint on the public service
  would be a hole. M3 builds the import service the endpoint will call. M5 adds the thin
  view and the share extension.
- Net worth, carry-forward of last known balances, and the debt view (M4).
- Holdings, trades and positions from BankSync (R§2). Only one value per account.
- Importers for the UK and EU banks. Their history comes from BankSync. A gap gets its own
  issue, with a sample, once one is seen (tracker item, §11).
- Push delivery. The reminder is queued as a `Notification`; M5 sends it.

**Anti-goals: it fails even if it "works" when…**

- A re-upload or an overlapping export doubles a row, or two genuine identical purchases
  on one day collapse into one.
- A layout change in a PDF produces rows instead of a refusal.
- An import silently goes to the wrong account, or creates a new account for an existing
  one because a masked card number was printed differently.
- A carried opening balance counts as income.
- Code names a provider outside its own connector module (architecture §6).

## 3. Approaches considered

**Where parsing happens.**

- *A. Parse at upload, store only the parsed rows.* Simple, but a parser fix can't be
  re-run: the file is gone.
- *B. Store the uploaded file as the raw payload, parse in normalise (chosen).* Same as
  BankSync: ingest stores untouched data, normalise derives rows, and
  `sync --stage normalise --since …` re-parses after a fix. The upload still parses once
  up front to refuse a bad file before anything is stored, and normalises inline so Eddie
  sees the result straight away.
- *C. Upload to a bucket and import from a job.* Adds a bucket, an event trigger and an
  IAM path for a single user's few uploads a month. No.

**Which account a file goes to.**

- *Ask every time:* tedious, and the M5 share extension has no form.
- *Create institutions from names in code:* breaks "providers are data" (architecture §6).
- *Learn it once (chosen):* the first upload of an account names a file-import connection
  (or a new institution name) in the admin. After that the account's key, taken from the
  file's own account identifier, finds it again with no input.

**Deduplication.** The bank's id where the format has one; otherwise a content hash with
an occurrence number within the file, which `ledger.domain.dedupe` already supports.
Fuzzy matching (Actual Budget's approach) was rejected: it merges real rows (R§5).

**Pending card rows.** Importing them needs an FX guess and a sweep when they post. File
imports take posted rows only; pending ones are counted and skipped.

## 4. Design

### 4.1 BankSync readiness (chunk 1)

Discovery creates an `Institution` per newly linked bank. When the bank's name is taken
it appends ` (<institutionId or bank id>)`; if that is taken too, `create` raises
`IntegrityError` and every BankSync connection fails each run. Fix: after the id suffix,
try ` (2)`, ` (3)`, … up to the 100-character limit, and only then fail that one bank
with `name_taken` (others carry on).

An empty `/v1/banks` list means BankSync glitched or the key lost its scope, never that
Eddie unlinked everything. Discovery then revokes and creates nothing, counts
`empty_bank_list` (visible in the run's `JobRun` counts) and logs a warning, and ingest
reads the known connections by their bank ids as usual. If BankSync really has lost
them, those reads fail and mark the connections, as for any provider error.

Error messages carry BankSync's error `code` as well as its `referenceId` (M2 spec
§4.3), through `_safe_token`.

Pipeline bugs found in M2 verification, fixed here because staging checks rely on them:

- The `acceptance` job was seen reporting success while pytest failed. Prove with a test
  that `python -m spending.jobrun pytest …` exits with pytest's code. If the cause is in
  `.github/workflows/`, the build returns `needs_approval` with the exact diff.
- `tests/pipeline/test_promote.py` breaks on runners with `safe.bareRepository=explicit`.
  The test sets its own git config for the subprocesses it starts.
- `test_live_sync_ingests` only checks that raw records exist at any time. It filters on
  `fetched_at >= begun` so a stale database can't pass it.

No change is needed for broker accounts: an unknown BankSync `accountType` already
creates the account inactive with a warning naming the type, and Eddie sets it in the
admin. Institutions with a broker or pension account already count as investing for the
flow classifier.

### 4.2 File imports: data flow

```
admin upload / manage.py import_statement
  │  size ≤ 5 MB, ≤ 20 PDF pages
  ▼
detect(filename, head) ─► one importer, or refuse: unknown_format / ambiguous_format
  ▼
importer.parse(bytes) ─► Statement (pure dataclasses), or refuse: bad_file, balance_mismatch,
  │  no_accounts, no_valid_rows (nothing imports, some rows rejected), only_pending (every row pending)
  ▼
lock the sha256 until commit, so parallel uploads of one file run one after the other
  ▼
same sha256 already stored on any connection: already_imported with that record, nothing stored
  ▼
resolve the connection: each account's key ─► Account on a file-import connection
  │  none known: use the chosen connection or create Institution(connector_type=file) + Connection
  │  else refuse account_conflict, with a reason: other_connection (known on two
  │  connections, or the upload names another), two_homes, no_connection, not_file,
  │  revoked, name_taken, name_too_long
  ▼
store RawRecord(kind=file): the file, base64, with format, name, sha256, size, from, to
  ▼
upsert accounts (name, currency, type from the importer)
  ▼
if the sync lock is free: normalise this record now ─► ImportResult
else: leave it for a sync (normalised_at stays NULL): the running one if it hasn't
      reached normalise yet, otherwise the next, up to 6 hours away. A manual
      `sync --stage fx` or `sync --since …` holds the same lock, so an upload during
      one is normalised by the next sync
  ▼
next scheduled sync: fx ─► transfers ─► flow_kind, as for every row
```

Nothing is stored for a refused file. A refusal returns a `StatementError` code that the
admin shows in plain words; the logs carry the code, the format and the size, never the
contents.

**Raw payload.** `RawRecord(kind="file", account_external_id="")`, one per file, with
`payload = {"format", "filename", "sha256", "size", "content_b64", "from", "to"}`. `from`
and `to` are the statement's earliest and latest dates over all its accounts, so the
normalise stage's `--since` filter (`payload__to >= since`) works unchanged. `content_hash`
is the sha256 of the file.

**Normalise.** `ledger/services/normalise.py` picks up `kind="file"` records as well as
`transactions` ones, in fetch order, each in its own transaction with the raw row locked
(`select_for_update`) so an inline import and a sync never apply the same record at
once. A file record is decoded, handed to its importer by `payload["format"]`, and each
statement account is applied with the same `_apply` used for BankSync windows:

- rows older than the 12-month backfill target of the record's `fetched_at` day are
  skipped and counted `too_old` (consistent 12 months across sources; it also drops the
  carried "brought forward" entry of a full-history MT940 export, R§3);
- the statement's closing balance per account becomes a `BalanceSnapshot` for its date,
  through the same writer the `balances` stage uses (moved to
  `ledger/services/snapshots.py`), card and loan balances negated as today;
- the pending sweep finds nothing to sweep, because file rows are all booked.

The transactions-window path dispatches by the institution's connector type (BankSync
today) instead of always calling BankSync's parser. An unknown type is a `NormaliseError`.

**Account keys.** `Account.external_id` for a file account is
`statement_account_id(format_family, identifier)`: `"f-"` + the first 32 hex digits of the
sha256 of the family and the identifier as printed in the file (IBAN for MT940 and
Alpian, plus the currency for Alpian's sub-accounts; the card *account* number for the
UBS card file; the masked card number for Swisscard, which has nothing better; the
masked account number for Robinhood). It's hashed because ingest and normalise log
account external ids. The importer gives a display name built from the last four
characters of the identifier, and Eddie can rename it. The import remembers the name it
last gave in `Account.provider_name` and only overwrites the account's name while the two
still match; comparing with the name it would give now can't tell a rename from a change
in the importer's naming.

**Dedupe and occurrence.** A row's `external_id` is the bank's reference when the format
has one (MT940's bank reference after `//`), else `None`. Without one,
`dedupe_hash(..., occurrence=n)` uses the row's 0-based position among rows in the same
statement account with the same date, amount, currency and normalised description, in
file order. Re-importing the same export, or an overlapping one, gives the same keys.
An MT940 reference keys its row only when no other row of the account in that file shares
it, so one booking can come keyed by reference from one file and by occurrence from
another. Normalise therefore keys every row that has a reference against the account's
stored rows (`keyed_by_reference`). A row whose reference repeats in its file takes the
stored reference key when the row there has its date, amount and currency (a matching
description wins a tie), else its occurrence key. A row whose reference is unique in its
file keeps an occurrence key it already has, else takes the reference key, so a corrected
booking (a parser fix re-normalised from the stored file) updates in place.
`ImportResult.duplicates` counts rows whose key already existed before the upsert.

**Admin.** A page at `/admin/ledger/transaction/import/` (next to Reconciliation) with a
file field, a "file-import connection" choice and a "new institution name" field, both
optional. The result shows rows parsed, new rows, duplicates, rows too old, pending rows
skipped, rejected rows by reason, balances written, and whether FX and transfers will run
at the next sync. A refusal shows its reason. The same service backs
`manage.py import_statement PATH [--connection ID | --institution NAME]`.

**Lock.** `job_lock` moves from `ops/locks.py` to `spending/locks.py` (ops keeps a
re-export), so the ledger import service can try the `sync` lock without importing `ops`.
It never waits: a busy lock means a sync will normalise the record, either the running one
(if it hasn't passed its normalise stage) or the next scheduled one, up to 6 hours later.
The page says that, and doesn't promise the running sync applies it.

**Connection status.** A successful import calls `record_connection_ok` on the file
connection, so `last_synced_at` is the last import. Rejected rows mark it as normalise
does for BankSync (`normalise:<reason>`, one `sync_issue` a day). The ingest stage skips
file connections (no factory), as today.

### 4.3 The importers

Each importer is a module in `connections/connectors/files/` with `format`, `detect()`
and `parse()`. It may name its provider (architecture §6). Checks and mappings that
decide numbers live in pure helpers in `connections/domain/statements.py`.

| Format | Module | Detect | Rows | Balances and checks |
| --- | --- | --- | --- | --- |
| `mt940` | `mt940.py` (`mt-940` package) | starts with `{1:` or `:20:` after whitespace | each `:61:`: booked on the entry date, value on the value date, sign from `C`/`D`/`RC`/`RD`, bank reference as id, description = supplementary details + `:86:` text, merchant = description. `NTRF` → hint `transfer`, `NCHG` → `fee`, `NINT` → `interest` | per statement: `:60F:` + entries = `:62F:` exactly, else `balance_mismatch`. Closing balance → snapshot. Account type `current`. Several statements in one file are fine |
| `ubs_card_csv` | `ubs_card_csv.py` | ISO-8859-1, optional `sep=;`, header equals the 13 known columns | one per row with an account number; `Booked` = booked on, `Purchase date` = value on; exactly one of `Debit`/`Credit` (else `ambiguous_direction`); amount in `Currency`; original = `Amount` in `Original currency`. A row without an account number is rejected as `bad_row` under the file's first kept account, as are the rejections of an account that keeps no rows | no balance. The first blank line or `Total` line ends the rows, and nothing after it is read. Account type `card` |
| `swisscard_csv` | `swisscard_csv.py` | UTF-8 (BOM allowed), header equals the 12 known columns | `Posted` rows only (`Pending` counted `pending_skipped`; a file of only pending rows is refused as `only_pending`); what a card that keeps no rows rejected or skipped is counted under the first kept card; direction from `Debit/Credit`, and `Amount`'s sign must agree (debit ≥ 0, credit ≤ 0) else `amount_mismatch`; merchant = `Merchant`; original = `Amount in foreign currency` in `Foreign Currency` | no balance. Account type `card` |
| `alpian_pdf` | `alpian_pdf.py` (`pdfplumber`) | `%PDF`, and page 1 has the Overview table and an "Account Statement" for an IBAN | one statement account per currency with activity or a non-zero balance; rows from word positions (wrapped `Type` cells joined); debit/credit columns give the sign | per currency: start + credits − debits = end; each row's running balance follows from the previous one; the IBAN on the line under the title passes mod 97; no Overview-shaped line after the Overview stops. End balance → snapshot on the period's last day. Type `current` |
| `robinhood_pdf` | `robinhood_pdf.py` (`pdfplumber`) | `%PDF`, page 1 has "Account Summary" and "Portfolio Value" | none (activity tables are ignored and counted) | Total Securities + Brokerage Cash + Deposit Sweep = closing Portfolio Value, else `balance_mismatch`. Closing Portfolio Value (USD) → snapshot on the period's last day. Type `broker` |

Amounts are parsed as `Decimal` from the text (decimal comma for MT940, `'` or `,`
thousands separators stripped where the format uses them) and converted with
`spending.money.minor_units`, which refuses extra decimals. A row that fails is
`Rejected` with M2's reasons (`bad_row`, `bad_currency`, `bad_precision`,
`ambiguous_direction`, `amount_mismatch`); a file whose balance check fails is refused as
a whole. Country is blank for all five: none has a structured location field, and
architecture §4a forbids reading one out of a descriptor. `mcc` stays blank: the CSVs
give category descriptions, not codes.

### 4.4 The purchase's own amount (chunk 3)

`Transaction` gains `original_amount` (`BigIntegerField`, null) and `original_currency`
(`CharField(3)`, blank), set together when the provider reports the purchase in a
currency other than the account's. Constraints: both or neither; the currency passes
`currency_check`; it differs from `currency`; the sign matches `amount`. Normalise owns
both columns (in `_UPDATE_FIELDS`), and a change to them clears the row's conversion like
a change of amount does.

In the FX stage, a row whose `original_currency` is the reporting currency takes
`amount_reporting = original_amount` with `fx_source = "card"` and `fx_rate` = the
implied rate (`original / amount` in major units, rounded half-even to 10 places, for
display only). No rate multiplies money there, so `convert` stays the only function that
does. Rows with any other original currency convert from the account's currency at the
ECB rate as now: the card's rate already decided what Eddie paid in that currency. If
the reporting-currency setting changes, rows are re-converted by the same rule.
BankSync rows never set these columns, so nothing changes for them.

### 4.5 Manual valuations (chunk 5)

- Eddie creates, in the admin, an `Institution` with `connector_type=manual`, a
  `Connection` and an `Account` (type `pension` for Smart Pension), then enters
  `ManualValuation(account, as_of, amount, currency)` rows. `ManualValuation.clean()`
  allows only accounts on manual connections and requires the account's currency.
- A `valuations` sync stage, after `balances` and before `fx`, makes each valuation's
  `BalanceSnapshot` (same writer, same day) and deletes a manual account's snapshots that
  no longer have a valuation. It's idempotent and touches only manual accounts. Saving or
  deleting a valuation in the admin calls the same service for that account at once.
- A `valuation_reminders` daily task queues one `Notification(type=pension_reminder)` per
  active manual account per month, with `dedupe_key = valuation_reminder:<account>:<YYYY-MM>`,
  once the local date's day is at least `settings.VALUATION_REMINDER_DAY` (default 1,
  Terraform variable) and the account has no valuation dated in that month. Delivery is M5.

## 5. Interfaces

```python
# connections/domain/statements.py  (pure)
@dataclass(frozen=True, slots=True)
class StatementRow:
    booked_on: date
    value_on: date | None
    amount: int  # minor units, negative is money out
    currency: str
    description: str
    merchant_raw: str
    external_id: str | None  # the bank's own reference, else None
    flow_hint: str = ""  # "" or a FlowHint value
    original_amount: int | None = None
    original_currency: str = ""


@dataclass(frozen=True, slots=True)
class StatementBalance:
    as_of: date
    amount: int
    currency: str


@dataclass(frozen=True, slots=True)
class StatementAccount:
    external_id: str  # statement_account_id(...)
    name: str
    currency: str
    type: str  # an Account.Type value
    since: date
    until: date
    rows: list[StatementRow]
    rejected: list[Rejected]  # connections.domain.banksync.Rejected moves here
    closing: StatementBalance | None
    skipped: Mapping[str, int]  # pending_skipped, activity_ignored, ...


@dataclass(frozen=True, slots=True)
class Statement:
    format: str
    accounts: list[StatementAccount]


class StatementError(SafeError):  # code only: unknown_format, ambiguous_format,
    code: str  # too_large, bad_file, balance_mismatch,
    # no_accounts, no_valid_rows, only_pending, unknown_account, account_conflict
    reason: str  # account_conflict only: other_connection, two_homes, no_connection,
    # not_file, revoked, name_taken, name_too_long


def statement_account_id(family: str, identifier: str) -> str: ...
def occurrences(rows: Sequence[StatementRow]) -> list[int]: ...
def check_running_total(opening: int, rows: Sequence[int], closing: int) -> bool: ...


# connections/connectors/files/base.py
class FileImporter(Protocol):
    format: str

    def detect(self, filename: str, head: bytes) -> bool: ...
    def parse(self, data: bytes) -> Statement: ...


# connections/connectors/files/__init__.py
IMPORTERS: tuple[FileImporter, ...]


def importer_for(filename: str, data: bytes) -> FileImporter: ...  # raises StatementError
def importer_named(format: str) -> FileImporter: ...  # KeyError if unknown


# ledger/services/imports.py
@dataclass(frozen=True, slots=True)
class ImportResult:
    format: str
    connection_id: int
    record_id: int  # when already_imported, the earlier upload's record
    already_imported: bool
    normalised: bool  # False when the sync lock was busy
    counts: Mapping[str, int]  # rows, new, duplicates, too_old, pending_skipped,
    # rejected_<reason>, balances, accounts_created


def import_statement(
    *,
    filename: str,
    data: bytes,
    connection_id: int | None = None,
    new_institution: str = "",
    now: datetime | None = None,  # the record's fetched_at; defaults to timezone.now()
) -> ImportResult: ...  # raises StatementError


# insights/services/valuations.py
def snapshot_valuations(account_ids: Collection[int] | None = None) -> dict[str, int]: ...
def queue_valuation_reminders(*, today: date) -> int: ...
```

`NormalisedTransaction` gains `value_on`, `occurrence`, `original_amount` and
`original_currency` with defaults, so BankSync's parser is unchanged.

## 6. Edge cases

| Case | Behaviour |
| --- | --- |
| Same file uploaded twice | `already_imported`, nothing stored, result shows the earlier record. Checked before the connection is resolved, so a second upload under a new institution name or another connection is still `already_imported` |
| Overlapping exports (last 3 months, every month) | same keys; only new rows are added |
| Two identical coffees on one day | occurrences 0 and 1: two rows, both kept on re-import |
| An export with one of those coffees missing on a later download | the remaining one keeps occurrence 0; no change. Recorded as a risk (R2) |
| A row the bank edits between exports (description) | a new key: a duplicate row. Visible in reconciliation; Eddie deletes it in the admin. Risk R2 |
| An MT940 reference unique in a monthly file but repeated in a longer export (the bank reused it), in either import order | each booking stays on the key it was first stored under; the reused one gets an occurrence key. One row per booking. Risk R2 |
| An MT940 reference that a later, non-overlapping file gives to a different booking | the reference key is trusted, so it overwrites the stored row and one booking is lost. Not seen in practice; it can't be told apart from a corrected booking. Risk R2 |
| MT940 entry dated across New Year | `mt-940` guesses the entry year from the value date; covered by a fixture |
| Full-history MT940 with a "brought forward" credit | older than 12 months, so skipped as `too_old`. If one ever lands inside the window, Eddie locks its flow kind in the admin |
| MT940 account with balances but no movements (alone, or beside other accounts in the file) | kept, even at a zero balance, because the bank listed the account in the file: the account is created and its closing balance written. Its window is the statements' own period. An account's window always ends at its newest closing balance, even when that statement has no movements, so a `--since` re-normalise from that date finds the file. (This replaces the earlier `no_accounts` refusal of a file with no movements; a file with no statements at all is still refused.) |
| Alpian sub-account with no activity and zero balance | not created |
| Alpian sub-account with a balance but no rows | created, with its snapshot |
| Robinhood statement with activity rows | rows ignored, counted `activity_ignored`; deposits are seen from the bank side |
| File whose account is on a different connection than the one chosen | refused `account_conflict` (`other_connection`) |
| First upload with neither connection nor institution name | refused `unknown_account`, asking for one |
| A sync running during an upload | stored; the running sync normalises it if it hasn't passed normalise yet, else the next one; the page says it waits for a sync |
| A file connection revoked in the admin | its accounts still resolve; the import is refused `account_conflict` (`revoked`), and the page says the connection is revoked, so nothing writes into a revoked connection |
| A CSV re-saved by Excel in a Swiss locale (`;` separators) | refused `unknown_format`; the import page says to upload CSVs as exported |
| A manual account given a provider connection | `clean()` refuses the valuation |
| Valuation deleted | its snapshot goes with it at once and on the next `valuations` run |
| Card row with original currency = account currency | original columns left empty |
| Reporting currency changes from GBP to EUR | GBP originals no longer apply; rows re-convert at ECB, EUR originals now apply |

## 7. Test strategy

- **Pure tests first** (`tests/connections/domain/`, `tests/ledger/domain/`):
  `statement_account_id`, `occurrences`, running-total checks, sign rules per format, the
  card-amount rule, with adversarial cases: amounts with too many decimals, both or
  neither of debit and credit, a balance off by one minor unit, a negative original on a
  positive row, two identical rows, JPY and KWD amounts.
- **Importer tests** against synthetic fixtures in `tests/fixtures/<format>/`: MT940 and
  CSV fixtures are hand-written text; PDF fixtures are generated by a script committed
  next to them (`tests/fixtures/<format>/make_fixtures.py`, using `fpdf2` as a dev
  dependency only, or hand-written PDF operators if that's simpler) so they can be
  rebuilt. Every fixture uses invented names, `CH00`-style test IBANs from the ISO 13616
  examples, and made-up card numbers. Each importer has a "layout changed" fixture that
  must refuse.
- **Service and stage tests** with the DB: import → rows, re-import → duplicates only,
  overlapping import, `already_imported`, account resolution and conflicts, refusal
  stores nothing, busy lock leaves the record for normalise, `--since` re-normalise
  changes nothing, FX picks the original amount.
- **Money totals.** One test imports the UBS MT940 and UBS card fixtures together and
  checks that the card repayment pairs as `debt_repayment` and the month's spend equals
  the hand-computed figure in the fixture's README.
- **Acceptance tests** (`tests/acceptance/`) run the same service on staging against
  throwaway institutions prefixed `acceptance-`, then delete them (§8).

## 8. Acceptance criteria

AT = acceptance test on staging after deploy; CI = unit tests on the merge commit;
V = verifier check with read-only credentials.

**Chunk 1, BankSync readiness**

- CI: a second bank with a taken name and a taken suffixed name gets ` (2)`; at the length
  limit the name is cut to fit. An empty bank list revokes nothing, counts
  `empty_bank_list`, and the known connections are still ingested.
- CI: a BankSync error with `code` and `referenceId` shows both in `last_error`.
- CI: `spending.jobrun pytest` on a failing test exits non-zero.
- CI: `tests/pipeline/test_promote.py` passes with `safe.bareRepository=explicit` set
  globally.
- AT: the synthetic scenario serves two banks with one name and a third whose suffixed
  name is taken; all three get institutions and connections, and an empty bank list run
  leaves them active (`test_banksync_readiness.py`).
- AT: `test_live_sync_ingests` only counts raw records fetched in this run.
- V: the `acceptance` execution for the deploy has the same pass/fail state as its pytest
  summary in the job logs.

**Chunk 2, import framework + MT940**

- CI: the MT940 fixture imports with the right rows, signs, dates, hints and closing
  snapshot; one off-by-a-cent fixture is refused `balance_mismatch` and stores nothing.
- CI: re-importing is `already_imported`; an overlapping fixture adds only its new rows.
- AT: on staging, `import_statement` with the synthetic MT940 fixture creates a file
  institution, connection, account, transactions and snapshot; a second run is
  `already_imported`; the overlapping fixture adds exactly its new rows; a sync then
  converts every imported row (`test_imports.py`). The card repayment can't pair until
  the card CSVs arrive, so chunk 3 checks that.
- AT: the `normalise` stage re-run with `--since` over the imported window changes no row.
- AT: the admin import page answers behind IAP (302 to Google or 401/403 without
  identity, like `/admin/`).

**Chunk 3, card CSVs and the purchase's own amount**

- CI: both card fixtures import; Swisscard pending rows are skipped; credits are positive;
  originals are set only when they differ from the account currency.
- CI: two identical rows stay two; re-import adds none.
- CI: with reporting currency GBP, a CHF row with a GBP original gets exactly the
  original as `amount_reporting` and `fx_source=card`; with EUR it converts at ECB.
- AT: on staging, both CSV fixtures import, a sync converts them, and every GBP-original
  row's `amount_reporting` equals its `original_amount` (`test_imports.py`).

**Chunk 4, PDF statements**

- CI: the Alpian fixture gives one account per active currency, rows with the right
  signs, and closing snapshots; the Robinhood fixture gives one broker snapshot. A fixture
  with a broken total, and one with a changed header, are refused.
- AT: on staging, both PDF fixtures import through the deployed image (so `pdfplumber`
  and its native wheels load in the container) and give the expected counts.

**Chunk 5, manual valuations**

- CI: a valuation on a non-manual account is refused; saving one writes the snapshot;
  deleting it removes the snapshot; the stage is idempotent.
- CI: reminders are queued once per account per month, not when a valuation exists for
  the month, not before the reminder day.
- AT: on staging, a throwaway manual account with a valuation gets its snapshot after a
  sync, converted to the reporting currency; `valuation_reminders` queues exactly one
  notification for it and none on a second run (`test_valuations.py`).
- AT: `SYNC_STAGES` on staging is `ingest, normalise, balances, valuations, fx,
  transfers, flow_kind`, and `DAILY_TASKS` includes `valuation_reminders`.

**Not checkable on staging (prod, by Eddie: human tasks M3-H1, M3-H2)**

- Trading 212, Schwab, Amex US and HSBC US appear through BankSync with sensible values.
  Staging's BankSync key sees one low-traffic account only (decision #1).
- Eddie's real statements import without refusals. Real files exist only in prod.

## 9. Risks

| # | Risk | Mitigation |
| --- | --- | --- |
| R1 | BankSync's broker `amount` is cash, not total value | M3-H1 asks Eddie to compare; a follow-up adds `/holdings` if so |
| R2 | CSV rows have no id, so a bank edit or a dropped duplicate in a later export causes a stray or missing row. MT940 references are unique per file, not forever: a reference unique in a monthly file can repeat in a longer export, so the same booking would come keyed by reference once and by occurrence once, and be counted twice | occurrence keys; reconciliation shows it; documented. A row with a reference is keyed against the stored rows first, so it keeps the key it already has (#127). A reference-keyed row the bank edits or a parser fix corrects keeps its key. A reference reused across two non-overlapping files is taken for a correction and overwrites the older booking. After a parser fix that changes such a row's date or amount, re-normalise from before the file that stored it, or the repeat in a later export won't find it |
| R3 | A PDF layout change | balance checks refuse the file; a fixture per layout; parser fix + `--since` re-normalise from the stored file |
| R4 | `pdfplumber` brings native wheels (`pypdfium2`, Pillow) into the image | AT runs the PDF import inside the deployed image |
| R5 | Trading 212 card spend doesn't come through BankSync | M3-H1 asks; a T212 CSV importer is a small chunk on this framework |
| R6 | Large files or many pages slow the admin request | 5 MB and 20-page caps |
| R7 | Imported rows wait up to 6 hours for FX and transfers | the result page says so; `POST /sync` (M5) will trigger it |
| R8 | Swiss card spend has no country, so M4 trips miss it | known; M4 decides (tracker item) |

## 10. Rulings

- R1: Trading 212 and Schwab come through BankSync; their API connectors (#25, #26) are
  retired. - Eddie said so on #4 and #5. - If BankSync misses data, a connector comes back
  (about a day each).
- R2: No `/holdings` call in M3. - One value per account is all net worth needs, and
  BankSync's balance is the documented value. - A follow-up of about half a day if
  M3-H1 shows it's cash only.
- R3: Store the uploaded file in `RawRecord.payload` (base64), parse it in normalise. -
  Keeps "every stage re-runs from stored data". - About 1.4× the file size in the DB, a
  few MB a year.
- R4: `POST /api/v1/imports` moves to M5 with auth; M3 uploads through the admin and a
  command. - No unauthenticated upload on the public service. - None: the endpoint is a
  thin view on `import_statement`.
- R5: File imports skip pending rows. - Swisscard pending rows have no card-currency
  amount, and posted rows replace them with no link. - Spend lags until the next export
  after posting.
- R6: File imports skip rows older than the 12-month backfill target. - Same history depth
  as BankSync; drops full-history exports' carried balance. - Older history needs an
  explicit change.
- R7: A file account's key is a hash of the file's own identifier. - Ingest and normalise
  log account external ids. - Two formats for one account (none today) would need a link.
- R8: The first upload of an account names its connection; later uploads find it. -
  "Providers are data" and the M5 share extension has no form. - One extra admin step per
  new account.
- R9: `mt-940` for MT940 and `pdfplumber` for PDFs (R§4). - Maintained, typed or simple,
  and they parse the samples. - Swapping a parser is contained in one module.
- R10: Card rows keep the purchase's own amount, and the FX stage uses it when it is in the
  reporting currency. - The spec already says a bank-reported card rate wins; Eddie's GBP
  spend on CHF cards is exact this way. - Two nullable columns.
- R11: `job_lock` moves to `spending/locks.py`. - The ledger import service needs it and
  can't import `ops`. - None.
- R12: No country and no MCC from the Swiss files. - Architecture §4a; the CSVs give
  descriptions, not codes. - M4's trips and categoriser see less for these rows.
- R13: Manual valuations only on manual connections, in the account's currency. - A
  valuation can't fight a provider's own balance. - Eddie can't override a broker's value
  by hand.
- R14: The reminder is queued from `VALUATION_REMINDER_DAY` (default 1) each month. -
  The spec says "monthly, with a reminder" without a day. - A setting change.

## 11. Follow-ups this milestone leaves

- Statement importers for UK and EU banks if BankSync's history is short for one (M2-H2's
  statement check will show it). Needs a sample.
- The daily health check (M6) must skip file and manual connections, which never sync.
- M4: carry each account's last known balance forward for the daily net-worth series.
- M4: use the card files' category descriptions as a categoriser hint, if the LLM rules
  allow it (spec: merchant, amount, currency, country, MCC).
- The unused `schwab-tokens`, `trading212-api-key`, `simplefin-access-url` and
  `enable-banking-key` secret containers. Removing them destroys infrastructure, so it
  waits for Eddie (approval category 5).
