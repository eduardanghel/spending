# M4 Insights Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Every booked row gets a category, refund, trip and subscription where one
applies. Budgets, net worth and debts are computed from that, alerts are queued, and all
of it is served over an authenticated `/api/v1`.

**Architecture:** Five new sync stages after `flow_kind` (categorise, refunds,
subscriptions, trips, alerts) and three daily tasks. Each stage's logic is pure in
`<app>/domain/`, and each stage's writes go through `<app>/services/`. The inbox is a
selector over flags already on the rows. A new `identity` app handles Sign in with
Apple and our own tokens. DRF views in `<app>/api/` call selectors and services only.

**Tech Stack:** Python 3.13, Django 6.1, DRF 3.18, Postgres 16, pytest-django, mypy
strict, ruff, import-linter, httpx, google-auth. New runtime dependencies: `PyJWT`
(chunk 10) and `drf-spectacular` (chunk 11).

**Spec:** `docs/specs/m4-insights.md` (cited as S§n). Read §4 (design), §6 (edge cases),
§8 (acceptance criteria) and §10 (Rulings) before any chunk. Research is in
`docs/research/m4-insights.md` (R§n). Architecture §2, §5, §8 and §12 were amended in the
plan PR.

## Chunks

Each chunk is one PR and one issue (`m4-insights.issues.json`). Dependencies are real
ones. Chunks without one can be built at the same time.

