# M3 Remaining Connectors Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Every provider Eddie has today feeds the ledger: four more banks through
BankSync, the Swiss banks and Robinhood through statement imports in the admin, and the
pension through manual valuations.

**Architecture:** BankSync needs only hardening. File imports store the uploaded file
untouched as a `RawRecord(kind="file")`, the `normalise` stage parses it with a
per-format importer into a pure `Statement`, and the rows go through FX, transfers and
flow kind like BankSync rows. Manual valuations become `BalanceSnapshot`s through a new
`valuations` sync stage.

**Tech Stack:** Python 3.13, Django 6.1, Postgres 16, pytest-django, mypy strict, ruff,
import-linter. New runtime dependencies: `mt-940` (chunk 2), `pdfplumber` (chunk 4). New
dev dependency: `fpdf2` (chunk 4, fixture generator only).

**Spec:** `docs/specs/m3-remaining-connectors.md` (cited as S§n). Read it first,
especially §4 (design), §5 (interfaces), §6 (edge cases), §8 (acceptance criteria) and
§10 (Rulings). Research: `docs/research/m3-remaining-connectors.md` (R§n). Architecture
§4, §5 and §6 were updated for this milestone in the plan PR.

## Chunks

Each chunk is one PR and one issue (`m3-remaining-connectors.issues.json`). Run them in order.

