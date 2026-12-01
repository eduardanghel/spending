# M4 design: insights

Milestone 4 turns the reconciled ledger from M2 and M3 into the answers Eddie actually
wants: where the money went by category, which payments recur, which credits are
refunds, what each trip cost, how the month is tracking against budget, what he's worth,
and when each debt will be gone. It also builds the authenticated REST API the iOS app
(M5) will read, so every number can be checked over HTTP on staging before any Swift exists.

Research: `docs/research/m4-insights.md` (R§n). Architecture: `docs/architecture.md`,
amended in this PR (decision records dated 2026-11-29 for #53).

## 1. Why, and what changed since the milestone was drafted

The M4 issues (#29–#36, #7) were drafted before any code existed. Since then:

- **The categoriser model is Gemini, not Claude.** Eddie said on #7: "use Gemini 3.1
  Flash Lite", model `publishers/google/models/gemini-3.1-flash-lite`. It isn't served in
  europe-west2: a probe from this run got a 404 there, and answers on Vertex AI's `eu`
  multi-region endpoint (R§1). Gemini needs no Model Garden terms, and the API is already
  enabled, so #7 has nothing left for Eddie to do.
- **Totals already exist.** `ledger/domain/totals.py` computes spend, income and moved
  amounts by flow kind, and `ledger/selectors.reconcile` serves the admin's reconciliation
  page. M4 adds a per-category breakdown on top of the same rules. It doesn't add a second
  definition of "spend".
- **`review_reason` is one column**, owned by the transfers stage (`transfer_ambiguous`)
  and the flow-kind stage (`transfer_unmatched`), and `needs_review` mirrors it. M2 (§4.6)
  left M4 to decide how the inbox grows.
- **Rows mostly lack a country.** BankSync sends none (M2 K4), so only file imports with a
  location (the Swiss card files) can open a trip. That limit is stated in §9 (K2). No
  country is guessed.
- **Card and loan balances are already negative** (`−abs(reported)`, M2 Ruling 11), so net
  worth is a plain sum of snapshots. The M3 plan asked M4 to carry each account's last
  balance forward (M3 §11).
- **Notifications are only queued so far.** `notify.Notification` rows exist, and the
  valuation reminder queues them, but nothing sends a push. APNs needs Eddie's Apple
  Developer account and `.p8` key (#8, M5).
- **The API, auth and alert drafts sat in M4** (#34, #35, #36), but the spec and
  architecture §8 placed auth in M5. Ruling R1 settles it: the backend API and auth are
  built here, and APNs delivery stays in M5.

## 2. Goals, non-goals, anti-goals

**Goals**

1. Every booked spend row gets a category from Eddie's rules, from the model, or from Eddie
   through the review inbox. A manual choice is never overwritten.
2. The review inbox lists everything a human must settle: low-confidence categories,
   ambiguous and unmatched transfers, and new or repriced subscriptions. Resolving an item
   changes the ledger and, for categories, teaches a rule.
3. Refunds net against their purchase's category. Recurring series are found and their
   price rises flagged. Trips are tagged and named.
4. Month-to-date spend per category against the month's budget, with 80% and 100% alerts
   queued once per category per month, and an alert for any large transaction.
5. A daily net-worth series with a breakdown by account type and country, and a debt view
   with a payoff date and a promo-end warning.
6. `/api/v1` with Sign in with Apple, serving every screen in the spec's API table except
   `POST /imports` (which stays in M5 with the share extension), and a committed OpenAPI schema.

**Non-goals**

- Sending pushes (APNs) and the digest schedule's delivery time: M5 (#39) delivers queued
  notifications. M4 queues them with ids and computed figures.
- Consent-expiry reminders and the 24-hour health check: M6 (#41).
- `POST /imports`: M5, with the share extension (spec amendment, 2026-11-29).
- Merchant renames by rule: the spec's `Rule` sets category and flow kind only. It's a follow-up.
- Holdings-level investment values: one balance per account (decision #52).

**Anti-goals** (failures even if it all "works")

- A number that changes because a stage overwrote Eddie's own choice.
- Anything beyond merchant, amount, currency, country and MCC in a model request.
- A refund link, trip or subscription invented from a guess (fuzzy merchant names, a
  country inferred from a currency or a city name).
- A total that silently treats an unconverted row as zero, or a second definition of spend.
- Alerts that flood on a backfill: a 12-month import must not queue a year of
  large-transaction pushes.
- Any `/api/v1` route reachable without a valid access token, except `POST /auth/apple`
  and `POST /auth/refresh`.

## 3. Approaches considered

**Where the review inbox lives.**
(a) A `ReviewItem` table that every stage writes. It's one queue, but it duplicates state
that already lives on the rows, so the two can disagree.
(b) Keep each reason on its own row and build the inbox in a selector that reads
transactions with a transfer reason, transactions waiting on a category, and new or
repriced subscriptions. The state can't drift, and no M2 stage changes.
(c) Turn `needs_review` into a generated column over several reasons. That's tidy, but
converting a live column breaks expand-then-contract.
**Chosen: (b).** Category review gets its own column (`category_review`), so the
transfer stages' ownership of `needs_review` and `review_reason` stays exactly as M2 built
it.

**How a rule's flow kind takes effect.**
(a) The categorise stage writes `flow_kind`. The flow-kind stage would rewrite it on the
next run, so the two stages would fight.
(b) The flow-kind stage evaluates the rules' `set_flow_kind` itself, through the same pure
rule matcher. **Chosen.** A rule can't turn a paired transfer leg into spend: a pair
always decides first.

**Net-worth storage.**
(a) A `NetWorthSnapshot` table written daily. It goes stale when a late balance arrives,
and it's a second source of truth.
(b) Compute the series from `BalanceSnapshot`, carrying each account's last balance
forward. **Chosen.** Balances are already snapshotted daily per account (the spec's
"snapshotted daily"), and a re-run fixes history for free.

**Calling the model.** (a) The `google-genai` SDK. (b) `httpx` plus `google-auth`, both
already dependencies, posting one documented REST call. **Chosen: (b)**, with no new
dependency (R§1).

**Where the API's identity code lives.** (a) `spending/`. It may not hold models or domain
logic (architecture §2). (b) A new `identity` app at the bottom of the dependency order,
next to `notify`. **Chosen: (b).** Nothing imports it except `spending/urls.py` and
`spending/settings.py`.

## 4. Design

### 4.1 Pipeline after M4

```
SYNC:  ingest → normalise → balances → valuations → fx → transfers → flow_kind
       → categorise → refunds → subscriptions → trips → alerts
DAILY: fx_rates → valuation_reminders → subscriptions → promo_warnings → digests
```

Each new stage takes the usual `StageContext` (connection ids, `since`/`until`), is
idempotent, returns counts only, and runs in one `transaction.atomic()`. A failure stops
the run, because these stages are cross-account like transfers (architecture §5). The one
exception is the model call. A Vertex failure isn't a bug, so the categorise stage
catches it and leaves the rows for the next run (§4.3).

### 4.2 Rules and the categorise stage (chunk 1)

**Columns added to `Transaction`** (expand-only, all with defaults):

| Column | Meaning |
| --- | --- |
| `category_source` | `""` (not yet), `rule`, `model`, `manual`, `refund`. Who set `category` |
| `category_rule` | FK to the `Rule` that set it, null otherwise (SET_NULL) |
| `category_suggestion` | FK to `Category`: the model's low-confidence guess, shown in the inbox |
| `category_confidence` | `Decimal(4,3)`, null unless the model answered |
| `category_review` | bool, with a partial index: waiting on Eddie for a category |
| `category_attempts` | small int: model calls that failed for this row, which caps retries |

**`Rule` gains** `confirmations` (int, default 0, used by learned rules) and a
`match_merchant_exact` text field. A learned rule matches the merchant exactly, after case
and space folding. That avoids building a regex from merchant text.

**Which rows are categorised.** Booked rows whose `flow_kind` is `spend`, `fee`,
`refund`, `income` or `interest`, whose `category_source` isn't `manual` or `refund`. Rows
whose kind is `transfer`, `debt_repayment` or `saving_investing` aren't categorised: their
kind already says what they are, and `category` is cleared on them unless it's manual.

**Matching** is pure, in `ledger/domain/rules.py`:

```python
@dataclass(frozen=True, slots=True)
class RuleSpec:
    id: int
    source: str                 # "manual" | "learned"
    priority: int
    merchant_regex: str         # "" = any
    merchant_exact: str         # "" = any; folded
    account_id: int | None
    amount_min: int | None      # signed minor units of the row's own currency, inclusive
    amount_max: int | None
    category_id: int | None
    flow_kind: str              # "" = doesn't set

@dataclass(frozen=True, slots=True)
class RuleTarget:
    merchant: str               # merchant, else description, as stored
    account_id: int
    amount: int

def order(rules) -> list[RuleSpec]          # manual before learned, then priority desc, then id
def first_category(rules, target) -> RuleSpec | None
def first_flow_kind(rules, target) -> RuleSpec | None
def fold(text: str) -> str                  # casefold + collapse whitespace
```

Each field is set by the first rule in `order` that matches and sets that field. So a
high-priority "this account's outflows are saving" rule and a lower "Supermarket X is
Groceries" rule can both apply. Regexes run with `re.search(..., re.IGNORECASE)` over the
folded merchant. `Rule.clean()` already rejects bad patterns, and the stage skips a rule
whose pattern fails to compile (counted as `rule_invalid`), so one bad rule can't stop a sync.

**The stage.** For each candidate whose `category_source` is `""`, `rule` or `model`, it
evaluates the rules:
- Match: set the category, `category_source=rule`, `category_rule`, clear the suggestion,
  confidence and `category_review`.
- No match, and the row was `rule`: the rule was deleted or changed. Clear it back to `""`
  so the model step picks it up.
- No match and `""`: hand the row to the model step (§4.3). A `model` row keeps its
  category, and a later rule overrides it.

**Flow kind from rules.** `ledger/domain/flow.classify` gains `rule_kind: str` (`""` when
no rule sets one), applied after pairing and before hints: a paired row's kind still comes
from the pair. A rule kind also clears `transfer_unmatched`, because Eddie has said what
the row is. The flow-kind stage builds `RuleTarget`s and calls `first_flow_kind`.

### 4.3 The model categoriser (chunk 2)

**Adapter** `ledger/categoriser.py` (an adapter like `connections/secrets.py`, so it may
import `google.auth` and `httpx`):

```python
class Categoriser(Protocol):
    def categorise(self, items: Sequence[CategoryQuery], categories: Sequence[CategoryOption]) -> list[CategoryAnswer]: ...

class VertexCategoriser:   # REST generateContent, httpx with timeout=30s, token from google.auth.default()
class FakeCategoriser:     # tests: answers from a dict keyed by merchant
def make_categoriser() -> Categoriser | None   # None when CATEGORISER_MODEL is ""
```

**Pure request and response** in `ledger/domain/categorise.py`:

```python
@dataclass(frozen=True, slots=True)
class CategoryQuery:      # exactly the five allowed fields plus an opaque ref
    ref: str              # "q0", "q1"... per batch, never a row id
    merchant: str
    amount: int           # signed minor units
    currency: str
    country: str          # "" when blank
    mcc: str              # "" when blank

@dataclass(frozen=True, slots=True)
class CategoryOption:
    id: int
    label: str            # "Groceries / Supermarket"

@dataclass(frozen=True, slots=True)
class CategoryAnswer:
    ref: str
    category_id: int
    confidence: Decimal   # parsed from the JSON text as Decimal, clamped to [0, 1]

def build_request(items, options) -> dict[str, object]         # generateContent body
def parse_response(body: Mapping[str, object], refs, option_ids) -> list[CategoryAnswer]
def group_queries(rows) -> tuple[list[CategoryQuery], dict[str, list[int]]]
```

- **Payload.** System instruction plus one user part: JSON with `categories` (id and
  label, children only, for spend and non-spend trees in step with the row's sign) and
  `items`. `generationConfig`: `temperature 0`, `responseMimeType application/json`,
  `responseJsonSchema` with `category_id` as an integer `enum` of the offered ids,
  `thinkingConfig.thinkingLevel MINIMAL`. R§1 shows this shape working.
- **Grouping.** Rows with identical (folded merchant, amount, currency, country, MCC) share
  one query. Batches hold at most `CATEGORISER_BATCH` (default 40) queries, and a run makes at
  most `CATEGORISER_MAX_CALLS` (default 25) calls. The rest wait for the next sync and are
  counted as `deferred`.
- **Applying answers.** If confidence ≥ `CATEGORISER_MIN_CONFIDENCE` (default `0.8`, a
  `Decimal` setting), set the category with `category_source=model`. Otherwise
  `category_suggestion` and `category_confidence` are set, `category_review=True`, and the
  category stays null. An answer whose ref or id wasn't offered, or whose category was
  deleted during the call, is dropped and counted as `bad_answer`, and so is a sent row
  the reply leaves out. That row gains 1 `category_attempts` and is retried next run, so
  the 3-attempt cap below also covers a model that keeps skipping a row.
- **Failure.** HTTP errors, timeouts, malformed JSON, or an empty or blocked candidate
  raise `CategoriserError(SafeError)` with a code (`http_<status>`, `timeout`,
  `bad_response`). The stage catches it, adds 1 to `category_attempts` on the batch's rows,
  counts `model_failed`, logs at WARNING with the code only, and returns `ok=True`. After 3
  failed attempts a row gets `category_review=True` with no suggestion, so it reaches the
  inbox instead of retrying forever. A disabled categoriser (`CATEGORISER_MODEL=""`) does
  the same at once: every unmatched row waits in the inbox.
- **Privacy.** A unit test builds a request from a row carrying every field the ledger
  has, and asserts the serialised body contains only the five values. It contains no
  account, IBAN, description, id or date. Logs carry counts only.
- **Blank merchant.** A row whose merchant is blank is never sent, and the description is
  never put in its place, even though the rule step (§4.2) matches rules against the
  description in that case: rules run locally, and the model may see only the five
  fields. The row goes straight to review and is counted as `no_merchant_review` (§6).
- **Config.** Settings `CATEGORISER_MODEL` (default `""`), `CATEGORISER_LOCATION`
  (default `eu`), `CATEGORISER_MIN_CONFIDENCE`, `CATEGORISER_BATCH`,
  `CATEGORISER_MAX_CALLS`. The host is `aiplatform.<loc>.rep.googleapis.com` for `eu`/`us`,
  `aiplatform.googleapis.com` for `global`, else `<loc>-aiplatform.googleapis.com`.
  Terraform variables `categoriser_model` (default `gemini-3.1-flash-lite`) and
  `categoriser_location` (default `eu`) feed the job env, and `jobs-runtime` gets
  `roles/aiplatform.user` on its project in `infra/app/iam.tf`.

### 4.4 Review inbox (chunk 3)

**Selector** `insights/selectors.review_items(limit, cursor)` returns `ReviewItem`
dataclasses, newest first:

| `kind` | Source | Resolutions |
| --- | --- | --- |
| `category` | `Transaction.category_review` | `set_category(category_id, apply_to_similar)` |
| `transfer_ambiguous`, `transfer_unmatched` | `review_reason` | `pair_with(other_txn_id)`, `set_kind(kind)` |
| `subscription_new`, `subscription_price` | `Subscription.status=new` or `price_rise_pending` | `confirm`, `dismiss` |

Each item carries an opaque id (`txn:<id>`, `sub:<id>`), its kind and the row's display
fields. `review_count()` feeds the badge. The selector lives in `insights` because it reads
`Subscription`. It reads ledger rows through ledger's own selectors.

**Services** in `ledger/services/review.py` (transactions) and `insights/services/review.py`
(the dispatcher and subscriptions):

- `set_category(txn, category, apply_to_similar)` sets `category_source=manual` and clears
  review. It then **learns** (§2 R§2): a learned rule for the folded merchant is created at
  `confirmations=1`. If one exists with the same category, its `confirmations` goes up by 1.
  If one exists with a different category, it switches only when this is the second
  confirmation in a row for the new category. Until then it's tracked in
  `Rule.pending_category`. A row with a blank merchant teaches nothing. Manual rules are
  never touched by learning.
- With `apply_to_similar`, Eddie has said every such row is this category, so the learned
  rule takes the new category at once (`confirmations=1`, pending cleared) instead of
  waiting for a second choice in a row. A disabled learned rule is switched back on. The
  other rows with the same folded merchant then get the category at once
  (`category_source=rule`, pointing at the learned rule), but only the rows the categorise
  stage itself handles: booked, kind spend, fee, refund, income or interest, and source
  blank, `rule` or `model`. A row a manual rule would claim first is left alone, as are
  manual and refund-sourced rows, and pending or moved-kind rows. See the #187 decision
  record.
- `pair_with(txn, other)` creates a `manual` `TransferPair` after `transfer_pair_errors`
  checks it, and clears both legs' reasons. The flow-kind stage then gives them their kinds.
- `set_kind(txn, kind)` sets `flow_kind`, `flow_kind_locked=True` and clears the reason.
  That is "not a transfer".
- Subscriptions: `confirm` sets `active` (and accepts the new price). `dismiss` sets
  `dismissed`, which detection never resurrects.

All resolutions are idempotent, and they refuse an item that's no longer pending with
`ReviewStale(SafeError)`.

**Admin.** A "Review inbox" admin page (`/admin/insights/review/`, in `insights` because it reads subscriptions) lists the items with the
same actions. The admin gains the `set_branch_is_spend` action (M2 §11), taken under
`select_for_update`.

### 4.5 Refund netting (chunk 4)

The `refunds` stage, with its logic pure in `ledger/domain/refunds.py`:

- **Refund candidates.** Booked, unpaired rows with `amount > 0`, a non-blank merchant,
  converted, and kind `refund`, `income` or `debt_repayment` flagged `transfer_unmatched`.
  A row whose kind is locked is a candidate only if it's locked as `refund`, so Eddie
  locking a linked refund as a refund keeps its link and category (#215). That last kind is how a card refund with no provider hint
  arrives (M2 §4.7).
- **Purchases.** Booked rows on the **same account** with `amount < 0`, kind `spend`, the
  same folded merchant, the same currency, and booked 0–120 days before the refund. The
  room left on a purchase is `|amount|` minus the refunds already linked to it in the
  purchase's own currency. A manual link in another currency doesn't use up room, because
  its amount is in a different unit (#215).
- **Choice.** The newest purchase whose room ≥ the refund. Ties go to the higher id.
  Candidates are processed oldest first, so partial refunds fill one purchase in order. With no
  purchase that fits, nothing is linked: no fuzzy match, and no splitting across purchases.
- **Effects of a link.** An `auto` `RefundLink`. The refund row takes the purchase's
  category with `category_source=refund` (unless manual), and its `transfer_unmatched` is
  cleared. The flow-kind stage maps any row with a `RefundLink` to `refund`, so the next
  run keeps it (`FlowInput.is_refund`).
- **Re-runs.** An auto link whose rows no longer qualify (amount changed, purchase deleted)
  is removed, and its row's `category_source=refund` is cleared so it's recategorised.
  Manual links (made in the admin) are never created, moved or deleted by the stage, but a
  manually linked refund takes its purchase's category with `category_source=refund`
  (unless manual) like an auto-linked one, so it nets too (#215). `RefundLink` gains
  `method` (`auto`/`manual`, default `manual` for existing rows).
- **Category netting.** Totals already count a `refund` row's positive amount against
  spend. With the purchase's category on the refund, the per-category spend (§4.8) nets
  for free.

### 4.6 Subscriptions (chunk 5)

Pure detection in `insights/domain/subscriptions.py`:

```python
@dataclass(frozen=True, slots=True)
class Charge:      # one booked spend row
    day: date
    amount: int    # positive minor units (the charge's size)

@dataclass(frozen=True, slots=True)
class Series:
    merchant: str          # folded
    currency: str
    interval_days: int     # 7, 30, 91 or 365
    charges: tuple[Charge, ...]
    typical_amount: int    # median of the last 3 charges (lower median on even counts)
    last_seen: date
    price_rise: tuple[int, int] | None   # (old typical, new amount) when > 5%

def detect(merchant, currency, charges, *, today) -> list[Series]
```

- Rows: booked, kind `spend`, amount < 0, non-blank merchant, converted or not. Amounts are
  compared in the row's own currency, so FX never makes a series look repriced. They're
  grouped by (folded merchant, currency).
- A series is a chain of charges where each gap is within ±3 days of one interval, and
  each amount is within 10% of the chain's running median. It needs at least 3 charges, or 2
  for 365 days (Plaid's maturity rule, R§3). A group has at most one series per interval.
  The best chain is picked first: one still running (not yet 2 intervals + 3 days without a
  charge) beats one that has ended, then the longer chain wins, then the shorter interval,
  then the later last charge, then the earlier first charge. That chain becomes a series and
  its charges are removed. Any other chains at the same interval are older runs of that
  rhythm, so their charges are removed too and aren't read as a series at another interval.
  The search then repeats on what is left with the unused intervals. Two charges on the same
  day count once (the larger), and the other is ignored.
- **Price rise:** the newest charge is more than 5% above the median of the three before it.
- **Upsert** `Subscription` on (merchant, interval_days, currency), and add `account` (the
  newest charge's), `previous_amount`, `price_rise_on` and `first_seen`. New series get status
  `new`. A price rise on an `active` series sets `price_rise_pending=True`. A `dismissed`
  series stays dismissed and isn't flagged. A series with no charge for 2 intervals + 3 days
  becomes `ended`, and a new charge revives it as `new`.
- `Transaction` isn't linked to a subscription (the spec's model has no such column). The
  API lists a series' charges by merchant, currency and the series' date range.
- Runs in the sync (after refunds) and in the daily list, so `ended` happens even on a day
  with no new rows.

### 4.7 Trips (chunk 6)

- **Home country is data with dates:** a new `ledger.Residence(country, since)` model, edited in
  the admin and never seeded. `home_on(day)` is the latest `since ≤ day`. With no residence
  rows at all, the stage does nothing and counts `no_residence`.
- **Pure detection** in `ledger/domain/trips.py`. Input: for each day, the set of
  countries of booked spend-kind rows that carry a country (blank-country rows say
  nothing). A day is **foreign** if any of its countries isn't that day's home, **home**
  if all of them are home, and **silent** otherwise. A trip opens on the first of 2 consecutive
  calendar days that are both foreign. It closes before the first of 2 consecutive home days,
  and its `end` is its last foreign day. Silent days don't break a trip and don't close it. A
  trip whose last foreign day is within 2 days of today, with no 2 home days after it, is
  open (`end=None`).
- **Naming.** The trip's countries are stored, ordered by row count, then code. The
  auto name is `"<country name>, <Mon YYYY>"` of the most frequent country and the start
  month (`pycountry` names, English month abbreviations from a fixed table of 12, not the
  locale). Example: "Japan, Sep 2026".
- **Assignment.** Spend-kind rows booked inside `[start, end]` (or from `start` while
  open) whose country isn't the home country get `trip` (blank-country rows on those days
  included). That way a hotel paid on a home card during the trip counts, and home-country
  bills don't.
- **Trip cost** (`ledger.selectors.trips`) is `totals().spend` over the trip's rows plus
  any refund linked to a purchase on the trip, whatever day the refund lands. A refund
  tagged with a trip of its own counts there instead, and is never counted twice (#215).
- **Edits survive.** `Trip` gains `source` (`auto`/`manual`), `name_edited` and
  `auto_name`. `Transaction` gains `trip_locked`. A re-run matches each detected span to the
  existing auto trip it overlaps most, and updates its dates, countries and `auto_name`. The
  name changes only if `name_edited` is false. Rows with `trip_locked` are never reassigned. An auto trip
  no longer detected is deleted, unless it's name-edited or has locked rows, in which case it becomes `manual`.

### 4.8 Budgets and alerts (chunk 7)

- **Per-category spend** in `ledger/domain/totals.py`: `spend_by_category(rows) ->
  dict[int | None, int]`, using exactly the `totals()` rules for which kinds count. Child
  categories roll up into their top-level parent, keyed by both. `None` is uncategorised.
  The sum over top-level keys plus `None` equals `Totals.spend`, and a test asserts it.
- **Month-to-date** `insights/selectors.month_summary(month)`: spend, income, moved,
  saved (net paid into savings and investing, see `ledger/domain/totals.py`), the
  previous month's same-day-of-month spend, the top categories, unconverted and review counts,
  and the budget lines. A budget line is the category's limit for the month, its spend
  and its percent as an integer, rounded down, so 79.9% never shows as 80. A month with no budget rows
  inherits the newest earlier month's limits (read-time, nothing copied). A `Budget` whose
  currency isn't the reporting currency is reported as `currency_mismatch` with no percent.
- **The `alerts` stage** queues `Notification` rows (ids and figures only, no merchant):
  - `budget_threshold` at 80 and 100 for the current month, dedupe
    `budget:<category_id>:<YYYY-MM>:<80|100>`. 100 doesn't suppress 80 if both cross in one run:
    both are queued, and M5 may collapse them.
  - `large_transaction` for booked spend-kind rows with `|amount_reporting|` ≥
    `LARGE_TRANSACTION_MINOR` (a setting, minor units of the reporting currency, default
    25000), created within the last 24 hours and booked within the last 7 days, so
    backfills and imports of old statements queue nothing. Dedupe `large_txn:<txn_id>`.
- **Digests** (daily task): `weekly_digest` on the local Sunday (dedupe
  `weekly:<ISO year-week>`) and `month_end` on the 1st (dedupe `month_end:<YYYY-MM>` of the
  month just ended). The payload carries the computed totals in minor units. The spec's 18:00
  and 09:00 delivery times are M5's sender's job. The daily job runs at 06:30.
- `Notification.Type` gains `promo_ending`, `subscription_new` and `subscription_price`
  (choices only, no migration of data).

### 4.9 Net worth (chunk 8)

`insights/selectors.net_worth(start, end) -> NetWorthSeries`, pure aggregation in
`insights/domain/networth.py`:

- Each account contributes, on each day, its newest snapshot on or before that day. It's
  carried forward, but never before the account's first snapshot. An inactive account stops
  after its last snapshot. A carried value keeps its own `amount_reporting`. It isn't
  reconverted, so the money is rounded once.
- The total is the sum of `amount_reporting`. Cards and loans are already negative.
  Snapshots whose `reporting_currency` isn't the setting are counted in `unconverted` for
  that day and left out, never treated as 0.
- The breakdown is by account type (cash = current + savings, investments = broker,
  pension, cards, loans) and by institution country (blank as `""`). Each breakdown sums to the
  total, and a test asserts it.
- `range` is `1m`, `3m`, `1y` or `all`, and the series is daily. The API thins it to weekly beyond 1y.

### 4.10 Debt view (chunk 9)

`insights/selectors.debts(today)` over active `card` and `loan` accounts, with the pure part in
`insights/domain/debt.py`:

- **Balance** is the latest snapshot, owed as a positive figure for display.
- **Repayment rate** is the average monthly fall in the balance over the last 3 complete
  months, from month-end snapshots carried forward. A balance that didn't fall gives
  `rate=None` and "not paying down".
- **Projection** is simulated month by month in `Decimal`. Interest each month is
  `balance × rate / 12`, where the rate is `promo_apr` until `promo_ends_on` and `apr` after.
  Interest is rounded half-even to minor units, so the money is rounded once per step. Then the
  payment is applied. It stops at zero (giving a `payoff_on` month) or at 600 months ("never").
  With no `apr` and no promo, the rate is 0.
- **Promo warning** is set when `promo_ends_on` is within 60 days, and it says whether the
  projected balance at promo end is above zero. The daily `promo_warnings` task queues
  `promo_ending` with dedupe `promo:<account_id>:<promo_ends_on>`.
- `DebtTerms.currency` must equal the account's currency (`clean()`). `min_payment` is
  shown, and it's used as the rate when no history exists.

### 4.11 Identity and API auth (chunk 10)

A new `identity` app, reached by nothing but `spending/urls.py`, `spending/settings.py` and
`spending/api_urls.py` (which mounts `identity.api.urls` through a string `include`):

- `POST /api/v1/auth/apple {identity_token, nonce}`. The token is verified with PyJWT's
  `PyJWKClient` (one per process) against Apple's JWKS: RS256, `iss`, `aud` in
  `APPLE_AUDIENCES` (bundle ids, a setting, empty by default), `exp`, and `nonce` equal to
  SHA-256 hex of the sent nonce. The `sub` must be in `APPLE_ALLOWED_SUBS` (a setting).
  Otherwise the answer is 401 with a generic body. On success, a Django user `apple:<sub>`
  (no staff, no superuser) is fetched or created.
- **Tokens.** The access token is a JWT (HS256, 15 minutes, `sub=user id`, `typ=access`,
  `iss=spending`, `aud=api`) signed with a key derived as
  `HMAC-SHA256(SECRET_KEY, "identity.access-token")`, so no new secret is needed. The refresh
  token is 32 random bytes (urlsafe). Only its SHA-256 is stored, in `identity.RefreshToken(user,
  family, token_hash, expires_at, used_at, revoked_at)`, and it lasts 30 days.
- `POST /api/v1/auth/refresh` rotates: the old token is marked used and a new one is issued
  in the same family. **Reuse of a used token revokes the whole family** (theft detection).
  `POST /api/v1/auth/logout` revokes the family.
- `identity.authentication.AccessTokenAuthentication` is the default DRF authentication, and
  `IsAuthenticated` the default permission. Only the auth endpoints, which DRF sees as
  anonymous, opt out.
- `/api/v1` is mounted for `SERVICE_ROLE=api` only, never for `admin` or `job`. `local` and `ci`
  default to the `admin` role, so a developer sets `SERVICE_ROLE=api` and tests build the api urlconf.
- Logs: the outcome code only (`ok`, `bad_signature`, `bad_audience`, `not_allowed`...),
  never the token or `sub`.

### 4.12 API v1 (chunks 11–13)

DRF under `/api/v1/`. Each app keeps its views in `<app>/api/`, and `spending/api_urls.py`
includes them. Views call selectors and services and do no arithmetic. Every money value is
`{amount, currency}` in minor units. Beside each original goes the same in the reporting
currency, as `<name>_reporting` (`amount_reporting` on a transaction or review item), or null
when no rate exists yet. A `Money` serializer field in `spending/api.py` (glue, no domain) does
it. A transaction keeps what the FX stage stored. An amount with no booking day (subscription
amounts, debt balances, payments and projections) converts once, half-even, at the newest
cached rate dated within 7 days before today (`ledger.selectors.current_rates`). A list line
counts its own amounts with no rate in `unconverted` (amended for #224).

| Chunk | Endpoints |
| --- | --- |
| 11 | `GET /summary?month`, `GET /transactions?cursor&category&account&trip&q`, `GET /widget`, `GET /connections`, `GET /schema` |
| 12 | `GET /review`, `GET /budgets?month`, `GET /net-worth?range`, `GET /debts`, `GET /subscriptions`, `GET /trips` |
| 13 | `PATCH /transactions/{id}`, `POST /review/{id}/resolve`, `PUT /budgets?month`, `PATCH /trips/{id}`, `PATCH /subscriptions/{id}`, `POST /valuations`, `POST /devices`, `POST /sync` |

- Cursor pagination is keyset on `(booked_on, id)` descending, `limit` ≤ 100. `q` is a
  case-insensitive substring of merchant or description. Filters are ANDed.
- `PATCH /transactions/{id}` accepts `category` (+`apply_to_similar`), `trip` (sets
  `trip_locked`, or `null` to untag), and `kind` (`transfer` with `pair_with`, or another kind, which
  locks it). Each goes through the §4.4 services.
- `POST /sync` starts the `sync` Cloud Run job through the Run Admin API (`jobs.run`, no
  overrides). The API records each request itself, because the job's own `JobRun` row only
  appears once its container has started, seconds later, and a second call in that gap would
  otherwise start a second execution. A new `ops.SyncRequest(requested_at, status, execution)`
  row does this. Inside one transaction holding a Postgres transaction-level advisory lock
  (`pg_advisory_xact_lock`), so two concurrent calls queue, the API refuses with 429 when any
  of these holds: a `SyncRequest` that isn't `failed` was made in the last 60 minutes; a `sync`
  `JobRun` started in the last 60 minutes (scheduled runs count too); 4 non-failed
  `SyncRequest`s were made today in local time; or 8 `sync` `JobRun`s started today. Otherwise
  it writes a `pending` `SyncRequest` and commits, so the next call already sees it, then
  calls `jobs.run`. On success the row becomes `started` with the execution name, and the API
  returns 202. On a Run API error the row becomes `failed`, which doesn't count, so the app can
  retry, and the API returns 502 with a code and no body echo. A `pending` row older than
  10 minutes is one whose API call died before the Run API answered: each call marks such
  rows `failed` first, so they don't hold the hour or the day (#181). `api-runtime` gets
  `roles/run.invoker` on the `sync` job only (IAM on that one resource).
- The allowance reads the spec's "4/day background allowance" as 4 on-demand runs on top of
  the 4 scheduled ones, with 8 runs a day in all as a backstop. A job started without
  overrides records itself as a `manual` run, so the 8 counts every `sync` run, and a day with
  extra manual or acceptance runs leaves fewer on demand. Cloud Scheduler starts a copy of the
  job, `sync-scheduled`, whose args add `--trigger scheduler`, so only scheduled runs carry that
  label (#181).
- The schema comes from drf-spectacular. `openapi.yaml` is committed at the repo root, and a test
  regenerates it and fails on any difference. If drf-spectacular doesn't run on Django 6.1
  (R§8), chunk 11 stops and returns `needs_approval`, instead of hand-writing a schema.
- Added after the plan (#205): every operation carries a summary and a description, endpoints
  still to come are described in `openapi.planned.yaml`, and Swagger UI shows both on the admin
  service at `/admin/api/docs/`. A chunk that ships an endpoint deletes its planned entry
  (architecture §8).
- `POST /devices` stores an APNs token (upsert, `is_active=True`). Delivery is M5.

## 5. Interfaces (summary)

```python
# ledger/domain/rules.py        RuleSpec, RuleTarget, order, first_category, first_flow_kind, fold
# ledger/domain/categorise.py   CategoryQuery, CategoryOption, CategoryAnswer, build_request, parse_response, group_queries
# ledger/categoriser.py         Categoriser, VertexCategoriser, FakeCategoriser, make_categoriser, CategoriserError
# ledger/services/categorise.py categorise_window(ctx, categoriser) -> StageResult
# ledger/services/review.py     set_category, pair_with, set_kind, ReviewStale
# ledger/domain/refunds.py      RefundCandidate, Purchase, link_refunds(candidates, purchases) -> dict[int, int]
# ledger/services/refunds.py    link_window(ctx) -> StageResult
# ledger/domain/trips.py        Span, country_counts(countries), detect_trips(days, home_on, *, today) -> list[Span], trip_name(country, start)
# ledger/services/trips.py      tag_trips(ctx, today) -> StageResult
# ledger/domain/totals.py       + spend_by_category(rows, parents, currency)
# insights/domain/subscriptions.py  Charge, Series, detect
# insights/domain/networth.py   SnapshotPoint, NetWorthDay, series(points, accounts, start, end, currency)
# insights/domain/debt.py       Projection, project(balance, terms, monthly_payment, today)
# insights/selectors.py         month_summary, review_items, review_count, net_worth, debts, subscriptions, trips
# insights/services/alerts.py   queue_alerts(ctx, now) -> dict[str, int]; queue_digests(today); queue_promo_warnings(today)
# identity/services.py          sign_in_with_apple(token, nonce) -> TokenPair; refresh(token) -> TokenPair; logout(token)
```

New pure `domain/` packages (`insights.domain`, `identity.domain`) are added to the import-linter
"pure domain" contract in the same chunk that creates them.

## 6. Edge cases

- A rule and a manual category disagree: manual wins. A rule that's deleted: its rows fall back to
  the model at the next run.
- A rule regex that's catastrophically slow: Eddie writes rules in the admin, and it's his own
  data. The stage isn't protected beyond `re`. That's noted as a follow-up, not a blocker.
- A blank merchant: rules by description, account or amount can still match. The model is asked
  only when `merchant` isn't blank, because the request never carries the description (it can hold
  names and references). So a row with only a description goes straight to review.
- The model answers an id it wasn't offered, or the same ref twice: dropped, counted as `bad_answer`.
- A refund on a different card from the purchase: not linked (same account only). It's still a credit
  that reduces spend if its kind is `refund`.
- Two equal refunds of one purchase of the same amount: the first links, and the second finds no room
  and stays unlinked.
- A purchase in a foreign currency refunded in the card's currency: the currencies differ, so no link.
- A subscription charged on the 31st, landing on the 28th in February: the gap is 28 days, inside 30 ±3.
- A subscription whose price changes by exactly 5%: no flag (strictly greater). 10.0% still fits the
  series, and 10.1% breaks it.
- A trip crossing the start of a new residence (a move abroad): days are judged against each day's own
  home, so the old trip ends where the new home starts.
- A budget for a child category and one for its parent both exist: each is tracked on its own, and the
  parent's includes the child's spend.
- Month boundaries and "today" are computed in `settings.TIME_ZONE`.
- A Sunday-only weekly digest when the daily job fails on Sunday: it's skipped, not sent on Monday.
- Net worth on a day before any snapshot: an empty breakdown and total 0, with `accounts=0`, so the
  app can tell "no data" from "zero".
- A refresh token presented twice at the same instant (two app launches): the second sees it used
  and revokes the family, so Eddie signs in again. That's safe, and the risk is noted in §9.

## 7. Test strategy

- **Pure domain first, adversarial.** Rules ordering and conflicts. Request privacy (the
  serialised body is checked against every forbidden field). Response parsing (bad JSON,
  extra refs, unknown ids, confidence as a string, >1, <0). Refund choice (partial, several,
  oversized, tie, 120-day edge, other account, other currency). Subscription detection
  (each interval at ±3 and ±4 days, 10% and 10.1%, two charges a day, annual with 2 charges,
  ended and revived). Trips (silent days, mixed days, a move between residences, an open trip).
  Category totals summing to `Totals.spend`. Net-worth carry-forward and breakdown sums. Debt
  projection (0% promo then APR, payment ≤ interest means never, 600-month cap).
- **DB tests** for each stage's idempotency (run twice, compare rows), the manual-wins rules,
  and the learned-rule state machine.
- **No network.** `FakeCategoriser` and `httpx.MockTransport` for the Vertex adapter. A
  locally generated RSA JWKS for Apple tokens.
- **API tests** with DRF's client: every route 401s without a token, there are no float money
  values (the JSON is walked recursively for floats), and the schema is up to date.
- **Acceptance tests** on staging (`tests/acceptance/test_insights_*.py`): each builds a
  throwaway institution, connection and accounts with synthetic rows, runs the real stages scoped
  to its connection, asserts, and cleans up. The categoriser acceptance test makes one real
  Vertex call with synthetic merchants. API tests call `API_URL` with a token minted through
  `identity.services.issue_tokens` for a throwaway user (the acceptance job holds the Django
  key and the database already), and revoke it after.

## 8. Acceptance criteria

AT = acceptance test on staging. CI = unit or DB test in CI. V = verifier check with read-only credentials.

**Chunk 1, rules**
- [ ] CI: manual rules beat learned ones, then priority, then id. Category and flow kind can come from different rules.
- [ ] CI: a `manual` category is never changed by the categorise stage. A deleted rule's rows return to `""`.
- [ ] CI: a rule with `set_flow_kind=saving_investing` on an unpaired outflow makes it `saving_investing` and clears `transfer_unmatched`. A paired leg ignores it.
- [ ] AT: on staging, synthetic rows matching a new rule get its category after `categorise`, and a second run changes nothing (`test_insights_rules.py`).

**Chunk 2, the model**
- [ ] CI: the request body for a row with every field set contains only merchant, amount, currency, country and MCC values (plus the category list and refs).
- [ ] CI: confidence 0.8 is applied, 0.799 goes to review with a suggestion. A Vertex 500 leaves rows uncategorised with attempts +1, and the third failure sends them to review.
- [ ] AT: on staging, two synthetic merchants are categorised by the real `gemini-3.1-flash-lite` on `eu`: each row ends up with a category (`model`) or a suggestion (review), the stage is `ok`, and `model_failed == 0` (`test_insights_categoriser.py`).
- [ ] V: the `daily`/`sync` job env has `CATEGORISER_MODEL=gemini-3.1-flash-lite` and `CATEGORISER_LOCATION=eu`, and `jobs-runtime` holds `roles/aiplatform.user`.

**Chunk 3, inbox**
- [ ] CI: confirming a category creates a learned rule. Confirming the same merchant again raises `confirmations`. A different category switches the rule only on its second confirmation in a row.
- [ ] CI: `apply_to_similar` switches the learned rule at once and recategorises the categorise stage's own rows of that merchant (booked, a categorised kind, source blank, rule or model, no manual rule claiming it first), and no manual, refund-sourced, pending or moved-kind row.
- [ ] CI: `pair_with` makes a manual pair and both legs leave the inbox. `set_kind` locks the kind. A resolved item resolved again raises `ReviewStale`.
- [ ] AT: on staging, a synthetic low-confidence row, an unmatched transfer and a new subscription appear in `review_items`. Resolving each removes it and has its effect (`test_insights_review.py`).
- [ ] AT: `/admin/insights/review/` is behind IAP.

**Chunk 4, refunds**
- [ ] CI: the adversarial refund cases in §6 and §7 hold. The category of a refunded purchase nets to the post-refund amount.
- [ ] AT: on staging, a synthetic card purchase and a later same-merchant credit on the same card are linked, the credit becomes `refund` with the purchase's category, and a re-run keeps exactly one link (`test_insights_refunds.py`).

**Chunk 5, subscriptions**
- [ ] CI: the interval, amount and maturity cases in §6 and §7 hold. A dismissed series is never flagged again.
- [ ] AT: on staging, four synthetic monthly charges create one `new` subscription with the right interval and typical amount. A fifth, 8% dearer charge sets `price_rise_pending` (`test_insights_subscriptions.py`).

**Chunk 6, trips**
- [ ] CI: the trip cases in §6 and §7 hold. A renamed trip keeps its name after a re-run. Locked rows keep their trip.
- [ ] AT: on staging, synthetic rows with a foreign country on 3 consecutive days, then 2 home days, create one trip named "<Country>, <Mon YYYY>" holding those rows. A re-run changes nothing (`test_insights_trips.py`). The test creates a residence only if none exists, and removes only what it created.

**Chunk 7, budgets and alerts**
- [ ] CI: per-category spend sums to `Totals.spend`. Budget percents round down. A month with no budgets inherits the newest earlier month's.
- [ ] CI: a 12-month backfill queues no `large_transaction`. A new large row queues exactly one, and a re-run adds none.
- [ ] AT: on staging, a synthetic category with a budget crosses 80% then 100%: exactly one notification each, and re-runs add none (`test_insights_budgets.py`).

**Chunk 8, net worth**
- [ ] CI: carry-forward, an inactive account stopping, unconverted days, and both breakdowns summing to the total.
- [ ] AT: on staging, synthetic current, card and pension accounts with snapshots on different days give the expected daily totals, including carried days (`test_insights_networth.py`).

**Chunk 9, debts**
- [ ] CI: projections for a 0% promo then APR, never-pays-off, and min-payment fallback. The promo warning is set at 60 days and not at 61.
- [ ] AT: on staging, a synthetic card with terms and falling snapshots gets a payoff month, and a promo ending in 30 days queues one `promo_ending` (`test_insights_debts.py`).

**Chunk 10, auth**
- [ ] CI: Apple tokens with a bad signature, issuer, audience, expiry, nonce or non-allowlisted `sub` get 401. A good one gets tokens. Refresh rotates, and reuse revokes the family.
- [ ] AT: on staging, `POST /api/v1/auth/apple` with a forged token gets 401. A token minted by `issue_tokens` reaches an authenticated probe route, and its reused refresh token revokes it (`test_api_auth.py`).
- [ ] AT: the `admin` service still 404s `/api/v1/` (it's never mounted there).

**Chunks 11–13, API**
- [ ] CI: every `/api/v1` route except the auth ones gets 401 without a token. No response holds a JSON float. `openapi.yaml` is up to date.
- [ ] AT: on staging, each endpoint in its chunk returns figures equal to the selector's, computed in the same test for synthetic data (`test_api_*.py`).
- [ ] CI (chunk 13): a second `POST /sync` made before the first execution has written its `JobRun` gets 429, because the first call's `SyncRequest` is committed before `jobs.run` is called. A failed request doesn't count.
- [ ] AT (chunk 13): `POST /sync` returns 202, or 429 when a sync started or was requested in the last hour. An immediate second call gets 429.

## 9. Risks

| # | Risk | Mitigation |
| --- | --- | --- |
| K1 | The model's confidence is poorly calibrated, so wrong categories are applied at ≥ 0.8 | Learned rules from the inbox correct a merchant permanently. The threshold is a setting. `category_source=model` lets the app show "auto" |
| K2 | Few rows have a country (BankSync sends none), so trips are found only from card files | Stated. Eddie can tag trips by hand. If BankSync adds a location field, a normalise re-run fills it |
| K3 | Refund descriptors differ from purchase descriptors | Unlinked refunds still reduce spend when their kind is `refund`. Eddie can link by hand in the admin |
| K4 | drf-spectacular doesn't declare Django 6.1 | Chunk 11 checks it first and stops for approval rather than hand-writing a schema |
| K5 | Concurrent refresh from two app launches revokes the family | Safe failure (sign in again). M5 can serialise refresh in the app |
| K6 | The `eu` endpoint "doesn't guarantee data residency" | The payload is five non-identifying fields. The location is a setting, and Eddie can pick `global` or a region later |
| K7 | Large chunks 11–13 touch many files | Split by endpoint group. Each is reviewable on its own |

## 10. Rulings

1. **Backend API and auth are built in M4, APNs delivery in M5** - the M4 drafts (#34, #35) put
   them here, M5's issues (#37–#39) are iOS-only and depend on #35, and an HTTP API lets staging
   check every insight before any Swift exists - architecture §8 and the spec's milestone list
   are amended; if wrong, M5 waits on nothing and the API simply landed a milestone early.
2. **Gemini 3.1 Flash-Lite on the `eu` endpoint** - Eddie's choice (#7), and europe-west2 returned
   404 in a probe - spec amended; if wrong, it's a Terraform variable.
3. **#7 is retired** - nothing is left for Eddie: no Model Garden terms for Google's own models, and
   the API is enabled - if prod needs a quota bump, M4-H1 covers it.
4. **Category review is its own column** - the transfer stages keep `needs_review` and
   `review_reason` untouched - the inbox selector reads two flags; a later merge into one table is
   a contract migration.
5. **Rules' flow kinds are applied by the flow-kind stage** - one owner per column - the rule
   matcher is called from two stages.
6. **Learned rules match exactly on the folded merchant and switch category on the second
   confirmation in a row** - this avoids regex injection from merchant text and one-off hijacks (R§2) - a merchant whose
   descriptor varies (store numbers) needs a manual regex rule. `apply_to_similar` is the one exception and
   switches at once (§4.4, #187).
7. **Only spend, fee, refund, income and interest rows are categorised** - the moved kinds are
   their own answer - a transfer has no category in the app.
8. **Low-confidence guesses aren't applied** - "Uncategorised" is honest. The suggestion is one
   tap away - the category breakdown shows more uncategorised until Eddie clears the inbox.
9. **Refunds link only on the same account, the same currency and an exact folded merchant** - no
   guesses (anti-goal) - some real refunds stay unlinked (K3).
10. **Subscriptions need 3 charges (2 for annual)** - Plaid's maturity rule; 2 monthly charges is often a
    coincidence - a new subscription shows up a month later.
11. **Trips assign foreign and blank-country spend inside the span** - so a trip's cost includes what was
    paid on a home card abroad - a home-card online purchase during a trip counts as trip spend.
12. **Net worth is computed from snapshots, not stored** - one source of truth, history self-heals -
    every request recomputes; that's cheap at one user's scale.
13. **Carried balances keep their original conversion** - money is rounded once - a carried foreign
    balance doesn't move with FX until a new snapshot arrives.
14. **Debt projection is simulated month by month in `Decimal`** - it handles a promo end and never uses float -
    it's slightly different from a bank's daily-interest figure.
15. **Large-transaction alerts only for rows created in the last 24 h and booked in the last 7 days** -
    backfills must not flood (anti-goal) - a late-arriving large transaction older than a week isn't alerted.
16. **Budgets roll forward on read** - Eddie sets them once, not every month - changing a past month
    writes that month's own rows.
17. **The access-token key is derived from `SECRET_KEY`** - no new secret, no human step - rotating the
    Django key signs everyone out, which is the right outcome.
18. **A new `identity` app** - auth needs a model, and `spending/` holds none - one more import-linter
    contract.
19. **`POST /sync` starts the job itself, at most hourly, at most 4 on-demand runs and 8 runs in all a day, recorded in a small
    `ops.SyncRequest` table written before `jobs.run`** - the job's own `JobRun` row appears only once its container starts, so
    counting `JobRun` alone lets a quick second call start a second execution, and the advisory lock stops two concurrent calls
    both passing the check - one more table, and `api-runtime` can start the sync job (and only that job).
20. **`POST /imports` stays in M5** - it belongs with the share extension, and it already has an
    admin path - none.
21. **No new runtime dependency for the model**; **PyJWT** (chunk 10) and **drf-spectacular** (chunk 11)
    are added - PyJWT is the standard JOSE library and drf-spectacular is the spec's choice - each
    chunk records its own dependency Ruling.

## 11. Follow-ups this milestone leaves

- Merchant renames by rule (a `set_merchant` action), and a regex time limit for rules.
- The card files' own category text as a model hint, if it can be sent without breaking the five-field rule (M3 §11). Not in M4.
- Collapse 80% and 100% budget pushes that cross in the same run (M5's sender).
- Replace `review_reason`/`needs_review` and `category_review` with one review table, if the inbox grows more kinds.
