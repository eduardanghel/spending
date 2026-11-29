# M4 research: insights

Research for `docs/specs/m4-insights.md` (cited there as R§n). Gathered on 2026-11-29.
"Probe" means a call made from this planning run against the staging project with
read-only CI credentials. Each probe sent synthetic text only.

## 1. The categoriser model: Gemini 3.1 Flash-Lite on Vertex AI

- **Eddie changed the model** on #7 (2026-11-28): "Instead of using Claude Haiku or
  sonnet, use Gemini 3.1 Flash Lite", with the model ID
  `publishers/google/models/gemini-3.1-flash-lite`, "available in europe-west2".
- **Not in europe-west2.** Probe: `POST
  https://europe-west2-aiplatform.googleapis.com/v1/projects/<staging>/locations/europe-west2/publishers/google/models/gemini-3.1-flash-lite:generateContent`
  returned 404, "Publisher model ... was not found or your project does not have access
  to it".
- **It works on the EU multi-region endpoint and on global.** The same request to
  `https://aiplatform.eu.rep.googleapis.com/v1/projects/<staging>/locations/eu/...`
  and to `https://aiplatform.googleapis.com/v1/projects/<staging>/locations/global/...`
  returned a candidate, with `modelVersion: gemini-3.1-flash-lite`.
- **EU processing.** Google's locations page says the multi-region location string is
  `eu`, called on the `aiplatform.eu.rep.googleapis.com` host. It also says multi-region
  endpoints keep ML processing inside a boundary such as the EU, but "endpoints don't
  guarantee data residency". That is still closer to the spec's "same project, London"
  intent than `global`.
  Sources: <https://docs.cloud.google.com/vertex-ai/generative-ai/docs/learn/locations>,
  <https://docs.cloud.google.com/vertex-ai/generative-ai/docs/models/gemini/3-1-flash-lite>
- **Structured output works.** Probe: two synthetic items, `temperature: 0`,
  `responseMimeType: application/json`, a `responseJsonSchema` whose `category_id` was an
  integer `enum` of the allowed ids, and `thinkingConfig: {thinkingLevel: "MINIMAL"}`. The
  reply was valid JSON matching the schema (`{"results":[{"ref":"a","category_id":17,"confidence":0.98},...]}`).
  It used 309 prompt tokens and 82 output tokens. The model is a thinking model: replies carry
  a `thoughtSignature` part, so the parser must take the text part, not "the first part".
- **No Model Garden terms to accept.** Gemini is Google's own model. `aiplatform.googleapis.com`
  is already in `infra/app/apis.tf` and enabled on staging (`gcloud services list`). The
  runtime identity still needs `roles/aiplatform.user` to call it.
- **Price.** $0.25 per 1M input tokens and $1.50 per 1M output on the global tier, and
  about 10% more on regional and multi-region tiers ($0.275 input). At ~150 input tokens per item, a
  12-month backfill of 3,000 uncategorised rows costs well under $0.10. Sources:
  <https://cloud.google.com/vertex-ai/generative-ai/pricing>,
  <https://blog.google/innovation-and-ai/models-and-research/gemini-models/gemini-3-1-flash-lite/>
- **No SDK needed.** `google-auth` is already a dependency. It gives an access token from the
  runtime's default credentials, and `httpx` posts the REST request. The `google-genai` SDK
  would add a dependency for one call.
- **Pitfall: self-reported confidence.** A model's stated confidence isn't calibrated. The
  0.8 threshold is the spec's. The review inbox and learned rules are what correct the
  errors, so the threshold is a setting we can tune once Eddie has used the inbox.

## 2. Rules and learning in comparable tools

- **Actual Budget** runs rules in `pre`, `default` and `post` stages. Inside a stage it
  ranks them automatically from least to most specific. Each rule runs once, and "the rule
  that runs last will always win". Categorising a transaction creates or updates a
  `default`-stage rule that sets the payee's most common category, and Actual says to
  match on the *imported* payee, because an earlier rule may already have renamed it.
  <https://actualbudget.org/docs/budgeting/rules/>
- **Firefly III** groups rules and has "stop processing". Its non-strict mode (any trigger
  matches) is documented as unpredictable.
  <https://docs.firefly-iii.org/how-to/firefly-iii/features/rules/>
- **YNAB** used to be "last category wins", so a one-off recategorisation hijacked a
  payee's category. It now keeps the payee's category until two of the last three choices
  agree on a new one, and lets auto-categorisation be turned off per payee.
  <https://www.ynab.com/whats-new/categorization-that-matches-your-habits>
- **Monarch** applies rules in list order, top first, and can apply a rule to past
  transactions. <https://help.monarch.com/hc/en-us/articles/360048393372>
