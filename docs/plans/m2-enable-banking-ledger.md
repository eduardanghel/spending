# M2 BankSync + Core Ledger Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Sync the 10 UK/EU banks through BankSync every 6 hours, backfill 12 months,
and turn the raw data into transactions in the reporting currency (GBP today) with
transfers cancelled out, so the month's spend can be held against a statement.

> **Correction #101 (binding; overrides any task text below that disagrees).** Read
> S "Correction #101" and architecture section 4a first. Nothing about the world or
> about Eddie is hardcoded: no lists of cities, merchants, brands, descriptor prefixes,
> countries or currency exponents in code; use `pycountry`, `iso4217`, `zoneinfo`. The
> reporting currency is `settings.REPORTING_CURRENCY` and local dates use
> `settings.TIME_ZONE`. Wherever a task below says `amount_gbp`, `rate_to_gbp`,
> `to_gbp`, "GBP" (as the target) or "London", read `amount_reporting` +
> `reporting_currency`, `FxRate.rate` + `quote_currency`, `convert(money, rate,
> settings.REPORTING_CURRENCY)`, the reporting currency, and the local date. The schema
> and `convert` are already on `staging`. Tests that pin a conversion also run one case
> with a non-GBP reporting currency (`@override_settings(REPORTING_CURRENCY="EUR")`).

**Architecture:** Six sync stages (`ingest, normalise, balances, fx, transfers,
flow_kind`) run through the M1 runner. Only ingest and the FX rate fetch touch the
network. Everything that decides a number is a pure function in a `domain/` package,
and services do the loading and writing (architecture sections 3 and 5).

**Tech Stack:** Python 3.13, Django 6.1, Postgres 16, pytest-django, mypy strict, ruff,
import-linter, `httpx` (new runtime dependency, task 1.3), BankSync REST API,
Frankfurter v2 (ECB provider), Terraform.

**Spec:** `docs/specs/m2-enable-banking-ledger.md` (cited as S§n). Read it first,
especially section 4 (design), section 6 (edge cases), section 8 (acceptance criteria)
and section 10 (Rulings). Research with sources: `docs/research/m2-enable-banking-ledger.md`.

## Chunks

Each chunk is one PR and one issue (`m2-enable-banking-ledger.issues.json`). Run them in order.