| Chunk | Issue | Tasks | Delivers |
| --- | --- | --- | --- |
| 1 | M3-1 (#24) | 1.1–1.4 | BankSync discovery hardening, error codes, pipeline test reliability |
| 2 | M3-2 (#22) | 2.1–2.6 | Statement model, MT940 importer, file normalise, import service, command, admin page |
| 3 | M3-3 (#23) | 3.1–3.5 | Original purchase amounts, card amount in FX, UBS card and Swisscard CSV importers |
| 4 | M3-4 (#27) | 4.1–4.4 | PDF fixture generator, Alpian and Robinhood PDF importers |
| 5 | M3-5 (#28) | 5.1–5.3 | Manual valuations, `valuations` stage, monthly reminders |

Human issues: M3-H1 (link Trading 212, Schwab, Amex US and HSBC US in prod BankSync and
check their values; after chunk 1 reaches prod) and M3-H2 (first real imports and the
pension entry on prod; after chunks 2–5 reach prod).

## Global Constraints

- Money is `int` minor units plus an ISO 4217 code. Never `float`. Amounts from files are
  parsed as `Decimal` from text and converted with `spending.money.minor_units`, which
  refuses extra decimals. `convert` stays the only function that multiplies money by a rate.
- No code outside a connector's own module (`connections/connectors/files/<format>.py`),
  its fixtures and its labels names a provider (architecture §6). No lists of merchants,
  cities, countries or descriptor words anywhere (architecture §4a).
- Never log merchant, amount, description, IBAN, card or account numbers at INFO or above.
  Log record ids, format names, counts, sizes and `StatementError` codes.
- `StatementError` and every new exception subclass `spending.errors.SafeError` and carry
  only codes and counts. `domain/` may import `spending.errors` (architecture §3 and the
  2026-11-29 decision).
- Fixtures are synthetic: invented names, ISO 13616 example IBANs (`CH9300762011623852957`,
  `CH5604835012345678009`), invented card numbers. Never copy anything from the samples in
  `gs://setup-documents`.
- Size caps: 5 MB per file (`IMPORT_MAX_BYTES = 5 * 1024 * 1024`), 20 pages per PDF.
- File imports keep posted rows only, and only rows on or after
  `backfill_target(<local date of the record's fetched_at>)` (`connections.domain.windows`).
- `import_statement` takes an optional `now: datetime | None` (default `timezone.now()`),
  which becomes the record's `fetched_at`. **Every unit and acceptance test passes a
  fixed `now`** (`2026-11-15T12:00:00Z`), so fixtures dated October 2026 never age out.
- Migrations are expand-only and backwards-compatible (CLAUDE.md, architecture §11).
- New runtime dependencies get a Ruling in the PR summary (architecture §12).
- `make check` passes; `uv run python manage.py makemigrations --check` is clean.

## Review Focus

- **A CSV re-saved by Excel** (UTF-8 BOM, CRLF line ends, `sep=` line present or absent)
  must import exactly like the original, or be refused, never misread. Tests in tasks 3.3
  and 3.4.
- **Thousands separators** (`1'234.50`, `1,234.50` in CSVs; `1,234.56` and `$1,234.56`
  in PDFs) must parse to the exact minor units. Tests in tasks 3.3, 4.2 and 4.3.
- **The wrong connection chosen** for a file whose account is already known elsewhere must
  be refused `account_conflict`, with nothing stored. Test in task 2.4.
- **The same file renamed** must still be `already_imported` (sha256, not filename). Test
  in task 2.4.
- **An empty export** (header only, or an MT940 with no `:61:`) must be refused
  `no_accounts` or import zero rows without creating an account, never crash. Tests in
  tasks 2.2 and 3.3.

---

## Chunk 1: BankSync readiness (M3-1)

### Task 1.1: Discovery survives taken names and empty bank lists

**Files:**
- Modify: `connections/services/banksync_discovery.py` (`_institution_for`, `discover`, `prepare_run`)
- Test: `tests/connections/test_banksync_discovery.py`

**Interfaces:**
- Produces: `_free_name(base: str, suffix: str) -> str` in the same module; `RunPlan.counts`
  may carry `empty_bank_list` and `name_taken`.

- [x] **Step 1: Write failing tests**
  - `test_taken_suffixed_name_gets_a_counter`: institutions "Bank" (external id
    `inst-0`) and "Bank (inst-1)" (external id `inst-9`) exist; a new BankSync bank named
    "Bank" with `institutionId="inst-1"` matches neither by external id nor by adoption,
    so it is created as `"Bank (2)"`; another one with `institutionId="inst-1"`'s name
    taken again becomes `"Bank (3)"`.
  - `test_counter_name_respects_length_limit`: a 100-character name with taken
    variants yields a name of exactly 100 characters ending in `" (2)"`.
  - `test_every_name_taken_fails_only_that_bank`: with `_free_name` patched to exhaust,
    that bank's connection fails `name_taken`, and another bank in the same list still
    gets its connection.
  - `test_empty_bank_list_revokes_nothing`: two active BankSync connections; `/v1/banks`
    returns `{"data": []}`; after `prepare_run(all_connections=True)` both are still
    `active`, `plan.counts["empty_bank_list"] == 1`, `plan.error is None`, and
    `plan.factory` builds connectors for both, so they are still ingested.
- [x] **Step 2:** `uv run pytest tests/connections/test_banksync_discovery.py -k "counter or taken or empty" -v` — FAIL.
- [x] **Step 3: Implement.** `_free_name` tries the id suffix, then ` (2)` … ` (99)`,
  cutting the base so the whole fits 100 characters. An empty list skips every revoke
  and create, logs a warning, and returns the usual plan with `counts={"empty_bank_list": 1}`.
- [x] **Step 4:** run the same command — PASS.
- [x] **Step 5: Commit** `Keep discovery going when a bank's name is taken`.

### Task 1.2: BankSync error codes reach `last_error`

**Files:**
- Modify: `connections/connectors/banksync.py` (error mapping, `_safe_token`)
- Test: `tests/connections/test_banksync_client.py`

- [x] **Step 1: Write failing test** `test_error_code_and_reference_kept`: a 403 with body
  `{"success": false, "error": {"code": "SCOPE_MISSING", "referenceId": "ref-9"}}` raises
  `ConnectorError` whose `str()` contains both `SCOPE_MISSING` and `ref-9`, and a code
  with unsafe characters (`"a b<c>"`) is reduced to `abc`. Also assert the 429 body is
  parsed once (mock counts `json` calls or the helper is called once).
- [x] **Step 2:** run it — FAIL.
- [x] **Step 3: Implement** `ConnectorError(code, status=..., reference=...)` gains
  `provider_code: str = ""`, shown in `__str__` as `code <provider_code>`; keep it
  picklable (`__reduce__`), which also closes the tracker item.
- [x] **Step 4:** `uv run pytest tests/connections -v` — PASS.
- [x] **Step 5: Commit** `Show BankSync's own error code with its reference`.

### Task 1.3: Pipeline tests that can be trusted

**Files:**
- Test: `tests/test_jobrun.py`, `tests/pipeline/test_promote.py`
- Modify (only if the test fails): `spending/jobrun.py`

- [ ] **Step 1: Write the test** `test_pytest_failure_exits_non_zero`: run
  `python -m spending.jobrun pytest <tmp test file that asserts False>` in a subprocess
  with the proxy quit URL pointed at an unused port; assert `returncode != 0`. A second
  case with a passing file asserts `0`.
- [ ] **Step 2:** run it. If it fails, fix `jobrun.main` to return the command's exit code.
  If it passes, the cause is in the workflow: compare the `acceptance` execution's status
  with its log in the last failing run (`gcloud run jobs executions list …`), and if the
  YAML or a workflow script swallows the code, return `needs_approval` with the exact diff.
- [ ] **Step 3:** make `test_promote.py`'s fixture set `GIT_CONFIG_GLOBAL` to a temp file
  containing `[safe]\n\tbareRepository = all` for its subprocesses. Verify with
  `git config --global safe.bareRepository explicit && uv run pytest tests/pipeline/test_promote.py -v`
  (then unset it) — PASS.
- [ ] **Step 4: Commit** `Prove job exit codes and isolate the promote test's git config`.

### Task 1.4: Acceptance checks for chunk 1

**Files:**
- Create: `tests/acceptance/test_banksync_readiness.py`
- Modify: `tests/acceptance/test_banksync_live.py` (`test_live_sync_ingests`)

- [ ] **Step 1:** `test_live_sync_ingests` filters raw records on `fetched_at >= begun`,
  where `begun` is taken before the run starts.
- [ ] **Step 2:** `test_name_collisions_on_staging`: using the scenario's mock-transport
  pattern (`tests/acceptance/scenario.py`), serve `/v1/banks` with three banks named
  `acceptance-<uuid> Bank`, the second and third with ids whose suffixed name is
  pre-created; assert three institutions and three connections exist, names distinct,
  then serve `{"data": []}` and assert all three stay `active` and the stage counts
  `empty_bank_list`.
  Clean up everything created, in a `finally`.
- [ ] **Step 3:** run locally against the dev DB: `uv run pytest -c tests/acceptance/pytest.ini tests/acceptance/test_banksync_readiness.py -v` (skips without `API_URL` the way the other DB tests do; it must not fail).
- [ ] **Step 4:** `make check` — PASS. **Commit** `Check discovery name collisions on staging`.

---

## Chunk 2: Import framework and MT940 (M3-2)

### Task 2.1: The statement model

**Files:**
- Create: `connections/domain/statements.py`
- Modify: `connections/domain/banksync.py` (import `Rejected` from `statements`)
- Test: `tests/connections/domain/test_statements.py`

**Interfaces:**
- Produces (exactly as S§5): `StatementRow`, `StatementBalance`, `StatementAccount`,
  `Statement`, `StatementError(code: str)`, `Rejected` (moved here),
  `statement_account_id(family: str, identifier: str) -> str`,
  `occurrences(rows: Sequence[StatementRow]) -> list[int]`,
  `check_running_total(opening: int, amounts: Sequence[int], closing: int) -> bool`,
  `parse_amount(text: str, currency: str, *, decimal: str = ".") -> int` (raises
  `ValueError`; strips `'`, `,` (when `decimal="."`), spaces and a leading currency symbol
  `$ £ €`; refuses empty, exponent and extra decimals).

- [ ] **Step 1: Write failing tests**
  - `statement_account_id("mt940", "CH9300762011623852957")` starts with `"f-"`, is 34
    characters, is stable, and differs for family `"alpian_pdf"`.
  - `occurrences` of rows `[A, B, A, A]` (A identical) is `[0, 0, 1, 2]`; descriptions
    differing only in case or spacing count as identical (same normalisation as
    `dedupe_hash`).
  - `check_running_total(100000, [250000, -4550], 345450)` is True; off by one is False.
  - `parse_amount("1'234.50", "CHF") == 123450`; `parse_amount("1,234.50", "CHF") == 123450`;
    `parse_amount("342,1", "CHF", decimal=",") == 34210`; `parse_amount("5", "JPY") == 5`;
    `parse_amount("1.005", "GBP")` raises; `parse_amount("1E3", "GBP")` raises;
    `parse_amount("", "GBP")` raises; `parse_amount("$1,234.56", "USD") == 123456`.
  - `StatementError("balance_mismatch")` is a `SafeError` and `str()` is the code.
- [ ] **Step 2:** `uv run pytest tests/connections/domain/test_statements.py -v` — FAIL.
- [ ] **Step 3: Implement** the module. Add it to the float scanner's module list.
- [ ] **Step 4:** run again plus `uv run pytest tests/connections -v` — PASS.
- [ ] **Step 5: Commit** `Model parsed statements as pure data`.

### Task 2.2: Importer registry and the MT940 importer

**Files:**
- Create: `connections/connectors/files/__init__.py`, `connections/connectors/files/base.py`,
  `connections/connectors/files/mt940.py`
- Create: `tests/fixtures/mt940/statement.mt940`, `overlap.mt940`, `bad_balance.mt940`,
  `empty.mt940`, `new_year.mt940`, `README.md` (the figures below)
- Modify: `pyproject.toml`, `uv.lock` (`mt-940>=5.1.3`)
- Test: `tests/connections/test_mt940_importer.py`

**Interfaces:**
- Consumes: task 2.1.
- Produces: `FileImporter` protocol (S§5); `IMPORTERS: tuple[FileImporter, ...]`;
  `importer_for(filename: str, data: bytes) -> FileImporter` (raises
  `StatementError("unknown_format")` when none, `"ambiguous_format"` when two match);
  `importer_named(format: str) -> FileImporter` (`KeyError`); `MT940_IMPORTER.format == "mt940"`.

**Fixture figures** (account `CH9300762011623852957`, CHF, bank references `REF0001`…):

| File | `:60F:` | Entries (value date, C/D, amount, type, ref) | `:62F:` |
| --- | --- | --- | --- |
| `statement.mt940` | C 2026-10-01 1000,00 | 10-02 C 2500,00 NTRF 0001 · 10-05 D 45,50 NMSC 0002 · 10-10 D 300,00 NTRF 0003 · 10-15 D 5,00 NCHG 0004 · 10-31 C 0,35 NINT 0005 | C 2026-10-31 3149,85 |
| `overlap.mt940` | C 2026-10-09 3454,50 | 0003, 0004, 0005 as above · 11-03 D 12,00 NMSC 0006 | C 2026-11-03 3137,85 |
| `bad_balance.mt940` | as `statement` | as `statement` | 3149,84 |
| `new_year.mt940` | C 2026-12-30 0,00 | 12-31 value, entry 0102 → booked 2027-01-02 · C 10,00 NMSC 0007 | C 2027-01-02 10,00 |

- [ ] **Step 1: Write failing tests**
  - `test_detects_mt940`: `importer_for("x.sta", statement)` is the MT940 importer;
    `importer_for("x.csv", b"a,b\n")` raises `unknown_format`.
  - `test_parses_statement`: one account, `type="current"`, currency CHF, five rows;
    signs `[+250000, -4550, -30000, -500, +35]`; external ids `REF0001`…`REF0005`;
    hints `["transfer", "", "transfer", "fee", "interest"]`; `closing ==
    StatementBalance(date(2026,10,31), 314985, "CHF")`; `since/until` 2026-10-02/2026-10-31.
  - `test_booked_on_is_entry_date_value_on_is_value_date` using `new_year.mt940`:
    booked 2027-01-02, value 2026-12-31.
  - `test_balance_mismatch_refused`: `bad_balance.mt940` raises `StatementError("balance_mismatch")`.
  - `test_no_entries_refused`: `empty.mt940` (header and balances only) raises `no_accounts`.
  - `test_reversal_signs`: an `RC` entry is negative, `RD` positive.
- [ ] **Step 2:** `uv run pytest tests/connections/test_mt940_importer.py -v` — FAIL.
- [ ] **Step 3: Implement** with `mt940.models.Transactions` on the decoded text
  (`latin-1`). Description = supplementary details and `:86:` text joined by a space,
  whitespace collapsed; merchant = description. Account name `"Account …" + last 4 of IBAN`.
- [ ] **Step 4:** run again — PASS. Add a Ruling for `mt-940` to the PR summary.
- [ ] **Step 5: Commit** `Parse MT940 statements and check their balances`.

### Task 2.3: Normalise reads stored files

**Files:**
- Create: `ledger/services/snapshots.py` (`write_snapshot`, moved from `balances.py`'s `_write`)
- Modify: `ledger/services/normalise.py`, `ledger/services/balances.py`,
  `connections/domain/banksync.py` (`NormalisedTransaction` gains `value_on: date | None = None`,
  `occurrence: int = 0`)
- Test: `tests/ledger/test_normalise_files.py`

**Interfaces:**
- Consumes: tasks 2.1, 2.2.
- Produces: `write_snapshot(account: Account, as_of: date, amount: int, currency: str) -> None`;
  `file_payload(*, format: str, filename: str, data: bytes, since: date, until: date) -> dict[str, Any]`
  and `file_bytes(payload: Mapping[str, Any]) -> bytes` in `connections/domain/raw.py`;
  normalise counts `too_old`, `file_records`, `balances`.

- [ ] **Step 1: Write failing tests** (a file `RawRecord` built with `file_payload` from
  `statement.mt940`, `fetched_at=2026-11-15T12:00Z`, account already created):
  - `test_file_record_makes_rows_and_snapshot`: five transactions with `value_on` set and
    `status=booked`; one `BalanceSnapshot(as_of=2026-10-31, amount=314985)`.
  - `test_file_rows_older_than_target_skipped`: same record with `fetched_at` in 2027-12
    gives zero rows and `counts["too_old"] == 5`, snapshot still written.
  - `test_since_rerun_changes_nothing`: running normalise again with `since=2026-10-01`
    leaves the same rows (ids, amounts, hashes).
  - `test_transactions_dispatch_by_connector_type`: a `transactions` record on a
    connection whose institution has `connector_type="file"` raises `NormaliseError`.
  - `test_record_locked_once`: a record with `normalised_at` set is skipped when
    `since is None` even if listed (simulates the inline-import race).
- [ ] **Step 2:** `uv run pytest tests/ledger/test_normalise_files.py -v` — FAIL.
- [ ] **Step 3: Implement.** `_record_ids` takes kinds `transactions` and `file`; each
  record is fetched with `select_for_update()`. A file record: `importer_named(...)`,
  `parse(file_bytes(...))`, then per statement account map rows to
  `NormalisedTransaction` (with `occurrence` from `occurrences`), drop `too_old` rows, call
  `_apply` with a `ParsedWindow`, and `write_snapshot` the closing balance. `_transaction`
  passes `occurrence` and `value_on`; add `value_on` to `_UPDATE_FIELDS`.
- [ ] **Step 4:** `uv run pytest tests/ledger -v` — PASS (M2 tests unchanged).
- [ ] **Step 5: Commit** `Normalise stored statement files like BankSync windows`.

### Task 2.4: The import service and command

**Files:**
- Create: `spending/locks.py` (moved `job_lock`), `ledger/services/imports.py`,
  `ledger/management/commands/import_statement.py`
- Modify: `ops/locks.py` (re-export), `connections/services/ingest.py` (make
  `_upsert_account` public as `upsert_account`), `spending/settings.py`
  (`IMPORT_MAX_BYTES`)
- Test: `tests/ledger/test_imports.py`

**Interfaces:**
- Consumes: tasks 2.1–2.3.
- Produces: `import_statement(*, filename, data, connection_id=None, new_institution="", now=None) -> ImportResult`
  and `ImportResult` exactly as S§5; command
  `manage.py import_statement PATH [--connection ID | --institution NAME] [--now ISO]`
  printing the counts as `key=value` lines and exiting 1 on a refusal.

- [ ] **Step 1: Write failing tests** (all with fixed `now`):
  - `test_first_import_needs_a_home`: no connection or name → `StatementError("unknown_account")`,
    no `RawRecord`, no `Account`.
  - `test_new_institution_created`: `new_institution="acc-UBS"` creates
    `Institution(connector_type="file")`, an `active` `Connection`, one account, five
    transactions; `counts["new"] == 5`, `counts["duplicates"] == 0`, `normalised is True`.
  - `test_second_upload_finds_account`: then `overlap.mt940` with no connection →
    same connection; `counts["new"] == 1`, `counts["duplicates"] == 3`.
  - `test_same_bytes_renamed_already_imported`: `statement.mt940` again as `"other.txt"` →
    `already_imported is True`, `record_id is None`, still one `RawRecord(kind="file")`.
  - `test_wrong_connection_refused`: account known on connection A, upload names
    connection B → `account_conflict`, nothing stored.
  - `test_non_file_connection_refused`: `connection_id` of a BankSync connection →
    `account_conflict`.
  - `test_refused_file_stores_nothing`: `bad_balance.mt940` → `balance_mismatch`, no
    `RawRecord`, no `Institution` even with `new_institution` given.
  - `test_too_large_refused`: 5 MB + 1 byte → `too_large`.
  - `test_busy_lock_leaves_record`: with `job_lock("sync")` held in another connection
    (`pg_try_advisory_lock` from a second psycopg session), the import stores the record,
    `normalised is False`, no transactions; a following `normalise` stage run applies it.
  - `test_import_marks_connection_ok`: `last_synced_at == now`.
  - `test_revoked_connection_refused`: the account's connection set to `revoked` →
    `account_conflict`, nothing stored.
  - `test_renamed_account_keeps_its_name`: Eddie renames the account in the admin; a
    later import leaves his name. An account still carrying the importer's own name is
    updated if the importer's name changes.
  - `test_command_prints_counts`: `call_command("import_statement", path, "--institution", "x", "--now", "2026-11-15T12:00:00Z")` prints `new=5`.
- [ ] **Step 2:** `uv run pytest tests/ledger/test_imports.py -v` — FAIL.
- [ ] **Step 3: Implement** in the order of S§4.2's flow. Count duplicates by querying
  existing `dedupe_hash`es for the incoming rows before normalising. Log one INFO line per
  import: format, size, connection id, counts.
- [ ] **Step 4:** `make check` — PASS (import-linter must accept `ledger → spending.locks`).
- [ ] **Step 5: Commit** `Import statement files into the ledger`.

### Task 2.5: The admin import page

**Files:**
- Modify: `ledger/admin.py` (`get_urls`: `import/` → `import_view`, name `ledger_transaction_import`)
- Create: `ledger/forms.py` (`ImportForm`), `ledger/templates/admin/ledger/import.html`
- Test: `tests/ledger/test_import_admin.py`

- [ ] **Step 1: Write failing tests** with the admin test client (superuser):
  - GET `/admin/ledger/transaction/import/` is 200 and lists only `connector_type="file"`
    connections in the choice.
  - POST with `statement.mt940` and a new institution name shows `5 new`, `0 duplicates`
    and "FX and transfers run at the next sync".
  - POST with `bad_balance.mt940` shows "The balances in this file don't add up" and
    stores nothing.
  - POST with both a connection and a new name is a form error.
  - A non-admin request is 403 (existing IAP middleware behaviour).
  - The page escapes an institution name containing `<b>`.
- [ ] **Step 2:** run — FAIL. **Step 3:** implement; `ImportForm` passes `now=None`.
  One plain sentence per `StatementError` code, in a dict in `ledger/forms.py`.
- [ ] **Step 4:** run — PASS. **Step 5: Commit** `Add a statement import page to the admin`.

### Task 2.6: Acceptance checks for chunk 2

**Files:**
- Create: `tests/acceptance/statements.py` (helpers: `throwaway_import`, cleanup in
  dependency order: pairs, transactions, snapshots, raw records, accounts, connections,
  institutions), `tests/acceptance/test_imports.py`
- Create: `tests/acceptance/fixtures/statements/` (copies of the MT940 fixtures)

- [ ] **Step 1:** `test_mt940_import_on_staging`: import `statement.mt940` with
  `new_institution="acceptance-<uuid>"` and fixed `now`; assert 5 rows and the snapshot;
  re-import → `already_imported`; `overlap.mt940` → `new == 1`; then run `normalise`,
  `fx`, `transfers`, `flow_kind` with `StageContext(connection_ids=[id])` and assert no
  imported row has `amount_reporting` NULL; finally re-run `normalise` with
  `since=2026-10-01` and assert the row state is unchanged. Clean up in `finally`.
- [ ] **Step 2:** `test_import_page_behind_iap`: `fetch(admin_url + "/admin/ledger/transaction/import/", follow_redirects=False)` is a 302 to `accounts.google.com` or 401/403.
- [ ] **Step 3:** run locally as in task 1.4, step 3. `make check` — PASS.
- [ ] **Step 4: Commit** `Check statement imports on staging`.

---

## Chunk 3: Card CSVs and the purchase's own amount (M3-3)

### Task 3.1: Original amounts on transactions

**Files:**
- Modify: `ledger/models.py` (`Transaction.original_amount`, `original_currency`, constraints),
  `connections/domain/statements.py` (no change: already in `StatementRow`),
  `connections/domain/banksync.py` (`NormalisedTransaction.original_amount: int | None = None`,
  `original_currency: str = ""`), `ledger/services/normalise.py` (`_UPDATE_FIELDS`,
  `_clear_changed` also compares the originals)
- Create: `ledger/migrations/0007_transaction_original_amount.py`
- Test: `tests/test_models.py`, `tests/ledger/test_normalise_files.py`

- [ ] **Step 1: Write failing tests:** a row with only one of the two set violates
  `txn_original_both_or_neither`; `original_currency == currency` violates
  `txn_original_differs`; opposite signs violate `txn_original_same_sign`; `"XXX1"` fails
  the currency check. Normalise test: changing only `original_amount` in a re-read clears
  `amount_reporting`.
- [ ] **Step 2:** FAIL. **Step 3:** implement; migration adds nullable/blank columns
  (`db_default` for the CharField) and the checks.
- [ ] **Step 4:** `uv run pytest tests/test_models.py tests/ledger -v`; `makemigrations --check` — PASS.
- [ ] **Step 5: Commit** `Keep a card purchase's own amount and currency`.

### Task 3.2: The FX stage uses the card's own amount

**Files:**
- Modify: `ledger/domain/fx.py` (`card_amount`), `ledger/services/fx.py`
- Test: `tests/ledger/domain/test_fx.py`, `tests/ledger/test_fx_stage.py`

**Interfaces:**
- Produces: `card_amount(amount: Money, original: Money | None, reporting: str) -> tuple[int, Decimal] | None`
  returning `(amount_reporting, implied_rate)` when `original.currency == reporting`.

- [ ] **Step 1: Write failing tests**
  - `card_amount(Money(-2000,"CHF"), Money(-1800,"GBP"), "GBP") == (-1800, Decimal("0.9000000000"))`.
  - JPY original: `card_amount(Money(-1000,"CHF"), Money(-1700,"JPY"), "JPY") == (-1700, Decimal("170.0000000000"))`.
  - Returns None for `original=None` and for an original in a third currency.
  - Stage test: a CHF row with a GBP original gets `amount_reporting=-1800`,
    `fx_source="card"`, no Frankfurter request for that row; with
    `@override_settings(REPORTING_CURRENCY="EUR")` the same row converts at the seeded
    ECB rate with `fx_source="ecb"`; a second run changes nothing.
- [ ] **Step 2:** FAIL. **Step 3:** implement; the implied rate is
  `(Decimal(original) / Decimal(amount)) × 10^(exp(from) − exp(to))` quantized to 10
  places, `ROUND_HALF_EVEN`. Card rows are converted before the ECB pass.
- [ ] **Step 4:** `uv run pytest tests/ledger -v` — PASS.
- [ ] **Step 5: Commit** `Use the card's own amount when it is in the reporting currency`.

### Task 3.3: UBS card CSV importer

**Files:**
- Create: `connections/connectors/files/ubs_card_csv.py`, `tests/fixtures/ubs_card_csv/*.csv`, `README.md`
- Modify: `connections/connectors/files/__init__.py` (register)
- Test: `tests/connections/test_ubs_card_csv.py`

**Fixture `card.csv`** (ISO-8859-1, `sep=;` line, the 13 headers of R§3, account number
`1234 5678 9012`, card `5100 00XX XXXX 0001`, currency CHF; trailing blank, `Total` and
sums lines):

| Purchase | Booked | Booking text | Amount | Orig. | Debit | Credit |
| --- | --- | --- | --- | --- | --- | --- |
| 03.10.2026 | 04.10.2026 | Café Zéro London | 18.00 | GBP | 20.00 | |
| 06.10.2026 | 07.10.2026 | Piata Mica Bucuresti | 230.00 | RON | 50.00 | |
| 08.10.2026 | 09.10.2026 | Kiosk Bern | 4.50 | CHF | 4.50 | |
| 08.10.2026 | 09.10.2026 | Kiosk Bern | 4.50 | CHF | 4.50 | |
| 11.10.2026 | 11.10.2026 | Payment received | 300.00 | CHF | | 300.00 |

- [ ] **Step 1: Write failing tests**
  - Detection: `card.csv` and a BOM + CRLF copy without the `sep=` line both detect; a
    Swisscard header does not.
  - Five rows; amounts `[-2000, -5000, -450, -450, +30000]`; booked/value dates as above;
    originals `(-1800,"GBP")`, `(-23000,"RON")`, none, none, none; descriptions keep the
    accents (`"Café Zéro London"`); account type `card`; no closing balance.
  - The two Kiosk rows get occurrences 0 and 1 and two different dedupe hashes.
  - `"1'234.50"` in `Debit` parses to `-123450`.
  - A row with both Debit and Credit is `Rejected("ambiguous_direction")`; neither is
    `bad_row`; the `Total` lines are not rows.
  - A header-only file raises `no_accounts`.
- [ ] **Step 2:** FAIL. **Step 3:** implement with stdlib `csv` (`delimiter=";"`),
  decoding `utf-8-sig` first and `latin-1` on failure. Account key from `Account number`.
- [ ] **Step 4:** PASS. **Step 5: Commit** `Import UBS card CSV exports`.

### Task 3.4: Swisscard CSV importer

**Files:**
- Create: `connections/connectors/files/swisscard_csv.py`, `tests/fixtures/swisscard_csv/*.csv`, `README.md`
- Modify: `connections/connectors/files/__init__.py`
- Test: `tests/connections/test_swisscard_csv.py`

**Fixture `card.csv`** (UTF-8, all fields quoted, the 12 headers of R§3, card
`3700 00**** *0002`): posted debit 03.10.2026 `Cafe Uno, LONDON` / merchant `Cafe Uno`
CHF `3.00`, foreign GBP `2.60`; posted debit 05.10.2026 CHF `12.40`, no foreign; posted
credit 07.10.2026 CHF `-10.00`; pending 09.10.2026 with blank `Currency` and `Amount`,
foreign GBP `5.00`.

- [ ] **Step 1: Write failing tests**
  - Three rows `[-300, -1240, +1000]`; merchant of the first is `"Cafe Uno"`, description
    `"Cafe Uno, LONDON"`; original `(-260, "GBP")` on the first only;
    `skipped["pending_skipped"] == 1`.
  - A `Debit` row with a negative amount, or a `Credit` row with a positive one, is
    `Rejected("amount_mismatch")`.
  - The same file saved with CRLF and a BOM parses identically.
- [ ] **Step 2:** FAIL. **Step 3:** implement. Account key from `Card number`.
- [ ] **Step 4:** PASS. **Step 5: Commit** `Import Swisscard CSV exports`.

### Task 3.5: The money test and acceptance checks for chunk 3

**Files:**
- Test: `tests/ledger/test_import_totals.py`
- Modify: `tests/acceptance/test_imports.py`, `tests/acceptance/fixtures/statements/`

- [ ] **Step 1: Write the money test** `test_ubs_month_totals`: import `mt940/statement.mt940`
  and `ubs_card_csv/card.csv` into one file connection (fixed `now`); seed
  `FxRate(currency="CHF", quote_currency="GBP", rate=Decimal("0.9"))` for every day
  2026-09-28…2026-10-31; run `fx`, `transfers`, `flow_kind` with no network. Assert the
  MT940 `REF0003` debit and the card's 300.00 credit form one `TransferPair` and both
  are `debt_repayment`; `totals(...)` for 2026-10 in GBP has `spend == 11655`
  (4095 grocer + 1800 card own GBP + 4500 + 405 + 405 + 450 fee), `income == 225032`
  (2500.00 × 0.9 + 0.35 × 0.9 rounded half-even = 225000 + 32), `unconverted == 0`.
- [ ] **Step 2:** run; if a figure disagrees, recompute by hand and fix the code, never the
  expected value, unless the README's arithmetic is wrong (say so in the commit).
- [ ] **Step 3: Acceptance** `test_card_csvs_on_staging`: both card fixtures import into a
  throwaway connection; after `fx`, every row with `original_currency == settings.REPORTING_CURRENCY`
  has `amount_reporting == original_amount` and `fx_source == "card"`; re-import adds none.
- [ ] **Step 4:** `make check` — PASS. **Commit** `Check card imports and their totals`.

---

## Chunk 4: PDF statements (M3-4)

### Task 4.1: PDF fixtures and the dependency

**Files:**
- Modify: `pyproject.toml`, `uv.lock` (`pdfplumber>=0.11.11` runtime; `fpdf2` in `dev`)
- Create: `tests/fixtures/alpian_pdf/make_fixtures.py`, `tests/fixtures/robinhood_pdf/make_fixtures.py`,
  the generated PDFs, and a `README.md` per folder with the figures below
- Test: `tests/connections/test_pdf_fixtures.py`

**Alpian `statement.pdf`**: IBAN `CH5604835012345678009`, period 2026-10-01 to
2026-10-31; Overview rows `CHF 100.00 50.00 30.00 120.00`, `EUR 0.00 0.00 0.00 0.00`,
`USD 10.00 0.00 0.00 10.00`; table "Account Transactions - CHF": `2026-10-05 2026-10-05
Incoming Payment / A. Example / 0.00 50.00 150.00`, `2026-10-20 2026-10-20 Outgoing Local`
(wrapped) `Payment / B. Example / 30.00 0.00 120.00`; 2 pages, the table on page 2.
Variants: `bad_total.pdf` (CHF end 121.00), `changed_header.pdf` (column "Amount"
instead of "Debit").

**Robinhood `statement.pdf`**: period `01/10/2026 to 31/10/2026`, masked account
`********0003`; Account Summary: Brokerage Cash Balance `$150.00 $200.00`, Deposit Sweep
Balance `$30.00 $34.56`, Total Securities `$900.00 $1,000.00`, Portfolio Value
`$1,080.00 $1,234.56`; an empty Account Activity page. Variant `bad_total.pdf`
(Portfolio Value `$1,234.57`).

- [ ] **Step 1:** write the generators (fonts: the built-in Helvetica; positions chosen so
  columns align as in R§3). Test `test_fixtures_are_current`: regenerating into a temp dir
  gives text (via `pdfplumber`) equal to the committed files' text.
- [ ] **Step 2:** `uv run python tests/fixtures/alpian_pdf/make_fixtures.py` and the
  Robinhood one; `uv run pytest tests/connections/test_pdf_fixtures.py -v` — PASS.
- [ ] **Step 3: Commit** `Generate synthetic PDF statements for the importers`
  (Ruling for `pdfplumber` in the PR summary).

### Task 4.2: Alpian PDF importer

**Files:**
- Create: `connections/connectors/files/alpian_pdf.py`; register it
- Test: `tests/connections/test_alpian_pdf.py`

- [ ] **Step 1: Write failing tests**
  - Detection: `statement.pdf` → `alpian_pdf`; the Robinhood fixture → not Alpian; a
    non-PDF → not Alpian.
  - Two accounts: CHF (`type="current"`, rows `[+5000, -3000]`, closing
    `(2026-10-31, 12000, "CHF")`) and USD (no rows, closing `(2026-10-31, 1000, "USD")`);
    no EUR account.
  - The wrapped type joins to `"Outgoing Local Payment"` and appears in the description.
  - `bad_total.pdf` → `balance_mismatch`; `changed_header.pdf` → `bad_file`.
  - A 21-page PDF (generated in the test) → `too_large`.
  - Account keys differ per currency and are stable across two parses.
- [ ] **Step 2:** FAIL. **Step 3:** implement with `pdfplumber.open(io.BytesIO(data))`,
  `page.extract_words()`, grouping words into rows by `top` and into columns by the
  header words' `x0`. Check Overview totals and every running balance.
- [ ] **Step 4:** PASS. **Step 5: Commit** `Import Alpian PDF statements`.

### Task 4.3: Robinhood PDF importer

**Files:**
- Create: `connections/connectors/files/robinhood_pdf.py`; register it
- Test: `tests/connections/test_robinhood_pdf.py`

- [ ] **Step 1: Write failing tests**
  - One account, `type="broker"`, currency USD, no rows, closing
    `(2026-10-31, 123456, "USD")`; `skipped["activity_ignored"] == 0`.
  - `bad_total.pdf` → `balance_mismatch`.
  - Date `31/10/2026` reads as 31 October (day first).
- [ ] **Step 2:** FAIL. **Step 3:** implement from page 1's words: the period line and the
  four Account Summary lines (closing column). **Step 4:** PASS.
- [ ] **Step 5: Commit** `Import Robinhood statement values`.

### Task 4.4: Acceptance checks for chunk 4

**Files:**
- Modify: `tests/acceptance/test_imports.py`, `tests/acceptance/fixtures/statements/`

- [ ] **Step 1:** `test_pdf_imports_on_staging`: in the deployed image, import both PDF
  fixtures into throwaway connections; Alpian gives 2 accounts, 2 rows and 2 snapshots;
  Robinhood gives 1 broker account and 1 snapshot; after `fx` both snapshots have
  `amount_reporting` set. This proves `pdfplumber` and its native wheels load in Cloud Run.
- [ ] **Step 2:** `make check` — PASS. **Commit** `Check PDF imports on staging`.

---

## Chunk 5: Manual valuations (M3-5)

### Task 5.1: Valuations make snapshots

**Files:**
- Modify: `insights/models.py` (`ManualValuation.clean`), `insights/admin.py`
  (`ManualValuationAdmin.save_model` / `delete_model` call the service)
- Create: `insights/services/__init__.py`, `insights/services/valuations.py`
- Test: `tests/insights/test_valuations.py`

**Interfaces:**
- Consumes: `ledger.services.snapshots.write_snapshot` (task 2.3).
- Produces: `snapshot_valuations(account_ids: Collection[int] | None = None) -> dict[str, int]`
  (counts `snapshots`, `removed`).

- [ ] **Step 1: Write failing tests**
  - `clean()` refuses an account on a BankSync connection and a currency other than the
    account's.
  - Saving a valuation of 12,345.67 GBP on 2026-10-31 through the admin writes
    `BalanceSnapshot(as_of=2026-10-31, amount=1234567, currency="GBP")` with
    `amount_reporting` set (reporting currency GBP).
  - Deleting it removes the snapshot. A provider account's snapshots are never touched.
  - `snapshot_valuations()` twice gives the same rows.
- [ ] **Step 2:** FAIL. **Step 3:** implement. **Step 4:** PASS.
- [ ] **Step 5: Commit** `Turn manual valuations into balance snapshots`.

### Task 5.2: The `valuations` stage and monthly reminders

**Files:**
- Create: `insights/stages.py` (`ValuationsStage`,
  `ValuationRemindersTask`), `ops/stages.py`, `spending/settings.py`
  (`VALUATION_REMINDER_DAY = int(os.environ.get("VALUATION_REMINDER_DAY", "1"))`),
  `infra/app/variables.tf` + the shared env in `infra/app/run.tf`
  (`valuation_reminder_day`, default 1)
- Modify: `insights/services/valuations.py` (`queue_valuation_reminders(*, today: date) -> int`)
- Test: `tests/insights/test_valuations.py`, `tests/ops/test_commands.py`

- [ ] **Step 1: Write failing tests**
  - `SYNC_STAGES` names are `ingest, normalise, balances, valuations, fx, transfers,
    flow_kind`; `DAILY_TASKS` names end with `valuation_reminders`.
  - `queue_valuation_reminders(today=date(2026,11,1))` queues one
    `Notification(type="pension_reminder", dedupe_key="valuation_reminder:<id>:2026-11")`
    per active manual account without a November valuation, and returns that count; a
    second call returns 0; an account with a valuation on 2026-11-01 gets none; with
    `VALUATION_REMINDER_DAY=5` nothing is queued on 2026-11-04.
- [ ] **Step 2:** FAIL. **Step 3:** implement. `terraform fmt -recursive infra`.
- [ ] **Step 4:** `make check` — PASS. **Step 5: Commit** `Run valuations in the sync and remind monthly`.

### Task 5.3: Acceptance checks for chunk 5

**Files:**
- Create: `tests/acceptance/test_valuations.py`
- Modify: `tests/acceptance/test_pipeline.py` (expected stage list)

- [ ] **Step 1:** `test_manual_valuation_on_staging`: a throwaway manual institution,
  connection and pension account in `settings.REPORTING_CURRENCY`; a valuation for
  yesterday; run `valuations` and `fx` for that connection; assert one snapshot with
  `amount_reporting == amount`; run `valuation_reminders` for a day in the next month
  twice and assert exactly one new notification for the account. Clean up.
- [ ] **Step 2:** the stage-list test expects the new order and `valuation_reminders`.
- [ ] **Step 3:** `make check` — PASS. **Commit** `Check manual valuations on staging`.