| Chunk | Issue | Tasks | Delivers | Depends on |
| --- | --- | --- | --- | --- |
| 1 | M4-1 (#29) | 1.1–1.4 | Rule matcher, categorise stage (rules only), rule flow kinds | – |
| 2 | M4-2 (#30) | 2.1–2.4 | Gemini categoriser, Terraform settings and IAM | 1 |
| 3 | M4-3 (new) | 3.1–3.4 | Review inbox selector, resolution services, learned rules, admin page | 2, 5 |
| 4 | M4-4 (#31) | 4.1–4.3 | Refund netting stage | 1 |
| 5 | M4-5 (new) | 5.1–5.3 | Subscription detection (sync and daily) | – |
| 6 | M4-6 (#32) | 6.1–6.3 | Residence, trip detection and naming | – |
| 7 | M4-7 (#36) | 7.1–7.4 | Per-category spend, month summary, budget and large-transaction alerts, digests | 1 |
| 8 | M4-8 (#33) | 8.1–8.2 | Net-worth series | – |
| 9 | M4-9 (new) | 9.1–9.3 | Debt view and promo warnings | 5, 8 |
| 10 | M4-10 (#34) | 10.1–10.4 | `identity` app: Sign in with Apple, tokens, `/api/v1` mount | – |
| 11 | M4-11 (#35) | 11.1–11.4 | API base, schema, summary, transactions, widget, connections | 7, 10 |
| 12 | M4-12 (new) | 12.1–12.3 | API reads: review, budgets, net worth, debts, subscriptions, trips | 3, 6, 9, 11 |
| 13 | M4-13 (new) | 13.1–13.4 | API edits, devices, `POST /sync` | 12 |

Human issue M4-H1: after M4 reaches prod, enter the residence, budgets, debt terms and
the Apple sign-in settings, then clear the first inbox.

## Global Constraints

- Money is `int` minor units plus an ISO 4217 code. Never `float`: confidences and APRs
  are `Decimal`, and the model's JSON is parsed with `parse_float=Decimal`. `convert` stays
  the only function that multiplies money by a rate. Totals add already-rounded
  `amount_reporting` values, and an unconverted row is counted, never treated as 0.
- The categoriser request contains only merchant, amount, currency, country and MCC per
  item, plus the category list and opaque refs (`q0`, `q1`...). Never ids, accounts,
  descriptions or dates.
- Never log merchant, amount, description or tokens at INFO or above. `StageResult` and
  logs carry counts and codes only. New exceptions subclass `spending.errors.SafeError`.
- A manual choice is never overwritten by a stage: `category_source="manual"`,
  `flow_kind_locked`, `trip_locked`, `RefundLink.method="manual"`, `TransferPair.method="manual"`,
  `Subscription.status="dismissed"`.
- No code names a merchant, country, city or provider (architecture §4a, §6). Country names
  come from `pycountry`. Tests use synthetic values.
- Every stage is idempotent: a second run over the same window writes nothing (assert
  `updated_at` unchanged or row counts equal).
- "Today" and month boundaries use `timezone.localdate()` (`settings.TIME_ZONE`).
- New settings are read in `spending/settings.py`, validated at start-up
  (`ImproperlyConfigured` on a bad value), fed from Terraform variables in
  `infra/app/variables.tf` + `main.tf` `common_env`/`job_env`, and listed in `.env.example`.
- Migrations are expand-only: new columns nullable or with `db_default`
  (architecture §11). `uv run python manage.py makemigrations --check` is clean. Migration
  numbers in this plan are indicative. Chunks built in parallel take the next free number
  when they rebase, and keep one linear chain per app.
- New `domain/` packages are added to the import-linter "pure domain" contract in
  `pyproject.toml` in the chunk that creates them.
- New runtime dependencies get a Ruling in the PR summary (architecture §12).
- Every API operation has a `summary` and a `description` in its `extend_schema`. A chunk
  that ships an endpoint listed in `openapi.planned.yaml` deletes that entry, and any schema
  only it used, in the same commit (#205, architecture §8). `tests/api/test_api_docs.py`
  fails until it does.
- Acceptance tests create their own institution, connection and accounts (named
  `Acceptance <Topic> <uuid12>`), run stages with `StageContext(connection_ids=(id,))`, and
  delete everything they created in `finally`. Follow `tests/acceptance/test_valuations.py`.
- `make check` passes before every commit that ends a task.

## Review Focus

- **A row Eddie categorised by hand, then a sync.** The category must survive every stage,
  including refunds and a later rule that matches it. Test: task 1.3
  `test_manual_category_survives_rules_and_refunds` (extended in 4.2).
- **The model replies with something odd**: a thinking part before the text, the same
  ref twice, an id it wasn't offered, confidence `"0.9"` or `1.7`, or a truncated body. Each
  is dropped or clamped as S§4.3 says, never crashes the sync and never writes a category it
  wasn't offered. Test: task 2.1 `test_parse_response_adversarial`.
- **A 12-month backfill or an old statement import** must queue no large-transaction
  alerts and no budget alerts for past months. Test: task 7.3 `test_backfill_queues_nothing`.
- **A month boundary in London time**: a row booked on the 1st local day counts in the new
  month, and a Sunday digest is keyed by the local ISO week. Test: task 7.2
  `test_month_summary_uses_local_month` and task 7.4 `test_weekly_digest_local_sunday`.
- **An API response leaking a float or an unauthenticated route.** Test: task 11.1
  `test_every_route_needs_auth` and `test_no_float_in_any_response` (re-run in 12 and 13 over
  the new routes, because they iterate the URL resolver).

---

## Chunk 1: Rules and the categorise stage

### Task 1.1: Pure rule matcher

**Files:**
- Create: `ledger/domain/rules.py`
- Test: `tests/ledger/domain/test_rules.py`

**Interfaces:**
- Produces: `RuleSpec`, `RuleTarget` (S§4.2, exactly those fields), `fold(text) -> str`,
  `order(rules: Iterable[RuleSpec]) -> list[RuleSpec]`,
  `first_category(rules: Sequence[RuleSpec], target: RuleTarget) -> RuleSpec | None`,
  `first_flow_kind(rules, target) -> RuleSpec | None`, `matches(rule, target) -> bool`.
  `rules` passed to `first_*` are already ordered. A regex that fails to compile never matches.

- [x] **Step 1: Write failing tests**
  - `test_order_manual_before_learned_then_priority_then_id`: manual p0, learned p100, manual p5 order as manual p5, manual p0, learned p100.
  - `test_fields_come_from_different_rules`: rule A (p10, flow_kind `saving_investing`, no category) and rule B (p1, category 7). `first_flow_kind` is A and `first_category` is B.
  - `test_all_conditions_must_match`: regex + account + range. Each failing on its own means no match. Range bounds are inclusive at -500 and -100.
  - `test_regex_is_case_insensitive_search_over_folded_merchant`: `"coffee"` matches `"  The  COFFEE Shop "`.
  - `test_exact_matches_folded_whole_merchant_only`: `merchant_exact="acme ltd"` matches `"ACME  Ltd"` and not `"ACME Ltd 42"`.
  - `test_invalid_regex_never_matches`: `"("` doesn't match and doesn't raise.
  - `test_blank_merchant_matches_only_rules_without_merchant_condition`.
- [x] **Step 2: Run** `uv run pytest tests/ledger/domain/test_rules.py -q`. Expected: FAIL (module missing).
- [x] **Step 3: Implement** in `ledger/domain/rules.py`. Compile patterns with `functools.lru_cache(maxsize=512)` on the pattern string, and catch `re.error` to return None.
- [x] **Step 4: Run** the same command. Expected: PASS.
- [x] **Step 5: Commit** "Add a pure rule matcher for categories and flow kinds".

### Task 1.2: Transaction and Rule columns

**Files:**
- Modify: `ledger/models.py` (Transaction, Rule)
- Create: `ledger/migrations/0008_categorisation.py` (generated)
- Modify: `ledger/admin.py` (show the new fields read-only on Transaction, and `match_merchant_exact` and `confirmations` on Rule)
- Test: `tests/ledger/test_categorise_models.py`

**Interfaces:**
- Produces: `Transaction.CategorySource` TextChoices (`""` NONE, `rule`, `model`, `manual`,
  `refund`); fields `category_source` (CharField 10, `db_default=""`), `category_rule` (FK Rule,
  SET_NULL, null), `category_suggestion` (FK Category, SET_NULL, null, `related_name="+"`),
  `category_confidence` (Decimal 4,3, null), `category_review` (bool, `db_default=False`, partial
  index `txn_category_review`), `category_attempts` (PositiveSmallIntegerField, `db_default=0`).
  `Rule.match_merchant_exact` (CharField 255, blank, `db_default=""`), `Rule.confirmations`
  (PositiveIntegerField, `db_default=0`). The `rule_matches_something` check gains `match_merchant_exact`.
  Check `txn_confidence_0_1`.

- [x] **Step 1: Write failing tests**: `test_category_confidence_must_be_between_0_and_1` (IntegrityError at 1.001), `test_rule_with_only_exact_merchant_is_valid`, `test_category_source_choices_match_domain` (the values equal the constants `ledger/domain/rules.py` exports: `SOURCE_RULE` etc.).
- [x] **Step 2: Run** `uv run pytest tests/ledger/test_categorise_models.py -q`. Expected: FAIL.
- [x] **Step 3: Add the fields**, then `uv run python manage.py makemigrations ledger -n categorisation`.
- [x] **Step 4: Run** the tests and `uv run python manage.py makemigrations --check`. Expected: PASS, "No changes detected".
- [x] **Step 5: Commit** "Record who set each category and why a row waits for review".

### Task 1.3: Categorise stage, rules part

**Files:**
- Create: `ledger/services/categorise.py`
- Modify: `ledger/stages.py` (add `CategoriseStage`), `ops/stages.py` (insert after `FlowKindStage`)
- Test: `tests/ledger/test_categorise_stage.py`

**Interfaces:**
- Consumes: task 1.1 and 1.2.
- Produces: `categorise_window(ctx: StageContext, *, categoriser: Categoriser | None = None) -> StageResult`
  (name `"categorise"`). In this chunk `categoriser` is unused, and unmatched `""` rows are
  left alone (counted `unmatched`). `load_rules() -> list[RuleSpec]` (active rules, ordered).
  `CATEGORISED_KINDS = ("spend", "fee", "refund", "income", "interest")`.
  `CategoriseStage(categoriser_factory: Callable[[], Categoriser | None] | None = None)`.
- Counts: `rule_applied`, `rule_cleared`, `unmatched`, `moved_cleared`, `rule_invalid`.

- [x] **Step 1: Write failing DB tests**
  - `test_rule_sets_category_and_source`: the row gets category, `category_source="rule"`, `category_rule` and `category_review=False`.
  - `test_manual_category_survives_rules_and_refunds`: a manual row with a matching rule is unchanged after two runs. (Task 4.2 extends it with the refunds stage.)
  - `test_model_category_overridden_by_new_rule`.
  - `test_deleted_rule_returns_row_to_unset`: delete the rule and run again. `category_source=""` and the category is null.
  - `test_moved_kinds_lose_non_manual_category`: a `transfer` row with a rule category is cleared, and a manual one is kept.
  - `test_window_and_connection_scoping`: rows outside `since`/`until` or outside `connection_ids` are untouched.
  - `test_second_run_writes_nothing`: `updated_at` is unchanged.
- [x] **Step 2: Run** `uv run pytest tests/ledger/test_categorise_stage.py -q`. Expected: FAIL.
- [x] **Step 3: Implement.** Candidate filter: `status=booked`, `flow_kind__in=CATEGORISED_KINDS`, `category_source__in=("", "rule", "model")`, plus the window and connection filters as in `ledger/services/flow.py::_considered` (without the pad). Group writes with `bulk_update` on changed rows only. One `transaction.atomic()`.
- [x] **Step 4: Run** the stage tests, then `uv run pytest tests/ops -q` (the stage order test). Expected: PASS.
- [x] **Step 5: Commit** "Categorise rows by Eddie's rules in the sync".

### Task 1.4: Rule flow kinds, and acceptance

**Files:**
- Modify: `ledger/domain/flow.py` (`FlowInput.rule_kind: str = ""`), `ledger/services/flow.py`
- Test: `tests/ledger/domain/test_flow.py`, `tests/ledger/test_flow_stage.py`
- Create: `tests/acceptance/test_insights_rules.py`

**Interfaces:**
- Consumes: `load_rules`, `first_flow_kind`.
- Produces: `classify` precedence is pair, then rule kind, then hints, then sign. A rule kind returns reason `""`.

- [x] **Step 1: Write failing tests**: `test_rule_kind_beats_hint_but_not_pair`, `test_rule_kind_clears_transfer_unmatched` (domain), and `test_flow_stage_applies_rule_kind` (DB: an outflow with a `saving_investing` rule; after the stage, the kind is `saving_investing` and `needs_review=False`).
- [x] **Step 2: Run** `uv run pytest tests/ledger/domain/test_flow.py tests/ledger/test_flow_stage.py -q`. Expected: FAIL.
- [x] **Step 3: Implement.** The flow stage loads rules once per run and builds `RuleTarget(merchant=row.merchant or row.description, account_id, amount)`.
- [x] **Step 4: Write the acceptance test** `test_rule_categorises_on_staging`. Create a throwaway institution (`connector_type="file"`), connection, a `current` account in `settings.REPORTING_CURRENCY`, 2 booked rows with merchant `f"Acceptance Merchant {uuid}"`, a manual Rule with `match_merchant_exact` set to it, and the category `Groceries / Supermarket` (looked up by parent and name, as seeded). Run `FxStage, FlowKindStage, CategoriseStage` scoped to the connection. Assert both rows have the category with source `rule`, then a second run leaves `updated_at` unchanged. Clean up the rule, rows and institution.
- [x] **Step 5: Run** `uv run pytest tests -q -k "flow or rules"` and `make check`. Expected: PASS.
- [x] **Step 6: Commit** "Let rules set a row's flow kind and check rules on staging".

## Chunk 2: The model categoriser

### Task 2.1: Pure request and response

**Files:**
- Create: `ledger/domain/categorise.py`
- Test: `tests/ledger/domain/test_categorise.py`

**Interfaces:**
- Produces: `CategoryQuery`, `CategoryOption`, `CategoryAnswer` (S§4.3);
  `QueryRow(id: int, merchant: str, amount: int, currency: str, country: str, mcc: str)`;
  `group_queries(rows: Sequence[QueryRow]) -> tuple[list[CategoryQuery], dict[str, list[int]]]`
  (refs `q0..`, ref → row ids, one query per identical folded tuple; a blank merchant is skipped);
  `build_request(items, options) -> dict[str, object]`;
  `parse_response(body: Mapping[str, object], refs: Collection[str], option_ids: Collection[int]) -> list[CategoryAnswer]`;
  `CategoriserError(SafeError)` with `code: str`.

- [x] **Step 1: Write failing tests**
  - `test_request_contains_only_allowed_fields`: a `QueryRow` built from a dict that also has iban/description/account values (passed only so we can search for them). `json.dumps(build_request(...))` contains none of those strings. Each item's keys are exactly `{"ref","merchant","amount","currency","country","mcc"}`.
  - `test_request_schema_enumerates_offered_ids`: the `responseJsonSchema` `category_id.enum` equals the option ids. `generationConfig` has `temperature 0`, `responseMimeType "application/json"` and `thinkingConfig {"thinkingLevel": "MINIMAL"}`.
  - `test_group_queries_merges_identical_rows`.
  - `test_parse_response_takes_text_part_after_thought`: candidates parts `[{"thought": true, "text": "x"}, {"text": "{...}"}]`.
  - `test_parse_response_adversarial`: duplicate ref (first kept), unknown ref, unknown id, confidence `"0.9"` (→ `Decimal("0.9")`), `1.7` (→ 1), `-0.2` (→ 0), with non-JSON text, no candidates or `finishReason` `SAFETY` all raising `CategoriserError("bad_response")`.
  - `test_no_float_reaches_answers`: `type(answer.confidence) is Decimal`.
- [x] **Step 2: Run** `uv run pytest tests/ledger/domain/test_categorise.py -q`. Expected: FAIL.
- [x] **Step 3: Implement.** Parse the text with `json.loads(text, parse_float=Decimal, parse_int=int)`. Confidence becomes a `Decimal` via `Decimal(str(value))` only from int, Decimal or str, quantised to `0.001`.
- [x] **Step 4: Run** the tests. Expected: PASS.
- [x] **Step 5: Commit** "Build and check categoriser requests without account data".

### Task 2.2: Vertex adapter and fake

**Files:**
- Create: `ledger/categoriser.py`, `tests/fakes/categoriser.py`
- Modify: `spending/settings.py`, `.env.example`
- Test: `tests/ledger/test_categoriser_adapter.py`, `tests/test_settings_context.py`

**Interfaces:**
- Produces: `Categoriser` Protocol (`categorise(items, options) -> list[CategoryAnswer]`),
  `VertexCategoriser(http: httpx.Client, project: str, location: str, model: str, token: Callable[[], str])`,
  `vertex_host(location: str) -> str` (S§4.3 rule), `make_categoriser() -> Categoriser | None`.
  `FakeCategoriser(answers: Mapping[str, tuple[int, Decimal]], fail: str | None = None)`, keyed by merchant.
  Settings: `CATEGORISER_MODEL` (default `""`), `CATEGORISER_LOCATION` (`"eu"`),
  `CATEGORISER_MIN_CONFIDENCE` (`Decimal("0.8")`, must be in (0, 1]), `CATEGORISER_BATCH` (40, 1–100),
  `CATEGORISER_MAX_CALLS` (25, ≥ 1).

- [x] **Step 1: Write failing tests** (`httpx.MockTransport`): `test_posts_to_eu_rep_host_and_path` (URL is `https://aiplatform.eu.rep.googleapis.com/v1/projects/p/locations/eu/publishers/google/models/m:generateContent`, with a bearer header), `test_vertex_host_global_and_region`, `test_http_500_raises_code_http_500`, `test_timeout_raises_timeout`, `test_disabled_when_model_blank` (`make_categoriser()` is None), and the settings tests for bad values.
- [x] **Step 2: Run** `uv run pytest tests/ledger/test_categoriser_adapter.py tests/test_settings_context.py -q`. Expected: FAIL.
- [x] **Step 3: Implement.** The token comes from `google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])`, refreshed through `google.auth.transport.requests.Request` only when expired. The client uses `httpx.Client(timeout=30.0)`. The project is `settings.GOOGLE_CLOUD_PROJECT` (already in env).
- [x] **Step 4: Run** the tests. Expected: PASS.
- [x] **Step 5: Commit** "Call Gemini on Vertex AI through a small adapter".

### Task 2.3: Model step in the categorise stage

**Files:**
- Modify: `ledger/services/categorise.py`, `ledger/stages.py`
- Test: `tests/ledger/test_categorise_stage.py`

**Interfaces:**
- Consumes: 2.1, 2.2.
- Produces: rows still `""` after rules, with a non-blank merchant, `category_review=False` and
  `category_attempts < 3`, are sent in batches. Options are the child categories whose tree
  matches the sign: `is_spend=True` for amount < 0, all children for amount > 0, labelled
  `"<parent> / <child>"`. New counts: `model_applied`, `model_review`, `model_failed`,
  `bad_answer`, `deferred`, `no_merchant_review`, `disabled_review`.

- [x] **Step 1: Write failing tests** with `FakeCategoriser`:
  - `test_confidence_at_threshold_applied` (0.800 gives source `model`).
  - `test_below_threshold_goes_to_review_with_suggestion` (0.799 gives a null category, the suggestion, `category_review=True`).
  - `test_failure_counts_attempts_then_reviews`: `fail="http_500"`, run 3 times. Attempts go 1, 2, 3, and after the third `category_review=True`. The stage is `ok` each time.
  - `test_disabled_categoriser_sends_unmatched_to_review`.
  - `test_blank_merchant_goes_to_review_without_call`.
  - `test_max_calls_defers_rest` (batch 1, max calls 2, 3 distinct merchants gives `deferred == 1`).
  - `test_identical_rows_share_one_query`.
  - `test_model_never_overrides_rule_or_manual`.
- [x] **Step 2: Run** `uv run pytest tests/ledger/test_categorise_stage.py -q`. Expected: FAIL.
- [x] **Step 3: Implement.** Catch only `CategoriserError` around each call. Log `logger.warning("categoriser call failed: %s", exc.code)`.
- [x] **Step 4: Run** the tests. Expected: PASS.
- [x] **Step 5: Commit** "Ask the model for what the rules leave and queue doubtful answers".

### Task 2.4: Terraform, IAM and acceptance

**Files:**
- Modify: `infra/app/variables.tf` (`categoriser_model` default `"gemini-3.1-flash-lite"`, `categoriser_location` default `"eu"`), `infra/app/main.tf` (`job_env` gets `CATEGORISER_MODEL` and `CATEGORISER_LOCATION`), `infra/app/iam.tf` (`google_project_iam_member` `roles/aiplatform.user` for `jobs-runtime`, with `depends_on` the `aiplatform` API)
- Test: `tests/test_infra_run.py` (asserts the env keys exist on the job containers)
- Create: `tests/acceptance/test_insights_categoriser.py`

- [x] **Step 1: Write the failing infra test** `test_jobs_get_categoriser_env`. Run `uv run pytest tests/test_infra_run.py -q`. Expected: FAIL.
- [x] **Step 2: Edit Terraform**, then `terraform fmt -recursive infra`, and plan against staging (CLAUDE.md command). Expected: one IAM member added, and the env changes on `sync`, `daily`, `migrate` and `acceptance`.
- [x] **Step 3: Write the acceptance test** `test_real_model_categorises_synthetic_rows`. Create 2 booked GBP spend rows with merchants `f"Acceptance Bakery {uuid}"` (MCC `5462`) and `f"Acceptance Rail {uuid}"` (MCC `4111`), country `GB`. Run `FxStage, FlowKindStage, CategoriseStage()` scoped. Assert the result is `ok`, `counts["model_failed"] == 0`, and each row has `category_source == "model"` or (`category_review` and a non-null suggestion). Skip with a reason if `settings.CATEGORISER_MODEL == ""` off staging, and fail on staging.
- [x] **Step 4: Run** `make check`. Expected: PASS.
- [x] **Step 5: Commit** "Point the jobs at Gemini and check a real call on staging".

## Chunk 3: Review inbox

### Task 3.1: Learned rules and transaction resolutions

**Files:**
- Modify: `ledger/models.py` (`Rule.pending_category` FK Category null SET_NULL; `ledger/migrations/0009_rule_pending_category.py`)
- Create: `ledger/services/review.py`, `ledger/domain/learning.py`
- Test: `tests/ledger/domain/test_learning.py`, `tests/ledger/test_review_services.py`

**Interfaces:**
- Produces (pure): `LearnedState(category_id: int, confirmations: int, pending_category_id: int | None)`,
  `learn(state: LearnedState | None, chosen: int) -> LearnedState` (S§4.4 state machine: the same category
  adds +1 and clears pending; a different one sets pending first, then switches with `confirmations=1` on the second
  in a row).
- Produces (services): `set_category(txn_id: int, category_id: int, *, apply_to_similar: bool = False) -> int` (rows
  changed); `pair_with(txn_id: int, other_id: int) -> None`; `set_kind(txn_id: int, kind: str) -> None`;
  `ReviewStale(SafeError)`.

- [x] **Step 1: Write failing tests**: `test_learn_first_confirmation_creates`, `test_learn_same_category_strengthens`, `test_learn_switches_on_second_in_a_row`, `test_learn_interrupted_switch_resets` (A, B, A means A stays with pending cleared); DB `test_set_category_creates_learned_rule_exact_merchant`, `test_set_category_never_edits_manual_rule`, `test_apply_to_similar_skips_manual_rows`, `test_blank_merchant_teaches_nothing`, `test_pair_with_creates_manual_pair_and_clears_reasons`, `test_pair_with_refuses_invalid_pair` (same account gives `ValidationError`), `test_set_kind_locks`, `test_resolving_twice_raises_stale` (`set_category` on a row with `category_review=False` and source `manual` gives `ReviewStale`).
- [x] **Step 2: Run** `uv run pytest tests/ledger/domain/test_learning.py tests/ledger/test_review_services.py -q`. Expected: FAIL.
- [x] **Step 3: Implement.** A learned rule is `Rule(source="learned", match_merchant_exact=fold(merchant), set_category=..., priority=0)`. Each service is one `transaction.atomic()` with `select_for_update` on the row.
- [x] **Step 4: Run** the tests. Expected: PASS.
- [x] **Step 5: Commit** "Resolve review items and learn rules from Eddie's choices".

### Task 3.2: Inbox selector and subscription resolutions

**Files:**
- Create: `insights/selectors.py`, `insights/services/review.py`
- Test: `tests/insights/test_review.py`

**Interfaces:**
- Consumes: 3.1, and chunk 5's `Subscription.price_rise_pending`.
- Produces: `ReviewItem(id: str, kind: str, created: date, transaction_id: int | None, subscription_id: int | None, merchant: str, amount: int, currency: str, suggestion_id: int | None, confidence: Decimal | None)`;
  `review_items(*, limit: int = 50, before: str | None = None) -> list[ReviewItem]` (ordered by `created` desc, then id);
  `review_count() -> int`; `resolve(item_id: str, action: str, **params: object) -> None` with actions
  `set_category`, `pair_with`, `set_kind`, `confirm`, `dismiss`. An unknown action or id raises `ReviewStale`.

- [x] **Step 1: Write failing tests**: `test_items_cover_all_kinds` (one of each S§4.4 kind), `test_count_matches_items`, `test_resolve_each_kind_removes_it`, `test_dismissed_subscription_not_listed`, `test_confirm_price_rise_accepts_new_amount` (`typical_amount` becomes the new amount, flag cleared).
- [x] **Step 2: Run** `uv run pytest tests/insights/test_review.py -q`. Expected: FAIL.
- [x] **Step 3: Implement.** The selector reads transactions with `Q(category_review=True) | ~Q(review_reason="")` and subscriptions with `status="new"` or `price_rise_pending=True`.
- [x] **Step 4: Run** the tests. Expected: PASS.
- [x] **Step 5: Commit** "List everything waiting on Eddie in one inbox".

### Task 3.3: Admin review page and the category branch action

**Files:**
- Create: `insights/templates/admin/insights/review.html`
- Modify: `insights/admin.py` (the review page), `ledger/admin.py` (a `set_branch_is_spend` action on `CategoryAdmin` using `select_for_update`)
- Test: `tests/insights/test_review_admin.py`

**Interfaces:**
- Consumes: `review_items`, `resolve`. `ledger.admin` may not import `insights` (layers), so the page is registered in `insights/admin.py` at `/admin/insights/review/` (S§4.4), with a view added through a `get_urls` override on `SubscriptionAdmin`.

- [x] **Step 1: Write failing tests**: `test_review_page_lists_items_escaped` (a merchant `<b>x</b>` renders escaped), `test_post_resolves_and_redirects`, `test_stale_post_shows_message`, `test_branch_action_flips_children`.
- [x] **Step 2: Run** `uv run pytest tests/insights/test_review_admin.py -q`. Expected: FAIL.
- [x] **Step 3: Implement** with the existing import page (`ledger/templates/admin/ledger/import.html`) as the pattern for layout and CSRF.
- [x] **Step 4: Run** the tests. Expected: PASS.
- [x] **Step 5: Commit** "Add the review inbox to the admin".

### Task 3.4: Acceptance

**Files:**
- Create: `tests/acceptance/test_insights_review.py`
- Modify: `tests/acceptance/test_admin.py` (add `/admin/insights/review/` to the IAP-protected paths)

- [x] **Step 1: Write** `test_review_inbox_on_staging`. Create a synthetic row with `category_review=True` and a suggestion, an unpaired outflow with a `transfer` hint (run `FlowKindStage` to flag it), and a `Subscription(status="new")` with a unique merchant. Assert all 3 ids appear in `review_items(limit=500)`. Resolve them (`set_category`, `set_kind` `spend`, `dismiss`), then assert none remain and a learned rule exists for the folded merchant. Clean up the rule too.
- [x] **Step 2: Run** `make check`. Expected: PASS.
- [x] **Step 3: Commit** "Check the review inbox on staging".

## Chunk 4: Refund netting

### Task 4.1: Pure refund linking

**Files:**
- Create: `ledger/domain/refunds.py`
- Test: `tests/ledger/domain/test_refunds.py`

**Interfaces:**
- Produces: `RefundCandidate(id, account_id, booked_on, amount, currency, merchant)`,
  `Purchase(id, account_id, booked_on, amount, currency, merchant, already_refunded: int)`,
  `link_refunds(candidates: Sequence[RefundCandidate], purchases: Sequence[Purchase]) -> dict[int, int]`
  (refund id → purchase id). `WINDOW_DAYS = 120`.

- [x] **Step 1: Write failing tests**: `test_links_same_merchant_same_account`, `test_partial_refunds_fill_in_order` (purchase 100.00, refunds 30.00 then 70.00 both link, and a third of 1.00 doesn't), `test_refund_larger_than_any_purchase_unlinked`, `test_newest_fitting_purchase_wins`, `test_tie_goes_to_higher_id`, `test_120_days_inclusive_121_not`, `test_refund_before_purchase_not_linked`, `test_other_account_or_currency_not_linked`, `test_merchant_match_is_folded_exact_only` (`"Shop  A"` = `"shop a"`, `"Shop A Ltd"` ≠).
- [x] **Step 2: Run** `uv run pytest tests/ledger/domain/test_refunds.py -q`. Expected: FAIL.
- [x] **Step 3: Implement.** Process candidates by (`booked_on`, id), tracking each purchase's remaining room.
- [x] **Step 4: Run** the tests. Expected: PASS.
- [x] **Step 5: Commit** "Match refunds to the purchase they reverse".

### Task 4.2: Refunds stage

**Files:**
- Modify: `ledger/models.py` (`RefundLink.method` with `TransferPair.Method` choices, `db_default="manual"`; `ledger/migrations/0010_refundlink_method.py`), `ledger/domain/flow.py` (`FlowInput.is_refund: bool = False`, mapped to `refund` right after the pair check), `ledger/services/flow.py`
- Create: `ledger/services/refunds.py`
- Modify: `ledger/stages.py` (`RefundsStage`), `ops/stages.py` (after `CategoriseStage`)
- Test: `tests/ledger/test_refunds_stage.py`, `tests/ledger/test_categorise_stage.py`

**Interfaces:**
- Produces: `link_window(ctx) -> StageResult` (name `"refunds"`, counts `linked`, `kept`, `removed`). Candidates per S§4.5, with purchases loaded from `since − 120 days`.

- [x] **Step 1: Write failing tests**: `test_card_credit_becomes_refund_with_purchase_category` (the credit was `debt_repayment` + `transfer_unmatched`; afterwards the kind is `refund`, `category_source="refund"`, the reason is cleared and `needs_review=False`), `test_rerun_keeps_one_link`, `test_flow_stage_keeps_refund_kind_for_linked_row`, `test_stale_auto_link_removed_and_category_cleared`, `test_manual_link_never_touched`, `test_category_netting` (purchase −50.00 Groceries, refund +20.00 gives Groceries spend 30.00 via `spend_by_category` if chunk 7 has merged, else via `totals()` on the two rows), and extend `test_manual_category_survives_rules_and_refunds` with `RefundsStage`.
- [x] **Step 2: Run** `uv run pytest tests/ledger/test_refunds_stage.py tests/ledger/test_flow_stage.py -q`. Expected: FAIL.
- [x] **Step 3: Implement.** One `transaction.atomic()`. Write the refund's category only if its source isn't `manual`.
- [x] **Step 4: Run** the tests. Expected: PASS.
- [x] **Step 5: Commit** "Net refunds against their purchase in the sync".

### Task 4.3: Acceptance

- [x] **Step 1: Write** `tests/acceptance/test_insights_refunds.py::test_refund_links_on_staging`. Use a synthetic `card` account and a purchase of −40.00 with merchant `f"Acceptance Shop {uuid}"`, categorised by a manual rule, plus a +15.00 credit 10 days later with the same merchant and no hint. Run `FxStage, TransfersStage, FlowKindStage, CategoriseStage, RefundsStage` scoped, twice. Assert one `RefundLink(method="auto")`, the credit's kind is `refund` with the purchase's category, and the counts are `linked == 1` on the first run and `kept == 1` on the second.
- [x] **Step 2: Run** `make check`. Expected: PASS.
- [x] **Step 3: Commit** "Check refund netting on staging".

## Chunk 5: Subscriptions

### Task 5.1: Pure detection

**Files:**
- Create: `insights/domain/__init__.py`, `insights/domain/subscriptions.py`
- Modify: `pyproject.toml` (add `insights.domain` to the pure-domain contract)
- Test: `tests/insights/domain/__init__.py`, `tests/insights/domain/test_subscriptions.py`

**Interfaces:**
- Produces: `Charge`, `Series` (S§4.6); `INTERVALS = (7, 30, 91, 365)`, `TOLERANCE_DAYS = 3`,
  `AMOUNT_TOLERANCE = Decimal("0.10")`, `PRICE_RISE = Decimal("0.05")`;
  `detect(merchant: str, currency: str, charges: Sequence[Charge], *, today: date) -> list[Series]`;
  `is_ended(series: Series, today: date) -> bool` (no charge for `2 × interval + 3` days).

- [x] **Step 1: Write failing tests**: `test_monthly_three_charges_detected`, `test_two_monthly_not_enough`, `test_annual_two_charges_detected`, `test_gap_plus_minus_3_ok_4_not` (for each interval), `test_amount_10_percent_ok_10_1_breaks`, `test_price_rise_over_5_percent_flagged_exactly_5_not`, `test_same_day_charges_count_once`, `test_feb_28_after_jan_31_fits_monthly`, `test_longest_chain_wins_then_shorter_interval`, `test_ended_after_two_missed`. Amounts use exact `Decimal` comparisons (`amount * 100 <= median * 110`), never float.
- [x] **Step 2: Run** `uv run pytest tests/insights/domain/test_subscriptions.py -q`. Expected: FAIL.
- [x] **Step 3: Implement.** Greedy chains per interval from each start charge, and keep the best chain per S§4.6.
- [x] **Step 4: Run** the tests and `uv run lint-imports`. Expected: PASS.
- [x] **Step 5: Commit** "Detect recurring payments from charge history".

### Task 5.2: Subscriptions stage and daily task

**Files:**
- Modify: `insights/models.py` (Subscription: `account` FK null SET_NULL, `first_seen` Date null, `previous_amount` BigInt null, `price_rise_on` Date null, `price_rise_pending` bool `db_default=False`; `insights/migrations/0003_subscription_details.py`), `notify/models.py` (Type adds `subscription_new`, `subscription_price`, `promo_ending`; `notify/migrations/0002_notification_types.py`)
- Create: `insights/services/subscriptions.py`
- Modify: `insights/stages.py` (`SubscriptionsStage`, which is also used in `DAILY_TASKS`), `ops/stages.py`
- Test: `tests/insights/test_subscriptions_stage.py`

**Interfaces:**
- Produces: `refresh_subscriptions(ctx: StageContext, *, today: date) -> StageResult` (name `"subscriptions"`, counts
  `series`, `created`, `updated`, `price_rises`, `ended`, `revived`). It reads all booked `spend` rows with amount < 0 from the last
  400 days, for the merchants touched in the window (or all if unbounded). The window is used only to choose merchants.

- [x] **Step 1: Write failing tests**: `test_creates_new_series`, `test_rerun_idempotent`, `test_price_rise_sets_pending_on_active`, `test_dismissed_never_flagged_or_revived`, `test_ended_then_revived_as_new`, `test_transfer_rows_ignored`.
- [x] **Step 2: Run** `uv run pytest tests/insights/test_subscriptions_stage.py -q`. Expected: FAIL.
- [x] **Step 3: Implement.** Merchant is `fold(row.merchant)` (import `ledger.domain.rules.fold`; insights may import ledger).
- [x] **Step 4: Run** the tests. Expected: PASS.
- [x] **Step 5: Commit** "Keep detected subscriptions current in the sync and daily job".

### Task 5.3: Acceptance

- [x] **Step 1: Write** `tests/acceptance/test_insights_subscriptions.py::test_subscription_detected_on_staging`. Use 4 synthetic charges of −9.99 at 30-day steps ending yesterday, with a unique merchant. Run `SubscriptionsStage` scoped and assert one `new` series with `interval_days=30` and `typical_amount=999` (stored as a positive size). Add a fifth charge of −10.79 (+8%), re-run with status set `active`, and assert `price_rise_pending`.
- [x] **Step 2: Run** `make check`. Expected: PASS.
- [x] **Step 3: Commit** "Check subscription detection on staging".

## Chunk 6: Trips

### Task 6.1: Pure trip detection and naming

**Files:**
- Create: `ledger/domain/trips.py`
- Test: `tests/ledger/domain/test_trips.py`

**Interfaces:**
- Produces: `Span(start: date, end: date | None, countries: tuple[str, ...], last_foreign: date)`;
  `detect_trips(days: Mapping[date, frozenset[str]], home_on: Callable[[date], str | None], *, today: date) -> list[Span]`;
  `trip_name(country: str, start: date) -> str` (`"Japan, Sep 2026"`, via `pycountry.countries.get(alpha_2=...)`, and
  `common_name` when present, else `name`); `country_counts(rows) -> tuple[str, ...]` (by count desc, then code).

- [x] **Step 1: Write failing tests**: `test_two_foreign_days_open_trip`, `test_one_foreign_day_not_a_trip`, `test_two_home_days_close`, `test_silent_days_neither_break_nor_close`, `test_mixed_day_is_foreign`, `test_open_trip_has_no_end`, `test_move_changes_home_from_since` (home GB until 2026-06-01, then FR: FR days after that are home), `test_name_most_frequent_country_and_start_month`, `test_no_home_means_no_trips`.
- [x] **Step 2: Run** `uv run pytest tests/ledger/domain/test_trips.py -q`. Expected: FAIL.
- [x] **Step 3: Implement.** Walk the days in order, as S§4.7 says. The month abbreviation comes from a 12-tuple constant (`"Jan"`..`"Dec"`).
- [x] **Step 4: Run** the tests. Expected: PASS.
- [x] **Step 5: Commit** "Find trips from foreign spend against a dated home country".

### Task 6.2: Residence, trip columns and the trips stage

**Files:**
- Modify: `ledger/models.py` (`Residence(country CharField 2 with the ISO check, since DateField unique)`; `Trip.source`, `Trip.auto_name`, `Trip.name_edited`; `Transaction.trip_locked` `db_default=False`; `ledger/migrations/0011_trips.py`), `ledger/admin.py` (register `Residence`; `TripAdmin.save_model` sets `name_edited=True` when the name changed)
- Create: `ledger/services/trips.py`
- Modify: `ledger/stages.py` (`TripsStage`), `ops/stages.py` (after subscriptions)
- Test: `tests/ledger/test_trips_stage.py`

**Interfaces:**
- Produces: `tag_trips(ctx: StageContext, *, today: date) -> StageResult` (name `"trips"`, counts `trips_created`, `trips_updated`,
  `trips_removed`, `rows_tagged`, `rows_untagged`, `no_residence`). Detection always reads all spend rows. `connection_ids` limits which
  rows it reads, so the acceptance test sees only its own.

- [x] **Step 1: Write failing tests**: `test_creates_named_trip_and_tags_rows`, `test_home_country_rows_not_tagged`, `test_rerun_idempotent`, `test_edited_name_survives`, `test_locked_row_keeps_trip`, `test_undetected_auto_trip_removed_unless_edited`, `test_no_residence_does_nothing`.
- [x] **Step 2: Run** `uv run pytest tests/ledger/test_trips_stage.py -q`. Expected: FAIL.
- [x] **Step 3: Implement** the overlap matching per S§4.7.
- [x] **Step 4: Run** the tests and `makemigrations --check`. Expected: PASS.
- [x] **Step 5: Commit** "Tag trips in the sync and keep Eddie's edits".

### Task 6.3: Acceptance

- [x] **Step 1: Write** `tests/acceptance/test_insights_trips.py::test_trip_tagged_on_staging`. If no `Residence` exists, create `Residence(country="GB", since=2000-01-01)` and remember it. Rows: country `JP` on 3 consecutive days 20–18 days ago, then `GB` on the next 2 days. Run `TripsStage` scoped and assert one trip named `trip_name("JP", start)`, holding the 3 JP rows and no GB row. A re-run changes nothing. Delete the trip, the rows and the residence only if this test created it.
- [x] **Step 2: Run** `make check`. Expected: PASS.
- [x] **Step 3: Commit** "Check trip tagging on staging".

## Chunk 7: Budgets and alerts

### Task 7.1: Spend by category

**Files:**
- Modify: `ledger/domain/totals.py`
- Test: `tests/ledger/domain/test_totals.py`

**Interfaces:**
- Produces: `CategoryRow(TotalRow fields + category_id: int | None)`;
  `spend_by_category(rows: Iterable[CategoryRow], *, parents: Mapping[int, int | None], currency: str) -> dict[int | None, int]`.
  It holds each child's own spend and each top-level category's rolled-up spend, and `None` is uncategorised.

- [x] **Step 1: Write failing tests**: `test_top_level_plus_none_equals_spend_total` (a property-style loop over 200 seeded random row sets built with `random.Random(n)`, mixing kinds, signs, pending and unconverted rows), `test_refund_nets_its_category`, `test_child_rolls_up_into_parent`.
- [x] **Step 2: Run** `uv run pytest tests/ledger/domain/test_totals.py -q`. Expected: FAIL.
- [x] **Step 3: Implement** by reusing `totals()`'s kind rules through one shared helper `_spend_value(row, currency) -> int | None`, so the two can't drift.
- [x] **Step 4: Run** the tests. Expected: PASS.
- [x] **Step 5: Commit** "Break spend down by category with the same rules as the total".

### Task 7.2: Month summary selector

**Files:**
- Modify: `insights/selectors.py` (create it if chunk 3 hasn't merged)
- Create: `insights/domain/budgets.py` (pure: `BudgetLine`, `budget_lines(limits, spend, currency) -> list[BudgetLine]`, `percent(spent, limit) -> int | None` rounded down)
- Test: `tests/insights/domain/test_budgets.py`, `tests/insights/test_month_summary.py`

**Interfaces:**
- Produces: `MonthSummary(month: date, currency: str, totals: Totals, previous_spend_to_date: int, by_category: dict[int | None, int], top_categories: list[tuple[int | None, int]], budgets: list[BudgetLine], uncategorised: int)` (`uncategorised` counts the month's spend-kind rows with no category; the inbox count is chunk 3's `review_count()`, added to the API in chunk 11);
  `month_summary(month: date, *, today: date) -> MonthSummary`; `budget_limits(month: date) -> dict[int, tuple[int, str]]` (rolled forward);
  `BudgetLine(category_id, limit, currency, spent, percent: int | None, status: Literal["ok", "currency_mismatch"])`.

- [x] **Step 1: Write failing tests**: `test_percent_rounds_down` (799/1000 → 79), `test_zero_limit_percent_none`, `test_budgets_roll_forward`, `test_currency_mismatch_line`, `test_month_summary_uses_local_month` (`TIME_ZONE=Europe/London`, a row booked on the 1st), and `test_previous_month_same_day` (31 March compared with 28 February when February is shorter).
- [x] **Step 2: Run** `uv run pytest tests/insights -q -k "budget or summary"`. Expected: FAIL.
- [x] **Step 3: Implement.** Totals come from `ledger.domain.totals`, and the selector does no arithmetic beyond calling them.
- [x] **Step 4: Run** the tests. Expected: PASS.
- [x] **Step 5: Commit** "Summarise the month against its budgets".

### Task 7.3: Alerts stage

**Files:**
- Create: `insights/services/alerts.py`
- Modify: `spending/settings.py` + `infra/app` (`LARGE_TRANSACTION_MINOR`, default 25000, ≥ 1; Terraform var `large_transaction_minor`), `insights/stages.py` (`AlertsStage`), `ops/stages.py` (last in `SYNC_STAGES`)
- Test: `tests/insights/test_alerts.py`

**Interfaces:**
- Produces: `queue_alerts(ctx: StageContext, *, now: datetime) -> dict[str, int]` (counts `budget_80`, `budget_100`, `large`).
  Payloads: budget `{"category_id", "month", "threshold", "spent", "limit", "currency"}`, and large `{"transaction_id"}`.

- [x] **Step 1: Write failing tests**: `test_80_and_100_once_each_per_month`, `test_both_thresholds_in_one_run`, `test_rerun_adds_nothing`, `test_large_new_row_once`, `test_backfill_queues_nothing` (500 rows created now but booked 30–365 days ago, all above the threshold, give 0), `test_old_created_row_not_alerted`, `test_threshold_is_inclusive`.
- [x] **Step 2: Run** `uv run pytest tests/insights/test_alerts.py -q`. Expected: FAIL.
- [x] **Step 3: Implement** with `Notification.objects.get_or_create(dedupe_key=...)` as in `insights/services/valuations.py`.
- [x] **Step 4: Run** the tests. Expected: PASS.
- [x] **Step 5: Commit** "Queue budget and large-transaction alerts once each".

### Task 7.4: Digests and acceptance

**Files:**
- Modify: `insights/services/alerts.py` (`queue_digests(today: date) -> dict[str, int]`), `insights/stages.py` (`DigestsTask`), `ops/stages.py` (`DAILY_TASKS`)
- Test: `tests/insights/test_alerts.py`
- Create: `tests/acceptance/test_insights_budgets.py`

- [x] **Step 1: Write failing tests**: `test_weekly_digest_local_sunday` (key `weekly:2026-W48` for 2026-11-29, nothing on a Monday), `test_month_end_on_first_for_previous_month` (2026-12-01 gives `month_end:2026-11`), and `test_digest_payload_has_totals_no_merchants`.
- [x] **Step 2: Run** `uv run pytest tests/insights/test_alerts.py -q`. Expected: FAIL. Then implement, and run again. Expected: PASS.
- [x] **Step 3: Write** the acceptance test `test_budget_alerts_on_staging`. Use a synthetic top-level category `f"Acceptance Budget {uuid}"` (`is_spend=True`) with a child, and a budget of 100.00 for this month. Add rows of −80.00 and then −25.00 (each created now, booked today), and run `FlowKindStage, AlertsStage` scoped after each. Assert exactly one `budget:<id>:<month>:80` and one `:100`, and that a third run adds none. Delete the notifications, budget, rows and categories.
- [x] **Step 4: Run** `make check`. Expected: PASS.
- [x] **Step 5: Commit** "Queue weekly and month-end digests and check budget alerts on staging".

## Chunk 8: Net worth

### Task 8.1: Pure series

**Files:**
- Create: `insights/domain/networth.py` (and `insights/domain/__init__.py` if chunk 5 hasn't merged, plus the contract line)
- Test: `tests/insights/domain/test_networth.py`

**Interfaces:**
- Produces: `SnapshotPoint(account_id: int, as_of: date, amount_reporting: int | None, reporting_currency: str)`,
  `AccountMeta(account_id: int, group: str, country: str, is_active: bool)` (group in `cash`, `investments`, `pension`, `cards`, `loans`),
  `NetWorthDay(day: date, total: int, by_group: dict[str, int], by_country: dict[str, int], accounts: int, unconverted: int)`,
  `series(points, accounts, *, start: date, end: date, currency: str) -> list[NetWorthDay]`; `GROUP_OF = {"current": "cash", "savings": "cash", "broker": "investments", "pension": "pension", "card": "cards", "loan": "loans"}`.

- [x] **Step 1: Write failing tests**: `test_carry_forward_between_snapshots`, `test_nothing_before_first_snapshot`, `test_inactive_stops_after_last_snapshot`, `test_unconverted_counted_not_zero`, `test_breakdowns_sum_to_total` (a seeded random loop), `test_card_negative_reduces_total`, `test_empty_day_has_zero_accounts`.
- [x] **Step 2: Run** `uv run pytest tests/insights/domain/test_networth.py -q`. Expected: FAIL.
- [x] **Step 3: Implement** in one pass over the days with each account's latest point.
- [x] **Step 4: Run** the tests. Expected: PASS.
- [x] **Step 5: Commit** "Build a daily net-worth series from balance snapshots".

### Task 8.2: Selector and acceptance

**Files:**
- Modify: `insights/selectors.py` (`net_worth(start: date, end: date, *, account_ids: Collection[int] | None = None) -> list[NetWorthDay]`, `RANGES = {"1m": 30, "3m": 91, "1y": 365}` plus `"all"`)
- Test: `tests/insights/test_networth_selector.py`
- Create: `tests/acceptance/test_insights_networth.py`

- [x] **Step 1: Write failing DB tests**: `test_selector_matches_domain` and `test_points_before_start_seed_carry_forward` (a snapshot 10 days before `start` counts from day one). Run them (FAIL), implement, run again (PASS).
- [x] **Step 2: Write** the acceptance test `test_net_worth_on_staging`. Use synthetic accounts: current +1,000.00 (snapshot 5 days ago), card −200.00 (snapshot 3 days ago) and pension +5,000.00 (via `ManualValuation` 4 days ago, then `ValuationsStage`), all in the reporting currency. Run `net_worth(today-5, today, account_ids=...)` and assert the totals per day, from today−5 to today, are 1000.00, 6000.00, 5800.00, 5800.00, 5800.00 and 5800.00, in minor units. The pension counts from its own `as_of` day, because `ValuationsStage` writes the snapshot on that day.
- [x] **Step 3: Run** `make check`. Expected: PASS.
- [x] **Step 4: Commit** "Serve net worth over time and check it on staging".

## Chunk 9: Debt view

### Task 9.1: Pure projection

**Files:**
- Create: `insights/domain/debt.py`
- Test: `tests/insights/domain/test_debt.py`

**Interfaces:**
- Produces: `Terms(apr: Decimal | None, promo_apr: Decimal | None, promo_ends_on: date | None, min_payment: int | None)`,
  `Projection(payoff_on: date | None, months: int | None, balance_at_promo_end: int | None, total_interest: int)`,
  `project(owed: int, terms: Terms, monthly_payment: int | None, *, today: date) -> Projection`,
  `monthly_rate(month_end_balances: Sequence[int]) -> int | None`, `promo_warning(terms, today) -> bool` (≤ 60 days, ≥ 0).
  `MAX_MONTHS = 600`.

- [x] **Step 1: Write failing tests**: `test_zero_rate_is_balance_over_payment` (1,000.00 at 100.00 takes 10 months), `test_promo_then_apr` (hand-computed 3-month example in the test's docstring), `test_payment_not_above_interest_never`, `test_cap_600_months`, `test_interest_rounded_half_even_each_month`, `test_promo_warning_60_yes_61_no`, `test_rate_none_when_balance_not_falling`, `test_min_payment_used_without_history`.
- [x] **Step 2: Run** `uv run pytest tests/insights/domain/test_debt.py -q`. Expected: FAIL.
- [x] **Step 3: Implement.** Interest is `(Decimal(balance) * apr / Decimal(1200)).quantize(Decimal(1), ROUND_HALF_EVEN)`, and months advance by calendar month from `today`.
- [x] **Step 4: Run** the tests. Expected: PASS.
- [x] **Step 5: Commit** "Project debt payoff through a promo rate change".

### Task 9.2: Debts selector, terms validation and promo warnings

**Files:**
- Modify: `insights/models.py` (`DebtTerms.clean()`: currency must equal the account's, and the account type must be card or loan), `insights/selectors.py` (`DebtLine` and `debts(today: date, *, account_ids=None) -> list[DebtLine]`), `insights/services/alerts.py` (`queue_promo_warnings(today) -> int`), `insights/stages.py` (`PromoWarningsTask`), `ops/stages.py`
- Test: `tests/insights/test_debts.py`

**Interfaces:**
- Produces: `DebtLine(account_id, name, currency, owed: int, terms: Terms | None, monthly_payment: int | None, projection: Projection | None, promo_warning: bool)`.
  The monthly rate comes from the month-end balances of the last 3 complete months, taken from `net_worth`'s carry-forward points for that account.

- [x] **Step 1: Write failing tests**: `test_debt_line_for_card_with_terms`, `test_terms_currency_must_match`, `test_promo_warning_queued_once`. Run them (FAIL), implement, run again (PASS).
- [x] **Step 2: Commit** "List debts with payoff dates and warn before a promo ends".

### Task 9.3: Acceptance

- [x] **Step 1: Write** `tests/acceptance/test_insights_debts.py::test_debt_view_on_staging`. Use a synthetic card with month-end snapshots of −3,000.00, −2,700.00, −2,400.00 and −2,100.00 over the last 3 complete months plus today, and `DebtTerms(apr=24.900, promo_apr=0, promo_ends_on=today+30d)`. Assert `monthly_payment == 30000`, `payoff_on` is not None, `promo_warning`, and exactly one `promo:<id>:<date>` notification after running `PromoWarningsTask` twice.
- [x] **Step 2: Run** `make check`. Expected: PASS.
- [x] **Step 3: Commit** "Check the debt view on staging".

## Chunk 10: Identity and API auth

### Task 10.1: The `identity` app and token model

**Files:**
- Create: `identity/__init__.py`, `identity/apps.py`, `identity/models.py` (`RefreshToken`), `identity/migrations/0001_initial.py`, `identity/admin.py` (read-only list, revoke action)
- Modify: `spending/settings.py` (`INSTALLED_APPS`), `pyproject.toml` (root package `identity`; contracts: `identity` forbidden from importing `connections`, `ledger`, `insights`, `notify` and `ops`; those apps forbidden from importing `identity`; add `identity.domain` to the pure contract)
- Test: `tests/identity/__init__.py`, `tests/identity/test_models.py`

**Interfaces:**
- Produces: `RefreshToken(user FK auth.User CASCADE, family UUID, token_hash CharField 64 unique, created_at, expires_at, used_at null, revoked_at null)`.

- [x] **Step 1: Write failing tests**: `test_token_hash_unique` and `test_lint_imports_contracts` (runs `lint-imports` and expects exit 0). Run `uv run pytest tests/identity -q`. Expected: FAIL. Implement, then run again. Expected: PASS.
- [x] **Step 2: Commit** "Add an identity app for API sign-in".

### Task 10.2: Apple token verification

**Files:**
- Create: `identity/domain/__init__.py`, `identity/domain/apple.py` (pure claim checks), `identity/apple.py` (adapter: `PyJWKClient("https://appleid.apple.com/auth/keys")` singleton, `httpx`-free; PyJWT does the fetch)
- Modify: `pyproject.toml` (`PyJWT[crypto]>=2.15.1`), `uv.lock`, `spending/settings.py` (`APPLE_AUDIENCES`, `APPLE_ALLOWED_SUBS`: comma lists, default empty), `infra/app` (vars `apple_audiences`, `apple_allowed_subs`, default `""`, into `api_env`)
- Test: `tests/identity/test_apple.py` (a locally generated RSA key and JWKS, with `PyJWKClient` patched to return it)

**Interfaces:**
- Produces: `AppleClaims(sub: str)`; `verify_identity_token(token: str, nonce: str, *, audiences: Collection[str], allowed: Collection[str], jwks: KeyLookup, now: datetime) -> AppleClaims`;
  `SignInRefused(SafeError)` with codes `bad_token`, `bad_signature`, `bad_issuer`, `bad_audience`, `expired`, `bad_nonce`, `not_allowed`, `not_configured` (no audiences).

- [x] **Step 1: Write failing tests**: one per code, plus `test_good_token_returns_sub`, `test_nonce_compared_as_sha256_hex` and `test_hs256_token_refused` (algorithm confusion).
- [x] **Step 2: Run** `uv run pytest tests/identity/test_apple.py -q`. Expected: FAIL.
- [x] **Step 3: Implement** with `jwt.decode(token, key, algorithms=["RS256"], audience=list(audiences), issuer="https://appleid.apple.com", options={"require": ["exp", "iat", "sub", "aud", "iss"]})`, and map PyJWT's exceptions to codes.
- [x] **Step 4: Run** the tests. Expected: PASS.
- [x] **Step 5: Commit** "Verify Sign in with Apple identity tokens".

### Task 10.3: Our tokens, rotation and the auth endpoints

**Files:**
- Create: `identity/services.py`, `identity/authentication.py`, `identity/api/__init__.py`, `identity/api/views.py`, `identity/api/urls.py`, `spending/api_urls.py`
- Modify: `spending/urls.py` (mount `api/v1/` only when `role == "api"`; `local` and `ci` default to `admin`, so API tests use a urlconf built with `build_urlpatterns("api")`, as `tests/urlconfs/` already does for roles), `spending/settings.py` (`REST_FRAMEWORK` defaults: `AccessTokenAuthentication`, `IsAuthenticated`, `UNAUTHENTICATED_USER=None`)
- Test: `tests/identity/test_tokens.py`, `tests/identity/test_auth_api.py`, `tests/test_urls.py`

**Interfaces:**
- Produces: `TokenPair(access: str, refresh: str, access_expires_in: int)`; `issue_tokens(user: User, *, family: UUID | None = None, now: datetime | None = None) -> TokenPair`;
  `sign_in_with_apple(identity_token: str, nonce: str) -> TokenPair`; `refresh(token: str) -> TokenPair`; `logout(token: str) -> None`;
  `decode_access(token: str, *, now: datetime) -> int` (user id) raising `TokenRefused(SafeError)`; `ACCESS_TTL = 15 min`, `REFRESH_TTL = 30 days`.
  Routes: `POST /api/v1/auth/apple`, `/auth/refresh`, `/auth/logout` and `GET /api/v1/auth/me` (`{"user": id}`, the probe route the acceptance test uses).

- [x] **Step 1: Write failing tests**: `test_access_token_expires_after_15_minutes`, `test_access_key_is_derived_not_secret_key` (a token signed with the raw `SECRET_KEY` is refused), `test_refresh_rotates`, `test_reused_refresh_revokes_family`, `test_expired_refresh_refused`, `test_logout_revokes`, `test_apple_endpoint_401_generic_body` (the body is `{"detail": "sign-in refused"}` for every code), `test_me_requires_token`, `test_admin_role_has_no_api` (`build_urlpatterns("admin")` resolves no `api/v1/`), `test_logs_never_contain_token` (caplog).
- [x] **Step 2: Run** `uv run pytest tests/identity tests/test_urls.py -q`. Expected: FAIL.
- [x] **Step 3: Implement.** The key is `hmac.new(settings.SECRET_KEY.encode(), b"identity.access-token", hashlib.sha256).digest()`. Refresh tokens are `secrets.token_urlsafe(32)`, stored as a sha256 hex. `refresh` uses `select_for_update` on the token row.
- [x] **Step 4: Run** the tests. Expected: PASS.
- [x] **Step 5: Commit** "Issue and rotate API tokens after Apple sign-in".

### Task 10.4: Acceptance

- [x] **Step 1: Write** `tests/acceptance/test_api_auth.py`:
  - `test_forged_apple_token_refused`: POST a self-signed RS256 JWT to `{API_URL}/api/v1/auth/apple`. Expect 401.
  - `test_minted_token_reaches_me_and_reuse_revokes`: create user `f"acceptance-{uuid}"`, `issue_tokens(user)`, and GET `/api/v1/auth/me` with the bearer token. Expect 200. Then refresh twice with the same refresh token: the second gets 401 and the family is revoked. Delete the user.
  - `test_admin_service_has_no_api`: `{ADMIN_URL}/api/v1/auth/me` isn't 200 (IAP 302/401/403, or 404 behind it).
- [x] **Step 2: Run** `make check`. Expected: PASS.
- [x] **Step 3: Commit** "Check API sign-in on staging".

## Chunk 11: API base, summary and transactions

### Task 11.1: API glue and the schema

**Files:**
- Create: `spending/api.py` (`MoneyField(amount_attr, currency_attr)`, `CursorPagination` subclass ordered by `("-booked_on", "-id")`, `page_size=50`, `max_page_size=100`), `openapi.yaml`
- Modify: `pyproject.toml` (`drf-spectacular>=0.30.0`), `uv.lock`, `spending/settings.py` (`DEFAULT_SCHEMA_CLASS`), `spending/api_urls.py` (`GET /api/v1/schema` via `SpectacularAPIView`, authenticated)
- Test: `tests/api/__init__.py`, `tests/api/test_api_base.py`

- [x] **Step 1: Check drf-spectacular on Django 6.1 first.** `uv add drf-spectacular` and `uv run python manage.py spectacular --file /tmp/s.yaml --validate --fail-on-warn`. If it errors on Django 6.1, stop the chunk and return `needs_approval`, proposing either pinning a fork or writing the schema by hand (S§9 K4).
- [x] **Step 2: Write failing tests**: `test_every_route_needs_auth` (walk `get_resolver(build_urlpatterns("api"))`, and every `api/v1/` route except `auth/apple`, `auth/refresh` and `auth/logout` gives 401 without a token, for each of its methods), `test_no_float_in_any_response` (helper `assert_no_float(obj)`, applied to every GET in `tests/api` through a shared fixture `api_client`), and `test_openapi_up_to_date` (generate and compare with the committed `openapi.yaml`; the failure message names `make schema`).
- [x] **Step 3: Run** `uv run pytest tests/api -q`. Expected: FAIL. Implement, add a `make schema` target, regenerate, then run again. Expected: PASS.
- [x] **Step 4: Commit** "Add the API's money field, pagination and schema".

### Task 11.2: Summary and widget

**Files:**
- Create: `insights/api/__init__.py`, `insights/api/serializers.py`, `insights/api/views.py`, `insights/api/urls.py`
- Modify: `spending/api_urls.py`
- Test: `tests/api/test_summary.py`

**Interfaces:**
- Consumes: `month_summary` (7.2).
- Produces: `GET /api/v1/summary?month=YYYY-MM` (default current; a bad month gives 400) returning spend, income, the moved kinds, previous spend to date, top 5 categories `{id, name, spend}`, budgets, `unconverted`, `pending_excluded` and `review_count`. `GET /api/v1/widget` returns `{month_spend, budget_percent, top_categories[3]}`, where `budget_percent` is total spend over the sum of limits, rounded down, or null.

- [x] **Step 1: Write failing tests**: `test_summary_equals_selector`, `test_summary_bad_month_400`, `test_widget_top_three`. Run them (FAIL), implement, run again (PASS).
- [x] **Step 2: Commit** "Serve the month summary and widget".

### Task 11.3: Transactions list and connections

**Files:**
- Create: `ledger/api/{__init__,serializers,views,urls}.py`, `connections/api/{__init__,serializers,views,urls}.py`
- Modify: `ledger/selectors.py` (`transactions(*, category: int | None, account: int | None, trip: int | None, q: str) -> QuerySet[Transaction]`), `spending/api_urls.py`
- Test: `tests/api/test_transactions.py`, `tests/api/test_connections.py`

**Interfaces:**
- Produces: `GET /api/v1/transactions` items `{id, booked_on, merchant, amount{amount,currency}, amount_reporting{...}|null, original{...}|null, fx_rate (string)|null, fx_source, flow_kind, category, category_source, trip, account{id,name}, status, needs_review}`.
  `GET /api/v1/connections` returns `{id, institution, status, last_synced_at, consent_expires_at, last_error_code}`. `last_error` is shown only as its code token, never free text.

- [x] **Step 1: Write failing tests**: `test_cursor_pages_are_stable_with_equal_dates`, `test_filters_and`, `test_q_matches_merchant_or_description_case_insensitive`, `test_fx_rate_is_string`, `test_connections_hide_free_text_error`. Run them (FAIL), implement, run again (PASS).
- [x] **Step 2: Commit** "Serve transactions and connection health".

### Task 11.4: Acceptance

- [x] **Step 1: Write** `tests/acceptance/test_api_reads.py`. A fixture `api_token` mints tokens for a throwaway user (task 10.4's pattern). `test_summary_matches_selector_on_staging` GETs `/api/v1/summary` and compares it with `month_summary` computed in the test (staging data, whatever it holds). `test_transactions_page_on_staging` creates 3 synthetic rows, GETs with `account=<id>&limit=2` and follows the cursor: 3 rows in total, newest first. `test_unauthenticated_401_on_staging` checks `/api/v1/summary` without a token.
- [x] **Step 2: Run** `make check`. Expected: PASS.
- [x] **Step 3: Commit** "Check the first API reads on staging".

## Chunk 12: API reads for the inbox and insights

### Task 12.1: Review and budgets

**Files:**
- Modify: `insights/api/{serializers,views,urls}.py`
- Test: `tests/api/test_review_api.py`, `tests/api/test_budgets_api.py`

**Interfaces:**
- Produces: `GET /api/v1/review?cursor` gives `ReviewItem`s and `count`. `GET /api/v1/budgets?month` gives budget lines, including categories without a budget but with spend (`limit: null`).

- [x] **Step 1: Write failing tests**: `test_review_lists_items_and_count`, `test_budgets_roll_forward_visible`. Run them (FAIL), implement, run again (PASS).
- [x] **Step 2: Commit** "Serve the review inbox and budgets".

### Task 12.2: Net worth, debts, subscriptions and trips

**Files:**
- Modify: `insights/api/*`, `ledger/api/*` (trips), `ledger/selectors.py` (`trips() -> list[TripLine]` with spend totals via `totals()` over each trip's rows)
- Test: `tests/api/test_wealth_api.py`, `tests/api/test_subscriptions_trips_api.py`

**Interfaces:**
- Produces: `GET /api/v1/net-worth?range=1m|3m|1y|all` gives `{series: [{day, total}], latest: {by_group, by_country}}`, thinned to weekly (Sundays plus the last day) beyond 1y. `GET /api/v1/debts`, `GET /api/v1/subscriptions` (`{id, merchant, interval_days, typical{...}, last_seen, status, price_rise_pending, monthly_equivalent}`, where `monthly_equivalent` is `typical × 30 // interval_days` in integer minor units, labelled approximate in the schema). `GET /api/v1/trips` gives `{id, name, start, end, countries, spend{...}, unconverted}`.

- [x] **Step 1: Write failing tests**: `test_net_worth_range_and_thinning`, `test_bad_range_400`, `test_debts_payload`, `test_subscription_monthly_equivalent_integer`, `test_trip_spend_equals_totals`. Run them (FAIL), implement, run again (PASS).
- [x] **Step 2: Regenerate** `openapi.yaml` (`make schema`) and commit "Serve net worth, debts, subscriptions and trips".

### Task 12.3: Acceptance

- [x] **Step 1: Write** `tests/acceptance/test_api_insights.py`. For each of `/review`, `/budgets`, `/net-worth?range=1m`, `/debts`, `/subscriptions` and `/trips`, build the matching synthetic data (reuse helpers from the chunk 3–9 acceptance modules, moved into `tests/acceptance/insights_data.py`), GET with `api_token`, and compare with the selector's result computed in the test.
- [x] **Step 2: Run** `make check`. Expected: PASS.
- [x] **Step 3: Commit** "Check the insight endpoints on staging".

## Chunk 13: API edits, devices and sync

Added by #205 after this chunk was planned: its endpoints are documented in
`openapi.planned.yaml` until they ship. When this chunk lands, give each new operation a
summary and a description, and delete their planned entries.

### Task 13.1: Transaction edits and review resolution

**Files:**
- Modify: `ledger/api/*`, `insights/api/*`
- Test: `tests/api/test_edits.py`

**Interfaces:**
- Consumes: `set_category`, `pair_with`, `set_kind`, `resolve`.
- Produces: `PATCH /api/v1/transactions/{id}` takes `{category?, apply_to_similar?, trip? (int|null), kind?, pair_with?}`. `trip` sets `trip_locked=True` (null untags and locks). The answer is 200 with the row, 400 on a validation error, or 409 on `ReviewStale`. `POST /api/v1/review/{id}/resolve` takes `{action, ...params}`, and returns 204 or 409.

- [x] **Step 1: Write failing tests**: `test_patch_category_learns_rule`, `test_patch_trip_locks`, `test_patch_kind_transfer_requires_pair_with`, `test_resolve_stale_409`. Run them (FAIL), implement, run again (PASS).
- [x] **Step 2: Commit** "Let the app recategorise, tag trips and resolve the inbox".

### Task 13.2: Budgets, trips, subscriptions, valuations and devices

**Files:**
- Create: `insights/services/budgets.py` (`set_budgets(month: date, limits: Mapping[int, int]) -> None`: upserts that month's rows in the reporting currency; a limit of `null` deletes the row), `notify/services.py` (`register_device(token: str) -> Device`), `notify/api/*`
- Modify: `insights/api/*`, `ledger/api/*`, `ledger/services/trips.py` (`rename_trip(trip_id, name)` sets `name_edited`), `insights/services/subscriptions.py` (`dismiss`)
- Test: `tests/api/test_edits.py`

**Interfaces:**
- Produces: `PUT /api/v1/budgets?month` takes `{limits: {category_id: minor|null}}`. `PATCH /api/v1/trips/{id}` takes `{name}`. `PATCH /api/v1/subscriptions/{id}` takes `{status: "dismissed"|"active"}`. `POST /api/v1/valuations` takes `{account, as_of, amount}` (through `ManualValuation.full_clean()`, then `snapshot_valuations([account])`). `POST /api/v1/devices` takes `{apns_token}` (64–200 hex chars).

- [x] **Step 1: Write failing tests**: `test_put_budgets_upsert_and_delete`, `test_rename_trip_survives_trips_stage`, `test_valuation_rejects_non_manual_account`, `test_device_upsert_idempotent`. Run them (FAIL), implement, run again (PASS).
- [x] **Step 2: Commit** "Let the app set budgets, rename trips and enter valuations".

### Task 13.3: `POST /sync`

**Files:**
- Create: `ops/api/{__init__,views,urls}.py`, `ops/services.py` addition `request_sync(*, now: datetime, runner: Callable[[], str]) -> SyncOutcome`, and adapter `ops/runjobs.py` (`run_sync_job() -> str`: `POST https://run.googleapis.com/v2/projects/{p}/locations/{region}/jobs/sync:run` with `httpx` and a `google.auth` token, timeout 10 s)
- Modify: `ops/models.py` (`SyncRequest(requested_at DateTimeField default now, status CharField pending/started/failed, execution CharField blank)`, indexed on `requested_at`; `ops/migrations/`), `infra/app/iam.tf` (`google_cloud_run_v2_job_iam_member` on the `sync` job: `roles/run.invoker` for `api-runtime`), `infra/app/main.tf` (`api_env` gets `GOOGLE_CLOUD_REGION = var.region`), `spending/api_urls.py`
- Test: `tests/ops/test_sync_api.py`, `tests/test_infra_run.py`

**Interfaces:**
- Produces: `SyncOutcome(started: bool, execution: str | None, retry_after: int | None)`. The check runs in one `transaction.atomic()` that first takes `pg_advisory_xact_lock` on a fixed key, so concurrent calls queue. Refuse if a non-failed `SyncRequest` was made, or a `JobRun(name="sync")` started, within the last 60 minutes; or if 4 non-failed `SyncRequest`s were made, or 8 `sync` `JobRun`s started, today in local time (S§4.12). Otherwise write a `pending` `SyncRequest` and commit, and only then call `runner()`. Success sets `started` and the execution name; a Run API error sets `failed`, which doesn't count. The answer is 202 `{execution}`, or 429 with a `Retry-After` header. A Run API error gives 502 with a code and no body echo.

- [ ] **Step 1: Write failing tests**: `test_starts_when_quiet`, `test_429_within_hour` (a `JobRun` and, separately, a `SyncRequest`), `test_429_before_job_row_exists` (call twice with a runner that writes no `JobRun`: the second gets 429 and the runner ran once), `test_request_committed_before_runner` (the runner sees the `pending` row from a second connection), `test_429_after_4_on_demand_today`, `test_429_after_8_runs_today`, `test_failed_request_does_not_count`, `test_run_api_error_502`, `test_api_runtime_can_invoke_only_sync` (Terraform text test). Run them (FAIL), implement, run again (PASS). `terraform fmt -recursive infra` and the staging plan show one IAM member on the `sync` job only.
- [ ] **Step 2: Commit** "Start a sync when the app opens, at most hourly".

### Task 13.4: Acceptance

- [ ] **Step 1: Write** `tests/acceptance/test_api_edits.py`. `test_patch_category_on_staging` uses a synthetic row with `category_review`: PATCH its category with `apply_to_similar`, assert the learned rule exists, and clean up. `test_budget_put_on_staging` PUTs a synthetic category's limit, GETs `/budgets` and sees it, then cleans up. `test_sync_endpoint_on_staging` POSTs `/sync`, expecting 202 or 429 (a deploy's own sync may be running), and an immediate second POST gets 429. That holds even if the first started an execution, because its `SyncRequest` is already committed. `test_device_register_on_staging` POSTs a synthetic 64-hex token and deletes it.
- [ ] **Step 2: Run** `make check`. Expected: PASS.
- [ ] **Step 3: Commit** "Check the API edits and sync trigger on staging".
