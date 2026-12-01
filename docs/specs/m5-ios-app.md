# M5 design: the iOS app

Plan issue #54, 30 Nov 2026. Research and sources: `docs/research/m5-ios-app.md`.
Plan: `docs/plans/m5-ios-app.md`.

## 1. Why, and what this milestone delivers

Everything Eddie wants from the app is computed on the server already. M4 shipped every
read and edit the five tabs need, Sign in with Apple, `POST /devices` and `GET /widget`.
Pushes are queued as `Notification` rows, but nothing sends them. M5 is where he finally
reads the numbers on his iPhone, gets the alerts the spec promises, and can drop a statement
file into the app instead of opening the admin.

M5 delivers:

- **Backend:** a schema the Swift generator reads cleanly, the ISO minor-unit exponent on
  every amount, `POST /api/v1/imports`, an APNs sender with delivery at the spec's times, and
  a silent push after each sync so the widget refreshes.
- **iOS:** a SwiftUI app (iOS 17+) with Sign in with Apple, Face ID lock and the five tabs; a
  home-screen widget (small and medium); a share extension for CSV, MT940 and PDF files;
  push registration and deep links.
- **Shipping:** builds signed and uploaded to TestFlight by Xcode Cloud, the build path
  Eddie chose on #54 (section 2).