| Chunk | Issue | Tasks | Delivers |
| --- | --- | --- | --- |
| 1 | M2-1 (#16) | 1.1–1.6 | Log redaction, schema expand, connector contract, generic ingest with isolation, run lock |
| 2 | M2-2 (#20) | 2.1–2.4 | BankSync client, connector, discovery, automatic backfill |
| 3 | M2-3 (#17) | 3.1–3.5 | Parser, merchant and country from provider fields, normalise and balances stages, the synthetic scenario |
| 4 | M2-4 (#18) | 4.1–4.4 | `convert` same-currency check, Frankfurter client, FX stage into the reporting currency, daily rates |
| 5 | M2-5 (#19) | 5.1–5.5 | Transfer matcher, transfers stage, flow-kind classifier and stage |
| 6 | M2-6 (#21) | 6.1–6.4 | Totals, `reconcile()`, the admin Reconciliation page |

Human issues: M2-H1 (the staging BankSync account; the M2-2 build doesn't wait for it, but its live checks do) and
M2-H2 (the prod statement check, after M2-6 ships to prod).

## Global Constraints

- Money is `int` minor units plus an ISO 4217 code. Never `float`. FX rates are `Decimal`.
  Round once, converting to the reporting currency (`settings.REPORTING_CURRENCY`, GBP
  today), with `ROUND_HALF_EVEN`, in `spending.money.convert` only.
- Every provider JSON body is parsed with `json.loads(text, parse_float=Decimal)`. Stored
  payloads hold those numbers as exact strings (`str(decimal)`).
- Read-only: the BankSync client may send only `GET` to `/v1/whoami`, `/v1/banks`,
  `/v1/banks/{bid}/accounts`, `/v1/banks/{bid}/accounts/{aid}/transactions` and
  `/v1/banks/{bid}/accounts/{aid}/balances`. Nothing else, ever.
- Never log merchant, amount, description, account number or a response body at INFO or
  above. Exceptions we raise ourselves subclass `spending.errors.SafeError` and carry only
  ids, codes and counts.
- The DB holds only `secret_ref`. The key's ref is `settings.BANKSYNC_SECRET_REF`.
- No network in unit tests: `httpx.MockTransport` plus synthetic fixtures in
  `tests/fixtures/banksync/` and `tests/fixtures/frankfurter/`. No real names, IBANs,
  account numbers or transactions anywhere.
- Migrations are expand-only and must work with the previous release's code.
- Dependency order `spending ← connections ← ledger ← insights ← ops`; `notify` is
  importable from `ledger` and `ops` only. Stage wrappers live in `ledger/stages.py`.
- Every stage is idempotent: running it twice over the same data leaves the same rows.
- Providers are data (architecture section 6, #91). No code, migration or acceptance test
  names a provider or looks an `Institution` up by a name written in code. Tests and the
  scenario create their own synthetic institutions; a fresh database has none.
- `make check` passes before every push. `terraform fmt -recursive infra` before pushing infra.
- No edits under `.github/workflows/` or `infra/bootstrap/`. If a chunk needs one, return
  `needs_approval` with the exact diff.
- Commits follow CLAUDE.md "Writing" (run `make hooks` first). Titles stay unique on a branch.
- "Today" is `timezone.localdate()`, in `settings.TIME_ZONE` (`Europe/London` today).
- Nothing about the world or Eddie is hardcoded (architecture section 4a, #101).
- Synthetic acceptance data lives under `tests/acceptance/fixtures/` (only `tests/acceptance/`
  ships in the image) and uses dates in March 2010, which no real row can have.

## Review Focus

1. **A BankSync row whose `amount` sign disagrees with `debitAmount`/`creditAmount`:** it must be rejected and the connection flagged, never stored with a guessed sign. Pinned in task 3.1 (`test_sign_disagreement_is_rejected`).
2. **A pending row that posts without `pendingTransactionId`:** the pending row must disappear on the next read of its window, not linger next to its posted twin. Pinned in task 3.3 (`test_pending_without_link_is_swept`).
3. **Two transfers competing for one inflow on different accounts:** neither may pair; all three legs go to review. Pinned in task 5.1 (`test_rival_inflows_on_two_accounts_are_ambiguous`).
4. **A Postgres constraint error on a row with a merchant in it:** the merchant must not reach any log line, because Postgres quotes the failing row. Pinned in task 1.1 (`test_db_error_message_is_redacted`).
5. **A sync started while another is running** (scheduler plus acceptance): the second must record `skipped` and touch nothing. Pinned in task 1.5 (`test_second_sync_is_skipped_while_locked`).

---

## Chunk 1: Pipeline groundwork (M2-1)

### Task 1.1: Redact exception messages in JSON logs

**Files:**
- Create: `spending/errors.py`
- Modify: `spending/logging.py` (`JsonFormatter.formatException`), `docs/architecture.md` §10, `docs/decisions.md`
- Test: `tests/test_logging.py`

**Interfaces:**
- Produces: `class SafeError(Exception)`: base for exceptions whose message holds only ids, codes and counts. Later tasks subclass it (`ConnectorError`, `NormaliseError`, `StageError`).
- `JsonFormatter.formatException(exc_info) -> str` keeps the standard traceback layout (so Error Reporting still parses it) but every exception in the chain that isn't a `SafeError` prints as `ModuleName.ClassName: <redacted>`.

- [x] **Step 1: Write the failing tests**

```python
def test_exception_message_is_redacted(capsys):
    logger = logging.getLogger("tests.redact")
    try:
        raise ValueError("CANARY-7f3a merchant text")
    except ValueError:
        logger.exception("boom")
    line = capsys.readouterr().out.strip().splitlines()[-1]
    record = json.loads(line)
    assert "CANARY-7f3a" not in line
    assert "ValueError: <redacted>" in record["stack_trace"]
    assert record["stack_trace"].startswith("Traceback (most recent call last):")


def test_safe_error_keeps_its_message(capsys): ...   # SafeError("connection 4: auth_failed") appears verbatim

def test_chained_cause_is_redacted_too(capsys): ...  # raise SafeError(...) from ValueError("CANARY") -> no CANARY

@pytest.mark.django_db
def test_db_error_message_is_redacted(capsys):
    # Insert a Transaction whose merchant is "CANARY-db" with currency "gbp" (fails
    # currency_check). Log the IntegrityError with logger.exception.
    # Assert "CANARY-db" not in the output and "IntegrityError: <redacted>" is.
```

- [x] **Step 2: Run them to verify they fail**

Run: `uv run pytest tests/test_logging.py -k "redact or safe_error" -v`
Expected: FAIL (the canary is printed).

- [x] **Step 3: Implement `SafeError` and the formatter change**

Build the text with `traceback.TracebackException(..., capture_locals=False)`, and
replace `exc_str` on each node of the chain (`__cause__`, `__context__`) when the
original exception isn't a `SafeError`. Existing M1 tests that assert on exception text
in `stack_trace` change to assert on the type; say why in the commit.

- [x] **Step 4: Run the logging tests**

Run: `uv run pytest tests/test_logging.py -v`
Expected: PASS

- [x] **Step 5: Amend architecture §10 and log the decision**

Add to §10: "JSON logs redact exception messages. Our own exceptions subclass
`spending.errors.SafeError` and carry only ids, codes and counts." Add a
`docs/decisions.md` row (issue #16) saying why: Postgres errors quote the failing row.

- [x] **Step 6: Commit** — `Redact exception messages in JSON logs`

### Task 1.2: Expand the schema for M2 and move banks to BankSync

**Files:**
- Modify: `connections/models.py`, `ledger/models.py`, `ops/models.py`, `connections/admin.py`, `ledger/admin.py`
- Create: `connections/migrations/0004_*.py` (schema), `connections/migrations/0005_banksync_institutions.py` (data), `ledger/migrations/0004_*.py`, `ops/migrations/0002_*.py`
- Test: `tests/test_models.py`, `tests/connections/test_banksync_migration.py`

**Interfaces:**
- Produces (S§4.2):
  - `ConnectorType.BANKSYNC = "banksync", "BankSync"` replaces `ENABLE_BANKING`.
  - `Connection.external_id = CharField(max_length=255, blank=True)` with
    `UniqueConstraint(fields=["institution", "external_id"], condition=~Q(external_id=""), name="connection_unique_external_id")`.
  - `Account.history_start = DateField(null=True, blank=True)`.
  - `RawRecord.normalised_at = DateTimeField(null=True, blank=True)`, plus
    `Index(fields=["kind", "normalised_at"], name="rawrecord_kind_normalised")`.
  - `Transaction.ReviewReason(TextChoices)`: `TRANSFER_AMBIGUOUS = "transfer_ambiguous"`,
    `TRANSFER_UNMATCHED = "transfer_unmatched"`; `Transaction.review_reason = CharField(max_length=30, choices=..., blank=True)`;
    `Transaction.flow_kind_locked = BooleanField(default=False)`.
  - `JobRun.Status.SKIPPED = "skipped", "Skipped"`.
- The data migration selects by type, never by name (#91): every institution whose
  `connector_type` is `enable_banking` or `simplefin` becomes `banksync`. Reverse sets
  `banksync` back to `enable_banking` (the simplefin split isn't kept; the previous
  release only displays the value). Notes are left alone. It's idempotent, and on a
  fresh database, which has no institutions, it changes nothing.
- *Correction (#91):* PR #92 built this task before the correction, with a name list.
  It must follow this version when it's brought in line.
- The `Connection` admin shows and edits `external_id`, so Eddie can attach a bank that
  discovery couldn't match (S§4.3). The `Account` admin can edit `type` and `is_active`.

- [x] **Step 1: Write the failing tests**

```python
@pytest.mark.django_db
def test_banksync_migration_moves_by_type():
    # Synthetic rows made before 0005: two old-type rows and one manual row.
    ...  # after 0005: both old-type rows are banksync, the manual row is untouched,
    ...  # and no row is enable_banking or simplefin. Names are invented.


def test_connection_external_id_unique_per_institution(): ...  # two blanks allowed, two "b-1" refused
def test_review_reason_defaults_blank_and_flow_kind_unlocked(): ...
```

Also a migration round-trip test with `MigrationExecutor`: migrate to `0004`, create a
synthetic `enable_banking` institution, migrate to `0005`, then back, and check its
`connector_type` each way.

- [x] **Step 2: Run them to verify they fail**

Run: `uv run pytest tests/test_models.py tests/connections/test_banksync_migration.py -v`
Expected: FAIL

- [x] **Step 3: Edit the models, run `uv run python manage.py makemigrations`, write the data migration, update the admin**

The old seed migration `0002_seed_institutions.py` is a no-op since #91 and stays so.
Replace every remaining `ENABLE_BANKING` / `enable_banking` reference in code (not in
old migrations). The Terraform `enable-banking-key` container stays (S Ruling 16).

- [x] **Step 4: Run the tests and `makemigrations --check`**

Run: `uv run pytest tests/test_models.py tests/connections -v && uv run python manage.py makemigrations --check --dry-run`
Expected: PASS, "No changes detected"

- [x] **Step 5: Commit** — `Expand the schema for BankSync and the M2 stages`

### Task 1.3: Connector contract and registry

**Files:**
- Create: `connections/connectors/__init__.py`, `connections/connectors/base.py`, `connections/connectors/registry.py`, `connections/domain/__init__.py`, `tests/fakes/__init__.py`, `tests/fakes/connector.py`
- Modify: `pyproject.toml` (add `httpx>=0.28.1,<0.30`; import-linter), `uv.lock`, `docs/architecture.md` §3 (allow `models.py` to import its own app's `domain/`, as `ledger/models.py` already does; M1 follow-up) and §6, `docs/decisions.md`
- Test: `tests/connections/test_registry.py`, `tests/test_no_floats.py`

**Interfaces:**
- Produces, in `connections/connectors/base.py`:

```python
@dataclass(frozen=True, slots=True)
class RawPayload:
    kind: str  # a RawRecord.Kind value
    payload: dict[str, Any]  # JSON-safe; numbers from providers as exact strings
    fetched_at: datetime
    account_external_id: str = ""  # "" for connection-level payloads


@dataclass(frozen=True, slots=True)
class AccountInfo:
    external_id: str
    name: str
    currency: str
    type: str | None  # an Account.Type value, or None when unknown


class ConnectorError(SafeError):
    def __init__(self, code: str, *, status: int | None = None, reference: str = "") -> None: ...

    code: str  # e.g. "auth_failed", "reauth_required" (S§4.3 table)


class SkipAccount(SafeError):  # 425 and similar: skip this account this run
    reason: str


class Connector(Protocol):
    def list_accounts(self) -> tuple[RawPayload, list[AccountInfo]]: ...
    def fetch_transactions(
        self, account_external_id: str, since: date, until: date
    ) -> RawPayload: ...
    def fetch_balance(self, account_external_id: str) -> RawPayload | None: ...
```

- `connections/connectors/registry.py`: `ConnectorFactory = Callable[[Connection], Connector]`;
  `register(connector_type: str, factory: ConnectorFactory) -> None`;
  `get_factory(connector_type: str) -> ConnectorFactory` (raises `KeyError`).
- `tests/fakes/connector.py`: `FakeConnector(accounts, windows, balances, errors)` that
  records calls, for the ingest tests.
- The architecture §6 protocol changes to the one above: transactions are fetched per
  account and date window (backfill needs windows), and balances per account. §6 also
  records two smaller departures: a provider's pure parsing lives in
  `connections/domain/<provider>.py` (BankSync's in `connections/domain/banksync.py`, not
  `normalise_banksync.py`, because it parses accounts and balances too), and BankSync
  discovery reads the key through `SecretStore` from `settings.BANKSYNC_SECRET_REF`,
  because no `Connection` (and so no `secret_ref`) exists yet when it runs. Add a
  `docs/decisions.md` row (#16) covering all three.
- import-linter: the "no Django in domain" contract lists `connections.domain` and
  `ledger.domain`, with a comment that every new `*/domain` package must be added (M1
  follow-up). `tests/test_no_floats.py` scans `connections/domain` too.

- [x] **Step 1: Write the failing tests** — `test_register_and_get`, `test_unknown_type_raises_keyerror`, `test_connector_error_message_is_code_and_status_only` (`str(ConnectorError("auth_failed", status=401, reference="r-1")) == "auth_failed (status 401, ref r-1)"`).
- [x] **Step 2: Run them to verify they fail** — `uv run pytest tests/connections/test_registry.py -v`, expect FAIL.
- [x] **Step 3: Implement; `uv add "httpx>=0.28.1,<0.30"`; update import-linter and the float scanner.**
- [x] **Step 4: Run** `uv run pytest tests/connections tests/test_no_floats.py -v && uv run lint-imports` — expect PASS and "Contracts: N kept, 0 broken".
- [x] **Step 5: Commit** — `Define the connector contract and registry`

Ruling for the PR: `httpx` is the client architecture §12 already names; it's maintained
by Encode, and `MockTransport` removes the need for `respx`.

### Task 1.4: Generic ingest with per-connection isolation

**Files:**
- Create: `connections/domain/windows.py`, `connections/services/__init__.py`, `connections/services/ingest.py`, `ledger/stages.py`, `ledger/services/__init__.py`, `ledger/services/failures.py`
- Modify: `ops/stages.py`, `ledger/pipeline.py` (add `StageError(SafeError)`), `docs/architecture.md` §5, `docs/decisions.md`
- Test: `tests/connections/test_windows.py`, `tests/connections/test_ingest.py`, `tests/ledger/test_ingest_stage.py`

**Interfaces:**
- `connections/domain/windows.py` (pure):

```python
@dataclass(frozen=True, slots=True)
class Window:
    since: date
    until: date
    backfill: bool


def plan_windows(
    *,
    today: date,
    history_start: date | None,
    since: date | None,
    lookback_days: int = 14,
    target_days: int = 365,
    window_days: int = 90,
) -> list[Window]: ...
```

  Rules (S§4.3): with `since`, one window `[since, today]`. Otherwise one incremental
  window `[today − lookback_days, today]`, then, while `history_start` is None or later
  than `today − target_days`, 90-day backfill windows going backwards from
  `history_start` (or from `today − lookback_days`), the last one clipped at
  `today − target_days`. Newest first.
- `connections/services/ingest.py`:

```python
@dataclass(frozen=True, slots=True)
class IngestOutcome:
    connection_id: int
    counts: dict[str, int]
    error: ConnectorError | None


def ingest_connection(
    connection: Connection, connector: Connector, *, today: date, since: date | None
) -> IngestOutcome: ...
def store_raw(connection: Connection, raw: RawPayload) -> bool: ...  # True if stored
```

  `ingest_connection` commits in steps, each in its own `transaction.atomic()`, so a long
  backfill keeps its progress when a later step fails: list accounts (store raw,
  upsert `Account` by `(connection, external_id)`; new accounts get the mapped type, or
  `current` with `is_active=False` and a WARNING naming the unknown type; existing
  accounts only update `name` and `currency`), then for each active account fetch each
  planned window and the balance. After a backfill window is stored it sets
  `history_start = window.since`. If a backfill window comes back with no rows and is
  older than the account's oldest transaction, it sets `history_start` to the target
  and counts `history_short`. `SkipAccount` counts `not_ready` and moves to the next
  account. A `ConnectorError` stops this connection and is returned in `error`.
  `store_raw` applies the "when a read is stored" rule in S§4.3 (compare `content_hash`
  with the newest record of the same kind and account on the same London day; `hash =
  sha256(content_hash + fetched_at.isoformat())`).
- `ledger/services/failures.py`: `record_connection_failure(connection_id: int, code: str, *, today: date) -> None`
  sets `status` (`expired` for `reauth_required`, else `error`), `last_error=code[:64]`,
  and `Notification.objects.get_or_create(dedupe_key=f"sync_issue:{id}:{code}:{today.isoformat()}", defaults={type: SYNC_ISSUE, payload: {connection_id, institution, code}})`.
  `record_connection_ok(connection_id, now)` sets `active`, clears `last_error`, sets `last_synced_at`.
- `ledger/stages.py`: `class IngestStage` with `name = "ingest"` and
  `__init__(self, factory_for: Callable[[Connection], Connector] | None = None)` (None
  means "use the registry"). `run(ctx)` picks connections (`ctx.connection_ids`, else
  every non-revoked connection whose institution has a registered connector type), calls
  `ingest_connection` for each, logs a failure at ERROR (`connection %s failed: %s`, id
  and code), records it, and returns `StageResult("ingest", ok=no failures, counts=summed)`.
  Also `PlaceholderStage(name)` returning `ok=True, counts={}` for `normalise`,
  `balances`, `fx`, `transfers`, `flow_kind` until their chunks replace them.
- `ops/stages.py`: `SYNC_STAGES = [IngestStage(), PlaceholderStage("normalise"), ...]` in S§4.1 order.

- [x] **Step 1: Write the failing tests**

```python
def test_plan_windows_incremental_only_when_backfilled():
    ws = plan_windows(today=date(2026, 11, 28), history_start=date(2025, 11, 1), since=None)
    assert ws == [Window(date(2026, 11, 14), date(2026, 11, 28), backfill=False)]


def test_plan_windows_first_run_backfills_365_days_in_90_day_steps():
    ws = plan_windows(today=date(2026, 11, 28), history_start=None, since=None)
    assert ws[0] == Window(date(2026, 11, 14), date(2026, 11, 28), False)
    assert [w.backfill for w in ws[1:]] == [True] * 4
    assert ws[-1].since == date(2025, 11, 28)
    # consecutive windows touch without gaps: ws[i+1].until == ws[i].since - 1 day


def test_plan_windows_resumes_from_history_start(): ...
def test_plan_windows_since_overrides_everything(): ...
```

DB tests with `FakeConnector`: `test_ingest_stores_raw_and_upserts_accounts`,
`test_identical_reread_same_day_stores_nothing`, `test_reread_sequence_a_b_a_stores_three`,
`test_unknown_account_type_is_inactive`, `test_existing_account_type_is_never_overwritten`,
`test_backfill_sets_history_start_per_window`, `test_failure_midway_keeps_earlier_windows_progress`
(the third window raises: the first two windows' raw records and `history_start` stay,
and the next run starts from there), `test_one_connection_failing_does_not_stop_the_next`
(two connections, first raises `ConnectorError("provider_unavailable")`: second syncs,
first is `error`, one notification, `StageResult.ok is False`),
`test_notification_once_per_day_per_code`, `test_reauth_required_marks_expired`.

- [x] **Step 2: Run them to verify they fail** — `uv run pytest tests/connections/test_windows.py tests/connections/test_ingest.py tests/ledger/test_ingest_stage.py -v`
- [x] **Step 3: Implement the above**
- [x] **Step 4: Run** the same command plus `uv run pytest tests/ops -v` — expect PASS.
- [x] **Step 5: Amend architecture §5 and log the decision.** Replace the "Each stage
  commits per connection" bullet with S§4.1's isolation rule: ingest commits per
  connection, step by step (accounts, each window, each balance), and a failure marks
  that `Connection` and the run moves on; stages that work across accounts (FX,
  transfers, flow kind) run in one `transaction.atomic()` each and a failure stops the
  run, because it's a bug, not a bank outage; a normalise rejection of one connection's
  payload still marks that connection. Also move balance snapshots from the `daily` list
  to the `balances` sync stage. Add a `docs/decisions.md` row (#16) saying why: transfer
  matching pairs legs across connections, so it can't commit per connection.
- [x] **Step 6: Commit** — `Ingest raw payloads one connection at a time`

### Task 1.5: One sync at a time, and smaller M1 loose ends

**Files:**
- Create: `ops/locks.py`
- Modify: `ops/services.py`, `ops/management/commands/sync.py`, `ops/management/commands/daily.py`, `gunicorn.conf.py` or `Dockerfile`, `.gitignore`
- Test: `tests/ops/test_locks.py`, `tests/ops/test_commands.py`, `tests/test_jobrun.py`

**Interfaces:**
- `ops/locks.py`: `@contextmanager def job_lock(name: str, *, wait_seconds: float = 0, poll: float = 1.0, sleep=time.sleep) -> Iterator[bool]`
  using `pg_try_advisory_lock(hashtext('job:' || name))` in a loop until it succeeds or
  `wait_seconds` pass; yields whether it got the lock; always unlocks.
- `run_job(name, stages, ctx, trigger, *, lock_wait: float = 0) -> JobRun`: without the
  lock it creates a `JobRun(status=SKIPPED, finished_at=now)`, logs WARNING
  `"%s skipped: another run holds the lock"` and returns it. Both commands take
  `--lock-wait SECONDS` (default 0) and exit 0 on `skipped`.
- `sync` also takes `--until YYYY-MM-DD`, passed to `StageContext.until`.

- [x] **Step 1: Write the failing tests** — `test_second_sync_is_skipped_while_locked` (hold `job_lock("sync")` on a second DB connection, call `sync`: one `JobRun(status="skipped")`, exit 0, no stage ran); `test_lock_wait_gets_the_lock_once_released`; `test_jobrun_pytest_returns_failure_code` (`spending.jobrun` main with `["pytest", <tmp file with a failing test>]` returns 1, with the proxy calls stubbed).
- [x] **Step 2: Run them to verify they fail** — `uv run pytest tests/ops tests/test_jobrun.py -v`
- [x] **Step 3: Implement.** Also: stop gunicorn's `Control server error: [Errno 13] Permission denied: '/home/app'` (M1 follow-up from #70) by giving the `app` user a writable home (`useradd --create-home`) or disabling the control server in `gunicorn.conf.py`, whichever gunicorn 27's docs support; and add `gha-creds-*.json` to `.gitignore`.
- [x] **Step 4: Run** `make check` — expect PASS.
- [x] **Step 5: Commit** — `Let only one sync or daily run at a time` (the gunicorn and `.gitignore` lines go in a separate commit, `Quiet gunicorn's control server and ignore CI credentials`).

### Task 1.6: Acceptance tests for chunk 1

**Files:**
- Create: `tests/acceptance/test_pipeline.py`
- Modify: `tests/acceptance/test_jobs.py` (pass `--lock-wait 600` so a scheduled run can't make it flaky)

- [x] **Step 1: Write the tests**
  - `test_sync_stage_order`: `[s.name for s in ops.stages.SYNC_STAGES] == ["ingest", "normalise", "balances", "fx", "transfers", "flow_kind"]`.
  - `test_no_old_connector_types`: no institution has `connector_type` `enable_banking`
    or `simplefin`. It names no provider.
  - `test_lock_skips_a_second_run`: hold `job_lock("sync")` on a separate connection, run `sync --trigger acceptance`, assert one `skipped` JobRun, then delete it.
  - `test_redacted_exception_reaches_the_log`: generate `token = "ZZCANARY" + uuid4().hex`, raise and `logger.exception` a `ValueError(token)`, and print `canary(reversed)=` + `token[::-1]` so the verifier can search for the token without the test itself writing it.
- [x] **Step 2: Run locally against the dev DB** — `uv run pytest -c tests/acceptance/pytest.ini tests/acceptance/test_pipeline.py` with `API_URL` and `DATABASE_URL` set. Expected: PASS.
- [x] **Step 3: Commit** — `Check the stage list, the lock and log redaction on staging`

The verifier then runs `gcloud logging read` for the reversed-back token (expect zero
entries) and for the `<redacted>` entry (expect one, with `stack_trace`).

---

## Chunk 2: BankSync connector (M2-2)

### Task 2.1: The BankSync HTTP client

**Files:**
- Create: `connections/connectors/banksync.py` (client part), `tests/fixtures/banksync/README.md`
- Modify: `spending/settings.py` (`BANKSYNC_SECRET_REF`, `BANKSYNC_REQUESTS_PER_MINUTE`, default 8), `.env.example`, `infra/app/variables.tf`, `infra/app/main.tf` (`job_env` gets `BANKSYNC_REQUESTS_PER_MINUTE = var.banksync_requests_per_minute`), `infra/envs/staging.tfvars` (8), `infra/envs/prod.tfvars` (18)
- Test: `tests/connections/test_banksync_client.py`

**Interfaces:**

```python
class BankSyncClient:
    BASE_URL = "https://api.banksync.io"
    def __init__(self, http: httpx.Client, api_key: str, *, requests_per_minute: int,
                 clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep, max_retries: int = 3) -> None: ...
    def get(self, path: str, params: Mapping[str, str] | None = None) -> BankSyncResponse: ...

@dataclass(frozen=True, slots=True)
class BankSyncResponse:
    body: dict[str, Any]   # Decimals already turned into str
    cache: str             # X-BankSync-Cache or ""
    age: int | None        # Age header

def make_http_client() -> httpx.Client   # base_url, timeout Timeout(30, connect=10)
```

- `get` refuses (raises `ValueError`) any `path` that doesn't fullmatch one of the five
  allowed patterns, and only ever sends `GET`.
- Spacing: waits until `60 / requests_per_minute × 1.1` seconds have passed since the
  previous request. 429: sleep `min(int(Retry-After or 60), 120)` and retry, at most
  `max_retries` times, then `ConnectorError("rate_limited", status=429)`.
- Status mapping per S§4.3. 409 bodies are read for `recovery.action` and `code`:
  `reconnect`/`reauth_required` gives `ConnectorError("reauth_required")`,
  `restart_pagination` gives `RestartPagination(SafeError)`. 425 gives
  `SkipAccount("not_ready")`. 501 gives `NoBalance(SafeError)`. Network errors and
  timeouts give `provider_unavailable`. A 2xx body that isn't an object with
  `success: true` gives `bad_response`. Error text never includes the body.
- `_jsonable(value)`: recursively converts `Decimal` to `str`.

- [x] **Step 1: Write the failing tests** with `httpx.MockTransport` and a fake clock:
  `test_only_allowed_get_paths` (every write path from R§1 raises before any request;
  the transport records zero requests), `test_requests_are_spaced`,
  `test_429_waits_retry_after_then_succeeds`, `test_429_three_times_is_rate_limited`,
  parametrised `test_status_mapping` over every row of the S§4.3 table,
  `test_amounts_parsed_as_decimal_then_stored_as_exact_strings`
  (`{"amount": 19.99}` becomes `"19.99"`, and `0.1` stays `"0.1"`),
  `test_error_message_has_no_body` (a 500 whose body contains `"CANARY"`: `str(err)` has no CANARY).
- [x] **Step 2: Run them to verify they fail** — `uv run pytest tests/connections/test_banksync_client.py -v`
- [x] **Step 3: Implement**, plus the settings, Terraform variable (with a `validation` of 1..30) and tfvars.
- [x] **Step 4: Run** the tests and `terraform fmt -recursive infra` — expect PASS.
- [x] **Step 5: Commit** — `Add a rate-limited, read-only BankSync client`

### Task 2.2: The BankSync connector

**Files:**
- Modify: `connections/connectors/banksync.py` (connector part)
- Create: `connections/domain/banksync.py` (account parsing only in this task), `tests/fixtures/banksync/{banks,accounts,transactions_page1,transactions_page2,transactions_empty,balances,error_409_reauth,error_409_restart}.json`
- Test: `tests/connections/test_banksync_connector.py`, `tests/connections/domain/test_banksync_accounts.py`

**Interfaces:**
- `class BankSyncConnector` implementing `Connector` (task 1.3): `__init__(self, client: BankSyncClient, bank_id: str)`.
  - `list_accounts()` → `RawPayload(kind="accounts", payload={"source": "banksync", "bank_id", "body"})` and the parsed `AccountInfo` list.
  - `fetch_transactions(aid, since, until)` follows `meta.cursor` while `meta.hasMore`,
    keeping `from`/`to`; on `RestartPagination` it starts the window again once, then
    `ConnectorError("pagination_failed")`. Returns one envelope `RawPayload(kind="transactions", account_external_id=aid, payload={"source": "banksync", "bank_id", "account_id", "from", "to", "content_hash", "pages": [...data arrays...], "cache": [...], "age": [...]})`.
  - `fetch_balance(aid)` → `RawPayload(kind="balances", ...)` with `content_hash`, or `None` on `NoBalance`.
- `connections/domain/banksync.py`: `ACCOUNT_TYPES: dict[str, str]` (S§4.3 table, keys
  case-folded with `-`, `_` and spaces collapsed), `parse_accounts(body: Mapping[str, Any]) -> list[AccountInfo]`,
  `content_hash(envelope: Mapping[str, Any]) -> str` (SHA-256 of canonical JSON without `cache`, `age`, `content_hash`).
- Fixtures are synthetic and shaped exactly like R§1's schemas. The README says that
  BankSync always sends a transaction `id`, so the content-hash `occurrence` path is
  unused for BankSync (M1 follow-up on `occurrence` ordinals).

- [x] **Step 1: Write the failing tests** — `test_window_follows_cursor_into_one_envelope`, `test_restart_pagination_once_then_fails`, `test_content_hash_ignores_cache_headers`, `test_501_balance_is_none`, `test_account_type_mapping` (parametrised: `"Checking"`→current, `"credit card"`→card, `"CREDIT_CARD"`→card, `"Mortgage"`→loan, `"crypto"`→None).
- [x] **Step 2: Run them to verify they fail**
- [x] **Step 3: Implement**
- [x] **Step 4: Run** `uv run pytest tests/connections -v` — expect PASS.
- [x] **Step 5: Commit** — `Fetch BankSync accounts, transaction windows and balances`

### Task 2.3: Discovery and wiring into the sync

**Files:**
- Create: `connections/services/banksync_discovery.py`
- Modify: `connections/models.py` and a new `connections/migrations/00NN_*.py` (`Institution.external_id`, blank `country`, `is_investing`), `connections/admin.py` (edit all three), `connections/domain/banksync.py` (status mapping), `connections/connectors/registry.py` (register `banksync`), `ledger/stages.py` (`IngestStage` runs discovery first when `ctx.connection_ids` is empty)
- Test: `tests/connections/test_banksync_discovery.py`, `tests/ledger/test_ingest_stage.py`

**Interfaces:**
- Schema (S§4.2, expand-only): `Institution.external_id = CharField(max_length=255,
  blank=True, db_default="")` with `UniqueConstraint(fields=["connector_type",
  "external_id"], condition=~Q(external_id=""), name="institution_unique_external_id")`;
  `Institution.country` gets `blank=True`, and `institution_country_iso3166` becomes
  `Q(country="") | Q(country__regex=r"^[A-Z]{2}$")`; `Institution.is_investing =
  BooleanField(default=False, db_default=False)`, shown and edited in the admin (S§4.7).
- `connections/domain/banksync.py`: no table of bank names (#91);
  `connection_status(connection_status: Mapping[str, Any] | None) -> tuple[str, str]` → `(Connection.Status value, last_error)`.
- `connections/services/banksync_discovery.py`:

```python
@dataclass(frozen=True, slots=True)
class DiscoveryResult:
    connection_ids: list[int]
    created: int  # connections
    institutions_created: int
    revoked: int


def discover(client: BankSyncClient, *, secret_ref: str) -> DiscoveryResult: ...
```

  Applies S§4.3 "Discovery": find the institution by `institutionId`, else adopt a
  blank-id one of the same name (lowest id), else create it with a blank country (WARNING +
  count; a taken name gets the `institutionId`, else the bank `id`, appended and is cut to
  fit),
  then create the connection,
  status from `connectionStatus`, `revoked` for missing banks (never deletes).
- `IngestStage.run`, for BankSync: read the key once with `get_secret_store().read(settings.BANKSYNC_SECRET_REF)`;
  on `SecretNotFound` log WARNING "BankSync not configured" and return `ok=True,
  counts={"skipped_unconfigured": 1}`. Build one `BankSyncClient` for the run (shared
  spacing). Run `discover` only when `ctx.connection_ids` is empty (the acceptance
  scenario passes its own ids, so it never revokes real connections). A
  `ConnectorError` from discovery is an `auth_failed`-style failure for every BankSync
  connection. When `IngestStage` was built with an explicit `factory_for` (the
  acceptance scenario and tests), it reads no key and runs no discovery.

- [x] **Step 1: Write the failing tests** — `test_unknown_bank_gets_an_institution_and_is_synced` (a name the code has never seen; blank country), `test_same_name_different_institution_ids_get_two_institutions` (with the second name suffixed), `test_blank_id_institution_with_same_name_is_adopted`, `test_rediscovery_creates_nothing`, `test_missing_institution_id_falls_back_to_name`, `test_taken_name_without_institution_id_gets_bank_id_suffix`, `test_disconnected_bank_marks_error_with_code`, `test_missing_bank_is_revoked_then_restored`, `test_missing_key_skips_cleanly`, `test_explicit_connection_ids_skip_discovery`.
- [x] **Step 2: Run them to verify they fail**
- [x] **Step 3: Implement**
- [x] **Step 4: Run** `make check` — expect PASS.
- [x] **Step 5: Commit** — `Discover BankSync banks and sync them on schedule`

### Task 2.4: Acceptance tests for chunk 2

**Files:**
- Create: `tests/acceptance/test_banksync_live.py`

- [x] **Step 1: Write the tests** (shapes and counts only, never merchants or amounts)
  - `test_staging_key_scopes_are_known`: `GET /v1/whoami` with the staging key: `authMethod == "apiKey"`, `banks:read` is held, every scope is in BankSync's documented scope list (write scopes allowed, per Eddie on #20), and `planTier` is one of `standard`, `professional`, `business`, `enterprise`.
  - `test_live_sync_ingests`: `call_command("sync", "--trigger", "acceptance", "--lock-wait", "600")`; then at least one `Connection` with `institution__connector_type="banksync"` and status `active`, at least one active `Account` on it, `RawRecord`s of kinds `accounts`, `transactions` and `balances` for it, and every active account has `history_start` set. Failure messages say "link one low-traffic account in the staging BankSync workspace (issue M2-H1)" when there are no banks.
  - `test_ingest_counts_have_no_rate_limit`: the newest acceptance `JobRun`'s ingest entry has no `rate_limited` count.
- [x] **Step 2: Run** against staging-like settings locally where possible; otherwise note in the PR that they run on staging only.
- [x] **Step 3: Commit** — `Check the live BankSync sync on staging`

---

## Chunk 3: Normalise and balances (M2-3)

### Task 3.1: Parse BankSync transaction windows

**Files:**
- Modify: `spending/money.py` (add `minor_units`), `connections/domain/banksync.py`
- Create: `tests/fixtures/banksync/parse_cases.json`
- Test: `tests/test_money.py`, `tests/connections/domain/test_banksync_parse.py`

**Interfaces:**
- `spending.money.minor_units(value: Decimal, currency: str) -> int`: exact conversion;
  `ValueError` if not finite or if it has more decimal places than the exponent allows
  after `normalize()`. `minor_units(Decimal("19.990"), "GBP") == 1999`;
  `minor_units(Decimal("19.999"), "GBP")` raises; `minor_units(Decimal("1500"), "JPY") == 1500`;
  `minor_units(Decimal("1.234"), "KWD") == 1234`.
- `connections/domain/banksync.py`:

```python
@dataclass(frozen=True, slots=True)
class NormalisedTransaction:
    external_id: str
    booked_on: date
    amount: int
    currency: str
    description: str
    merchant_raw: str
    pending: bool
    pending_of: str | None


@dataclass(frozen=True, slots=True)
class Rejected:
    index: int
    reason: str  # ambiguous_direction | amount_mismatch | bad_precision | bad_row


@dataclass(frozen=True, slots=True)
class ParsedWindow:
    account_external_id: str
    since: date
    until: date
    rows: list[NormalisedTransaction]
    rejected: list[Rejected]


def parse_window(envelope: Mapping[str, Any]) -> ParsedWindow: ...
```

  Rules in S§4.4 "Direction, not trust", "Minor units", "Dates", "Text". Numbers arrive
  as strings (task 2.1) or `Decimal`; `Decimal(str(x))` either way, and a `float`
  raises `bad_row`. `index` counts across pages.

- [x] **Step 1: Write the failing tests** — table-driven from `parse_cases.json`, at least: debit row → negative; credit row → positive; `test_sign_disagreement_is_rejected` (`amount "-12.34"`, `debitAmount "0"`, `creditAmount "12.34"` is accepted as +1234 only if `abs` agrees; `amount "12.30"` with `debitAmount "12.34"` is `amount_mismatch`); both set → `ambiguous_direction`; both zero → amount 0; `"19.999"` GBP → `bad_precision`; JPY and KWD; `date` with a time part keeps the calendar date; missing `id` → `bad_row`; `pendingTransactionId` → `pending_of`; `merchantName` preferred over `description` for `merchant_raw`.
- [x] **Step 2: Run them to verify they fail**
- [x] **Step 3: Implement**
- [x] **Step 4: Run** `uv run pytest tests/test_money.py tests/connections/domain -v` — PASS.
- [x] **Step 5: Commit** — `Parse BankSync windows without trusting the amount's sign`

### Task 3.2: Merchant and country from the provider's fields

(Rewritten for correction #101. An earlier version of this task cleaned descriptors
with hand-written prefix, brand and city lists and parsed country codes out of the
descriptor; that is withdrawn.)

**Files:**
- Create: `ledger/domain/merchant.py`, `ledger/domain/country.py`
- Modify: `pyproject.toml` / `uv.lock` (add `pycountry`, with a Ruling), the import-linter
  contract if needed (domain may import pure reference-data packages, architecture §3)
- Test: `tests/ledger/domain/test_merchant.py`, `tests/ledger/domain/test_country.py`

**Interfaces:**
- `merchant_name(merchant_raw: str) -> str`: whitespace collapsed, nothing else changed,
  truncated to the column length. `merchant_raw` is already `merchantName` or the
  description (task 3.1). Never empty for non-blank input.
- `country_code(value: str | None) -> str`: `pycountry.countries.lookup` on the
  provider's location value (alpha-2, alpha-3, numeric or name), returning alpha-2; ""
  for `None`, blank or unrecognised. A connector's parser passes a location only from a
  field its provider documents. BankSync documents none (R§1), so BankSync rows get ""
  and the function serves later connectors. Don't invent field names. No descriptor
  parsing, no fallback to the institution's country.

- [x] **Step 1: Write the failing tests** — merchant: whitespace collapse; a long value
  truncated; blank stays blank. Country: `"FR"`, `"FRA"`, `"250"` and `"France"` give
  `"FR"`; `"gb"` gives `"GB"`; `"Atlantis"`, `""` and `None` give `""`. A test asserts
  `ledger/domain/merchant.py` and `country.py` hold no list or set literal of
  place, merchant or country names.
- [x] **Step 2–4:** fail, implement, pass (`uv run pytest tests/ledger/domain -v`).
- [x] **Step 5: Commit** — `Take merchant and country from the provider's own fields`

### Task 3.3: The normalise stage

**Files:**
- Create: `ledger/services/normalise.py`
- Modify: `ledger/stages.py` (`NormaliseStage` replaces the placeholder), `ledger/pipeline.py` (`NormaliseError(SafeError)`), `ops/stages.py`
- Test: `tests/ledger/test_normalise.py`

**Interfaces:**
- `normalise(ctx: StageContext, *, today: date) -> StageResult`. Selects
  `RawRecord(kind="transactions")` with `normalised_at IS NULL` (or, with `ctx.since`,
  every record whose envelope `to >= since`), limited to `ctx.connection_ids` when
  given, ordered by `fetched_at, id`. For each record: `parse_window`, then steps 1–6 of
  S§4.4, inside one `transaction.atomic()` per record. Rejections are counted
  `rejected_<reason>`, logged at WARNING (`raw record %s row %s rejected: %s`), and the
  connection is recorded as failed (`normalise:<reason>`) via task 1.4's
  `record_connection_failure`; the stage's `ok` is then False.
- Counts: `records`, `upserted`, `changed`, `pending_replaced`, `pending_swept`, `rejected_*`.

- [x] **Step 1: Write the failing tests** (DB): `test_upsert_is_idempotent` (normalise the same record twice, by resetting `normalised_at`: same rows, same ids); `test_changed_amount_clears_the_conversion_and_auto_pair` (and keeps a manual pair); `test_pending_replaced_by_posted_link`; `test_pending_without_link_is_swept`; `test_booked_rows_are_never_swept`; `test_rerun_with_since_in_fetch_order_ends_in_latest_state` (records A (pending) then B (posted): reprocessing both with `since` leaves only the posted row); `test_rejected_row_marks_connection_but_keeps_others`; `test_merchant_and_country_from_provider_fields` (no location field gives a blank country, never the institution's); `test_flow_kind_and_review_fields_untouched`.
- [x] **Step 2–4:** fail, implement, pass (`uv run pytest tests/ledger -v`).
- [x] **Step 5: Commit** — `Turn stored BankSync windows into transactions`

### Task 3.4: The balances stage

**Files:**
- Create: `ledger/services/balances.py`
- Modify: `connections/domain/banksync.py` (`parse_balance`), `ledger/stages.py`, `ops/stages.py`
- Test: `tests/connections/domain/test_banksync_parse.py`, `tests/ledger/test_balances.py`

**Interfaces:**
- `parse_balance(envelope: Mapping[str, Any], *, fetched_at: datetime, default_currency: str) -> ParsedBalance | None`
  with `ParsedBalance(account_external_id: str, as_of: date, amount: int, currency: str)`;
  `as_of` is the local date (`settings.TIME_ZONE`) of `balanceAsOf`, else `retrievedAt`,
  else `fetched_at`.
- `snapshot_balances(ctx: StageContext) -> StageResult`: unprocessed (or windowed)
  balances records in `fetched_at` order, `update_or_create` on `(account, as_of)`;
  `card`/`loan` store `−abs(amount)`; a snapshot already in the reporting currency sets
  `amount_reporting = amount` and `reporting_currency`, other currencies leave both empty
  for the FX stage. Marks `normalised_at`.

- [x] **Step 1: Write the failing tests** — `test_card_balance_is_negative`, `test_newest_record_of_the_day_wins`, `test_unchanged_balance_still_gets_a_daily_snapshot` (with task 1.4's store rule), `test_eur_snapshot_waits_for_fx`.
- [x] **Step 2–4:** fail, implement, pass.
- [x] **Step 5: Commit** — `Snapshot balances from stored BankSync reads`

### Task 3.5: The synthetic scenario and chunk 3 acceptance tests

**Files:**
- Create: `tests/acceptance/fixtures/banksync_month/scenario.json`, `tests/acceptance/fixtures/banksync_month/expected.json`, `tests/acceptance/scenario.py`, `tests/acceptance/test_scenario.py`, `tests/acceptance/test_ledger_live.py`
- Test: `tests/test_scenario_harness.py` (runs the harness against the local test DB in CI, so it's proven before staging)

**Interfaces:**
- `tests/acceptance/scenario.py`:

```python
@dataclass
class Scenario:
    connection_ids: tuple[int, ...]
    account_ids: dict[str, int]  # scenario key ("A".."E") -> Account.id
    canary: str  # "ZZCANARY" + uuid hex, substituted into "{canary}"

    def run_round(self, n: int) -> list[StageResult]: ...  # ingest round n, then every later stage
    def rerun_stages(self) -> list[StageResult]: ...  # every stage after ingest, same window


@contextmanager
def scenario(path: Path) -> Iterator[Scenario]: ...
```

  `scenario()` takes `job_lock("sync", wait_seconds=600)`, creates five `Connection`s
  (`status="pending"`, `external_id=f"acceptance-{uuid}-{key}"`) on five throwaway
  synthetic institutions it creates itself (`name=f"Acceptance {key} {uuid}"`,
  `connector_type="banksync"`, and the country `scenario.json` gives each), their accounts with `history_start=2010-03-01`, and seeds
  the scenario's `FxRate` rows; it serves the scenario through `BankSyncConnector` on an
  `httpx.MockTransport`, calls stages with `StageContext(connection_ids=..., since=date(2010, 3, 1), until=date(2010, 3, 12))`,
  and in `finally` deletes, in order: transfer pairs, transactions, snapshots, raw
  records, notifications whose `dedupe_key` names those connections, accounts,
  connections, the scenario's institutions, and the seeded `FxRate` rows. It never
  relies on any provider already being in the database (#91). Stages that don't exist yet are skipped
  by name, so the harness works from chunk 3 on. Every stage after ingest must touch
  only rows of `ctx.connection_ids` when it's set (FX and transfers included), so live
  staging rows never reach the harness's failing FX transport or pair with scenario legs.
- **The scenario** (`scenario.json`, two ingest rounds; all dates March 2010; FX seeded
  for every weekday from 2010-02-22 to 2010-03-05 at EUR 0.88000 / RON 0.21500, and
  2010-03-08..12 at EUR 0.90000 / RON 0.21500, so the FX stage never needs to fetch;
  the harness gives `FxStage` a transport that fails the test if it's called). Accounts, each on its own synthetic institution: A current GBP (country GB), B card
  GBP (GB), C current EUR (FR), D current RON (RO), E savings GBP (GB). The descriptors
  below are invented text; nothing in the code knows them.

| # | Acct | Date | Amount | Descriptor | Expected kind / pair |
| --- | --- | --- | --- | --- | --- |
| 1 | A | 03-01 | +2,500.00 | ACME LTD SALARY | income |
| 2 | A | 03-02 | −45.67 | CARD PAYMENT TO TESCO STORES 2041 LONDON GB | spend, merchant "Tesco Stores" |
| 3 | A | 03-02 | −3.20 | COSTA COFFEE | spend (not fee) |
| 4 | A | 03-03 | −2.00 | MONTHLY ACCOUNT FEE | fee |
| 5 | B | 03-02 | −12.34 | SQ *BLUE BOTTLE PARIS FR | spend, country FR |
| 6 | B | 03-04 | −100.00 | AMAZON.CO.UK | spend |
| 7 | B | 03-08 | +20.00 | AMAZON.CO.UK | refund |
| 8 | A→B | 03-05 / 03-08 | −300.00 / +300.00 | CARD ACCOUNT PAYMENT / PAYMENT RECEIVED THANK YOU | pair, debt_repayment |
| 9 | A→C | 03-03 / 03-04 | −500.00 GBP / +562.50 EUR | TRANSFER TO EUR ACCOUNT / VIREMENT RECU | pair (GBP 500.00 vs 495.00 = 1%), transfer |
| 10 | C | 03-05 | −30.00 EUR | PAIEMENT CB 0503 CARREFOUR CITY {canary} | spend, `amount_gbp` −2640 |
| 11 | D | 03-06 (Sat) | −15.00 RON | PLATA LA MEGA IMAGE 0123 | spend, Friday's rate, `amount_gbp` −322 (−322.5 half-even) |
| 12 | A→E ×2 | 03-09 | −50.00 / +50.00, twice | TRANSFER TO SAVINGS / TRANSFER FROM CURRENT | two pairs (interchangeable), saving_investing |
| 13 | A, E | 03-02 / 03-08 | −75.00 / +75.00 | GIFT SHOP / CREDIT | no pair (6 days); spend / income |
| 14 | A; E; B | 03-10 | −40.00; +40.00; +40.00 | TRANSFER; CREDIT; PAYMENT RECEIVED | all three `transfer_ambiguous`; spend / income / debt_repayment |
| 15 | A | 03-11 → 03-12 | −9.99 | NETFLIX | round 1 pending `p1`; round 2 booked with `pendingTransactionId: p1` |
| 16 | A | 03-11 | −15.00 | UBER | round 1 pending `p2`; absent in round 2 (swept) |
| 17 | E | 03-12 | +1.23 | INTEREST PAID | interest |
| 18 | B | 03-12 | −4.56 | INTEREST CHARGED | interest (counts as spend) |

  Balances: round 1 reports `balanceAsOf` 2010-02-28, round 2 2010-03-12. Opening
  A 1,000.00, B owed 500.00, C 0.00, D 100.00 RON, E 1,000.00. Closing is opening plus
  the account's booked rows, except D, which reports 80.00 RON (true 85.00) so the
  drift check has something to find.
- **Correction #101 for this table:** expected merchants are the descriptor (or
  `merchantName`) as sent, whitespace collapsed, so row 2's merchant is the whole
  descriptor, not "Tesco Stores". Expected countries are blank for every BankSync row,
  row 5 included. Descriptors should be invented names, not real brands.
- `expected.json` holds, per row, `amount`, `currency`, `status`, `merchant` (where the
  table names one) and `country` for chunk 3; chunks 4–6 add `amount_gbp`, kinds, pairs,
  review reasons and totals. **Totals** (chunk 6): spend £322.38 (32,238 minor units with GBP as the reporting currency; it was £302.38 until task 5.5 made row 7 a repayment under review), income
  £2,616.23 (261,623), drift 0 on A, B, C and E, and −500 (RON minor) on D. These are
  hand-computed from the table; if the builder's arithmetic disagrees, the PR must say
  which row and why before changing a number.

- [x] **Step 1: Write `scenario.json`, `expected.json`, the harness, and `tests/test_scenario_harness.py`** (runs both rounds on the CI database and asserts chunk 3's expectations).
- [x] **Step 2: Write the acceptance tests**
  - `test_scenario_normalises_as_expected`: rounds 1 and 2, then every expected chunk-3 field per row; rows 15 and 16 leave exactly one booked NETFLIX row and no UBER row.
  - `test_scenario_rerun_changes_nothing`: snapshot all scenario rows, `rerun_stages()`, compare.
  - `test_live_rows_have_no_rejections` (`test_ledger_live.py`): after `sync`, the newest acceptance JobRun's normalise counts have no `rejected_*` key, at least one live account has a `Transaction`, and every live account whose stored windows hold a booked row has one. An account the provider sends nothing for, such as a newly linked brokerage, may stay empty.
  - `test_live_pending_rows_have_no_posted_twin`: no booked row's raw `pendingTransactionId` equals a still-pending row's `external_id` on the same account (join through the newest window record).
  - `test_live_accounts_have_recent_snapshots`: each active live BankSync account has a `BalanceSnapshot` dated today or yesterday (local date, `settings.TIME_ZONE`).
- [x] **Step 3: Run** `uv run pytest tests/test_scenario_harness.py -v` — PASS; `make check` — PASS.
- [x] **Step 4: Commit** — `Add the synthetic month scenario and check normalise on staging`

---

## Chunk 4: FX (M2-4)

### Task 4.1: Refuse a same-currency conversion at any rate but 1

(Rewritten for correction #101: `to_gbp` is now `convert(money, rate, to)`, and it
already multiplies in a context wide enough to be exact, so nothing rounds before the
final `quantize`.)

**Files:** Modify `spending/money.py`, `docs/architecture.md` §4 (the `Money` comparison text). Test: `tests/test_money.py`.

**Interfaces:** `convert(money, rate, to)` unchanged in signature. `money.currency == to`
with `rate != 1` raises `ValueError`.

- [x] **Step 1: Failing tests** — `test_same_currency_rate_must_be_one` (for GBP and for EUR), `test_negative_half_unit_tie` (`Money(-1500, "RON")` at `Decimal("0.215")` into GBP → `-322`).
- [x] **Step 2–4:** fail, implement, pass.
- [x] **Step 5:** Fix architecture §4 to match the code: `==` across currencies is False, ordering isn't defined, `+`/`-` raise `CurrencyMismatch` (M1 follow-up). Commit — `Refuse same-currency conversions at a rate other than 1`.

### Task 4.2: Frankfurter client and the pure FX rules

**Files:**
- Create: `connections/connectors/frankfurter.py`, `ledger/domain/fx.py`, `tests/fixtures/frankfurter/{range_eur.json,weekend.json}`
- Test: `tests/connections/test_frankfurter.py`, `tests/ledger/domain/test_fx.py`

**Interfaces:**

```python
# connections/connectors/frankfurter.py
@dataclass(frozen=True, slots=True)
class EcbQuote:
    date: date
    quote: str
    rate: Decimal  # EUR -> quote


def fetch_ecb_quotes(http: httpx.Client, start: date, end: date) -> list[EcbQuote]: ...


# GET https://api.frankfurter.dev/v2/rates?from=..&to=..&base=EUR&providers=ecb ; ConnectorError("provider_unavailable") on failure


# ledger/domain/fx.py
def rates_to(
    quotes: Sequence[EcbQuote], quote_currency: str
) -> dict[tuple[date, str], Decimal]: ...


# quote_currency is settings.REPORTING_CURRENCY. With Q = quote_currency: EUR -> EURQ; X -> EURQ / EURX in a 50-digit
# context, quantised to 10 places half-even; Q itself omitted; days without Q skipped. If Q is EUR, EUR -> 1 is omitted
# and X -> 1 / EURX. Q must be an ECB currency; otherwise nothing converts and the stage counts no_rate.


def pick_rate(
    rates: Mapping[date, Decimal],
    booked_on: date,
    *,
    latest_published: date | None,
    max_age_days: int = 7,
) -> Decimal | None: ...


# None unless latest_published >= booked_on and a rate dated in [booked_on - 7, booked_on] exists; returns the newest such
```

- [x] **Step 1: Failing tests** — `test_eur_rate_is_eurgbp`, `test_ron_rate_is_cross_rate_quantised` (EURGBP 0.83415, EURRON 5.3405 → `Decimal("0.1561932403")`), `test_rates_quoted_in_eur_and_chf` (the same fixture with `quote_currency` EUR and CHF), `test_weekend_uses_friday`, `test_today_before_publication_is_none`, `test_gap_over_7_days_is_none`, `test_quotes_parsed_as_decimal` (fixture `0.83415` never becomes a float), `test_http_error_is_provider_unavailable`.
- [x] **Step 2–4:** fail, implement, pass.
- [x] **Step 5: Commit** — `Fetch ECB rates and derive reporting-currency rates exactly`

### Task 4.3: The FX stage and the daily rates task

**Files:**
- Create: `ledger/services/fx.py`
- Modify: `ledger/stages.py` (`FxStage`, `FxRatesTask`), `ops/stages.py` (`DAILY_TASKS = [FxRatesTask()]`)
- Test: `tests/ledger/test_fx_stage.py`

**Interfaces:**
- `ensure_rates(http: httpx.Client, start: date, end: date) -> int` (upserts `FxRate`, returns rows written; fetches only when a weekday in the range has no rows). The FX stage calls it for `[earliest unconverted date − 7 days, latest]`. A TARGET holiday inside that range triggers one cheap re-fetch per run, which is acceptable.
- `convert(ctx: StageContext, *, http: httpx.Client) -> StageResult`: transactions and
  balance snapshots with `amount_reporting IS NULL` or a `reporting_currency` other than
  the setting (or, with `ctx.since`, every row in the window), rows already in the
  reporting currency first and at once, then the others per S§4.5. Counts `converted_same`,
  `converted_ecb`, `no_rate`, `waiting`. A `ConnectorError` from the fetch logs ERROR and
  returns `ok=False` after converting what it can.
- `FxStage(http_factory=make_frankfurter_client)`, `FxRatesTask` (name `fx_rates`) calls `ensure_rates(today − 14, today)`.

- [x] **Step 1: Failing tests** — `test_reporting_currency_rows_convert_without_rates`, `test_changing_the_reporting_currency_reconverts` (`override_settings(REPORTING_CURRENCY="EUR")`), `test_saturday_row_waits_then_uses_friday`, `test_unknown_currency_counts_no_rate_and_stays_ok`, `test_converted_row_never_changes_on_rerun`, `test_fetch_only_missing_days`, `test_frankfurter_down_fails_stage_but_converts_same_currency_rows`, `test_snapshots_converted_too`.
- [x] **Step 2–4:** fail, implement, pass.
- [x] **Step 5: Commit** — `Convert transactions and balances to the reporting currency`

### Task 4.4: Acceptance tests for chunk 4

**Files:** Create `tests/acceptance/test_fx.py`; extend `expected.json` (`amount_reporting`, `reporting_currency`, `fx_rate`, `fx_source` per row) and `test_scenario.py`.

- [x] **Step 1: Write the tests**
  - `test_daily_fetches_ecb_rates`: `call_command("daily", "--trigger", "acceptance", "--lock-wait", "600")`, then `FxRate` rows exist for EUR, RON, USD and CHF on each of the 5 business days before today that the ECB published (use the fetched quotes' dates, not a calendar).
  - `test_scenario_amount_reporting`: every row's `amount_reporting`, `reporting_currency`, `fx_rate`, `fx_source` match `expected.json`, including row 11 (−322) and row 9's +49,500.
  - `test_live_rows_converted`: every booked live row older than 4 days in the reporting currency or an ECB currency has `amount_reporting`.
- [x] **Step 2: Run** `uv run pytest tests/test_scenario_harness.py -v` — PASS.
- [x] **Step 3: Commit** — `Check currency conversion on staging`

---

## Chunk 5: Transfers and flow kind (M2-5)

### Task 5.1: The transfer matcher (pure)

**Files:** Create `ledger/domain/transfers.py`. Test: `tests/ledger/domain/test_transfers.py`.

**Interfaces:** `Leg`, `Match`, `MatchResult`, `match_transfers(legs) -> MatchResult`
exactly as in S§4.6, plus `confidence(day_gap: int, gap_ratio: Decimal) -> Decimal`.
Eligibility filtering happens in the service; the matcher assumes every leg is eligible.

The loop the signature doesn't determine:

```python
edges = all_valid_edges(legs)  # S§4.6 rules, integer arithmetic
while True:
    best_out = strictly_best(
        edges, side="out"
    )  # out_id -> edge, ties broken only among interchangeable legs (by id)
    best_in = strictly_best(edges, side="in")
    accepted = [e for e in best_out.values() if best_in.get(e.in_id) == e]
    if not accepted:
        break
    pairs += accepted
    used = {e.out_id for e in accepted} | {e.in_id for e in accepted}
    edges = [e for e in edges if e.out_id not in used and e.in_id not in used]
ambiguous = {e.out_id for e in edges} | {e.in_id for e in edges}
```

- [x] **Step 1: Failing tests** (each a small hand-built list of legs):
  `test_simple_pair`; `test_same_currency_must_match_to_the_penny` (−100.00 vs +99.99: no edge);
  `test_cross_currency_within_2_percent` (GBP 500.00 vs EUR leg worth 490.01: pair) and
  `test_cross_currency_just_outside` (worth 489.99: no edge); `test_six_days_apart_is_no_edge`;
  `test_inflow_booked_before_outflow_pairs`; `test_same_account_never_pairs`;
  `test_two_outflows_one_inflow_closest_day_wins` (strictly better day gap pairs, the other is ambiguous only if it still has an edge);
  `test_rival_inflows_on_two_accounts_are_ambiguous` (scenario row 14);
  `test_interchangeable_legs_pair_by_id` (scenario row 12);
  `test_partial_card_repayment_pairs_exact_amount`;
  `test_chain_resolves_after_first_acceptance` (accepting one pair leaves another uniquely best);
  `test_result_is_independent_of_input_order` (shuffle the legs 20 times with a fixed seed: same pairs);
  `test_confidence_values` (same day exact → `1.000`; 3 days, 1% → `0.750`; floor `0.500`).
- [x] **Step 2–4:** fail, implement, pass (`uv run pytest tests/ledger/domain/test_transfers.py -v`).
- [x] **Step 5: Commit** — `Pair transfers only when the match is unambiguous`

### Task 5.2: The transfers stage

**Files:** Create `ledger/services/transfers.py`; modify `ledger/stages.py`, `ops/stages.py`, `ledger/models.py` (`TransferPair.clean`, `RefundLink.clean`). Test: `tests/ledger/test_transfers_stage.py`, `tests/test_models.py`.

**Interfaces:** `match_window(ctx: StageContext) -> StageResult` per S§4.6 "The stage"
and "Who owns `review_reason`". Counts `pairs_created`, `pairs_kept`, `pairs_removed`,
`ambiguous`. One `transaction.atomic()` for the stage. `TransferPair.clean()` and
`RefundLink.clean()` raise `ValidationError` for a missing leg id instead of
`RelatedObjectDoesNotExist`.

- [x] **Step 1: Failing tests** — `test_stage_creates_auto_pairs`, `test_manual_pair_is_never_touched`, `test_invalid_auto_pair_is_removed` (leg's `amount_reporting` set back to NULL), `test_rerun_is_idempotent`, `test_ambiguous_reason_set_and_cleared`, `test_pending_and_unconverted_legs_ignored`, `test_inactive_account_ignored`, `test_clean_dangling_leg_is_validation_error`.
- [x] **Step 2–4:** fail, implement, pass.
- [x] **Step 5: Commit** — `Write transfer pairs and flag ambiguous legs`

### Task 5.3: Flow hints from the provider's fields, and the flow-kind classifier (pure)

> **Rewritten for correction #101 by the M2-5 build.** The keyword lists and
> `flow_hints.py` are withdrawn (S§4.7). What BankSync documents is in R§6: only `type`
> has documented values (`debit`, `credit`, `transfer`, `fee`).

**Files:** Create `connections/domain/hints.py`, `ledger/domain/flow.py`; modify
`connections/domain/banksync.py`, `ledger/models.py` (+ migration), `ledger/services/normalise.py`.
Test: `tests/connections/domain/test_banksync_hints.py` (or the existing BankSync parser
tests), `tests/ledger/domain/test_flow.py`, `tests/ledger/test_normalise.py`.

**Interfaces:**

```python
# connections/domain/hints.py: provider-neutral, so any connector can map into it
class FlowHint(StrEnum):
    INTEREST = "interest"
    FEE = "fee"
    REPAYMENT = "repayment"
    TRANSFER = "transfer"
    REFUND = "refund"


# connections/domain/banksync.py
def flow_hint(row: Mapping[str, Any]) -> str: ...  # "" or a FlowHint value


# NormalisedTransaction gains `flow_hint: str = ""`; `_parse_row` sets it.
# Only `type`, case-folded and stripped: "transfer" -> transfer, "fee" -> fee. Every other
# value (debit, credit, undocumented ones such as "card"), and every `category` or
# `providerCategory` value, gives "".

# ledger/models.py: Transaction.flow_hint = CharField(max_length=20, choices=FlowHint,
# blank=True, default="", db_default="")  (expand-only migration). Normalise owns it and
# writes it like `merchant` (add it to `_UPDATE_FIELDS`).


# ledger/domain/flow.py
@dataclass(frozen=True, slots=True)
class FlowInput:
    amount: int
    account_type: str
    descriptor: str  # read only to find an investing institution's name (data, never code)
    hint: str  # "" or a FlowHint value, from the provider's structured fields
    pair_in_account_type: str | None  # set when this row is in a pair
    current_reason: str  # so transfer_ambiguous is respected


def classify(
    row: FlowInput,
    investing_names: frozenset[str],  # case-folded names of Eddie's investing institutions
    # (marked is_investing, or with active accounts all broker or pension), minus the row's own;
    # loaded by the stage (S§4.7, #91)
) -> tuple[str, str]: ...  # (FlowKind value, review_reason owned by this stage or "")
def names_institution(descriptor: str, name: str) -> bool: ...  # whole words, case-folded
```

Rules, in order (S§4.7 as corrected):
1. **Paired:** inflow on `card`/`loan` → `debt_repayment`; on `savings`/`broker`/`pension`
   → `saving_investing`; else `transfer`. No reason.
2. **Hints:** `interest` → `interest`; `fee` → `fee`; an outflow whose descriptor names
   (whole words, case-folded) one of `investing_names` → `saving_investing`.
3. **Unpaired credit on a card or loan:** `debt_repayment` + `transfer_unmatched`, with or
   without a `repayment` hint. Only a `refund` hint makes it `refund` (no reason).
4. **Unpaired `transfer` hint:** kind by sign (rule 5) + `transfer_unmatched`.
5. **Otherwise by sign:** negative or zero → `spend`, positive → `income`.

A row whose `current_reason` is `transfer_ambiguous` gets its kind but `""` as this
stage's reason, so the stage leaves the reason alone. No list of descriptor words exists
anywhere in the code, and a descriptor's words never decide a kind; only institution names
loaded from the database are looked for in it. No broker or fund is named in code (#91).

- [x] **Step 1: Failing tests.** Hints: parametrised `type` values (`"transfer"`,
  `" Transfer "`, `"FEE"` give hints; `"debit"`, `"credit"`, `"card"`, `""`, missing, a
  non-string give none), and a row with `category: "Transfer"` / `providerCategory:
  "TRANSFER_OUT"` but `type: "debit"` gives none; normalise stores `flow_hint` and updates
  it when the provider changes `type`. Classifier, table-driven, one case per rule plus:
  a `MONTHLY ACCOUNT FEE` descriptor with no hint (spend, not fee: words never decide),
  the `fee` hint on an outflow (fee), `interest` hint negative and positive (interest), an
  `INTEREST CHARGED` descriptor with no hint (spend), card credit without a hint
  (`debt_repayment`, `transfer_unmatched`), card credit with a `repayment` hint (same),
  loan credit without a hint (same), card credit with a `refund` hint (`refund`, no
  reason), current outflow with the `transfer` hint unpaired (spend, `transfer_unmatched`),
  current inflow with the `transfer` hint unpaired (income, `transfer_unmatched`), a
  `TRANSFER` descriptor with no hint (spend, no reason), pair into savings, broker and
  pension (`saving_investing`), pair into card and loan (`debt_repayment`), pair
  current→current (`transfer`), zero amount (spend), an outflow naming a synthetic
  institution in `investing_names` (`saving_investing`, any case), the name only as part
  of a longer word (spend), an inflow naming it (income), the same outflow with an empty
  `investing_names` (spend), an ambiguous row keeps no reason of its own (each rule).
- [x] **Step 2–4:** fail, implement, pass (`uv run pytest tests/connections tests/ledger -v`,
  `uv run python manage.py makemigrations --check`).
- [x] **Step 5: Commit** — `Carry the provider's documented transaction type as a hint` (hint
  type, BankSync mapping, column, normalise) and `Classify each transaction's flow kind`
  (the classifier).

### Task 5.4: The flow-kind stage

**Files:** Create `ledger/services/flow.py`; modify `ledger/stages.py`, `ops/stages.py`. Test: `tests/ledger/test_flow_stage.py`.

**Interfaces:** `classify_window(ctx: StageContext) -> StageResult`: booked rows in the
window (or rows with blank `flow_kind`), skipping `flow_kind_locked`; writes
`flow_kind`, and sets or clears `transfer_unmatched` and `needs_review` per S§4.6 "Who
owns `review_reason`". Loads the investing institutions once per run: those marked
`is_investing`, plus those with at least one active account where every active account is
`broker` or `pension` (an `exclude()` alone would also match account-less institutions, so
it must require an active account). Each row gets that set minus its own institution's name. Tests:
`test_bank_with_savings_and_current_is_not_investing` (an unpaired outflow naming it
stays spend), `test_own_institution_name_is_not_investing`, `test_broker_only_institution_is_investing`,
`test_institution_without_active_accounts_is_not_investing` (one with no accounts and one
with only an inactive broker account; an outflow naming either stays spend),
`test_marked_institution_is_investing` (marked `is_investing` with no accounts, and marked
while holding a card account; both count). Counts by kind and `unmatched`.
Pending rows keep a blank kind. Each row's `FlowInput.hint` is its `flow_hint` column
(task 5.3); the descriptor passed in is the row's `description`, else its `merchant`.

- [x] **Step 1: Failing tests** — `test_locked_row_kept`, `test_both_legs_of_a_pair_share_kind`, `test_rerun_is_idempotent`, `test_unmatched_reason_cleared_once_paired`, `test_never_overwrites_ambiguous_reason`, `test_pending_rows_unclassified`.
- [x] **Step 2–4:** fail, implement, pass.
- [x] **Step 5: Commit** — `Run flow-kind classification in the sync`

### Task 5.5: Acceptance tests for chunk 5

**Files:** modify `tests/acceptance/fixtures/banksync_month/scenario.json` (a `type` per
row), `tests/acceptance/scenario.py` (the mock sends the row's `type`, else `debit` or
`credit` by sign, as BankSync always sends one), extend `expected.json` (pairs, and
`flow_kind`, `review_reason`, `needs_review` per row) and `tests/acceptance/test_scenario.py`.

**Correction #101 for the table in task 3.5.** Descriptors no longer decide kinds, so the
rows that need a hint carry BankSync's documented `type` (R§6) and the rest follow the
corrected rules. Row by row, against the task 3.5 table:

| Row | `type` sent | Kind / reason now | Why it changed |
| --- | --- | --- | --- |
| 4 | `fee` | fee | Was decided by the word FEE; now by the hint. Same kind. |
| 7 | (credit) | debt_repayment, `transfer_unmatched` | Was refund. BankSync documents no refund value, and an unpaired card credit with no hint goes to review as a repayment (S§4.7). |
| 8, 9, 12 | `transfer` | unchanged (paired) | BankSync marks transfers; pairing decides the kind anyway. |
| 13 out | `transfer` | spend, `transfer_unmatched` | Was spend with no reason. The hint is added so staging checks rule 4: a transfer whose other leg booked 6 days later. |
| 14 A | `transfer` | spend, `transfer_ambiguous` | unchanged; the ambiguous reason wins. |
| 17 | (credit) | income | Was interest, decided by the word INTEREST. BankSync documents no interest value. |
| 18 | (debit) | spend | Was interest. Same effect on totals, since interest charged counted as spend. |

Every other row keeps its kind and has no reason. `needs_review` is true exactly for rows
7, 13 out and the three legs of 14. Pairs: row 8 at confidence `0.850` (3 days), row 9 at
`0.850` (1 day, 1% gap), and row 12's two pairs at `1.000`. Row 12's legs are
interchangeable, so the test checks that each pair joins a row-12 outflow to a row-12
inflow and that every row-12 leg is in exactly one pair, not which id pairs with which.

- [x] **Step 1: Write the tests** — `test_scenario_pairs` (exactly the pairs of rows 8, 9 and 12, with methods `auto`; none for 13 or 14), `test_scenario_kinds_and_reasons` (every row's kind, reason and `needs_review` as in the table), `test_scenario_rerun_changes_nothing` extended to pairs and kinds.
- [x] **Step 2: Run** `uv run pytest tests/test_scenario_harness.py -v` — PASS.
- [x] **Step 3: Commit** — `Check transfer pairs and flow kinds on staging`

---

## Chunk 6: Reconciliation (M2-6)

### Task 6.1: Totals (pure)

**Files:** Create `ledger/domain/totals.py`. Test: `tests/ledger/domain/test_totals.py`.

**Interfaces:**

```python
@dataclass(frozen=True, slots=True)
class TotalRow:
    amount_reporting: int | None
    amount: int
    flow_kind: str
    status: str
    needs_review: bool


@dataclass(frozen=True, slots=True)
class Totals:
    currency: str  # settings.REPORTING_CURRENCY
    spend: int
    income: int
    moved: dict[str, int]
    unconverted: int
    pending_excluded: int
    needs_review: int


def totals(rows: Iterable[TotalRow]) -> Totals: ...
```

Rules in S§4.8. `moved` keys: `transfer`, `debt_repayment`, `saving_investing`.

- [x] **Step 1: Failing tests** — `test_refund_reduces_spend`, `test_negative_interest_is_spend_positive_is_income`, `test_fee_is_spend`, `test_transfers_never_in_spend`, `test_null_reporting_amount_counted_not_zeroed` (a NULL row, or one converted into an old reporting currency, changes `unconverted`, not `spend`), `test_pending_excluded`, `test_review_rows_still_count`, `test_total_equals_sum_of_rows` (property-style over 200 random rows with a fixed seed).
- [x] **Step 2–4:** fail, implement, pass.
- [x] **Step 5: Commit** — `Define spend, income and moved totals`

### Task 6.2: `reconcile()`

**Files:** Create `ledger/selectors.py`. Test: `tests/ledger/test_reconcile.py`.

**Interfaces:**

```python
@dataclass(frozen=True, slots=True)
class AccountReconciliation:
    account_id: int
    name: str
    institution: str
    currency: str
    totals: Totals
    native_net: int  # Σ booked amount, account minor units
    opening: tuple[date, int] | None  # newest snapshot dated before start, else the first in range
    closing: tuple[date, int] | None  # newest snapshot dated on or before end
    drift: int | None  # closing - opening - Σ booked in (opening day, closing day]
    history_start: date | None
    connection_status: str


@dataclass(frozen=True, slots=True)
class Reconciliation:
    start: date
    end: date
    accounts: list[AccountReconciliation]
    overall: Totals


def reconcile(
    start: date, end: date, *, connection_ids: Sequence[int] | None = None
) -> Reconciliation: ...
```

- [x] **Step 1: Failing tests** — `test_overall_equals_sum_of_accounts`, `test_drift_zero_when_balances_agree`, `test_drift_reported_when_not`, `test_no_snapshots_means_no_drift`, `test_query_count_is_bounded` (`django_assert_max_num_queries(6)` regardless of row count).
- [x] **Step 2–4:** fail, implement, pass.
- [x] **Step 5: Commit** — `Reconcile accounts over any date range`

### Task 6.3: The admin Reconciliation page

**Files:** Modify `ledger/admin.py` (a `get_urls` addition on the `Transaction` admin, path `reconciliation/`, view `admin_site.admin_view(...)`); create `ledger/templates/admin/ledger/reconciliation.html`. Test: `tests/ledger/test_reconciliation_admin.py`.

**Interfaces:** `GET /admin/ledger/transaction/reconciliation/?from=YYYY-MM-DD&to=YYYY-MM-DD`
(defaults: the previous calendar month). Renders the `Reconciliation` with amounts
formatted from minor units in the template (a small `minor_to_major` template filter
using `minor_exponent`, no float). Bad dates give a form error, not a 500. A link to it
sits on the Transaction changelist.

- [x] **Step 1: Failing tests** — `test_staff_sees_report`, `test_bad_dates_show_error`, `test_api_role_404s` (with the `api` URLconf from `tests/urlconfs/api.py`), `test_amounts_render_without_float` (JPY row shows `1,500`, GBP `302.38`).
- [x] **Step 2–4:** fail, implement, pass.
- [x] **Step 5: Commit** — `Show reconciliation in the admin`

### Task 6.4: Acceptance tests for chunk 6 and the prod check notes

**Files:** extend `expected.json` (totals, drift) and `tests/acceptance/test_scenario.py`; create `tests/acceptance/test_reconcile_live.py`.

- [x] **Step 1: Write the tests**
  - `test_scenario_totals`: `reconcile(date(2010, 3, 1), date(2010, 3, 12), connection_ids=...)` gives spend 32,238 (row 7 is now a repayment under review, not a refund; task 5.5), income 261,623, drift 0 on A, B, C, E and −500 on D, `unconverted == 0`, `pending_excluded == 0` after round 2.
  - `test_scenario_canary_marker`: print `canary(reversed)=` plus the reversed scenario canary, so the verifier can check it never reached a log.
  - `test_live_reconcile_last_month`: `reconcile()` over the previous calendar month on live staging data returns without error, and every booked row older than 4 days in GBP or an ECB currency is converted.
- [x] **Step 2: Run** `uv run pytest tests/test_scenario_harness.py -v` and `make check` — PASS.
- [x] **Step 3: Write the prod check** into the PR description (the issue M2-H2 body already holds it): which admin URL, which ranges, what "within £5" compares.
- [x] **Step 4: Commit** — `Check the month's totals on staging`
