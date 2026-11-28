# M1 Foundations Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Harden the merged data model, then put the app on staging with Cloud SQL, structured
logs, CMEK-encrypted secrets, the scheduled `sync`/`daily` jobs and an IAP-protected admin.

**Architecture:** One image, run as the `api` service, the `admin` service (native IAP) and
jobs. Every workload reaches a private Cloud SQL through the Auth Proxy sidecar with IAM
DB auth. Code follows `docs/architecture.md`: pure `domain/` functions, thin services, and a
one-way app order enforced by import-linter.

**Tech Stack:** Python 3.13, Django 6.1, psycopg 3, pytest-django, mypy strict, ruff,
import-linter, google-auth, google-cloud-secret-manager, Terraform (google and google-beta
providers ~> 7.0), Cloud Run, Cloud SQL Postgres 16, Secret Manager, KMS, Cloud Scheduler, IAP.

**Spec:** `docs/specs/m1-foundations.md`. Read it with this plan, especially sections 3
(model fixes), 4 (components) and 7 (acceptance criteria). Section 9 holds the Rulings.

## Chunks

Each chunk is one PR and one issue (see `m1-foundations.issues.json`). Run them in order.

| Chunk | Issue key | Tasks | What it delivers |
| --- | --- | --- | --- |
| 1 | M1-1 | 1.1–1.7 | Model fixes, `Money`, the dedupe key, import-linter |
| 2 | M1-2 (#12) | 2.1–2.4 | JSON logs, trace correlation, Error Reporting |
| 3 | M1-3 (#11) | 3.0–3.6 | Role-based routes (`api` drops `/admin`), Cloud SQL, proxy sidecar, `jobrun`, grants, `/ready` |
| 4 | M1-4 (#14) | 4.1–4.4 | KMS, secret containers, `SecretStore` |
| 5 | M1-5 (#15) | 5.1–5.5 | Pipeline runner, `JobRun`, `sync`/`daily`, Scheduler |
| 6 | M1-6 (#13) | 6.1–6.4 | `admin` service with IAP, JWT verification |

## Global Constraints

- Money is `int` minor units plus an ISO 4217 code. Never `float`. FX rates are `Decimal`.
  Round once, converting to GBP, with `ROUND_HALF_EVEN`.
- Read-only everywhere. No payment, transfer or order endpoints, and no write scopes.
- Never log transaction contents (merchant, amount, description) at INFO or above.
- Provider secrets live in Secret Manager. The DB holds only `secret_ref`. No secret
  values in Terraform, code, fixtures or logs.
- No network in unit tests. Fixtures are synthetic.
- Migrations are expand-only in M1, and each must work with the previous release's code.
- `/health` never touches the DB. Cloud Run reserves paths ending in `z`.
- `make check` (ruff, format, mypy --strict, pytest, and from chunk 1 `lint-imports`) passes
  before every push. `terraform fmt -recursive infra` before pushing infra.
- No edits under `.github/workflows/` or `infra/bootstrap/`. If a chunk needs one, return
  `needs_approval` with the exact diff.
- Commits follow CLAUDE.md "Writing". Run `make hooks` first.
- Region `europe-west2`, time zone `Europe/London`.
- Proxy image `gcr.io/cloud-sql-connectors/cloud-sql-proxy`, pinned to the newest 2.28.x
  tag that task 3.0 confirms.

## Review Focus

1. **Negative amounts at exact rounding ties** (refunds, money out): `to_gbp(Money(-3, "EUR"), Decimal("0.5"))` must be `-2` (half-even), not `-1` or `-2` by accident of `int()` truncation. Pinned in task 1.1.
2. **A search term in the URL** (`/api/v1/transactions?q=Tesco`, later): the request log line must carry the route, never the query or raw path. Pinned in task 2.2.
3. **A forged `X-Goog-Authenticated-User-Email` header without a JWT** on the admin service: must be 403, not a login. Pinned in task 6.1.
4. **A job whose command raises, or whose proxy never starts**: the job must still end (sidecar told to quit) with a non-zero exit, never hang until timeout. Pinned in task 3.2.
5. **A secret value surfacing in an exception or `repr`** when Secret Manager errors: the value must never appear. Pinned in task 4.2.

---

## Chunk 1: Model fixes (M1-1)

### Task 1.1: The `Money` type and the one GBP conversion

**Files:**
- Modify: `spending/money.py`, and the three `models.py` files that import `currency_check`
- Create: `spending/constraints.py`
- Test: `tests/test_money.py`

**Interfaces:**
- Produces: `Money(minor: int, currency: str)` (frozen, slots dataclass, supports `+`, `-`,
  unary `-` and `==` within one currency), `CurrencyMismatch(ValueError)`,
  `minor_exponent(currency: str) -> int`, `to_gbp(money: Money, rate_to_gbp: Decimal) -> int`.
  `FX_RATE_DIGITS` and `FX_RATE_DECIMALS` stay in `spending/money.py`. `currency_check()`
  moves unchanged to `spending/constraints.py`, because it imports Django and `money.py`
  must import only the standard library (architecture section 4). Update the imports in
  `connections/models.py`, `ledger/models.py` and `insights/models.py`. The migrations hold
  the serialised constraint, not a reference to the function, so the move adds no migration.

- [x] **Step 1: Write the failing tests**

```python
@pytest.mark.parametrize("bad", [1.0, True, Decimal("1"), "1"])
def test_money_rejects_non_int(bad):
    pytest.raises(TypeError, Money, bad, "GBP")


@pytest.mark.parametrize("code", ["gbp", "GB", "GBPX", ""])
def test_money_rejects_bad_currency(code):
    pytest.raises(ValueError, Money, 1, code)


def test_add_same_currency():
    assert Money(150, "EUR") + Money(-50, "EUR") == Money(100, "EUR")


def test_add_mixed_currency_raises():
    pytest.raises(CurrencyMismatch, lambda: Money(1, "EUR") + Money(1, "GBP"))


@pytest.mark.parametrize(
    ("code", "exp"),
    [
        ("GBP", 2),
        ("EUR", 2),
        ("RON", 2),
        ("JPY", 0),
        ("KRW", 0),
        ("ISK", 0),
        ("KWD", 3),
        ("BHD", 3),
        ("TND", 3),
    ],
)
def test_minor_exponent(code, exp):
    assert minor_exponent(code) == exp


@pytest.mark.parametrize(
    ("money", "rate", "pence"),
    [
        (Money(1234, "GBP"), Decimal("1"), 1234),
        (Money(1000, "EUR"), Decimal("0.8350"), 835),
        (Money(1, "EUR"), Decimal("0.5"), 0),  # 0.5p -> 0 (half-even)
        (Money(3, "EUR"), Decimal("0.5"), 2),  # 1.5p -> 2
        (Money(5, "EUR"), Decimal("0.5"), 2),  # 2.5p -> 2
        (Money(-1, "EUR"), Decimal("0.5"), 0),
        (Money(-3, "EUR"), Decimal("0.5"), -2),
        (Money(1000, "JPY"), Decimal("0.0052"), 520),  # 1000 yen
        (Money(1000, "KWD"), Decimal("2.6"), 260),  # 1.000 KWD
    ],
)
def test_to_gbp(money, rate, pence):
    assert to_gbp(money, rate) == pence


def test_to_gbp_rejects_float_rate():
    pytest.raises(TypeError, to_gbp, Money(1, "EUR"), 0.5)


def test_to_gbp_rejects_non_positive_rate():
    pytest.raises(ValueError, to_gbp, Money(1, "EUR"), Decimal("0"))
```

(Add full type annotations when writing them out. mypy runs on tests.)

- [x] **Step 2: Run and see them fail.** Run `uv run pytest tests/test_money.py -q`. Expected: ImportError for `Money`.
- [x] **Step 3: Implement in `spending/money.py`.** `_EXPONENTS` lists only the non-2 codes: 0 for JPY, KRW, ISK, CLP, VND, UGX, PYG, XAF, XOF, XPF, RWF, and 3 for BHD, KWD, JOD, OMR, TND, IQD, LYD. Every other valid code is 2. Validate with `type(x) is int` so `bool` is rejected. `to_gbp` computes `Decimal(minor) * rate * Decimal(10) ** (2 - exponent)` and calls `.quantize(Decimal(1), rounding=ROUND_HALF_EVEN)`.
- [x] **Step 4: Move `currency_check()` to `spending/constraints.py`** and fix the three imports.
- [x] **Step 5: Run and see them pass.** Run `uv run pytest -q && uv run python manage.py makemigrations --check --dry-run`. Expected: all pass, and "No changes detected".
- [x] **Step 6: Commit** ("Add a Money type and the single GBP conversion").

### Task 1.2: Ban floats in money and domain code

**Files:**
- Test: `tests/test_no_floats.py`

- [x] **Step 1: Write the test.** `test_no_float_in_money_or_domain_code` parses `spending/money.py` and every `*/domain/**/*.py` with `ast`. It fails on any `ast.Name(id="float")` and any `ast.Constant` whose value is a `float`, listing `file:line`. Add a second test, `test_float_scanner_catches_floats`, that runs the scanner function over the source string `"x = 1.5\ny = float(2)"` and expects two hits. That proves the scanner works.
- [x] **Step 2: Run it.** Run `uv run pytest tests/test_no_floats.py -q`. Expected: PASS. (The rule is new and the code has no floats, so the second test is the one that proves the scanner.)
- [x] **Step 3: Commit** with task 1.3, since it creates the first `domain/` package.

### Task 1.3: One upsert key for transactions

**Files:**
- Create: `ledger/domain/__init__.py`, `ledger/domain/dedupe.py`
- Test: `tests/ledger/test_dedupe.py`, `tests/ledger/test_upsert.py` (create `tests/ledger/__init__.py`)

**Interfaces:**
- Produces: `dedupe_hash(*, external_id: str | None, booked_on: date, amount: int, currency: str, description: str, occurrence: int = 0) -> str`.
  It returns 64 hex characters. M2 ingest **must** use it, with `(account, dedupe_hash)` as the conflict target.
- `occurrence` exists because some file importers have no provider ids. Two real £3.20
  coffees at the same shop on the same day have identical content, and without it the
  upsert would keep only one. The caller passes the row's 0-based position among rows
  with the same date, amount, currency and normalised description in one fetch or file,
  in the provider's order. Fetch windows are whole days, so both coffees are always in
  the same fetch and get the same ordinals on every re-fetch. The id form ignores it.

- [x] **Step 1: Write the failing tests.**
  - `test_id_form_ignores_content`: same `external_id`, different amount and description, same hash.
  - `test_blank_external_id_uses_content`: `external_id=""` and `None` give the same hash.
  - `test_id_and_content_forms_never_collide`: `external_id="2026-11-01|-1234|GBP|x"` against the content form of exactly those fields gives different hashes.
  - `test_description_normalised`: `"  TESCO   Store "` and `"tesco store"` give the same hash.
  - `test_amount_sign_matters`: `-1234` and `1234` give different hashes.
  - `test_identical_rows_differ_by_occurrence`: the content form with `occurrence=0` and `occurrence=1` gives different hashes, and the same `occurrence` gives the same hash.
  - `test_occurrence_ignored_in_id_form`: same `external_id`, `occurrence` 0 and 1, same hash.
  - `test_negative_occurrence_rejected`: `occurrence=-1` raises `ValueError`.
  - `test_bulk_create_upserts_on_account_and_dedupe_hash` (DB): `Transaction.objects.bulk_create([...], update_conflicts=True, unique_fields=["account", "dedupe_hash"], update_fields=["merchant"])` runs twice with a changed merchant. Afterwards there's one row with the new merchant.
- [x] **Step 2: Run them and see them fail.** Run `uv run pytest tests/ledger -q`. Expected: ImportError, while the upsert test passes already. That's fine, because it pins behaviour M2 relies on.
- [x] **Step 3: Implement.** Hash `sha256("id:" + external_id)` when `external_id` is non-empty. Otherwise hash `sha256("content:" + f"{booked_on.isoformat()}|{amount}|{currency}|{norm}|{occurrence}")`, where `norm = " ".join(description.casefold().split())`.
- [x] **Step 4: Run them and see them pass.** Run `uv run pytest tests/ledger -q`. Expected: PASS.
- [x] **Step 5: Commit** ("Derive one transaction upsert key and ban floats in domain code").

### Task 1.4: Constraints that keep GBP amounts consistent

**Files:**
- Modify: `ledger/models.py` (`Transaction.Meta.constraints`), `connections/models.py` (`BalanceSnapshot`, `Institution`)
- Create: migrations `ledger/migrations/0003_*.py` and `connections/migrations/0003_*.py` (`makemigrations`)
- Test: `tests/test_models.py` (append)

Constraint names and conditions (write them exactly):

| Name | Condition |
| --- | --- |
| `txn_gbp_amount_matches` | `~Q(currency="GBP") \| ((Q(amount_gbp__isnull=True) \| Q(amount_gbp=F("amount"))) & Q(fx_source__in=["", "none"]) & Q(fx_rate__isnull=True))` |
| `txn_fx_source_none_is_gbp` | `~Q(fx_source="none") \| Q(currency="GBP")` |
| `txn_converted_has_rate` | `Q(currency="GBP") \| Q(amount_gbp__isnull=True) \| (Q(fx_rate__isnull=False) & Q(fx_source__in=["ecb", "card"]))` |
| `txn_gbp_sign_matches` | `Q(amount_gbp__isnull=True) \| Q(amount_gbp=0) \| (Q(amount__gt=0) & Q(amount_gbp__gt=0)) \| (Q(amount__lt=0) & Q(amount_gbp__lt=0))` |
| `txn_country_iso3166` | `Q(country="") \| Q(country__regex=r"^[A-Z]{2}$")` |
| `balancesnapshot_gbp_amount_matches` | `~Q(currency="GBP") \| Q(amount_gbp__isnull=True) \| Q(amount_gbp=F("amount"))` |
| `institution_country_iso3166` | `Q(country__regex=r"^[A-Z]{2}$")` |

- [x] **Step 1: Write the failing tests** (use the existing `rejects()` helper and `make_txn`):
  - `test_gbp_txn_amount_gbp_must_equal_amount`: GBP, amount -500, amount_gbp -499 is rejected.
  - `test_gbp_txn_cannot_have_fx_rate`: GBP with fx_rate 1.1 is rejected.
  - `test_fx_source_none_only_for_gbp`: EUR with `fx_source="none"` is rejected.
  - `test_converted_txn_needs_rate_and_source`: EUR with amount_gbp -420 and no fx_rate is rejected. EUR with -420, rate 0.84 and source `ecb` is accepted.
  - `test_gbp_sign_must_match`: EUR amount -500, amount_gbp 420 is rejected. amount -1, amount_gbp 0 is accepted.
  - `test_txn_country_must_be_two_letters` (parametrize "gb", "GBR"); `test_txn_country_blank_allowed`.
  - `test_gbp_balance_amount_gbp_must_equal_amount`; `test_institution_country_must_be_two_letters`.
  - `test_seeded_rows_satisfy_new_constraints`: no seeded institution violates. (The migration would fail anyway, so this is a cheap readability guard.)
- [x] **Step 2: Run them and see them fail.** Run `uv run pytest tests/test_models.py -q -k "gbp or country or fx_source or converted"`. Expected: the reject tests FAIL.
- [x] **Step 3: Add the constraints and run `uv run python manage.py makemigrations ledger connections`.**
- [x] **Step 4: Run them and see them pass.** Run `uv run pytest -q && uv run python manage.py makemigrations --check --dry-run`. Expected: PASS and "No changes detected".
- [x] **Step 5: Commit** ("Make the database refuse inconsistent GBP amounts").

### Task 1.5: Cross-row validators for categories, transfers and refunds

**Files:**
- Create: `ledger/domain/links.py`
- Modify: `ledger/models.py` (`Category.clean`, `TransferPair.clean`, `RefundLink.clean`)
- Test: `tests/ledger/test_links.py`, `tests/test_models.py`

**Interfaces:**
- Produces: `Leg(account_id: int, amount: int)` (frozen dataclass),
  `transfer_pair_errors(out_leg: Leg, in_leg: Leg) -> list[str]`,
  `refund_link_errors(refund: Leg, original: Leg) -> list[str]`. These are pure functions. The M2 and M4 services call the same ones.

- [x] **Step 1: Write the failing tests.**
  - `test_transfer_legs_must_be_on_different_accounts`.
  - `test_transfer_out_leg_must_be_negative`; `test_transfer_in_leg_must_be_positive`.
  - `test_valid_transfer_has_no_errors`.
  - `test_refund_must_be_positive_and_original_negative`.
  - DB-backed tests through `full_clean()`:
    - `test_transfer_pair_clean_rejects_same_account`.
    - `test_child_category_must_match_parent_is_spend`: a child of "Transfers" with `is_spend=True` raises `ValidationError` on `parent`.
    - `test_parent_is_spend_change_rejected_while_children_disagree`: flipping `is_spend` on a seeded parent that has children, through `full_clean()`, raises `ValidationError` on `is_spend`. The same change on a parent with no children is accepted.
    - `test_seeded_children_match_parent_is_spend`.
- [x] **Step 2: Run them and see them fail.** Run `uv run pytest tests/ledger/test_links.py tests/test_models.py -q`.
- [x] **Step 3: Implement.** The functions return human-readable messages. `clean()` raises `ValidationError` with them. `Category.clean` keeps the existing depth check and adds the `is_spend` check from both sides: a child must match its parent, and a saved parent can't change `is_spend` while any child has the old value (`self.children.exclude(is_spend=self.is_spend).exists()`, skipped when `self.pk` is None). A whole branch is flipped with `Category.set_branch_is_spend()`, which updates the parent and its children together. The admin runs `clean()`, so it can't create the drift.
- [x] **Step 4: Run them and see them pass.**
- [x] **Step 5: Commit** ("Validate transfer pairs, refunds and category spend-ness").

### Task 1.6: Enforce the module boundaries

**Files:**
- Modify: `pyproject.toml` (dev dependency `import-linter`, `[tool.importlinter]`), `Makefile` (`lint` runs `uv run lint-imports`)

Contracts:
1. `layers`: `insights`, `ledger`, `connections`, `spending`. Use `ignore_imports` for `spending.urls -> **` and `spending.settings -> **`. (`ops` is added as the top layer in task 3.3, when the app exists.)
2. `forbidden`: `notify` must not import `connections`, `ledger` or `insights`.
3. `forbidden`: `connections` must not import `notify`.
4. `forbidden`: `ledger.domain` and `spending.money` must not import `django`. import-linter only sees third-party packages such as `django` when the root `[tool.importlinter]` table sets `include_external_packages = true`, so set it. This contract holds only because task 1.1 moved `currency_check()` out of `spending/money.py`.

- [x] **Step 1: Add the config, then run `uv add --dev import-linter && uv run lint-imports`.** Expected: "Contracts: 4 kept, 0 broken."
- [x] **Step 2: Check that it bites.** Temporarily add `import ledger.models` to `connections/models.py`, run `uv run lint-imports`, and confirm it reports broken. Do the same with `import django` in `ledger/domain/dedupe.py`. Then revert both.
- [x] **Step 3: Run `make check`.** Expected: PASS.
- [x] **Step 4: Commit** ("Enforce the app dependency order with import-linter").

### Task 1.7: Acceptance test for the schema

**Files:**
- Modify: `tests/acceptance/conftest.py` (add the `db_connection` fixture)
- Create: `tests/acceptance/test_schema.py`

**Interfaces:**
- Produces fixture `db_connection`. It sets `DJANGO_SETTINGS_MODULE=spending.settings`, calls `django.setup()` once and yields `django.db.connection`. If `DATABASE_URL` is unset it calls `pytest.skip("acceptance job has no database until M1-3 (#11)")`. Later chunks reuse it. Acceptance tests that use it only read, or delete what they write.

- [x] **Step 1: Write `test_new_constraints_exist_on_staging`.** It selects `conname` from `pg_constraint` and asserts each name from the task 1.4 table is present.
- [x] **Step 2: Run it locally against the dev DB.** Run `DATABASE_URL=postgres://spending:spending@localhost:5432/spending API_URL=http://unused uv run --group acceptance pytest -c tests/acceptance/pytest.ini tests/acceptance/test_schema.py` after `uv run python manage.py migrate`. Expected: PASS.
- [x] **Step 3: Commit** ("Check the new constraints on staging"), then push and run `make check`.

---

## Chunk 2: Structured logging (M1-2, #12)

### Task 2.1: `JsonFormatter`

**Files:**
- Create: `spending/logging.py`
- Test: `tests/test_logging.py`

**Interfaces:**
- Produces:
  - `TraceContext(trace_id: str, span_id: str | None)` (frozen dataclass) and `current_trace: ContextVar[TraceContext | None]`.
  - `JsonFormatter(logging.Formatter)`.
  - `logging_config(level: str, fmt: Literal["json", "text"]) -> dict[str, Any]`, a dictConfig used by settings and gunicorn.
  - Extra fields are opt-in only: `logger.info("msg", extra={"fields": {...}})`. The formatter emits `record.fields`, and no other extras.

- [x] **Step 1: Write the failing tests.**
  - `test_one_json_line_per_record`.
  - `test_severity_mapping` (parametrize DEBUG, INFO, WARNING, ERROR, CRITICAL, each to the same name).
  - `test_exception_has_stack_trace_and_error_type`: `stack_trace` contains "Traceback", `@type == "type.googleapis.com/google.devtools.clouderrorreporting.v1beta1.ReportedErrorEvent"`, and the output line contains no raw `\n`.
  - `test_trace_field_when_project_and_context_set`: with `GOOGLE_CLOUD_PROJECT=p` and `current_trace` set to `("abc", "00f067aa0ba902b7")`, the output has `logging.googleapis.com/trace == "projects/p/traces/abc"` and the matching `spanId`.
  - `test_no_trace_field_without_project`.
  - `test_service_context`: `K_SERVICE=api` wins, then `CLOUD_RUN_JOB=sync`, else `local`. `version` comes from `APP_VERSION`.
  - `test_only_opt_in_fields_emitted`: `extra={"merchant": "X"}` is absent from the output, while `extra={"fields": {"count": 3}}` is present.
- [x] **Step 2: Run them and see them fail.** Run `uv run pytest tests/test_logging.py -q`.
- [x] **Step 3: Implement.** Use `json.dumps(..., default=str)`, `time` from `record.created` in RFC 3339 UTC, and `stack_trace` from `self.formatException(record.exc_info)`.
- [x] **Step 4: Run them and see them pass.**
- [x] **Step 5: Commit** ("Log one JSON line per record for Cloud Logging").

### Task 2.2: Trace and request middleware

**Files:**
- Create: `spending/middleware.py`
- Test: `tests/test_middleware.py`

**Interfaces:**
- Produces:
  - `parse_traceparent(value: str) -> TraceContext | None`, for the W3C format `00-<32 hex>-<16 hex>-<2 hex>`. All-zero ids are rejected.
  - `parse_cloud_trace_context(value: str) -> TraceContext | None`, for `TRACE/SPAN;o=1`. SPAN is decimal and is converted to 16 lower-case hex.
  - `TraceMiddleware`.

- [x] **Step 1: Write the failing tests.**
  - Parser tests, valid and invalid, for both formats. `traceparent` wins when both headers are present.
  - `test_request_line_logs_route_not_path`: `client.get("/health?q=Tesco")` logs exactly one `request` record from logger `spending.request`. Its `fields` are `{"method": "GET", "route": "health", "status": 200, "duration_ms": <int>}`, and "Tesco" appears nowhere in the formatted line.
  - `test_unmatched_route_logged_as_placeholder`: a 404 logs `route == "<unmatched>"`.
  - `test_trace_context_reset_after_request`.
- [x] **Step 2: Run them and see them fail.**
- [x] **Step 3: Implement.** Add the middleware first in `MIDDLEWARE`. Read `request.resolver_match.route` after the response. Use a `token = current_trace.set(...)` / `reset(token)` pair in `finally`.
- [x] **Step 4: Run them and see them pass.**
- [x] **Step 5: Commit** ("Correlate logs with request traces and log routes, not paths").

### Task 2.3: Wire logging into Django, gunicorn and Terraform

**Files:**
- Modify: `spending/settings.py` (`LOGGING = logging_config(LOG_LEVEL, LOG_FORMAT)`, where `LOG_FORMAT` comes from env and defaults to `json`; remove the TODO), `Dockerfile` (`CMD exec gunicorn -c gunicorn.conf.py spending.wsgi:application`), `infra/app/main.tf` (`GOOGLE_CLOUD_PROJECT = var.project_id` in `local.common_env`)
- Create: `gunicorn.conf.py` (`bind`, `workers=2`, `threads=4`, `timeout=120`, `accesslog=None`, `logconfig_dict=logging_config(...)`)
- Test: `tests/test_logging.py`

- [x] **Step 1: Write the failing tests.**
  - `test_settings_use_json_formatter`.
  - `test_unhandled_view_error_logged_with_stack_trace`: a test-only URLconf (`@override_settings(ROOT_URLCONF="tests.urls_boom")`) has a view that raises. `Client(raise_request_exception=False)` gets a 500, and an ERROR record from `django.request` carries `exc_info`.
  - `test_gunicorn_conf_uses_same_config`: import `gunicorn.conf` as a module and check that `logconfig_dict["formatters"]["json"]["()"]` points to `JsonFormatter`.
- [x] **Step 2: Run them, implement, and run them again.** Run `uv run pytest tests/test_logging.py -q`, then `docker build -t spending:test . && docker run --rm -e DJANGO_SECRET_KEY=x spending:test python -c "import logging,django,os;os.environ['DJANGO_SETTINGS_MODULE']='spending.settings';django.setup();logging.getLogger('x').info('hi')"`. Expected: one JSON line on stdout.
- [x] **Step 3: Run `terraform fmt -recursive infra` and the staging plan command from CLAUDE.md.** Expected: only the env var is added to `api` and the jobs.
- [x] **Step 4: Commit** ("Use JSON logs in Django, gunicorn and every workload").

### Task 2.4: Acceptance tests for logging

**Files:**
- Modify: `tests/acceptance/conftest.py`. Generalise `get` into `fetch(url_or_path, *, headers=None, follow_redirects=True) -> Response`, where `Response` is a frozen dataclass of `status`, `headers` and `body` (JSON or text). 4xx and 5xx are returned, not raised. Keep `get` as a thin wrapper so `test_deploy.py` keeps working.
- Create: `tests/acceptance/test_logging.py`

- [x] **Step 1: Write the tests.**
  - `test_deployed_logging_is_json`: after `django.setup()`, the root handler's formatter is a `JsonFormatter`, and a formatted record has `serviceContext.version == os.environ["APP_VERSION"]`.
  - `test_traced_request_is_served`: GET `/health` with `traceparent: 00-<random 32 hex>-<random 16 hex>-01` returns 200. Print `ACCEPTANCE_TRACE_ID=<id>`.
  - `test_error_event_is_logged`: `logging.getLogger("acceptance").exception(...)` inside an `except` block, with the message `acceptance-error-<APP_VERSION>`. Print the marker.
- [x] **Step 2: Run them locally.** Run `API_URL=http://127.0.0.1:8000 APP_VERSION=dev uv run --group acceptance pytest -c tests/acceptance/pytest.ini tests/acceptance` against `uv run python manage.py runserver`. Expected: PASS.
- [x] **Step 3: Write the verifier's checks in the PR description.**
  - `gcloud logging read 'jsonPayload.message="request" AND trace="projects/$GCP_STAGING_PROJECT/traces/<id>"' --project $GCP_STAGING_PROJECT --freshness 1h` finds one entry.
  - `gcloud logging read 'jsonPayload.message:"acceptance-error-<version>" AND jsonPayload.stack_trace:*'` finds one.
  - `gcloud beta error-reporting events list --service=acceptance --project $GCP_STAGING_PROJECT` lists it.
- [x] **Step 4: Commit** ("Check structured logs and error events on staging") and push.

---

## Chunk 3: Cloud SQL (M1-3, #11)

### Task 3.0: Confirm the proxy flags and Terraform schema

- [x] **Step 1: Check the proxy flags.** Run `docker run --rm gcr.io/cloud-sql-connectors/cloud-sql-proxy:2.28.1 --help | grep -E -- '--(auto-iam-authn|private-ip|quitquitquit|health-check|http-address|http-port|admin-port)'`. Expected: all seven flags listed. Note the default admin port (expected 9091) and HTTP port (expected 9090). Use the newest 2.28.x tag that works. If a flag is missing, record a Ruling with the replacement.
- [x] **Step 2: Check the Terraform schema.** In `infra/app`, after `terraform init -backend=false`, run `terraform providers schema -json | jq '.provider_schemas["registry.terraform.io/hashicorp/google"].resource_schemas["google_cloud_run_v2_job"].block.block_types.template.block.block_types.template.block.block_types.containers.block.attributes | has("depends_on")'`. Expected: `true`. If it's `false`, the job relies on `jobrun`'s TCP wait alone. Write that down in the PR.
- [x] **Step 3: Check the database roles attribute.** Run `terraform providers schema -json | jq '.provider_schemas["registry.terraform.io/hashicorp/google"].resource_schemas["google_sql_user"].block.attributes | has("database_roles")'`. Expected: `true`. If it's `false`, return `blocked`. Granting `cloudsqlsuperuser` would then need a one-off human `gcloud sql users create … --database-roles` command, and the exact command goes in the question.

Result (2026-11-28): 2.28.1 is the newest 2.28.x tag and lists all seven flags (admin port 9091, HTTP port 9090). With google provider 7.46.2, job containers support `depends_on`, and `google_sql_user` has `database_roles`.

### Task 3.1: `/ready` and DB settings

**Files:**
- Modify: `spending/health.py` (add `ready`), `spending/urls.py` (`path("ready", ready)`), `spending/settings.py` (`CONN_HEALTH_CHECKS = True`, `OPTIONS = {"connect_timeout": 5}`)
- Test: `tests/test_health.py`

- [x] **Step 1: Write the failing tests.**
  - `test_ready_ok_when_db_up`: 200 `{"status": "ok", "db": "ok"}`.
  - `test_ready_503_when_db_down`: patch `spending.health.connection.cursor` to raise `OperationalError`. Expect 503 `{"status": "unavailable", "db": "error"}`, and a WARNING log naming `OperationalError` without the exception message.
  - `test_health_never_queries_db`: `django_assert_num_queries(0)`.
- [x] **Step 2: Implement.** Run `SET LOCAL statement_timeout = 3000` and `SELECT 1` inside `transaction.atomic()`.
- [x] **Step 3: Run `uv run pytest tests/test_health.py -q`.** Expected: PASS.
- [x] **Step 4: Commit** ("Add a /ready check that proves the database is reachable").

### Task 3.1a: Routes by service role (the public API stops serving `/admin`)

**Files:**
- Modify: `spending/settings.py`, `spending/urls.py`
- Test: `tests/test_urls.py`

**Interfaces:**
- Settings:
  - `SERVICE_ROLE` comes from env. When unset it's `"admin"` if `ENVIRONMENT in ("local", "ci")`, else `"api"`. Any value outside `{"api", "admin", "job"}` raises `RuntimeError`.
  - `IAP_AUDIENCE` comes from env. `RuntimeError` if `SERVICE_ROLE == "admin"`, `ENVIRONMENT in ("staging", "prod")` and `IAP_AUDIENCE` is empty. So no deployed admin can ever run without IAP verification.
- `spending.urls.build_urlpatterns(role: str) -> list[URLPattern | URLResolver]` returns:
  - `api`: `health`, `ready`;
  - `admin`: `health`, `ready`, `admin/`;
  - `job`: empty.

  `urlpatterns = build_urlpatterns(settings.SERVICE_ROLE)`.

- [x] **Step 1: Write the failing tests.** Use `override_settings(ROOT_URLCONF=...)` with tiny modules under `tests/urlconfs/` that call `build_urlpatterns("api")` and `build_urlpatterns("admin")`.
  - `test_api_role_404s_admin`.
  - `test_api_role_serves_health_and_ready`.
  - `test_admin_role_serves_admin`.
  - `test_job_role_has_no_routes`.
  - `test_bad_role_rejected` (call the settings helper `resolve_service_role(env: Mapping[str, str]) -> str` directly).
  - `test_admin_without_audience_refused_in_staging`.
- [x] **Step 2: Run them, implement, and run them again.** Run `uv run pytest tests/test_urls.py -q && make check`.
- [x] **Step 3: Commit** ("Stop serving the admin from the public API service").

This lands in chunk 3, before the database exists, because today the public `api` serves `/admin/`. Once Cloud SQL is wired up, that would become a working password login on a public URL. Task 3.5 sets `SERVICE_ROLE=api` on `api` and `SERVICE_ROLE=job` on the jobs.


### Task 3.2: `spending.jobrun`, which runs a command and stops the sidecar

**Files:**
- Create: `spending/jobrun.py`
- Test: `tests/test_jobrun.py`

**Interfaces:**
- Produces:
  - `main(argv: list[str]) -> int`. If `argv[0] == "pytest"` it calls `pytest.main(argv[1:])`. Otherwise it runs `django.core.management.execute_from_command_line(["manage.py", *argv])`, catches `SystemExit`, and returns its code (an exception gives 1 after an ERROR log).
  - `wait_for_port(host: str, port: int, timeout_s: float) -> bool`.
  - `quit_sidecar(url: str) -> None`: POST with a 5 s timeout using `urllib.request`. It swallows every error.
- Proxy handling runs only when `CLOUD_SQL_PROXY=1`. Then `main` waits for `127.0.0.1:5432` (60 s, exit 2 with an ERROR log on timeout) and always calls `quit_sidecar(os.environ.get("CLOUD_SQL_PROXY_QUIT_URL", "http://127.0.0.1:9091/quitquitquit"))` in `finally`.
- Entry point: `if __name__ == "__main__": sys.exit(main(sys.argv[1:]))`.

- [x] **Step 1: Write the failing tests.** Use real local sockets and `http.server` on ephemeral ports. No external network.
  - `test_wait_for_port_true_when_listening`; `test_wait_for_port_false_after_timeout` (timeout 0.3).
  - `test_exit_code_passthrough`: `main(["check"])` returns 0. A management command that raises `CommandError(returncode=3)` returns 3.
  - `test_sidecar_quit_called_on_success_and_failure`: the HTTP server records POSTs, and both paths POST once.
  - `test_proxy_never_up_exits_2_and_still_quits`.
  - `test_no_proxy_mode_skips_wait_and_quit`.
- [x] **Step 2: Run them, implement, and run them again.** Run `uv run pytest tests/test_jobrun.py -q`. Expected: PASS.
- [x] **Step 3: Commit** ("Run jobs through a wrapper that always stops the proxy sidecar").

### Task 3.3: The `ops` app and `grant_db_access`

**Files:**
- Create: `ops/__init__.py`, `ops/apps.py`, `ops/migrations/__init__.py`, `ops/management/commands/grant_db_access.py`, `ops/management/commands/deploy_migrate.py`
- Modify: `spending/settings.py` (`INSTALLED_APPS += ["ops"]`, and `DB_APP_ROLE = os.environ.get("DB_APP_ROLE", "")`), `pyproject.toml` (add `ops` as the top layer in import-linter)
- Test: `tests/test_grants.py`

**Interfaces:**
- Produces:
  - `grant_db_access`: no-op with an INFO line when `DB_APP_ROLE` is empty. Otherwise it runs, with `psycopg.sql.Identifier(role)`:
    - `GRANT USAGE ON SCHEMA public TO r`;
    - `GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO r`;
    - `GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO r`;
    - `ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO r`, and the same for sequences.
  - `deploy_migrate` runs `call_command("migrate", interactive=False)`, then `call_command("grant_db_access")`.

- [x] **Step 1: Write the failing tests.** A fixture creates role `m1_test_app_role` (NOLOGIN) and, on teardown, runs `DROP OWNED BY` and `DROP ROLE`.
  - `test_grants_dml_but_not_ddl`: `has_table_privilege(role, 'ledger_transaction', 'INSERT')` is true, `has_table_privilege(role, 'ledger_transaction', 'TRUNCATE')` is false, and `has_schema_privilege(role, 'public', 'CREATE')` is false.
  - `test_grant_is_idempotent` (runs twice).
  - `test_noop_without_role`.
  - `test_role_name_is_quoted`: a role named `jobs-runtime@p.iam` works. Create it with a quoted identifier.
- [x] **Step 2: Run them, implement, and run them again.** Run `uv run pytest tests/test_grants.py -q && uv run lint-imports`. Expected: PASS, and 4 contracts kept.
- [x] **Step 3: Commit** ("Grant the API role DML only, after every migration").

### Task 3.4: Network, Cloud SQL and IAM users in Terraform

**Files:**
- Create: `infra/app/network.tf`, `infra/app/sql.tf`, `infra/app/iam.tf` (move the two service accounts from `main.tf`, which keeps their addresses)
- Modify: `infra/app/outputs.tf` (`sql_connection_name`, `db_users`)

Values to use, from spec section 4.2:
- VPC `spending` with `auto_create_subnetworks = false`, and subnet `run-europe-west2` at `10.8.0.0/24`.
- `google_compute_global_address` `sql-psa` with `purpose = "VPC_PEERING"` and `prefix_length = 20`, plus `google_service_networking_connection`.
- Instance `spending-pg16`:
  - `POSTGRES_16`, `edition = "ENTERPRISE"`, `tier = "db-f1-micro"`;
  - `ipv4_enabled = false`, `private_network`, `ssl_mode = "ENCRYPTED_ONLY"`;
  - flag `cloudsql.iam_authentication=on`;
  - `backup_configuration { enabled, point_in_time_recovery_enabled = true, transaction_log_retention_days = 7, start_time = "02:00" }`;
  - `maintenance_window { day = 7, hour = 3 }`;
  - `deletion_protection = var.env == "prod"`, `deletion_protection_enabled = var.env == "prod"`.
- `google_sql_database` `spending`.
- `google_sql_user` per SA: `type = "CLOUD_IAM_SERVICE_ACCOUNT"`, `name = trimsuffix(email, ".gserviceaccount.com")`. Jobs get `database_roles = ["cloudsqlsuperuser"]`.
- Project IAM `roles/cloudsql.client` and `roles/cloudsql.instanceUser` for both SAs.

- [x] **Step 1: Write the Terraform, then run `terraform fmt -recursive infra && terraform -chdir=infra/app validate`.** Expected: "Success!".
- [x] **Step 2: Run the staging plan command from CLAUDE.md.** Expected: only adds (network, PSA, instance, database, 2 users, IAM), with no destroys. Paste the plan summary line in the PR.
- [x] **Step 3: Commit** ("Add a private Cloud SQL Postgres 16 with IAM database users").

### Task 3.5: Wire every workload through the proxy

**Files:**
- Create: `infra/app/run.tf` (move the `api` service and the jobs from `main.tf`, keeping their resource addresses)
- Modify: `infra/app/main.tf` (locals)

Rules:
- `local.proxy_container`: name `cloud-sql-proxy`, the pinned image, and args `["--private-ip", "--auto-iam-authn", "--health-check", "--http-address=0.0.0.0", "--quitquitquit", <connection_name>]`. Use a startup probe of `http_get /startup` on port 9090, and limits of `cpu = "1"` and `memory = "256Mi"` (changed from 0.5 in the build: see the PR's Rulings).
- App container: `name = "app"`, `depends_on = ["cloud-sql-proxy"]` (on the job only if task 3.0 step 2 says it's supported), and `ports { container_port = 8080 }` (service only).
- Env:
  - `DATABASE_URL = "postgres://${urlencode(<iam user>)}@127.0.0.1:5432/spending"`;
  - `CLOUD_SQL_PROXY = "1"`;
  - `SERVICE_ROLE = "api"` on `api` and `"job"` on every job.
- Startup probes run on the service's proxy container only. Cloud Run jobs may not support probes, and there `jobrun`'s TCP wait does the job.
- `vpc_access { network_interfaces { network, subnetwork }, egress = "PRIVATE_RANGES_ONLY" }` on the service and every job.
- `migrate` job: `command = ["python", "-m", "spending.jobrun"]`, `args = ["deploy_migrate"]`, env `DB_APP_ROLE = <api iam user>`. This removes the `DATABASE_URL unset` shell guard.
- `acceptance` job: `command = ["python", "-m", "spending.jobrun"]`, `args = ["pytest", "-c", "tests/acceptance/pytest.ini", "tests/acceptance"]`, env `DB_APP_ROLE = <api iam user>`.

- [x] **Step 1: Write it, then run `terraform fmt -recursive infra`, `validate`, and the staging plan.** Expected: the service and jobs update in place, the network and SQL resources from task 3.4 are added, and nothing is destroyed or replaced (a `moved` block isn't needed, because the addresses don't change).
- [x] **Step 2: Run the image locally.** Run `docker build -t spending:test . && docker run --rm -e DJANGO_SECRET_KEY=x spending:test python -m spending.jobrun check`. Expected: exit 0.
- [x] **Step 3: Commit** ("Connect the API and jobs to Cloud SQL through the proxy sidecar").

### Task 3.6: Acceptance tests for the database

**Files:**
- Create: `tests/acceptance/test_database.py`, and extend `test_deploy.py`

- [x] **Step 1: Write the tests.**
  - `test_ready_reports_db_ok`: `GET /ready` returns 200 `{"status": "ok", "db": "ok"}`.
  - `test_connected_as_jobs_iam_user`: `current_user` starts with `jobs-runtime@` and ends with `.iam`.
  - `test_postgres_16`: `server_version_num // 10000 == 16`.
  - `test_no_unapplied_migrations`: `MigrationExecutor(connection).migration_plan(executor.loader.graph.leaf_nodes()) == []`.
  - `test_institutions_seeded`: 19.
  - `test_api_does_not_serve_admin`: `fetch("/admin/")` returns 404.
  - `test_api_role_has_dml_not_ddl`: use `os.environ["DB_APP_ROLE"]`, with the same assertions as task 3.3.
  - `test_schema.py` from task 1.7 now runs, because `DATABASE_URL` is set.
- [x] **Step 2: Run them locally** against the dev DB with `DB_APP_ROLE` set to a test role, skipping `current_user` with `-k "not iam_user"`. Expected: PASS.
- [x] **Step 3: Write the verifier's checks in the PR.**
  - `gcloud sql instances describe spending-pg16 --project $GCP_STAGING_PROJECT --format=json` shows: `databaseVersion=POSTGRES_16`, `settings.ipConfiguration.ipv4Enabled=false`, `sslMode=ENCRYPTED_ONLY`, the `cloudsql.iam_authentication` flag `on`, and `backupConfiguration.enabled` and `pointInTimeRecoveryEnabled` true.
  - `gcloud run jobs executions list --job migrate --region europe-west2 --project $GCP_STAGING_PROJECT --limit 1` shows the execution succeeded.
- [x] **Step 4: Commit** ("Check the staging database and its grants after every deploy"), then push and run `make check`.

---

## Chunk 4: Secrets (M1-4, #14)

### Task 4.1: The `SecretStore` interface and in-memory store

**Files:**
- Create: `connections/secrets.py`
- Modify: `spending/settings.py` (`SECRET_STORE = os.environ.get("SECRET_STORE", "connections.secrets.InMemorySecretStore")`, `GCP_PROJECT = os.environ.get("GOOGLE_CLOUD_PROJECT", "")`)
- Test: `tests/connections/test_secrets.py`

**Interfaces:**
- Produces:
  - `class SecretStore(Protocol)`: `read(ref: str) -> str` and `write(ref: str, value: str) -> str` (returns the version resource name).
  - `validate_ref(ref: str, project: str) -> None`. It raises `ValueError` unless `ref` matches `^projects/([a-z0-9-]+)/secrets/[A-Za-z0-9_-]{1,255}$` and, when `project` is non-empty, group 1 equals `project`.
  - `InMemorySecretStore`.
  - `get_secret_store() -> SecretStore` (cached, `import_string(settings.SECRET_STORE)()`).
  - `SecretNotFound(LookupError)`.

- [x] **Step 1: Write the failing tests.**
  - `test_round_trip`.
  - `test_read_missing_raises_secret_not_found`.
  - `test_validate_ref_rejects` (parametrize: a version suffix, another project, `""`, `"enable-banking-key"`).
  - `test_repr_has_no_values`.
  - `test_get_secret_store_uses_setting`.
- [x] **Step 2: Run them, implement, and run them again.** Run `uv run pytest tests/connections -q`.
- [x] **Step 3: Commit** ("Add a typed secret store with an in-memory fake").

### Task 4.2: `SecretManagerStore`

**Files:**
- Modify: `connections/secrets.py`, `pyproject.toml` (`uv add google-cloud-secret-manager`). Add a mypy override only if the stubs are missing, with a reason comment.
- Test: `tests/connections/test_secret_manager_store.py`

**Interfaces:**
- Produces `SecretManagerStore(client: SecretManagerServiceClient | None = None, keep_versions: int = 2)`. It builds the client lazily.
  - `read` accesses `"{ref}/versions/latest"`. A `NotFound` from the API becomes `SecretNotFound(ref)`.
  - `write` calls `add_secret_version`, then lists versions with `filter="state:ENABLED"`, sorts them by `create_time` (newest first), and calls `destroy_secret_version` on all but the newest `keep_versions`. It returns the new version name. Only `ENABLED` versions count, because with delayed destruction (task 4.3) a destroyed version stays `DISABLED` until its scheduled time.

- [x] **Step 1: Write the failing tests** with a hand-written `FakeSecretManagerClient` that implements those four methods.
  - `test_read_latest`.
  - `test_write_keeps_two_versions` (three writes leave two `ENABLED` versions, and they're the newest two).
  - `test_write_is_idempotent_about_destroyed_versions`.
  - `test_write_leaves_disabled_versions_alone`: a version that's already `DISABLED` (scheduled for destruction, or disabled by hand) isn't destroyed again and doesn't count towards `keep_versions`.
  - `test_errors_never_contain_the_value`: the fake raises `GoogleAPICallError("boom")` on add. Assert the secret value string isn't in `str(exc)` or `repr(exc)`, or in any captured log record.
  - `test_ref_validated_before_any_call`.
- [x] **Step 2: Run them, implement, and run them again.** Run `uv run pytest tests/connections -q && make check`.
- [x] **Step 3: Commit** ("Store provider secrets in Secret Manager, keeping two versions").

### Task 4.3: KMS and secret containers in Terraform

**Files:**
- Create: `infra/app/secrets.tf` (move the `django_secret_key` resources here unchanged)
- Modify: `infra/app/main.tf` (add the `google-beta` provider `~> 7.0` with the same project and region; add `SECRET_STORE = "connections.secrets.SecretManagerStore"` to `common_env`), `infra/app/.terraform.lock.hcl` (`terraform init -upgrade -backend=false`)

Values, from spec section 4.5:
- `google_kms_key_ring` `spending` (europe-west2).
- `google_kms_crypto_key` `secrets`, `rotation_period = "7776000s"`, `lifecycle { prevent_destroy = true }`.
- `google_project_service_identity` `secretmanager` (`provider = google-beta`), with `roles/cloudkms.cryptoKeyEncrypterDecrypter` on the key.
- `local.provider_secrets = ["enable-banking-key", "simplefin-access-url", "schwab-tokens", "trading212-api-key", "apns-key"]` plus `acceptance-probe` when `var.env == "staging"`. Each uses user-managed replication in `var.region` with `customer_managed_encryption { kms_key_name }` and `depends_on` the KMS IAM.
- The five provider secrets set `version_destroy_ttl = "86400s"`, so a destroyed version can be restored for a day (spec 4.5, Ruling R8). `acceptance-probe` doesn't. Check the attribute first with `terraform providers schema -json | jq '.provider_schemas["registry.terraform.io/hashicorp/google"].resource_schemas["google_secret_manager_secret"].block.attributes | has("version_destroy_ttl")'`. Expected: `true`. If it's `false`, use `google-beta` for those secrets, and if neither has it, record a Ruling and note it under Follow-ups.
- `jobs-runtime` gets `secretAccessor` and `secretVersionManager` on each. On `acceptance-probe` only, it also gets `secretmanager.viewer`.
- The acceptance job gets env `SECRET_PROBE_REF = <probe secret id>`.

- [x] **Step 1: Write it, then run `fmt`, `validate`, and the staging plan.** Expected: only adds, plus an env update on the `api` service and the jobs. `django-secret-key` is unchanged.
- [x] **Step 2: Commit** ("Add a KMS key and CMEK secret containers for provider credentials").

### Task 4.4: Acceptance tests for secrets

**Files:**
- Create: `tests/acceptance/test_secrets.py`

- [x] **Step 1: Write the tests.**
  - `test_probe_secret_round_trip`: write `secrets.token_hex(16)` and read back the same value.
  - `test_at_most_two_live_versions`: after three writes, `list_secret_versions` with `filter="state:ENABLED"` returns at most 2.
  - `test_probe_uses_cmek`: `get_secret(name=ref).replication.user_managed.replicas[0].customer_managed_encryption.kms_key_name` ends with `/keyRings/spending/cryptoKeys/secrets`.
  - Skip all of them with a reason when `SECRET_PROBE_REF` is unset (local runs).
- [x] **Step 2: Write the verifier's check in the PR.** `gcloud secrets list --project $GCP_STAGING_PROJECT --format='table(name,replication.userManaged.replicas[0].customerManagedEncryption.kmsKeyName)'` shows the five provider secrets with the key, `gcloud secrets describe enable-banking-key --format='value(versionDestroyTtl)'` prints `86400s`, and `gcloud secrets versions list enable-banking-key` is empty.
- [x] **Step 3: Commit** ("Check secret storage and encryption on staging") and push.

---

## Chunk 5: Jobs (M1-5, #15)

### Task 5.1: Confirm the invoker role, and write the pipeline runner

**Files:**
- Create: `ledger/pipeline.py`
- Test: `tests/ledger/test_pipeline.py`

**Interfaces:**
- Produces:
  - `StageContext(connection_ids: tuple[int, ...] = (), since: date | None = None, until: date | None = None)`.
  - `StageResult(name: str, ok: bool, counts: Mapping[str, int])`.
  - `class Stage(Protocol)`: `name: str` and `def run(self, ctx: StageContext) -> StageResult`.
  - `StageFailed(Exception)`, with `.stage: str` and `.results: list[StageResult]`.
  - `run_stages(stages: Sequence[Stage], ctx: StageContext) -> list[StageResult]`: runs in order. On an exception it raises `StageFailed` from the original error.

- [x] **Step 1: Check the role.** Run `gcloud iam roles describe roles/run.invoker --format=json | jq -r '.includedPermissions[]' | grep -x run.jobs.run`. Expected: `run.jobs.run`. If it's absent, task 5.4 uses `roles/run.developer` on the two jobs. Record a Ruling.
- [x] **Step 2: Write the failing tests.**
  - `test_runs_in_order`.
  - `test_empty_list_returns_empty`.
  - `test_stops_at_first_failure_with_results_so_far` (`.results` has the stages that finished, and `__cause__` is the original).
  - `test_ctx_passed_through`.
- [x] **Step 3: Run them, implement, and run them again.** Run `uv run pytest tests/ledger/test_pipeline.py -q`.
- [x] **Step 4: Commit** ("Add the pipeline runner that later stages plug into").

### Task 5.2: The `JobRun` model

**Files:**
- Create: `ops/models.py`, `ops/admin.py`, `ops/migrations/0001_initial.py`
- Modify: `tests/test_models.py`. Rename `test_there_are_18_models` to `test_there_are_19_models` and add `"ops"` to `OUR_APPS`. Say in the commit that the spec now has 19 models (amendment of 2026-11-28).

Fields:
- `name` (`TextChoices` `sync`/`daily`);
- `trigger` (`scheduler`/`manual`/`acceptance`);
- `started_at` (default `timezone.now`), `finished_at` (null);
- `status` (`running`/`ok`/`failed`, default `running`);
- `stages` (`JSONField`, default `list`).

`Meta.ordering = ["-started_at"]`, plus an index on `(name, -started_at)`. `__str__` is `f"{name} {started_at:%Y-%m-%d %H:%M} {status}"`.

- [ ] **Step 1: Write the failing tests.** `test_there_are_19_models`, and `test_jobrun_defaults`. The admin-registration test covers the new admin automatically.
- [ ] **Step 2: Implement, run `makemigrations ops`, then `uv run pytest -q`.**
- [ ] **Step 3: Commit** ("Record every sync and daily run in a JobRun table").

### Task 5.3: The `sync` and `daily` commands

**Files:**
- Create: `ops/stages.py`, `ops/services.py`, `ops/management/__init__.py`, `ops/management/commands/sync.py`, `ops/management/commands/daily.py`
- Test: `tests/ops/test_commands.py`

**Interfaces:**
- Produces:
  - `ops.stages.SYNC_STAGES: list[Stage] = []` and `DAILY_TASKS: list[Stage] = []`.
  - `ops.services.run_job(name: str, stages: Sequence[Stage], ctx: StageContext, trigger: str) -> JobRun`. It writes the row, runs `run_stages`, stores `[{"name", "ok", "counts"}]`, and sets the status. On `StageFailed` it logs at ERROR with `exc_info` (stage name only) and returns the failed run.
  - `sync [--stage NAME] [--since YYYY-MM-DD] [--trigger {scheduler,manual,acceptance}]` (default trigger `manual`), and `daily [--trigger …]`. Both exit 1 on a failed run (`CommandError(returncode=1)`). An unknown `--stage` raises `CommandError(f"unknown stage {name}; valid: {names}", returncode=2)`.

- [ ] **Step 1: Write the failing tests.** Monkeypatch `ops.stages.SYNC_STAGES` with fake stages.
  - `test_sync_with_no_stages_records_ok_run`.
  - `test_failing_stage_marks_run_failed_and_exits_1`.
  - `test_unknown_stage_exits_2_with_valid_names`.
  - `test_since_is_passed_to_ctx`.
  - `test_jobrun_stages_hold_only_name_ok_counts`.
  - `test_daily_records_run`.
- [ ] **Step 2: Run them, implement, and run them again.** Run `uv run pytest tests/ops -q && uv run lint-imports`.
- [ ] **Step 3: Commit** ("Add the sync and daily commands with an empty stage list").

### Task 5.4: Terraform for the jobs and Scheduler

**Files:**
- Modify: `infra/app/run.tf` (jobs `sync` and `daily`), `infra/app/iam.tf` (the `scheduler` SA, `account_id = "scheduler"`)
- Create: `infra/app/scheduler.tf`

Values, from spec section 4.6:
- Both jobs use the shared proxy sidecar, `jobs-runtime`, `max_retries = 0`, and `command = ["python", "-m", "spending.jobrun"]`.
  - `sync`: `args = ["sync", "--trigger", "scheduler"]`, `timeout = "1800s"`.
  - `daily`: `args = ["daily", "--trigger", "scheduler"]`, `timeout = "900s"`.
- `google_cloud_run_v2_job_iam_member` gives the scheduler SA `roles/run.invoker` (or the role from task 5.1) on each job.
- `google_cloud_scheduler_job` `sync` (`0 */6 * * *`) and `daily` (`30 6 * * *`):
  - `time_zone = "Europe/London"`, `region = var.region`;
  - `http_target { http_method = "POST", uri = "https://run.googleapis.com/v2/projects/${var.project_id}/locations/${var.region}/jobs/<name>:run", oauth_token { service_account_email = <scheduler SA> } }`;
  - `retry_config { retry_count = 0 }`.
- Manual runs (`gcloud run jobs execute sync`) also record `trigger=scheduler`. That's accepted and documented in the job's description.

- [ ] **Step 1: Write it, then run `fmt`, `validate`, and the staging plan.** Expected: 2 jobs, 1 SA, 2 IAM members and 2 scheduler jobs added, nothing destroyed.
- [ ] **Step 2: Commit** ("Schedule the sync and daily jobs").

### Task 5.5: Acceptance tests for the jobs

**Files:**
- Create: `tests/acceptance/test_jobs.py`

- [ ] **Step 1: Write the tests.** Each one deletes the `JobRun`s it created (`trigger="acceptance"`) in a `finally`.
  - `test_sync_command_runs_ok`: `call_command("sync", "--trigger", "acceptance")`, then the newest acceptance `JobRun` is `ok`.
  - `test_daily_command_runs_ok`.
  - `test_unknown_stage_exits_2`.
  - `test_scheduled_sync_is_recent_once_started`: if any `JobRun(name="sync", trigger="scheduler")` exists, the newest `started_at` is within 7 hours.
- [ ] **Step 2: Write the verifier's checks in the PR.**
  - `gcloud scheduler jobs describe sync --location europe-west2 --project $GCP_STAGING_PROJECT` shows the schedule `0 */6 * * *`, `timeZone: Europe/London` and the scheduler SA. Do the same for `daily`.
  - After the first tick, `gcloud run jobs executions list --job sync …` shows a succeeded execution.
- [ ] **Step 3: Commit** ("Check the scheduled jobs on staging") and push.

---

## Chunk 6: IAP admin (M1-6, #13)

### Task 6.1: Verify the IAP JWT and map it to a superuser

**Files:**
- Create: `spending/iap.py`
- Modify: `spending/settings.py`. Read `ADMIN_EMAILS` from env (comma-separated, lower-cased), and append `spending.iap.IapAuthMiddleware` after `AuthenticationMiddleware` when `IAP_AUDIENCE` is set. Modify `spending/urls.py` so that, when `IAP_AUDIENCE` is set, the admin role adds `admin/login/` (a redirect to `/admin/`) before `admin/`. That leaves no password form behind IAP.
- Modify: `pyproject.toml` (`uv add "google-auth[cryptography]"`; `httpx` too if it isn't already a dependency)
- Test: `tests/test_iap.py`

**Interfaces:**
- Produces:
  - `IAP_CERTS_URL = "https://www.gstatic.com/iap/verify/public_key"`, `IAP_ISSUER = "https://cloud.google.com/iap"`.
  - `class IapError(Exception)`.
  - `fetch_certs() -> Mapping[str, str]`: httpx GET, 5 s timeout, cached in-process for 1 hour.
  - `verify_iap_jwt(token: str, audience: str, certs: Mapping[str, str]) -> str`. It wraps `google.auth.jwt.decode(token, certs=certs, audience=audience)`, checks `iss == IAP_ISSUER`, and returns the lower-cased `email` claim. Any failure raises `IapError`.
  - `IapAuthMiddleware`:
    - no header gives 403;
    - an `IapError` gives 403, logged at WARNING with the reason and the token's unverified `aud` (never the token);
    - an email not in `ADMIN_EMAILS` gives 403;
    - otherwise `User.objects.get_or_create(username=email)` with `email`, `is_staff=True`, `is_superuser=True` and an unusable password on create, followed by `login()` unless the session user already matches.

- [x] **Step 1: Write the failing tests.** Generate a P-256 key in the test with `cryptography`, sign with `google.auth.crypt.es256.ES256Signer` and `google.auth.jwt.encode`, and pass `certs={kid: public_pem}`. Patch `spending.iap.fetch_certs` in the middleware tests. Use `aud=/projects/123/locations/europe-west2/services/admin`.
  - `test_valid_token_returns_email`.
  - `test_expired_token_rejected`.
  - `test_wrong_audience_rejected`.
  - `test_wrong_issuer_rejected`.
  - `test_token_signed_by_other_key_rejected`.
  - `test_no_assertion_header_is_403`.
  - `test_forged_email_header_without_jwt_is_403`.
  - `test_unlisted_email_is_403`.
  - `test_listed_email_becomes_superuser_and_sees_admin_index`: GET `/admin/` returns 200 with "Site administration", and the user has an unusable password.
  - `test_second_request_reuses_session`.
  - `test_admin_login_redirects_when_iap_configured`.
  - `test_rejected_token_log_has_no_token`.
- [x] **Step 2: Run them, implement, and run them again.** Run `uv run pytest tests/test_iap.py -q && make check`.
- [x] **Step 3: Commit** ("Log admins in only from a verified IAP identity").

### Task 6.2: Confirm the Terraform IAP schema

- [x] **Step 1: Check the schema.** Run `terraform providers schema -json | jq '.provider_schemas["registry.terraform.io/hashicorp/google"] | (.resource_schemas | has("google_iap_web_cloud_run_service_iam_member")), (.resource_schemas["google_cloud_run_v2_service"].block.attributes | has("iap_enabled"))'`. Expected: `true` and `true`. If either is false, check `google-beta` the same way and use it for that resource. If neither has it, return `blocked`, with the console steps to enable IAP on the service as the fallback.

Result (2026-11-28): with google provider 7.46.2 both are `true`. `google_project_service_identity` exists only in google-beta, so the IAP service agent uses that provider.

### Task 6.3: The `admin` service in Terraform

**Files:**
- Create: `infra/app/iap.tf`
- Modify: `infra/app/variables.tf` (`variable "admin_members" { type = list(string), default = [] }`, validated so each entry starts with `user:`), `infra/envs/*.tfvars` (only if #9 has been answered), `infra/app/run.tf` (env `ADMIN_URL` on `acceptance`), `infra/app/outputs.tf` (`admin_url`)

Values, from spec section 4.7:
- `google_cloud_run_v2_service` `admin`, using the shared proxy and VPC settings:
  - `api-runtime`, `iap_enabled = true`, `ingress = "INGRESS_TRAFFIC_ALL"`, `max_instance_count = 1`, `deletion_protection = var.env == "prod"`;
  - env `SERVICE_ROLE=admin`, `IAP_AUDIENCE="/projects/${data.google_project.this.number}/locations/${var.region}/services/admin"`, `ADMIN_EMAILS=join(",", [for m in var.admin_members : lower(trimprefix(m, "user:"))])`, `CSRF_TRUSTED_ORIGINS="https://admin-${data.google_project.this.number}.${var.region}.run.app"`.
- `google_project_service_identity` `iap` (google-beta), with `roles/run.invoker` on `admin`.
- `google_iap_web_cloud_run_service_iam_member` for each entry of `admin_members`, with role `roles/iap.httpsResourceAccessor`.
- No `allUsers` binding on `admin`.

- [x] **Step 1: Write it, then run `fmt`, `validate`, and the staging plan.** Expected: the admin service, the IAP identity and the invoker are added, and the existing services get env updates only.
- [ ] **Step 2: Handle an IAP failure.** Expect this one. Google's IAP-on-Cloud-Run page says a project with no organisation must enable IAP the first time in the console, because OAuth clients can't be created programmatically (research notes, risk K2). If the staging apply fails on IAP OAuth or brand configuration, return `blocked` with the error and the exact console path (Security → Identity-Aware Proxy → enable for Cloud Run service `admin`). Keep the Terraform as written, so the next deploy adopts the console setting.
- [x] **Step 3: Commit** ("Serve the admin from its own IAP-protected Cloud Run service").

### Task 6.4: Acceptance tests for the admin

**Files:**
- Create: `tests/acceptance/test_admin.py`

- [x] **Step 1: Write the tests.**
  - `test_admin_requires_iap`: `fetch(os.environ["ADMIN_URL"] + "/admin/", follow_redirects=False)` returns 302 with `Location` containing `accounts.google.com`, or 401/403. Either way the body doesn't contain "Django administration".
  - `test_admin_url_set`: fails with a clear message if `ADMIN_URL` is missing.
- [x] **Step 2: Write the verifier's check in the PR.** `gcloud run services describe admin --region europe-west2 --project $GCP_STAGING_PROJECT --format=json` shows IAP enabled, and `gcloud run services get-iam-policy admin` has no `allUsers`.
- [x] **Step 3: Commit** ("Check on staging that only IAP reaches the admin") and push. Comment on #9 with the admin URL, so Eddie can do the final login check.

---

## Self-review (done 2026-11-28)

- **Spec coverage.**
  - Section 3 fixes 1–7 map to tasks 1.3, 1.4, 1.1/1.2, 1.5, 1.5, 1.4 and 1.6.
  - 4.1 maps to 2.1–2.3; 4.2 to 3.4–3.5; 4.3 to 3.2–3.3; 4.4 to 3.1; 4.5 to 4.1–4.3; 4.6 to 5.1–5.4; 4.7 to 3.1a and 6.1–6.3.
  - Each section 7 criterion has an AT in x.last or a V check written into the PR. Risks K1–K7 each have a check step (3.0, 5.1 step 1, 6.3, 6.4 step 2).
- **Types.** `TraceContext`, `current_trace`, `Stage`, `StageContext`, `StageResult`, `run_stages`, `run_job`, `SecretStore`, `get_secret_store`, `dedupe_hash`, `Leg`, `fetch`/`Response`, `db_connection` and `build_urlpatterns` are used with the same names and signatures everywhere.
- **Open choices left to the builder:** internal helper names, test fixture layout, and the exact wording of log messages (no contents).