**Non-goals.** No offline mode or local database of transactions (the spec forbids caching
transaction data outside the app's container, and the server computes every total). No
iPad layout, Apple Watch, lock-screen widget or Siri (spec, out of scope). No editing of
rules, categories or connections in the app (spec: rules and admin stay on web). No
App Store release; TestFlight only.

**Anti-goals.** The app must never show a number the server didn't compute, never sign Eddie
out because two of its own processes refreshed at once, and never push a backlog of stale
alerts on the day sending is switched on.

## 2. The build path (decided: C)

No agent can compile SwiftUI: agent runs are Linux. Spikes in this run (research §1) show
how far Linux gets: Swift 6.2 in Docker on the agent runner builds the generated API
client, `@Observable` view models and Foundation code, and XcodeGen generates the Xcode
project. What Linux can't do is compile the views, widget, share extension, Keychain and
Face ID code, or sign and upload.

| | A. Xcode Cloud only | B. GitHub macOS runners | **C. Linux package + Xcode Cloud (chosen)** |
| --- | --- | --- | --- |
| What builds the app | Xcode Cloud, on PRs and on merge | `macos-15` runners in Actions | Logic in a Swift package tested on Linux in every agent run and in `make check`; Xcode Cloud compiles the app on PRs touching `ios/` and ships to TestFlight on merge to `staging` |
| Cost | £0 (25 h/month included) | about $0.60–0.95 a build, so roughly £0–35 a month depending on iOS PR volume | £0 |
| Eddie's setup | Connect the repo to Xcode Cloud once, from Xcode on a Mac (as far as I could find) | No Mac needed. An App Store Connect API key in GitHub secrets, and new workflow YAML that only he can push | As A |
| Agent feedback | Only after a push, in App Store Connect / a GitHub check | Full logs with `gh` | Instant for logic on Linux; view compile errors from the Xcode Cloud check on the PR |

**Decided: C.** Eddie chose it on #54 (1 Dec 2026), and he has a Mac for the one-time
Xcode Cloud setup (M5-H1, step 6). The app's logic is tested on Linux in `make check`,
Xcode Cloud compiles the app on every PR that touches `ios/`, and it archives both schemes
and uploads them to TestFlight on every push to `staging` that touches `ios/`. No workflow
YAML and no GitHub macOS runner are needed. B stays the fallback if Xcode Cloud ever can't
build the project; only chunk 10 would change.

## 3. How the iOS code is laid out

```
ios/
  project.yml                 XcodeGen spec: targets, capabilities, build settings
  Spending.xcodeproj/         generated from project.yml and committed (Xcode Cloud reads it)
  Config/Staging.xcconfig     API base URL, bundle ids, app group, keychain group per env
  Config/Prod.xcconfig
  SpendingKit/                Swift package. Builds and tests on Linux.
    Package.swift
    Sources/SpendingAPI/      generated client (CLI output, committed) + openapi.sha256
    Sources/SpendingKit/      auth, token refresh, money and date formatting, deep links,
                              one @Observable store per screen, import and push models
    Tests/SpendingKitTests/   XCTest/Swift Testing, against a fake ClientTransport
  App/                        SwiftUI views, the App, Keychain, Face ID, push registration
  Widget/                     WidgetKit extension
  Share/                      share extension
  ci_scripts/                 Xcode Cloud scripts
```

- **Views are thin.** A view renders a store's state and calls its methods. Every decision a
  test can check (what a screen shows when a total has unconverted rows, which tab a link
  opens, when to refresh a token) is in `SpendingKit`. That's the iOS version of
  architecture §3's split, and it's what makes Linux tests worth having.
- **The generated client is committed.** `make ios-generate` runs `swift-openapi-generator`
  1.14.x's CLI in Docker on `openapi.yaml` and writes `Sources/SpendingAPI/`, plus the
  schema's SHA-256 in `openapi.sha256`. `make ios-check` regenerates and fails on any diff,
  so the client can't drift from the backend. Committing it also avoids Xcode Cloud's
  plugin-trust prompt, whose workaround trusts every plugin (research §2).
- **The project is generated.** `make ios-project` runs XcodeGen (pinned version) in Docker;
  `make ios-check` regenerates and diffs. Agents edit `project.yml`, never the pbxproj.
- **`make ios-check`** runs in Docker with the `swift:6.2` image: regenerate client and
  project and diff, `swift build`, `swift test`. `make check` calls it when `ios/` or
  `openapi.yaml` differs from `origin/staging`, and says so when it skips. Build outputs live
  in a named Docker volume so repeat runs are quick.
- **Two environments, two apps.** Staging and prod are separate builds with separate bundle
  ids (`io.eduardanghel.spending.staging` and `io.eduardanghel.spending`), API URLs, App
  Groups and keychain groups, from `Config/*.xcconfig`. Both can sit on the phone, and the
  staging app can't talk to prod. Each backend's `APPLE_AUDIENCES` and `APNS_TOPIC` name only
  its own bundle id.
- Dependencies: `swift-openapi-runtime` and `swift-openapi-urlsession` only. No third-party
  UI, networking or keychain libraries.

## 4. Backend changes

### 4.1 A schema the Swift client can use (chunk 1)

- **JSON-only writes.** `REST_FRAMEWORK["DEFAULT_PARSER_CLASSES"]` becomes JSON only, so the
  schema stops listing optional form and multipart bodies the generator skips with warnings
  (research §1). `POST /imports` sets its own `MultiPartParser`. The admin uses Django forms,
  not DRF, so it isn't affected. A test fails if any operation other than `import_statement`
  lists a non-JSON request body.
- **Every amount carries its exponent.** `Money` on the wire gains `exponent` (int, from
  `spending.money.minor_exponent`), so `{"amount": 31240, "currency": "GBP", "exponent": 2}`.
  Clients divide by `10^exponent` and never look up a currency table. Swift has no ISO 4217
  list, and Foundation's CLDR digits disagree with ISO for a few currencies. Additive, so old
  clients ignore it. `docs/architecture.md` §8 gains the field (decision record in the PR).
- `ConnectionHealth` gains `connector_type`, so the share extension can offer file-import
  connections as a home for a new account.

### 4.2 `POST /api/v1/imports` (chunk 2)

Multipart, behind the access token like every other route. Calls the existing
`ledger.services.imports.import_statement`.

| Field | |
| --- | --- |
| `file` | required; the filename is used for format detection, as in the admin |
| `connection` | optional; id of a file-import connection to put accounts it hasn't seen into |
| `new_institution` | optional; a name for a new institution and connection instead |

- **201** for a new file, **200** when `already_imported` (the same bytes were uploaded
  before), both with `ImportResult`: `format`, `connection_id`, `already_imported`,
  `normalised` (false when a sync held the lock), `failed`, and `counts` (`rows`, `new`,
  `duplicates`, `too_old`, `pending_skipped`, `balances`, `accounts_created`, plus any
  `rejected_*` or skip count the importer reported).
- **400** with `{"code": <StatementError reason>, "reason": <account_conflict reason or null>,
  "detail": <the sentence the admin shows>}` for every refusal: `too_large`, `unknown_format`,
  `ambiguous_format`, `bad_file`, `balance_mismatch`, `no_accounts`, `no_valid_rows`,
  `only_pending`, `unknown_account`, `account_conflict`. `unknown_account` is the one the
  share extension acts on: it asks where the accounts go and uploads again.
- **413** when the file is over `IMPORT_MAX_BYTES` (5 MB): refused from `Content-Length`
  when the request has one, and in any case by `import_statement`'s own `too_large` check,
  which the view maps to 413.
- Logs only format, size and counts, as the admin path does. Never the filename (it can name
  the bank and account) or any row.
- The planned entry in `openapi.planned.yaml` is deleted, which `tests/api/test_api_docs.py`
  requires.

### 4.3 Sending pushes (chunk 3)

**Where code goes.** `notify` keeps to architecture §2 (it imports no other app):

- `notify/apns.py`: the adapter. `ApnsClient.send(device_token, environment, push) ->
  ApnsResult`, over `httpx` with HTTP/2 (`httpx[http2]`, which adds `h2`), timeouts set,
  `apns-topic` from settings, `apns-push-type` `alert` or `background`, `apns-priority` 10 or
  5, `apns-collapse-id` from the notification's dedupe key (hashed to fit 64 bytes), and
  `apns-expiration` 24 hours ahead. Takes an injected `httpx.Client` for tests.
- `notify/domain/apns.py`: pure. The provider token's claims and its `iat` bucket (below),
  mapping an APNs status and reason to an outcome (`sent`, `drop_device`, `retry`,
  `config_error`), and the payload shape.
- `notify/domain/messages.py`: pure. `render(type, facts) -> Message(title, body, link)` from
  fully resolved facts. Amounts are formatted as `312.40 GBP` from minor units and
  `spending.money.minor_exponent`, with no symbol table (architecture §4a). The figures come
  from the payloads the queues already write (M4 §4.8). "Saved" in the month-end recap is the
  payload's `saved`, the same figure as `GET /summary`. A row queued before `saved` existed
  falls back to the negated `saving_investing` net in its `moved`. The ", saved ..." clause
  is left out when nothing net went into savings. A `sync_issue` body comes
  from its error code, with one generic sentence for a code `render` doesn't know.
- `notify/services.py`: state changes. `claim_pending(now, limit)`, `mark_sent`, `mark_failed`,
  `deactivate_device`.
- `insights/services/push.py`: the use case. It can read categories, accounts and
  connections, which `notify` can't, so it resolves each claimed notification's facts (a
  category's name, an institution's name, a transaction's amount and category), renders it,
  sends it to every active device and records the outcome. `ops` runs it (section 4.4).

**The provider token.** One ES256 JWT per key, with `iat` rounded down to a 40-minute
bucket (`iat = now - now % 2400`). Every process, job and environment inside one bucket
builds a token with the same `iat`, so the token changes at most every 40 minutes and is
never more than 40 minutes old plus a run's length. That fits Apple's "refresh between 20
and 60 minutes" without storing the token anywhere (research §3).

**The key** is the `apns-key` secret (its container already exists in `infra/app/secrets.tf`),
read through `SecretStore`. `APNS_KEY_ID`, `APNS_TEAM_ID` and `APNS_TOPIC` are settings fed
from new Terraform variables. While `APNS_KEY_ID` is empty, sending is off: the run logs one
WARNING and leaves rows pending. That's the state until Eddie finishes #8.

**Devices** gain `environment` (`sandbox` or `production`, default `production`).
`POST /devices` takes it as an optional field, and re-registering a known token with a
different environment updates it. TestFlight builds get production tokens even
when they talk to staging, so the APNs host follows the device, not the backend.

**Notification state.** `Notification` gains `status` (`pending`, `sending`, `sent`,
`failed`, `skipped`), `attempts`, `last_error` (a code, never a body) and `send_after`
(nullable). The expand migration adds them with defaults, and a data migration marks every
existing row `skipped` with `last_error="before_sending"`. Rows queued since M4 must never
go out as a burst on the first deploy with a key.

**Delivery, at most once per key.**

1. `claim_pending` selects `pending` rows whose `send_after` is null or past, oldest first,
   `FOR UPDATE SKIP LOCKED`, marks them `sending` and commits. A row older than 48 hours is
   marked `skipped` (`stale`) instead, or `sent` (`stale`) if `sent_to` shows a phone
   already has it. Either way it goes to no more devices.
2. Within the claim, a `budget_threshold` 80 and 100 for the same category and month: the
   80 is `skipped` (`superseded`) and only the 100 goes (the M4 follow-up). An 80 that some
   phone already has is `sent` (`superseded`) instead, and goes to no more devices: the 100
   tells them more. An 80 already sent in an earlier run doesn't stop a later 100: those
   are two real events.
3. Each row is rendered and sent to every active device. If any device took it, the row is
   `sent`. `410 Unregistered` or `400 BadDeviceToken` deactivates that device. `429`, `5xx`
   and timeouts put the row back to `pending` with `attempts + 1`, and after 5 it's `failed`.
   `403` (bad key, team or topic) is a config error: it logs at ERROR, puts the row back
   without costing an attempt, and stops the batch. Devices the row already reached are
   kept in `sent_to`, so the next run sends it only to the rest.
4. No active device: the row is `skipped` (`no_device`).
5. A row stuck in `sending` for 10 minutes (a crashed run) becomes `failed` with
   `last_error="unknown"`. It's never sent again, because it may already have been.
   `apns-collapse-id` means a rare duplicate replaces itself on the phone anyway.

**Scoped delivery, for acceptance tests.** `deliver` and `claim_pending` take optional
`notification_ids` and `device_ids`. When given, the run claims, ages and supersedes only
those rows and sends only to those devices. Scheduled runs never pass them. The staging
acceptance tests always do, so once Eddie's TestFlight app registers a real device on
staging, a test's synthetic row can't reach his phone, and a test never sends real pending
staging rows.

Logs carry ids, types, statuses and counts. Never a token, a title or a body.

**What a push says.** Titles and bodies carry category names, institution names, amounts
and dates. Never a merchant, a description or an account number. Eddie approved this
wording on #54, knowing the text passes through Apple's servers and shows on the lock
screen. If he later prefers generic text ("Budget alert"), it changes only `render`.

| Type | Title / body (example) | Link |
| --- | --- | --- |
| `budget_threshold` | "Eating out: 80% of budget" / "240.00 GBP of 300.00 GBP this month" | `spending://budgets?month=2026-11` |
| `large_transaction` | "Large transaction" / "312.40 GBP · Shopping" | `spending://transactions/123` |
| `sync_issue` | "Lloyds isn't syncing" / reason from its code (consent expired: renew in BankSync) | `spending://connections` |
| `weekly_digest` | "Your week" / "Spent 410.00 GBP; 1,240.00 GBP so far in November" | `spending://home` |
| `month_end` | "November recap" / "Spent 2,310.00 GBP, saved 600.00 GBP" | `spending://home?month=2026-11` |
| `pension_reminder` | "Pension balance due" / "Enter this month's balance" | `spending://wealth` |
| `subscription_new`, `subscription_price` | "New subscription" / "9.99 GBP every month" | `spending://subscriptions` |
| `promo_ending` | "0% rate ends 12 Jan" (the promo rate in the account's current terms) / "Card · 10 days left", counted from the send date, or "ends today". A row whose promo has ended or whose terms changed since queueing is skipped. | `spending://wealth` |
| `widget_refresh` | none (background push, `content-available`) | none |

### 4.4 When pushes go out (chunk 4)

- **After every run.** `ops/services._run_locked` runs delivery after the stage list, in a
  `finally`, still inside the job lock, for every `sync` and `daily` run whatever its
  trigger (and so for `sync-push` too, once the BankSync push work builds that job). It runs
  *even when an earlier stage raised `StageFailed`*, so a `sync_issue` from a failed ingest
  goes out in the same run. Its counts are added to the `JobRun`'s stages as a `deliver`
  entry before the row is saved, and a failure inside delivery is logged and recorded there
  without changing the run's own status.
- **The spec's times.** `daily` moves from 06:30 to **09:00** local (`scheduler.tf`), so the
  month-end recap queued on the 1st goes out at about 09:00, and valuation and promo reminders
  stop arriving at 06:30. FX rates don't care: ECB publishes in the afternoon. The weekly
  digest is queued on Sunday's daily run with `send_after` Sunday 18:00 local and goes out
  with the 18:00 scheduled sync (`0 */6 * * *` in `var.time_zone`). A failed Sunday daily run loses that week's digest, as
  it does today. Both times are settings
  (`WEEKLY_DIGEST_AT`, `MONTH_END_AT`), and a test reads `scheduler.tf` and fails if a
  scheduled run no longer lands on them. A dedicated notify job would cost a Cloud Scheduler
  job beyond the free three ($0.10 a month each), and the existing runs land on the right
  hours.
- **Widget refresh.** A `sync` run that wrote or changed any transaction or balance queues a
  `widget_refresh` (dedupe `widget:<jobrun id>`), sent as a background push. The app wakes,
  calls `WidgetCenter.reloadAllTimelines()`, and the widget fetches `/widget` itself
  (section 5.5). Apple throttles background pushes; the 30-minute timeline is the backstop.
- **No quiet hours** in M5. A large transaction at 00:05 pushes at 00:05. Follow-up if it
  annoys.

## 5. The app

### 5.1 Sign-in and tokens

- Sign in with Apple (`ASAuthorizationAppleIDProvider`) → `POST /auth/apple` → access (15 min)
  and refresh (30 days) tokens. The app makes a random 32-byte nonce per attempt, puts its
  SHA-256 (hex) in the Apple request, and sends the raw nonce with the identity token, as
  `/auth/apple` already requires (`identity/apple.py` checks it).
- If the server answers 403 `not_allowed`, the app decodes the `sub` from the identity token it
  holds and shows it with a copy button, so Eddie can put it in the allowlist (#8). Nothing new
  on the server.
- Tokens live in the Keychain, in the shared keychain group, with
  `kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly`, so the widget can refresh on a locked
  phone and nothing syncs to iCloud or another device.
- **One refresh at a time, across processes.** `TokenStore` (protocol in `SpendingKit`,
  Keychain implementation in the app target) and `RefreshCoordinator` (in `SpendingKit`):
  take an exclusive `flock` on a file in the App Group container, re-read the stored pair, and
  only refresh if the access token is still expired. Save the new pair before releasing the
  lock. The app, widget and share extension all go through it. Without it, two processes
  refreshing at once reuse a rotated token and the server revokes the family (M4 K5).
- An API call that gets 401 refreshes once and retries once. A refresh that fails with
  `invalid`, `reused` or `expired` signs out: tokens deleted, sign-in screen. Network errors
  never sign out.
- Sign out calls `/auth/logout`, then deletes the tokens and the push registration state.

### 5.2 Face ID lock

`LAContext.evaluatePolicy(.deviceOwnerAuthentication)` (Face ID, falling back to the
passcode) on launch and on returning after 5 minutes or more in the background. The
5-minute rule is a pure function in `SpendingKit` (`LockPolicy`). While locked, and whenever
the app is in the switcher, a cover view hides the content so the snapshot shows nothing.
Extensions don't ask for Face ID: the widget shows aggregates only, and the share extension
only uploads.

### 5.3 The five tabs

Each tab has a store in `SpendingKit` (`HomeStore`, `TransactionsStore`, `InboxStore`,
`WealthStore`, `MoreStore`). A store loads through the generated client, exposes
`state: Loading | Loaded(T) | Failed(ApiError)`, and has one method per edit. Screens only
render.

| Tab | Endpoints | Edits |
| --- | --- | --- |
| Home | `/summary?month`, `/spending?by=merchant` and `by=country`, `/review` count | — (month picker) |
| Transactions | `/transactions` (cursor pages, `q`, `category`, `account`, `trip`), detail from the row | `PATCH /transactions/{id}`: category, trip, transfer / not transfer, "apply to similar" |
| Inbox | `/review`; badge = its count | `POST /review/{id}/resolve` |
| Wealth | `/net-worth?range=1y`, `/debts`, accounts needing a valuation | `POST /valuations` |
| Budgets & more | `/budgets?month`, `/subscriptions`, `/trips`, `/connections` | `PUT /budgets`, `PATCH /subscriptions/{id}`, `PATCH /trips/{id}` |

- Every amount shows in the reporting currency, and a transaction's detail shows the original
  amount, currency, FX rate and source. Formatting is `MoneyFormatter` in `SpendingKit`, from
  `amount` and `exponent`, with the currency code shown as the server sent it.
- Where the server reports unconverted rows or review counts beside a total, the screen
  says so ("3 transactions not converted yet"). A total is never shown as complete when it
  isn't.
- Pull to refresh reloads the screen. Opening the app calls `POST /sync` once per launch, and
  a refusal is shown as "next refresh at 14:00", from the server's answer.
- Charts (net worth line, category bars) use Swift Charts on the server's points as sent.
- Connections show status, last sync, consent expiry and the last error. Every bank today is
  linked and re-consented in BankSync's own app (spec, consent lifecycle), so `/connections`
  has no re-link URL and M5 doesn't add one: an expired or failing BankSync connection says
  "Renew it in the BankSync app". The app never starts a bank link itself.

### 5.4 Deep links

`spending://<route>` with routes `home[?month]`, `transactions/<id>`, `budgets[?month]`,
`inbox`, `wealth`, `subscriptions`, `connections`. `DeepLink.parse(URL) -> Route?` in
`SpendingKit` is the only parser. An unknown or malformed link opens Home. Opening a link
while locked waits for Face ID first. The server builds links only from the same route list,
and a test on each side checks its list against `ios/deeplinks.json`.

### 5.5 Widget

- Small: month-to-date spend and budget %. Medium: plus the top three categories. From
  `GET /widget`, nothing else.
- The timeline provider calls `/widget` through the shared `RefreshCoordinator` and returns one
  entry with a reload policy of 30 minutes. Nothing is written to the App Group container: the
  only state outside the app's own container is the system's timeline entry, which holds three
  aggregates and category names, not transactions (spec: "No transaction data is cached
  outside the app's protected container").
- Signed out or refresh failed: a placeholder that says to open the app. A network error
  keeps showing the last entry with its "as of" time.
- Tapping opens `spending://home`.

### 5.6 Share extension

- Activation rule: file types `public.comma-separated-values-text`, `com.adobe.pdf`, and the
  MT940 extensions (`.sta`, `.mt940`, `.940`) through `public.plain-text` with an extension
  check in `SpendingKit` (`ImportFile.accepts(filename)`). One file at a time.
- Reads the file, refuses over 5 MB locally (the extension's memory limit is about 120 MB, so
  that's not a constraint), uploads to `/imports` through the shared coordinator, and shows
  the result: rows read, new rows, duplicates skipped, already imported, or the server's
  `detail` sentence.
- On `unknown_account` it shows a picker of file-import connections (`GET /connections`,
  `connector_type` a file type) plus "New institution…" with a name field, then uploads again
  with `connection` or `new_institution`.
- The file goes straight to the server. The extension keeps no copy.

### 5.7 Push

- Asks for notification permission after the first successful sign-in, registers for remote
  notifications, and sends the token to `POST /devices` with `environment` (`sandbox` in Debug
  builds, `production` otherwise) on every launch, so a changed token is picked up.
- A tapped alert opens its `link` through `DeepLink`. A background `widget_refresh` push calls
  `WidgetCenter.shared.reloadAllTimelines()` and finishes.

## 6. Error handling and edge cases

| Case | Behaviour |
| --- | --- |
| Access token expires mid-session | 401 → one coordinated refresh → one retry |
| App and widget refresh at the same moment | The file lock serialises them; the second sees the new pair and doesn't refresh |
| Refresh token reused or revoked | Sign out everywhere (the shared keychain is cleared) |
| Server 5xx or offline | Screen shows "couldn't load", with retry; last loaded state stays visible |
| A total has unconverted rows | Shown with a note, never as complete |
| Statement already imported | 200 with `already_imported`; extension says so |
| Statement whose accounts are unknown | `unknown_account` → picker → upload again |
| APNs key missing | Sending off, rows stay pending, one WARNING per run |
| Bad APNs key or topic (403) | ERROR log, rows go back to pending without an attempt, batch stops |
| Token from a deleted app (410) | Device deactivated; re-registering on next launch revives it |
| 80% and 100% cross in one run | Only the 100% push goes |
| Backlog from before sending existed | Marked `skipped` by migration; anything else older than 48 h skipped |
| Crash between send and save | Row ends `failed` (`unknown`), never resent |
| A deep link to a deleted transaction | Detail shows "not found" and a way back |

## 7. Test strategy

- **Backend (pytest, no network).** APNs adapter against `httpx.MockTransport` for every
  status and reason; the token bucket and claims as pure tests; delivery's state machine with
  adversarial cases (both thresholds, stale rows, crashed `sending`, 403 mid-batch, a device
  dying mid-batch, two runs claiming at once with `SKIP LOCKED`); `render` for every type, and
  a test that no rendered text contains a transaction's merchant or description; the imports
  view for every refusal code, 413, auth and re-upload; the schema rule (JSON-only writes) and
  the exponent on every Money.
- **Swift (Linux, `make ios-check`).** Stores against a fake `ClientTransport` with recorded
  JSON shaped by `openapi.yaml`; `RefreshCoordinator` with two concurrent callers in separate
  processes (`fork` of a tiny test helper) sharing a lock file; `MoneyFormatter` for exponents
  0, 2, 3 and 4 and negatives; `DeepLink` round trip against `deeplinks.json`; `LockPolicy`;
  `ImportFile.accepts`.
- **App compile and UI.** Xcode compiles views on the chosen build path. UI is checked by
  Eddie on TestFlight against the checklist in the human verification issue. No UI test
  suite in M5: there is no simulator in agent runs to keep it honest.
- **Acceptance on staging** (`tests/acceptance/`): section 8.

## 8. Acceptance criteria

Checked on staging by `tests/acceptance/`, unless marked **TestFlight** (Eddie, on the
human verification issue, because nothing on staging can run the app).

**Schema and imports**
- [ ] The deployed schema has no non-JSON request body except `import_statement`'s required
  multipart body.
- [ ] Every Money in `/summary`, `/transactions` and `/widget` carries `exponent`, equal to
  ISO 4217's minor unit for its currency.
- [ ] `POST /imports` with a synthetic statement from `tests/acceptance/statements.py`
  answers 201 with counts; the same bytes again answer 200 `already_imported`; a garbage
  file answers 400 `unknown_format`; no token answers 401; a 6 MB body answers 413.
- [ ] `/imports` is gone from `openapi.planned.yaml` and present in the deployed schema.

**Pushes**
- [ ] With the staging APNs key, a background push to a well-formed fake token on the
  production host gets `400 BadDeviceToken`, which proves key, team and topic are accepted
  (a `403` fails the test). *Needs #8.*
- [ ] A delivery run scoped to a synthetic notification and a registered fake device ends
  with the device deactivated and the row `skipped` (`no_device`) or `failed`, never `sent`,
  and no token, title or body in the logs. Other devices (Eddie's real one included) get
  nothing, and other pending rows stay pending.
- [ ] A synthetic 80% and 100% pair for one category and month, delivered in a run scoped to
  that pair and a fake device: one push attempted, the 80% row `skipped` (`superseded`).
- [ ] Rows created before the migration are `skipped` (`before_sending`).
- [ ] A weekly digest queued with `send_after` in the future isn't claimed; once past, it is.
- [ ] The `daily` scheduler job runs at 09:00 and the `sync` job's schedule includes 18:00.
  The acceptance job's identity can't read Cloud Scheduler and shouldn't gain that, so the
  verify agent checks it with `gcloud scheduler jobs describe` on staging, and a unit test
  ties `scheduler.tf` to the settings.
- [ ] Every link a rendered push carries parses with the shared route list, and the
  transaction it names exists on staging.

**Client contract**
- [ ] The deployed schema has the same paths, operations and components as the `openapi.yaml`
  whose SHA-256 is in `ios/SpendingKit/Sources/SpendingAPI/openapi.sha256`, so the committed
  Swift client matches what staging serves.

**App (TestFlight)**
- [ ] Sign in with Apple works with Eddie's Apple ID, and a different Apple ID is refused with
  its `sub` shown.
- [ ] Face ID on launch and after 5 minutes away; the switcher shows the cover.
- [ ] Each tab shows the same totals as the API for the same month, and each edit lands
  (checked in the admin).
- [ ] The widget shows month-to-date spend and budget %, and updates within 30 minutes of a
  sync.
- [ ] Sharing a UBS MT940 (or any supported file) from Files imports it and shows the counts.
- [ ] A budget push arrives and opens Budgets for the right month.
- [ ] Leaving the app signed in for over 15 minutes, then using the widget and the app
  together, doesn't sign Eddie out.

## 9. Risks

| Risk | Mitigation |
| --- | --- |
| SwiftUI written without a compiler fails to build | Logic in `SpendingKit` (compiled and tested on Linux); views thin; the Xcode Cloud build check on PRs touching `ios/` before merge |
| Apple scopes the provider-token limit per key across environments | 40-minute buckets keep both environments well inside "once per 20 minutes"; a 429 is logged by reason and the row retried |
| Background pushes throttled, so the widget lags | 30-minute timeline; iOS 26 widget pushes are a follow-up |
| Xcode Cloud can't build the project, or its 25 free hours run out | Builds run only when `ios/` changes; option B (macOS runners) is the fallback, and only chunk 10 changes |
| XcodeGen or the generator changes output between versions | Both pinned; regenerate-and-diff in `make ios-check` |
| Staging TestFlight app holds the one real BankSync account's data | The same data staging already holds (decisions, #1); phone storage stays inside the app container |
| A push text leaks more than intended | `render` is the only place text is built; a test checks merchants and descriptions never appear; wording approved by Eddie on #54 |

## 10. Rulings

1. **Build path C: a Linux-tested Swift package plus Xcode Cloud** - Eddie chose it on #54;
   it costs nothing beyond the membership and needs no workflow YAML - if Xcode Cloud falls
   short, only chunk 10 changes to option B.
2. **Logic lives in a Linux-tested Swift package; views stay thin** - it's the only part agents
   can compile and test - costs a store layer per screen, which is also what makes views simple.
3. **The Swift client is generated by the CLI and committed, with a drift check** - avoids
   Xcode Cloud's trust-every-plugin workaround and makes client changes reviewable - costs a
   `make ios-generate` step when the schema changes.
4. **The Xcode project is generated by XcodeGen and committed** - a hand-edited pbxproj can't be
   reviewed or merged sanely, and XcodeGen runs on Linux (spiked) - if XcodeGen stalls,
   Xcode 16's folder-synchronised groups need almost no project edits anyway.
5. **Writes are JSON-only in the schema; only `/imports` takes multipart** - the generator skips
   optional multipart bodies with warnings - nothing else used form bodies.
6. **Money on the wire carries `exponent`** - no ISO list exists in Swift, CLDR disagrees for a
   few currencies, and the server already owns the list - an additive field.
7. **Two apps, one per environment, with their own bundle ids** - staging can't reach prod data,
   and both fit on one phone - one more Apple setup step in #8.
8. **The APNs host follows the device's `environment`** - TestFlight builds get production
   tokens even against staging - one field on `Device`.
9. **Provider token `iat` in 40-minute buckets, stored nowhere** - every short-lived job shares a
   token without a table - if Apple counts signatures rather than `iat`, a 429 shows it and a
   cached token row is the fix.
10. **Existing queued rows are skipped by migration, and rows over 48 h old are skipped at send** -
    nobody wants a month of old alerts at once - an alert that was due goes unsent.
11. **At most once: a crashed `sending` row is never resent** - the spec says at most once per
    key - a rare alert lost on a crash.
12. **Delivery runs last in every `sync` and `daily` run, even after a failed stage** - the
    failure push must go out with the failure - none.
13. **`daily` moves to 09:00 and the weekly digest rides the 18:00 sync** - lands both spec times
    without a paid Scheduler job - a test ties the settings to `scheduler.tf`.
14. **Push text has category and institution names and amounts, never merchants or
    descriptions** - useful on the lock screen, and the text goes through Apple - Eddie
    approved it on #54; generic text is a one-function change.
15. **Widget refresh is a background push that wakes the app, not an iOS 26 widget push** - the
    spec targets iOS 17 - follow-up if Eddie's phone is on 26 and pushes lag.
16. **The widget fetches `/widget` itself and stores nothing in the App Group** - keeps the spec's
    "no data outside the container" literally - one API call per widget reload.
17. **Cross-process refresh lock with a file in the App Group** - the server revokes a family on
    reuse, and loosening that would weaken auth - a lock file.
18. **Keychain items are `AfterFirstUnlockThisDeviceOnly`** - the widget must refresh on a locked
    phone; still this-device-only as the spec says - a stolen, unlocked-once phone can read
    them, as with any app that refreshes in the background.
19. **The allowlist `sub` comes from the app's own refusal screen** - no server change, and the
    token holder learns only their own id - none.
20. **No UI test suite, TestFlight checklist instead** - agents have no simulator, so UI tests
    would only run on the Mac side and nobody would watch them - follow-up once the build path
    exists.
21. **`make ios-check` runs inside `make check` only when `ios/` or `openapi.yaml` changes,
    and always when that can't be told** - keeps local and agent runs fast on Python-only work.
    CI's `python` job checks out one commit with no `origin/staging`, and a push to `staging`
    has nothing to diff against, so there the check fails safe and always runs. Agents can't
    change `ci.yml`, so the script, not the workflow, carries this - the cost is a few minutes
    of Swift build on every CI run, and a skipped check says so in the output.
22. **No quiet hours** - not in the spec - follow-up.
23. **Bundle ids `io.eduardanghel.spending` and `.staging`** - reverse DNS of the domain already in
    `admin_members` - changing them later means a new app record in App Store Connect.

## 11. Follow-ups this milestone leaves

- iOS 26 WidgetKit push updates for the widget.
- Quiet hours for non-urgent pushes.
- UI tests on the Mac build path.
- An App Store Connect API key on staging so the verify agent can check TestFlight builds.
