# Personal Finance Aggregator — Spec

Nov 27, 2026 · @Eddie

## Goals and scope

One view, in his reporting currency (GBP today), of what Eddie spends, saves, owes and owns across all his providers (19 today, in five countries), synced automatically (BankSync pushes new data after each hourly feed run, and the app pulls everything every 6 hours) and read on iPhone.

**In scope (v1 = everything below)**

- Spending by category, merchant, country and trip, in the reporting currency with originals on tap
- Monthly budgets (calendar month) with push alerts
- Net worth over time: cash, cards, brokers, funds and pensions (today: Trading 212, Robinhood, Schwab, a US Treasury fund and Smart Pension)
- Debt payoff: card and loan balances, 0% promo end dates, payoff progress
- Subscription detection, refund netting, automatic trip tagging
- 12 months of history at launch

**Out of scope**

- Deretiq Business SRL and any joint or shared accounts
- Splits and reimbursements
- Making payments or moving money (read-only everywhere)
- A web dashboard (Django admin only), Apple Watch, lock-screen widget, Siri

## Decisions

All 20 decisions from the 27 Nov 2026 interview; each is a default to revisit, not a lock.

| Area | Decision |
| --- | --- |
| Jobs | Spending, budgets, net worth, debt payoff |
| Reporting currency | GBP today, but a setting: any ISO 4217 currency. Original currency and amount on each transaction |
| Where Eddie lives | The UK and London time today, but settings and data, not code: he may move, travel or open accounts in new currencies |
| History | 12 months; statement imports fill API gaps |
| Scope | Personal accounts only |
| Categorisation | Merchant rules, then LLM; low-confidence items go to a review inbox |
| Budget period | Calendar month |
| Investing and savings | Counted as saved/invested, never as spend |
| Extras | Trip tagging, subscriptions, refund netting |
| Pension | Pension balances without an API (Smart Pension today) entered manually each month, with a reminder |
| Alerts | Budget 80%/100%, large transactions, sync and consent issues, weekly and month-end digest |
| iOS editing | Review inbox, recategorise, tag trips, set budgets, enter pension; rules and admin stay on web |
| iOS surfaces | App + home-screen widget |
| Cloud | GCP, europe-west2 (London) |
| Sync cadence | Every 6 hours + on app open, plus BankSync pushing new data after its hourly feed runs |
| LLM | Gemini 3.1 Flash-Lite via Vertex AI in the same GCP project, on the EU multi-region endpoint (Eddie, #7) |
| Web UI | Django admin only |
| Admin protection | Google Identity-Aware Proxy, Eddie's Google account only |
| CI/CD | GitHub Actions with Workload Identity Federation |
| Monitoring | Push alerts for sync failures + Cloud Logging and Error Reporting |
| v1 scope | All connectors, all file imports and the iOS app |

## Data sources

The table is Eddie's providers today. They can change at any time, so the app holds them as data, not code: each is an `Institution` row, created when an aggregator's sync discovers a newly linked bank or by Eddie in the admin. Code is written per **connector** (an aggregator, a provider's API, a file format or manual entry), never per provider. Adding a bank to BankSync, or dropping one, needs no code change. Today BankSync handles 14 of the 19 providers, file imports handle 4 (one importer per file format), and manual entry handles the last one.

| Provider | Country | Type | Connector | Notes |
| --- | --- | --- | --- | --- |
| Lloyds | UK | Current | BankSync | PSD2/UK Open Banking |
| HSBC UK | UK | Current | BankSync |  |
| Virgin Money | UK | Current | BankSync |  |
| Barclaycard | UK | Card | BankSync |  |
| M&S Bank | UK | Card | BankSync |  |
| Amex UK | UK | Card | BankSync |  |
| CCF | FR | Current | BankSync |  |
| BNP Paribas | FR | Current | BankSync |  |
| BCR | RO | Current | BankSync |  |
| CEC Bank | RO | Current | BankSync | Covered (Eddie, #2) |
| Trading 212 | UK | Broker + card | BankSync | Covered (Eddie, #5); balance for net worth |
| Schwab | US | Broker | BankSync | Covered (Eddie, #4); balance for net worth |
| Amex US | US | Card | BankSync | Covered (Eddie, #2) |
| HSBC US | US | Current | BankSync | Covered (Eddie, #2) |
| UBS | CH | Current + card | File: MT940 (current), CSV (card) | No individual access to bLink |
| Swisscard | CH | Card | File: CSV |  |
| Alpian | CH | Current | File: PDF statement | No CSV export |
| Robinhood | UK | Broker | File: statement | No public API |
| Smart Pension | UK | Pension | Manual entry | Monthly balance, push reminder |

**Connector contract.** Every connector implements `list_accounts()`, `fetch_balances()` and `fetch_transactions(since)`, and returns raw payloads that are stored before they're normalised. File importers implement `parse(file) -> RawTransaction[]` and are picked by detecting the file type.

**Consent lifecycle.** Store each link's expiry. Push a renewal reminder 7 days before it expires; the renewal deep-links to the bank's redirect flow. Banks linked through BankSync are re-consented in BankSync's app, which reports the problem through the bank's connection status.

**Accounts to open:** a BankSync workspace on a plan with API access and room for 14 bank connections (Professional allows 15), with an API key that holds `banks:read`. BankSync's write scopes only manage the BankSync workspace, its feeds and bank links, and none of them can move money, so the key may hold them for now (Eddie, #20). They can be narrowed later. Banks are linked in BankSync's own app, so our app never starts a bank connection. In the same app, Eddie points a webhook endpoint at `/callbacks/banksync` and creates two hourly feeds to it, one for transactions and one for balances, covering every account (`docs/specs/banksync-push.md` §4.1). When a bank is linked, its accounts are added to both feeds.

Sources: [BankSync API reference](https://banksync.io/docs/api/reference) · [BankSync pricing](https://banksync.io/pricing) · [bLink](https://blink.six-group.com/en/get-started/guide-for-fintechs)

## Domain logic

This spec describes Eddie's situation today, not limits on the code (#101). Nothing about
the world (currencies, countries, cities, time zones, merchants) or about Eddie (where he
lives, his reporting currency, his providers) is written into the code. Facts about the
world come from maintained packages. Eddie's context is configuration or data. A value a
provider doesn't send is left blank, not guessed.

Transfer matching decides whether the totals are right: every pound that moves between Eddie's own accounts must cancel out, or every card repayment counts twice.

Each sync runs the same pipeline, in order, and each stage can be re-run on its own:

1. **Ingest:** fetch from the provider and store the raw payload, untouched. This is the only stage that calls a bank API.
2. **Normalise:** from the stored payload, upsert by `(account, provider_txn_id)`, or by a hash of date, amount and description when no ID exists, and replace pending transactions once they post. Signed amount in minor units, ISO currency, booking and value dates, merchant name (the provider's merchant field, else its description, as sent), country (the provider's own location field, normalised to ISO 3166 by a package, else blank). No lists of cities, merchants or descriptor prefixes.
3. **FX:** store the amount in the reporting currency, using the ECB reference rate for the booking date, or the last ECB day before it (Frankfurter API, cached daily). If the bank reports a card FX rate, use it instead and keep the source. BankSync reports none: a foreign purchase on a card arrives in the card's currency at the card's rate.
4. **Transfer matching:** pair an outflow with an inflow on another own account where the amounts match within 2% after FX, within 5 days. Card repayments pair the current-account debit with the card credit. Matched pairs get `kind=transfer` and are excluded from spend. Unmatched candidates go to the review inbox.
5. **Classify flow kind:** `spend`, `income`, `transfer`, `saving_investing` (into one of Eddie's own savings, broker, fund or pension accounts, known from his accounts and rules, not from a list of provider names), `refund`, `fee`, `interest`, `debt_repayment`.
6. **Categorise:** apply merchant rules first, highest priority wins. Anything left goes to the categoriser model on Vertex AI (Gemini 3.1 Flash-Lite today, a setting) with merchant, amount, currency, country and MCC (no account identifiers). Results with confidence ≥ 0.8 are applied; lower ones go to the review inbox. Each confirmation creates or strengthens a rule.
7. **Refund netting:** link a credit to its original purchase (same merchant, amount ≤ original, within 120 days). The category nets to the post-refund amount.
8. **Subscriptions:** a recurring series is the same merchant, an interval within ±3 days of 7, 30, 91 or 365, and the amount within 10%. Flag new series and price rises over 5%.
9. **Trips:** spend outside Eddie's home country on ≥ 2 consecutive days opens a trip, and it closes after 2 home-only days. The home country is data with dates (the UK today), so a move changes it from then on and old trips stay right. Auto-name it from country and month (e.g. Japan, Sep 2026); editable in the app.
10. **Budgets and alerts:** recompute month-to-date per category. Fire 80% and 100% pushes once per category per month, and a push for any transaction over the threshold (a setting in the reporting currency, 250 GBP today).

**Net worth** = cash balances + investment values + the pension entry − card balances − loans, snapshotted daily in the reporting currency.

**Debt view:** each card and loan has its balance, APR, a promo APR end date (entered in admin) and a minimum payment. It shows the payoff date at the current repayment rate and a warning 60 days before a 0% promo ends.

## Architecture and infrastructure

One Django codebase deploys as two Cloud Run workloads: a sync job that writes, and an API service that reads and takes edits. Both share one private Postgres.

&#91;embedded content: system architecture · 5 sources, 5 GCP components, iPhone\]

File uploads go to the API, which parses them inline. Bank OAuth callbacks also land on the API, then hand off to the sync job. So do BankSync's webhook deliveries: the API verifies and stores each one, and a `sync-push` job runs the pipeline on the stored rows without calling BankSync (`docs/specs/banksync-push.md`). Infrastructure is all Terraform: one GCP project per environment (staging and prod), Artifact Registry, Cloud Run services `api` (public) and `admin` (behind Cloud Run's native IAP), the `sync`, `sync-push`, `daily` and `migrate` jobs, Cloud Scheduler, Cloud SQL (Postgres 16), Secret Manager and KMS.

## Data model

There are 23 Django models in six apps (`connections`, `ledger`, `insights`, `notify`, `identity`, `ops`). Money is stored as integer minor units plus an ISO currency, and is never a float.

| Model | Key fields | Purpose |
| --- | --- | --- |
| Institution | name, country, connector\_type | One per provider. Data, not code: created by aggregator discovery or in the admin, never seeded |
| Connection | institution, status, consent\_expires\_at, secret\_ref, last\_synced\_at, last\_error | One bank link; secret\_ref points to Secret Manager |
| Account | connection, external\_id, name, type (current/savings/card/loan/broker/pension), currency, is\_active | Normalised account |
| BalanceSnapshot | account, as\_of, amount, currency, amount\_reporting, reporting\_currency | Daily balances; net-worth history |
| RawRecord | connection, kind, payload (JSONB), fetched\_at, hash | Untouched source data; lets every stage re-run |
| WebhookDelivery | delivery\_id, event\_type, feed\_id, job\_id, payload (JSONB), received\_at, status | One verified BankSync push, stored untouched and deduplicated by its id before anything is applied (`connections` app) |
| Transaction | account, external\_id, dedupe\_hash, booked\_on, value\_on, amount, currency, original\_amount, original\_currency, amount\_reporting, reporting\_currency, fx\_rate, fx\_source, merchant, description, country, mcc, status, flow\_kind, category, trip, needs\_review | Core table |
| TransferPair | out\_txn, in\_txn, confidence, method (auto/manual) | Links both legs of a transfer or card repayment |
| RefundLink | refund\_txn, original\_txn | Refund netting |
| Category | name, parent, is\_spend | Two-level tree |
| Rule | match (merchant regex, account, amount range), set (category, flow\_kind), priority, source (manual/learned) | Deterministic categorisation |
| Budget | category, month, limit, currency | Calendar-month budgets |
| Subscription | merchant, interval\_days, typical\_amount, last\_seen, status | Detected recurring series |
| Trip | name, start, end, countries | Auto-created, editable |
| Residence | country, since | Where Eddie lives, with dates: the home country for trips. Data, never seeded |
| FxRate | date, currency, quote\_currency, rate | Daily ECB rates, quoted in the reporting currency |
| ManualValuation | account, as\_of, amount | Manually entered balances (Smart Pension today) |
| DebtTerms | account, apr, promo\_apr, promo\_ends\_on, min\_payment | Debt payoff view |
| Device / Notification | apns\_token; type, payload, sent\_at, dedupe\_key | Push delivery, at most once per key |
| JobRun | name, trigger, started\_at, finished\_at, status, stages | One row per `sync`/`daily` run, with per-stage counts (`ops` app) |
| SyncRequest | requested\_at, status (pending/started/failed), execution | One row per `POST /sync` the API accepted, written before it starts the job, so the rate limit sees it at once (`ops` app) |
| RefreshToken | user, family, token\_hash, expires\_at, used\_at, revoked\_at | Rotating API refresh tokens, stored hashed (`identity` app) |

Indexes: `Transaction(account, booked_on)`, `Transaction(needs_review) WHERE true`, unique `(account, external_id)` and unique `(account, dedupe_hash)`.

## API for iOS

The REST API (DRF, `/api/v1`) is shaped for screens: the server computes every total, and the app only renders.

| Method + path | Returns / does |
| --- | --- |
| POST /auth/apple | Verify Sign in with Apple token, check allowlisted user ID, issue a 15-min access JWT and a 30-day opaque refresh token |
| GET /summary?month=YYYY-MM | Spend, income, saved/invested, budget progress, top categories, vs last month |
| GET /spending?month=YYYY-MM&by=merchant\|country | The month's spend grouped by merchant (folded name) or country (blank kept as its own group), largest first; the groups add up to the month's spend |
| GET /transactions?cursor&category&account&trip&q | Paged list, reporting currency + original amount |
| PATCH /transactions/{id} | Recategorise, set trip, mark transfer/not transfer; optional "apply to similar" creates a rule |
| GET /review | Inbox: low-confidence categories, unmatched transfers, new subscriptions |
| POST /review/{id}/resolve | Confirm or correct |
| GET/PUT /budgets?month | Read and set category limits |
| GET /net-worth?range=1y | Daily series + breakdown by account type and country |
| GET /debts | Balances, promo end dates, projected payoff |
| GET /subscriptions, /trips; PATCH /subscriptions/{id}, /trips/{id} | Lists with totals; PATCH to dismiss subscriptions or rename trips |
| POST /valuations | Monthly balance for a manually entered account (Smart Pension today) |
| POST /imports | Multipart upload of a statement file from the share extension; returns parse result (built in M5 with auth; M3 imports through the admin) |
| POST /sync | Trigger sync on app open (rate-limited per connection to the 4/day background allowance); a refusal says when the next one is allowed |
| GET /connections | Health, last pull and last push, data as of, consent expiry, connector type, a re-link URL for any connector that has one (BankSync links are renewed in BankSync's app, so they have none), whether each account is in BankSync's push feeds, when the next manual refresh is allowed |
| POST /devices | Register APNs token |
| GET /widget | Tiny payload: month-to-date spend, budget %, top 3 categories |

Publish an OpenAPI schema (drf-spectacular) and generate the Swift client from it with swift-openapi-generator, so the iOS models never drift from the backend.

Every endpoint is documented in that schema with a summary and a description. A Swagger UI page on the admin service (`/admin/api/docs/`, behind IAP) shows the live endpoints and, under a "planned" tag, the ones in this table that aren't built yet, so the app can be designed against what's coming. The planned ones live in a hand-written `openapi.planned.yaml`, and a test fails when an endpoint here is in neither schema, or when a shipped endpoint is still listed as planned.

## iOS app

The app is SwiftUI with Swift Charts, targets iOS 17+, and has five tabs, a widget and a share extension. It's distributed through TestFlight, which needs the $99/year Apple Developer Program. There are two builds, one per environment, each with its own bundle id, so the staging app can only reach staging. Its logic lives in a Swift package that builds and tests on Linux, and the Swift client is generated from the OpenAPI schema and committed (`docs/specs/m5-ios-app.md` §3).

| Screen | What it shows | Edits allowed |
| --- | --- | --- |
| Home | Month-to-date spend vs budget, saved/invested, vs last month, category bars, top merchants and countries | — |
| Transactions | Search and filter; detail shows original currency, FX rate, account, trip | Recategorise, set trip, mark transfer |
| Inbox | Review queue with a badge count | Confirm, correct, "apply to similar" |
| Wealth | Net-worth line, breakdown by type and country, debts with promo end dates, pension entry | Enter pension balance |
| Budgets & more | Budgets, subscriptions, trips, connection health with re-link | Set budgets, rename trips, dismiss subscriptions |

- **Widget (WidgetKit):** small and medium sizes showing month-to-date spend, budget % and the top 3 categories. It refreshes from `/widget` through a timeline every 30 minutes, plus a silent push after each sync that changed data. The widget fetches `/widget` itself and keeps nothing in a shared container.
- **Share extension:** shows up for CSV, MT940 and PDF files, then uploads to `/imports` and shows rows parsed and duplicates skipped.
- **Push (APNs, token-based .p8 key):** five types, each with a deep link: budget threshold, large transaction, sync/consent issue, weekly digest (Sunday 18:00), month-end recap (1st, 09:00). The reminders M4 added (pension, subscriptions, promo end) go the same way. Each alert is sent at most once; anything queued before sending existed, or more than 48 hours old, is skipped rather than sent late.
- **Security:** Face ID on launch and after 5 minutes in the background. Tokens live in the Keychain (this-device-only). No transaction data is cached outside the app's protected container.

## Security, ops and CI/CD

The system is read-only at every provider, nothing is reachable without Eddie's identity, and no long-lived cloud keys exist anywhere.

**Security**

- Every provider scope is read-only, and no payment or order endpoints are wired.
- Provider tokens and the BankSync API key sit in Secret Manager, encrypted with a Cloud KMS key. The database stores only `secret_ref`.
- Cloud SQL has a private IP only, with the Cloud SQL Auth Proxy connector, IAM database auth and SSL enforced.
- `/admin` is served only by the separate `admin` Cloud Run service, which sits behind IAP (Eddie's Google account); the public `api` service returns 404 for it. `/api` uses Apple-verified JWT; `/callbacks/*` are the only unauthenticated paths, each proving its sender: OAuth callbacks by `state` and nonce, BankSync's webhook by its Standard Webhooks signature and a 5-minute timestamp window.
- The LLM call sends only merchant, amount, currency, country and MCC, and runs on Vertex AI in the same project (EU multi-region endpoint).
- Separate service accounts for API, sync job and CI, each with least privilege. Cloud Audit Logs are on.

**Operations**

- Cloud SQL automated backups, 7-day point-in-time recovery, plus a weekly `pg_dump` to a locked GCS bucket kept for 90 days (built in milestone 6, with the restore drill).
- Structured JSON logs to Cloud Logging and exceptions to Error Reporting. A failed sync for any connection pushes an alert to the phone.
- A daily health check: each active connection synced in the last 24 hours, else alert. Once pushes are on, also alert when BankSync has sent nothing for 26 hours, or an account has been missing from its push feeds for 2 days.
- Two Cloud Run Jobs on Cloud Scheduler: `sync` (every 6 hours) and `daily` at 09:00 local (FX rates, balance snapshots, subscriptions, digests, consent reminders). Every `sync` and `daily` run ends by sending any pushes that are due. A third, `sync-push`, is started by the API when BankSync pushes new rows, one run at a time.

**CI/CD (GitHub Actions)**

- On every PR: ruff, mypy, pytest (with recorded fixtures per connector) and `terraform plan` posted as a comment.
- On merge to `staging`: build the image, push to Artifact Registry, run migrations as a Cloud Run Job, deploy to staging, then `terraform apply` after approval. `main` is prod: it moves only when Eddie runs `make promote`, which fast-forwards it to the last commit staging deployed.
- Auth uses Workload Identity Federation, so no service-account keys are stored in GitHub.
- iOS: the app's logic is a Swift package tested on Linux by `make check`. Xcode Cloud compiles the app on PRs that touch `ios/` and uploads both builds to TestFlight on merges to `staging` that touch `ios/`.

## Delivery plan, costs and risks

v1 includes everything, so it ships in six milestones. Each one ends with something usable, so the first correct spend figure arrives at milestone 2, not at the end.

1. **Foundations:** repo, Django apps, models, Terraform for GCP, CI/CD, IAP-protected admin.
2. **BankSync + core ledger:** 10 UK/EU providers, ingest, normalise, FX, transfer matching, 12-month backfill. *Exit: the month's spend total reconciles with statements to within £5.*
3. **Remaining connectors** for today's providers: Amex US, HSBC US, Trading 212 and Schwab through the BankSync connector, file importers for UBS (MT940 current account, CSV card), Swisscard CSV, Alpian PDF statements and Robinhood PDF statements, and manual valuations.
4. **Insights:** categorisation with rules + Vertex AI + review inbox, refunds, subscriptions, trips, budgets and alerts, net worth, debt terms, and the backend REST API with Sign in with Apple (all of it except `POST /imports`).
5. **iOS app:** the app and its sign-in, five tabs, widget, share extension with `POST /imports`, push delivery (APNs); TestFlight.
6. **Hardening:** consent-renewal flows, alert tuning, weekly `pg_dump` to a locked bucket, backup restore drill, cost check.

**Running costs (approximate, monthly)**

| Item | Cost |
| --- | --- |
| Cloud SQL Postgres, smallest shared-core instance (prod) | £8–12 |
| Cloud SQL Postgres, smallest shared-core instance (staging) | £8–12 |
| Cloud Run service + jobs, Scheduler, Secret Manager, KMS, logging | £1–3 |
| Gemini on Vertex AI (only uncategorised merchants after rules) | under £1 |
| Apple Developer Program ($99/year) | £6.50 |
| BankSync Professional ($16/month, 15 connections; Standard allows only 5) | £13 |
| **Total** | **£37–50** |

**Risks**

| Risk | Mitigation |
| --- | --- |
| A bank isn't on BankSync, or BankSync changes its plans or API | Enable Banking or GoCardless Bank Account Data as a second aggregator behind the same connector interface; file import as last resort |
| BankSync has no sandbox, so staging can't exercise a real bank link | Connector unit tests run on synthetic fixtures. Staging holds a key that sees one low-traffic real account, and the connector only ever sends it GETs, so acceptance tests can call the live API |
| BankSync may serve reads from a cache up to 6 hours old, and a REST read never asks the bank for new data | Record `X-BankSync-Cache` and `Age` with each raw payload. Hourly BankSync feeds ask each bank to refresh (at most every 6 hours per connection) and push the result to us, so freshness doesn't depend on how often we poll; the pull stays at 6 hours |
| A pushed row and its pulled twin carry different ids, doubling spend | Checked on staging before pushes go on in prod; afterwards any pushed row a later pull doesn't confirm goes to review, out of spend (`docs/specs/banksync-push.md` §4.5) |
| Background-sync limits or re-auth friction | Push reminders before expiry; sync on app open counts as a user-present session |
| Wrong transfer matching inflates spend | Matching tests on real fixtures; unmatched candidates go to the inbox, never silently counted |
| A broker's BankSync balance is cash only, or Trading 212's card spend doesn't come through | Eddie checks both on prod (M3-H1); holdings or a T212 CSV importer follow if needed |
| Single-user app holding high-value data | IAP, private DB, KMS, no stored keys, read-only scopes |

**Open questions**

- [x] Confirm all 10 UK/EU banks in BankSync's catalogue, especially CEC Bank, Amex UK and M&S (Eddie, #2: all covered)
- [x] Confirm Amex US and HSBC US on SimpleFIN Bridge (Eddie, #2: both are on BankSync instead)
- [x] Check which export formats Swisscard and Alpian offer (CSV or PDF only) (Eddie, #2: UBS and Swisscard CSV, Alpian PDF only; UBS later confirmed as MT940 + card CSV on #6)
- [ ] Set the large-transaction threshold (default £250) and per-category budgets
- [ ] Enter APR and promo end dates for each card and loan
- [ ] Decide the category tree (start from a 12-category default?)

## Amendments

Changes agents (or Eddie) made to this spec after 27 Nov 2026, newest last. Each line
gives the date, what changed, why, and a source or link. Changes in a CLAUDE.md approval
category need Eddie's sign-off first.

| Date | Change | Why | Source |
| --- | --- | --- | --- |
| 2026-11-28 | `/admin` moves from an HTTPS load balancer + serverless NEG + IAP to a separate `admin` Cloud Run service with native IAP. `api` returns 404 for `/admin`. | Native IAP on Cloud Run is documented by Google and works on the run.app URL, so the load balancer (about £15 a month and a certificate domain) buys nothing. | <https://docs.cloud.google.com/run/docs/securing/identity-aware-proxy-cloud-run>; `docs/specs/m1-foundations.md` section 1 |
| 2026-11-28 | Adds model `JobRun` in a new `ops` app: 19 models in five apps. | The pipeline mixes stages from `ledger` and `insights`, so its orchestration must live above both. A run record makes "last successful sync" a query for the daily health check. | `docs/architecture.md` sections 2 and 5 |
| 2026-11-28 | Clarified that the weekly `pg_dump` to a locked bucket is built in M6, as the milestone list says, not in M1. | Locking a bucket retention policy is irreversible and needs Eddie's sign-off. The restore drill that proves the dumps work is in M6, and no real data exists before M2. | <https://cloud.google.com/storage/docs/bucket-lock> |
| 2026-11-28 | Running costs list the staging Cloud SQL instance. The total goes from £17–26 to £25–38. Also states one project per environment. | Staging is a separate project (decisions log, setup) and needs a real database for acceptance tests. Issue #11 asks for it. | `docs/decisions.md` (setup); issue #11; <https://cloud.google.com/sql/pricing> |
| 2026-11-28 | The 10 UK/EU banks move from Enable Banking to BankSync. Accounts to open, security, milestone 2, running costs (+£13), risks and open questions are updated to match. | Eddie chose BankSync on issue #1 and has created an API key. BankSync is a paid service (Standard $6/month for 5 connections, Professional $16/month for 15), has no sandbox, returns amounts as JSON numbers, and supports read-only key scopes. | Issue #1; <https://banksync.io/docs/api/reference>; <https://banksync.io/pricing> |
| 2026-11-28 | Staging may hold a read-only BankSync key that sees one low-traffic real account. The plan is BankSync Professional. | BankSync has no sandbox, and Eddie approved limited real data on staging so the connector can be tested against the live API. | Issue #1 |
| 2026-11-28 | UBS imports MT940 for the current account and CSV for the UBS credit card, instead of camt.053. The share extension accepts MT940 instead of camt.053 XML. | UBS e-banking doesn't give Eddie camt.053, and he exported MT940 and a card CSV as samples. MT940 carries opening and closing balances, so imports can still be checked against the bank's balance. | Issue #6 |
| 2026-11-28 | Amex US and HSBC US move from SimpleFIN Bridge to BankSync, and SimpleFIN leaves accounts to open, costs (−£1) and risks. Swisscard imports CSV and Alpian PDF statements only; UBS keeps the MT940 and card CSV formats from #6. The first three open questions are ticked. | Eddie answered on #2: BankSync covers every non-Swiss bank, UBS and Swisscard export CSV, Alpian only PDF. BankSync Professional's 15 connections fit 12 banks. | Issue #2 |
| 2026-11-28 | Pipeline stage 1 (ingest) now only fetches and stores raw payloads; the upsert and pending replacement move to stage 2 (normalise). | A parser bug can then be fixed and re-run from stored payloads without calling the bank, which is what "each stage can be re-run on its own" needs. | `docs/specs/m2-enable-banking-ledger.md` sections 3 and 4.4 |
| 2026-11-28 | Country falls back to the institution's country, not the currency. FX names the last ECB day before a non-publication day, and notes that BankSync reports no card FX rate. | EUR can't tell France from Romania. Frankfurter returns the previous business day for weekends. BankSync's schema has no original amount or card rate. | `docs/research/m2-enable-banking-ledger.md` sections 1 and 4 |
| 2026-11-28 | The integration branch is now `staging` (the default branch, deployed to staging). `main` is what's in prod and only moves when Eddie promotes. | Agent work and follow-ups need a lane of their own, and prod should only ever get commits that deployed and passed acceptance on staging. | This PR (`pipeline/staging-branch`); `docs/superpowers/specs/2026-11-28-follow-up-lane-design.md` |
| 2026-11-28 | Providers are data, not code. The Data sources table is Eddie's providers today, not a list the app depends on. `Institution` rows are created by aggregator discovery or in the admin and are never seeded. Code is written per connector, never per provider. Scope lines that named providers (net worth, pension, flow kinds, valuations) now name the kind of account, with today's providers as examples. | Eddie, on #91: the providers can change at any time, and the app shouldn't rely on hardcoded provider values. No scope is dropped: the same accounts are covered, just not by name. | Issue #91; `docs/architecture.md` section 6; `docs/decisions.md` (#91) |
| 2026-11-28 | M2 design §4.3: a transactions read is compared only with the newest same-day read of the same window (`from`/`to`), and `RawRecord.hash` includes the account id. An empty backfill window stops the backfill only once a row has been seen for that account. | Comparing across windows re-stored an unchanged recent window on every backfill day. Two accounts with identical payloads read at the same instant collided on the hash. A quiet savings account would have stopped backfilling at its first empty window and silently lost older history. | #16 task review of plan task 1.4 |
| 2026-11-28 | The BankSync key no longer has to be limited to `banks:read` and `institutions:read`. It must hold `banks:read`, and may hold BankSync's other documented scopes, including the write ones. The connector itself stays GET-only on five paths. | Eddie, on #20: those scopes manage the connection to BankSync and aren't carried on to the bank connections. BankSync's scope list has nothing that moves money: `banks:write` links and unlinks banks, and the rest manage feeds, tables, dashboards and the workspace. | Issue #20; <https://banksync.io/docs/api/api-keys> |
| 2026-11-29 | Nothing about the world or about Eddie is hardcoded. The reporting currency (GBP today) and time zone are settings. Converted amounts are `amount_reporting` with their `reporting_currency`, and FX rates name their quote currency. Merchant and country come from the provider's own fields, normalised by a package, else blank: the descriptor parsing and the institution-country fallback go. Trips use a dated home country instead of "the UK". The large-transaction threshold is a setting. Data model, pipeline stages 2, 3, 9 and 10, and net worth are updated. | Eddie, on #101: he may move country, travel or add an account in a new currency, and the spec set out his situation, not limits. Hardcoded lists (cities, merchants, currency exponents) are never complete, and maintained packages already do this. A guessed country is worse than none, because it would put foreign spend at home. No scope is dropped. | Issue #101; `docs/architecture.md` section 4a; `docs/decisions.md` (#101) |
| 2026-11-29 | Trading 212 and Schwab come through BankSync, not their own APIs: the provider table, the connector count, accounts to open (14 BankSync connections, no Schwab app or T212 key), the consent lifecycle, the security line on the T212 key, milestone 3, costs and risks are updated. | Eddie on #5 ("banksync covers trading212") and #4 ("banksync covers the US accounts"). The branches that made this change were never opened as PRs. 14 banks fit BankSync Professional's 15. | Issues #4, #5; `docs/research/m3-remaining-connectors.md` §1–2 |
| 2026-11-29 | `POST /imports` is built in M5 with Apple auth. M3 imports statements through the admin and a management command, using the same service. | `/api/v1` doesn't exist anywhere until auth lands (architecture §8), and an unauthenticated upload on the public service would weaken security. Nothing leaves v1. | `docs/specs/m3-remaining-connectors.md` §2, R4 |
| 2026-11-29 | `Transaction` gains `original_amount` and `original_currency` (the purchase in its own currency, when a card file reports it), and `value_on` is listed. When the original currency is the reporting currency, FX uses that amount (`fx_source=card`). | Pipeline stage 3 already says a bank-reported card rate wins. Eddie uses CHF cards in London, so his GBP spend on them is then exact. | `docs/specs/m3-remaining-connectors.md` §4.4 |
| 2026-11-29 | File imports keep posted rows from the last 12 months only, deduplicate by the bank's reference or by content plus position in the file, and refuse any file whose balances don't add up. | Swisscard's pending rows have no card-currency amount; full-history exports start with a carried balance; a PDF misread must never write rows. | `docs/specs/m3-remaining-connectors.md` §4.2–4.3, R5–R6 |
| 2026-11-29 | Transfer matching: two legs in the same currency pair only when the amounts match exactly. The 2% band applies only across currencies. | A same-currency transfer that loses money on the way is a fee Eddie should see, not a transfer to hide. M2 built it this way (M2 design §4.6) but never logged it here. | `docs/specs/m2-enable-banking-ledger.md` §4.6; tracker #88 |
| 2026-11-29 | File imports keep Eddie's renamed account names by remembering the name the importer last gave in a new `Account.provider_name` column, and overwrite a name only while it still matches that. | Comparing with the name the importer would give now can't tell a rename from a change in the importer's own naming. | Issue #22; `docs/specs/m3-remaining-connectors.md` §4.2 |
| 2026-11-29 | M3 design §4.2 and §6: a busy sync lock no longer promises that the running sync applies an uploaded file, because one past its normalise stage leaves it for the next sync, up to 6 hours later. A file already uploaded is reported `already_imported` before any check on where it goes, and `account_conflict` carries a reason with its own sentence: another connection's account, both a connection and a new name given, no such connection, not a file import, revoked, name taken, name too long. | The old wording was wrong in one case, a re-upload under a new name was refused instead of recognised, and one sentence for seven causes didn't tell Eddie which applied. | Issue #130; tracker #109 items 32, 33, 36, 42, 54 |
| 2026-11-29 | The categoriser model is Gemini 3.1 Flash-Lite on Vertex AI's `eu` multi-region endpoint, not Claude. The decisions table, pipeline stage 6, security and running costs (£1–3 to under £1) are updated. | Eddie chose it on #7. A probe from the M4 plan run got a 404 for it in europe-west2 and an answer on `eu` and `global`. `eu` keeps processing inside the EU. | Issue #7; `docs/research/m4-insights.md` §1; <https://docs.cloud.google.com/vertex-ai/generative-ai/docs/learn/locations> |
| 2026-11-29 | The backend REST API and Sign in with Apple move from M5 to M4. M5 keeps the app, `POST /imports` with the share extension, and APNs delivery. | The M4 drafts (#34, #35) already held them, M5's issues depend on #35, and an HTTP API lets staging check every insight before the app exists. Nothing leaves v1. | `docs/specs/m4-insights.md` §1 and Ruling 1 |
| 2026-11-29 | Adds models `Residence` (the dated home country for trips, in `ledger`) and `RefreshToken` (in a new `identity` app): 21 models in six apps. | Spec stage 9 says the home country is data with dates, and refresh tokens must be stored to rotate and revoke them. | `docs/specs/m4-insights.md` §4.7 and §4.11; `docs/decisions.md` (#53) |
| 2026-11-29 | Adds model `SyncRequest` in `ops`: 22 models in six apps. `POST /sync` writes one before it starts the `sync` job and counts them for its limit. | The job's own `JobRun` row only appears once its container starts, so a second call in that gap would start a second execution. | PR #136 review; `docs/specs/m4-insights.md` §4.12 and Ruling 19 |
| 2026-11-29 | `POST /sync`'s "4/day background allowance" is read as 4 on-demand runs a day on top of the 4 scheduled ones, at most one an hour, with 8 `sync` runs a day in all as a backstop. | The spec line could mean either a shared 4 or 4 more. The scheduled runs alone use 4, so a shared 4 would leave the app nothing. | PR #136 review; `docs/specs/m4-insights.md` §4.12 |
| 2026-11-29 | BankSync pushes data as well as being pulled: two hourly feeds with a webhook destination, a verified receiver at `/callbacks/banksync`, a `WebhookDelivery` model (23 models in six apps), a `sync-push` job, freshness fields on `GET /connections` and `POST /sync` refusals, and two push health checks. Goals, decisions, accounts to open, architecture, data model, API, security, operations and risks are updated. Built through the follow-up lane after #143. | Eddie asked on #162 for push alongside pull and a manual fetch. BankSync's REST reads never ask the bank for new data; only feed runs do, at most every 6 hours per connection, and scheduled feed runs don't use our API budget. Webhooks come with BankSync Professional at no extra cost. | Issue #162; `docs/research/banksync-push.md`; <https://banksync.io/docs/api/webhooks-reference>; <https://banksync.io/docs/api/resources> |
| 2026-11-29 | M4 design §4.3 and §6: a sent row that gets no usable answer (left out of the reply, an id that wasn't offered, or a category deleted during the call) now costs an attempt like a failed call, so it reaches the inbox after 3. The model is asked only about rows with a non-blank merchant, so a row with only a description goes straight to review. | Without the attempt, a row the model kept skipping was sent on every sync for ever and never reached the inbox, the only place Eddie would see it. The request never carries the description (CLAUDE.md invariant), so a description-only row has nothing to send. | Issue #30 final review |
| 2026-11-29 | `POST /auth/apple` issues an opaque refresh token, not a refresh JWT. It is 32 random bytes, lasts 30 days, and only its SHA-256 is stored. | The `identity` app was built this way, because refresh tokens are stored so they can be rotated and a reused one can revoke its family. A random token stored as a hash does that, and a leaked table holds nothing usable. The spec row was never updated. | `docs/specs/m4-insights.md` §4.11; tracker #109 item 126 |
| 2026-11-29 | Adds `GET /spending?month&by=merchant\|country` to the API, and top merchants and countries to the Home screen. | The goals promise spending by category, merchant, country and trip. Categories come with `/summary` and trips with `/trips`, but nothing served merchants or countries. The groups use the same rule as every spend total, so they add up to the month's spend. | Issue #194 |
| 2026-11-30 | API docs: every endpoint gets a summary and description in the schema, and a Swagger UI page on the IAP-protected admin service shows the live endpoints plus the planned ones from `openapi.planned.yaml`. The subscriptions and trips row now names its PATCH routes, so a test can read the table. | Eddie asked on #205 for docs of every API, implemented or planned, to make the frontend easier to build. The admin service is already behind IAP, so the page exposes nothing new; the public API keeps its schema behind the access token. | Issue #205; `docs/decisions.md` (#205) |
| 2026-11-30 | Review items, subscriptions and debts carry reporting-currency amounts beside each original, as `<name>_reporting` (`{amount, currency}`, or null when there is no rate yet), the same shape transactions use. Amounts with no booking day (a subscription's typical charge and monthly equivalent, a debt's balance, payment, minimum payment and projection, a subscription's inbox item) convert once, half-even, at the newest cached ECB rate dated within 7 days before today. A transaction's inbox item shows the amount the FX stage stored. A list line counts its own amounts with no rate in `unconverted`; the review page counts unconverted items across the whole inbox. | The spec promises every amount in the reporting currency with the original on tap, but these endpoints only sent the original. A list endpoint is a bare array, so a top-level count would have broken its shape. A debt projection is run in the card's own currency and its results converted, so the pounds shown are the same projection, not one re-run on rounded numbers. | Issue #224; tracker #109 item 230; `docs/specs/m4-insights.md` §4.12 |
| 2026-11-30 | iOS app: two builds (staging and prod) with their own bundle ids; logic in a Linux-tested Swift package with a committed generated client. The widget fetches `/widget` itself and stores nothing shared, and the silent refresh push follows only syncs that changed data. Pushes are at most once, and a backlog from before sending existed (or over 48 hours old) is skipped. `daily` runs at 09:00 and every run ends by sending due pushes. `GET /connections` adds connector type and names the re-link URL only for connectors that have one. | Agents build on Linux and can't compile SwiftUI, so the testable logic has to live where they can test it. The staging app must never reach prod. M4 queued alerts for weeks with nothing sending them. The month-end recap's 09:00 needs a run at 09:00. BankSync consent is renewed in BankSync's app, so there's no URL to give. No scope is dropped. | `docs/specs/m5-ios-app.md` §2–5; `docs/research/m5-ios-app.md` §1, §3, §5 |
| 2026-12-01 | iOS builds go through Xcode Cloud, not fastlane in Actions, and they're triggered by merges to `staging` that touch `ios/`, not by tags. PRs touching `ios/` get an Xcode Cloud build check. Push titles and bodies may carry category names, institution names, amounts and dates, but never a merchant, a description or an account number. | Eddie chose option C on #54: it costs nothing beyond the Developer Program, and he has a Mac for the one-time Xcode Cloud setup. Building every staging merge matches how the rest of the app ships. He approved the push wording on #54 too. | Issue #54; `docs/specs/m5-ios-app.md` §2 and §4.3; `docs/research/m5-ios-app.md` §1 |
| 2026-12-01 | M5 month-end push: "saved" is the negated `saving_investing` net, and the ", saved ..." clause is left out when nothing net went into savings. | `moved` values are signed nets (savings deposits are negative), so showing them as-is would read "saved -600.00 GBP". | Final review of issue #308; `ledger/domain/totals.py` |
| 2026-12-01 | "Saved/invested" (Home, `GET /summary` `saved`, and the month-end push) is money that left any other account as `saving_investing`, less money that left a savings, broker or pension account as a `transfer` or `debt_repayment`. A `saving_investing` row on a savings, broker or pension account never counts: it is the far leg of a move already counted, or a move between two of them. `moved` is unchanged. This replaces the 2026-12-01 #308 reading for the push. | Both legs of a move from a current account into a tracked savings account are `saving_investing`, so their net was zero and the commonest saving showed as nothing. Counting one leg per move avoids double counting. The flow stage gives a withdrawal from savings the kind of the account it lands in, so it is read from the savings side. | Issue #329; tracker #109 item 581; `ledger/domain/totals.py` |
| 2026-12-01 | An unpaired outflow from a savings, broker or pension account stays `spend` and leaves "saved/invested" unchanged, whether or not it is flagged `transfer_unmatched`. The exception is an outflow whose descriptor names one of Eddie's investing institutions: it is `saving_investing`, a move between two wealth accounts, so it is in neither spend nor saved, only in `moved` (corrected by issue #342). An unpaired inflow stays `income` and leaves it unchanged too. Only a row with a move kind (from pairing, or from one of Eddie's rules) changes saved. | An unpaired row is not known to be a move, so it is treated like every other unmatched transfer: spend or income until it is paired or reviewed. Lowering saved for it as well would make one row count in two headline figures, and a rule already lets Eddie turn a real withdrawal into a `transfer`, which lowers saved and leaves spend. | Issue #336; tracker #109 items 605 and 609; `ledger/domain/totals.py` |
| 2026-12-01 | Corrects the #336 row above: an unpaired outflow from a savings, broker or pension account whose descriptor names an investing institution is `saving_investing`, not `spend`. It counts in neither spend nor "saved/invested", only in `moved`. | The #336 wording said every such outflow stays spend, but the flow stage has always given this one the investing kind, and totals ignore `saving_investing` on a wealth account. Money going from savings to a broker or pension is moved, not saved again and not spent, so the behaviour is right and the wording was wrong. Unit tests now pin it. | Issue #342; tracker #109 item 633; `ledger/domain/flow.py`, `ledger/domain/totals.py` |
