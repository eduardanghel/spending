# Issue 238: clean up MT940 overlap duplicates and pin the import test's clock

Spec: GitHub issue #238 (triaged from Follow-ups #109 items 272, 273, 275, 276, 280).
Background: #210 made the MT940 importer drop the copies that overlapping statements in
one file repeat (`_new_rows` in `connections/connectors/files/mt940.py`). Files stored and
normalised before that still have extra rows in the ledger.

## Global Constraints

- Money is `int` minor units. Never `float`.
- Don't log transaction contents (merchant, amount, description) at INFO or above. The
  cleanup command prints and logs counts and ids only.
- No network in unit tests. Fixtures are synthetic: never real names, IBANs, account
  numbers or transactions. New MT940 fixtures go in `tests/fixtures/mt940/` and are listed
  in its README; the acceptance suite's copies go in `tests/acceptance/fixtures/statements/`.
- Acceptance tests that write rows skip on prod (`ENVIRONMENT == "prod"`) and work only in
  a `throwaway_import` institution, like the existing ones in `tests/acceptance/test_imports.py`.
- `make check` (ruff, format, mypy --strict, pytest) must pass.
- Commits: imperative title of at most 72 characters, a blank line, then 1-2 short
  paragraphs on why. End with `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`.

## Task 1: Let the import form take the import time, and pin it in the acceptance test

- [x] `ImportForm.run()` in `ledger/forms.py` takes a keyword-only `now: datetime | None = None`
  and passes it to `import_statement` (today it hard-codes `now=None`). The admin view keeps
  calling it without one.
- [x] `test_mt940_overlapping_statements_on_staging` in `tests/acceptance/test_imports.py`
  calls `form.run(now=NOW)` (NOW from `tests/acceptance/statements.py`), and its comment says
  why. No acceptance test of an import depends on today's date.
- [x] Unit test in `tests/ledger/` that runs that acceptance test function against the CI
  database with `django.utils.timezone.now` patched to a moment in 2028 (for example
  2028-06-01 12:00 UTC), using `pytest.mark.django_db(transaction=True)` and passing
  `django.db.connection` as `db_connection`. It must fail if `run()` ignores `now`
  (check this by temporarily reverting, then restore). A unit test of the form itself
  that `now` reaches the record's `fetched_at` also belongs here.

## Task 2: A command that finds and removes MT940 overlap duplicates

The pre-#210 parse kept every copy. A row's key then was its reference when unique in the
file, else a content key with an occurrence counted over the whole account in file order
(`occurrences`, `dedupe_hash`). So old files left two kinds of extra rows:
- overlap copies: a shared entry booked a second time under occurrence 1 (or more);
- shifted occurrences: a row with no reference but the same date, amount and description
  as a dropped copy had a higher occurrence then, so its old key is no longer produced.

Approach (Ruling: compare key sets rather than guess at row content - keys are what
normalise upserts on, so a key normalise no longer produces is exactly a row it will never
touch again - if wrong, rows are missed, never wrongly removed):
- [x] `connections/connectors/files/mt940.py`: a public `parse_keeping_copies(data) ->
  Statement` that parses as before #210, keeping every copy (same builder, a flag that skips
  `_new_rows`). `Mt940Importer.parse` is unchanged in behaviour.
- [ ] New service `ledger/services/copies.py`:
  - `find_copies(connection_ids: Sequence[int] = ()) -> CopiesReport`. For each file
    connection holding at least one `format == "mt940"` file record (limited to
    `connection_ids` if given): the **current keys** per account are the union, over every
    file record of the connection (any format), of `account_keys(account, rows)` for the
    rows `statement_rows(current parse, fetched_at, ...)` gives. The **old keys** per account
    are, over every mt940 record, for every row of `statement_rows(parse_keeping_copies(...),
    fetched_at, ...)`: its content key (`external_id=None`, its occurrence) and, if it has a
    reference, its reference key. Extras are the account's stored `Transaction`s whose
    `dedupe_hash` is in old keys minus current keys. A connection with a file that no longer
    parses is skipped whole and counted as `unreadable`, since its current keys are unknown.
  - The report holds per-connection counts and the extra rows' ids (no contents).
  - `remove_copies(report) -> counts`: in one transaction, delete the extra rows (their
    transfer pairs and refund links cascade), then re-run `TransfersStage` and
    `FlowKindStage` unscoped (no connection_ids, so a partner leg on another connection is
    re-paired) over `since`=min, `until`=max of the deleted rows' `booked_on`.
- [ ] Management command `ledger/management/commands/mt940_copies.py`: `--connection N`
  (repeatable), `--apply`. Without `--apply` it prints one line per connection with its
  counts and a total, changes nothing, and says it was a report. With `--apply` it removes
  them and prints the counts removed and the transfer stage's counts. INFO logs hold counts
  only.
- [ ] Fixture `tests/fixtures/mt940/overlap_shifted.mt940` (and its acceptance copy): one
  account, two overlapping statements. Statement 1: 10-02 C 2500,00 NTRF REF0101 salary,
  10-05 D 45,50 NMSC REF0102 bakery. Statement 2: the REF0102 bakery copy, then a NONREF
  10-05 D 45,50 NMSC with the identical description (a genuine second purchase). Balances
  must check per statement. Listed in the README.
- [ ] A test helper `plant_pre_210_rows(record_id)` in `tests/acceptance/statements.py`
  that books the rows the pre-#210 normaliser would have added for a stored mt940 record:
  it parses with `parse_keeping_copies`, keys the rows with `statement_rows` +
  `account_keys` against what is stored, and bulk-creates booked `Transaction`s for keys not
  yet stored (only normalise's own columns). Used by unit and acceptance tests.
- [ ] Adversarial unit tests (`tests/ledger/test_copies.py`): `overlap_in_one` and
  `overlap_shifted` imported, planted, found (exact ids), report-only changes nothing,
  `--apply` leaves exactly the rows and sum of amounts a single current import gives, and a
  later full re-normalise adds and changes nothing. Never removed: an entry repeated on
  purpose inside one statement (same date, amount, description, with and without a
  reference; `noref.mt940` and a new fixture if needed); rows of a clean current import;
  rows on a non-mt940 file connection; a connection with a file that no longer parses. A
  transfer pair on a deleted copy is re-made on the surviving row after `--apply`.
- [ ] Acceptance tests in `tests/acceptance/test_imports.py`: plant both cases through
  `import_statement` plus `plant_pre_210_rows` in a throwaway, run the command with
  `--connection <throwaway connection>` report-only (finds both, state unchanged), then with
  `--apply` (extras gone, rows and total equal a single import's: 4 rows and 213650 for
  `overlap_in_one`).

Approval: deleting real rows is approval category 5. The acceptance test applies only to
its own throwaway rows on staging. `--apply` must not run on prod until Eddie approves on
issue #238.