- **What we take:** manual edits are never overwritten (an explicit source column, not
  inference). Learned rules sit below Eddie's own rules. Matching uses the merchant as the
  provider sent it. A learned rule changes category only after the new choice wins twice in
  a row (a cut-down version of YNAB's "two of the last three").

## 3. Recurring payments

- **Plaid's recurring streams** (`/transactions/recurring/get`) have frequencies WEEKLY,
  BIWEEKLY, SEMI_MONTHLY, MONTHLY, ANNUALLY and UNKNOWN, and statuses MATURE,
  EARLY_DETECTION and TOMBSTONED. A stream is MATURE after at least 3 transactions on a
  regular cadence, or 2 for annual. An early stream that misses its next expected date is
  tombstoned. Plaid recommends 180 days of history.
  <https://plaid.com/docs/api/products/transactions/>
- **Actual's schedules** accept a payment within 2 days either side of the date, and
  "is approximately" means ±7.5%. <https://actualbudget.org/docs/schedules/>
- **Monarch** leaves transfers and card payments out of recurring detection and keeps one
  recurring item per merchant. <https://help.monarch.com/hc/en-us/articles/4890751141908>
- **What we take:** the spec's intervals (7, 30, 91, 365 ±3 days) and ±10% amounts, plus
  Plaid's minimum of 3 charges (2 for annual), so one repeat purchase isn't a
  subscription. Only spend-kind rows count, so transfers and repayments never form a series.
  A series ends after it misses two expected dates.

## 4. Refunds

- Copilot documents refunds as a manual job: keep the refund in the purchase's category,
  and backdate it if needed.
  <https://intercom.help/copilotmoney/en/articles/5325170-refund-transactions>
- None of Monarch, Lunch Money or Plaid documents an automatic refund-to-purchase link.
- **Pitfalls we design for:** partial refunds, several refunds of one purchase, and a
  refund larger than any single purchase (a refund of two items bought separately stays
  unlinked). A merchant whose refund descriptor differs from its purchase descriptor also
  stays unlinked: only an exact match after case and space folding links, so a wrong
  link can't move money between categories.

## 5. Trips

- Revolut records a trip when card payments are made in a country other than the
  registered home country. The trip starts at the first such payment, and a direct move
  to another foreign country can start a new trip.
  <https://help.revolut.com/en-LV/help/accounts/budget-and-analytics/revolut-trips-how-is-a-trip-defined/>
- **Our data limits this.** BankSync rows have a blank country (M2 design K4). Only rows
  whose provider sends a location (today the Swiss card files) can open a trip.
  Eddie can still tag a trip by hand. That's the spec's design, and it's recorded as risk K2
  in the milestone spec.

## 6. Net worth

- Monarch keeps a daily snapshot of balances and net worth, treats liabilities as
  negative, and has an "invert balance" fix for loans that arrive with the wrong sign.
  <https://help.monarch.com/hc/en-us/articles/14882425704212>,
  <https://www.monarch.com/blog/net-worth-improvements-and-more>
- Our snapshots already store card and loan balances as `−abs(reported)` (M2 design §4.4,
  Ruling 11), so net worth is a plain sum. The M3 design (§11) asks M4 to carry each account's
  last known balance forward, so the daily series has no holes on days a provider skipped.

## 7. Debt payoff

- With balance B, monthly rate r = APR/12 and monthly payment P, months to pay off are
  N = −ln(1 − B·r/P) / ln(1 + r). That holds only when P > B·r: otherwise the debt never
  shrinks. At r = 0 it is B/P.
  <https://ryanoconnellfinance.com/calculators/credit-card-payoff-calculator/>,
  <https://calculator.academy/credit-card-payoff-time-calculator/>
- When a UK 0% promo ends, the remaining balance moves to the standard rate (around 35% APR
  today). <https://www.lloydsbank.com/credit-cards/help-and-guidance/0-percent-credit-cards-explained.html>,
  <https://www.comparethemarket.com/credit-cards/purchases/what-happens-when-credit-card-0-interest-period-ends/>
- **What we take:** simulate month by month (promo rate until `promo_ends_on`, then
  `apr`) in `Decimal`, instead of the closed form. That handles the rate change, and it never
  uses `float`.

## 8. API auth and push

- **Sign in with Apple.** Verify the identity token's RS256 signature against
  `https://appleid.apple.com/auth/keys` (by `kid`), with `iss = https://appleid.apple.com`,
  `aud` = the app's bundle id, and `exp` in the future. When the app sends a nonce, the
  token carries its SHA-256 hash.
  <https://developer.apple.com/documentation/sign_in_with_apple/sign_in_with_apple_rest_api/verifying_a_user>
- **PyJWT 2.15.1** (2026-09-28) has `PyJWKClient`, which caches the key set for 300 s by
  default and refetches on an unknown `kid`. Hold one client per process.
  <https://pypi.org/project/PyJWT/>, <https://pyjwt.readthedocs.io/en/stable/api.html>
- **djangorestframework 3.18.3** (already a dependency) supports Django 6.1.
  <https://pypi.org/project/djangorestframework/>
- **drf-spectacular 0.30.0** (2026-07-06) declares Django up to 6.0 only, so 6.1 isn't
  declared. Chunk 11 must check that it runs on 6.1 before relying on it.
  <https://pypi.org/project/drf-spectacular/>
- **APNs** needs a provider JWT (ES256, `kid` = key id, `iss` = team id), refreshed no
  more often than every 20 minutes and never older than an hour, over HTTP/2. That needs
  Eddie's Apple Developer account and `.p8` key (#8, M5), so delivery stays in M5.
  <https://developer.apple.com/documentation/usernotifications/establishing-a-token-based-connection-to-apns>
