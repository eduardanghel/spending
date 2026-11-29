# M2 research notes: BankSync, FX and the core ledger

Gathered on 2026-11-28 for the M2 plan (#51). The milestone is still titled "Enable
Banking + ledger" on GitHub, but Eddie moved the 10 UK/EU banks to BankSync on #1, so
everything below is about BankSync. Each note says where it came from. Where a source
was silent, the note says so, because several design choices in
`docs/specs/m2-enable-banking-ledger.md` exist only to cope with that silence.

## 1. BankSync API

Source: the OpenAPI 3.1 document at <https://banksync.io/docs/api/reference/openapi.json>
(downloaded and read field by field), the reference page
<https://banksync.io/docs/api/reference>, <https://banksync.io/docs/api/rest-api> and
<https://banksync.io/docs/api/resources>.

**Base URL and auth.** `https://api.banksync.io`, header `X-API-Key`. A key is bound to one
workspace. `GET /v1/whoami` returns `workspaceId`, `authMethod`, `scopes` (a list of
`resource:action` strings) and `planTier`. It answers on every plan, so it's a cheap way to
check a key, and the acceptance tests use it to prove the staging key holds `banks:read` and
no scope BankSync hasn't documented. The scope list is at
<https://banksync.io/docs/api/api-keys>: 34 `resource:action` scopes, none of which can move
money. `banks:write` links, changes and unlinks bank connections (a key can't permanently
delete one), and the other write scopes manage feeds, tables, dashboards, portals,
automations and the workspace.

**Endpoints we need** (all `GET`, all read-only):

| Path | Returns |
| --- | --- |
| `/v1/banks` | `data[]`: `id`, `name`, `source` (`plaid`, `snaptrade`, `saltedge`, `fiskil`, `quiltt`), `type`, `institutionId`, `connectionStatus {connected, status, errorCode, errorMessage, lastCheckedAt, source}`, `createdAt`, `updatedAt` |
| `/v1/banks/{bid}/accounts` | `data[]`: `id`, `bankId`, `accountNumber`, `accountName`, `accountType`, `balance`, `availableBalance`, `currency` |
| `/v1/banks/{bid}/accounts/{aid}/transactions?from&to&cursor` | `data[]` of transactions, `meta {count, cursor, hasMore, from, to, partial}`, plus `modified[]`, `removed[]` (ids) and `links.next` |
| `/v1/banks/{bid}/accounts/{aid}/balances` | `data`: `amount`, `availableBalance`, `pendingBalance`, `creditLimit`, `currency`, `date`, `retrievedAt`, `balanceAsOf` |

Endpoints we must never call: `POST /v1/banks/connections/start`, `.../complete`,
`.../{bid}/reauth`, `DELETE /v1/banks/{bid}`, and anything under feeds, tables,
automations or api-keys (they write). This matches the Ruling on #1 in `docs/decisions.md`.

**Transaction fields.** Required: `id`, `date`, `description`, `amount`, `creditAmount`,
`debitAmount`, `currency`, `category`, `type`, `pending`, `accountId`, `bankId`. Optional:
`authorizedDate`, `merchantName`, `originalDescription`, `cardLast4`, `cardholder`,
`providerCategory`, `reference`, `pendingTransactionId`. Schemas allow extra nullable
properties.

**What the docs don't say**, and why it matters:

- **Sign of `amount`.** The resources page says only "Signed amount". Plaid, one of
  BankSync's upstreams, uses *positive = money out* ([Plaid transaction
  states](https://plaid.com/docs/transactions/transactions-data/)), and SaltEdge uses
  negative = money out. So we can't trust the sign of `amount` on its own. `debitAmount`
  and `creditAmount` are both required on every row, so the design takes direction from
  them and checks that `abs(amount)` agrees (spec section 4.3).
- **No value date, MCC, merchant country, original foreign amount or card FX rate.** None
  of these fields exist in the schema. So `value_on` and `mcc` stay empty for BankSync,
  the FX "card rate" override has nothing to read, and country has to come from the
  descriptor or the institution (spec section 4.4).
- **No consent expiry date.** Banks carry only `connectionStatus`. A 409 response with
  `code: reauth_required`, `recovery.action: reconnect` and a `reconnectUrl` is how we
  learn that consent has lapsed.
- **History depth.** Not stated. The resources page mentions a `historyReadiness` state of
  `syncing` where "older months fill in automatically once loading finishes", and 425
  means "Provider data is not ready". UK Open Banking and PSD2 banks vary: many return
  only 90 days unless the customer has just authenticated. So backfill has to be
  re-runnable and has to report how far back each account actually reaches.
- **Card balance sign.** Not stated. Plaid reports a card's owed balance as positive.

**Pagination.** Date-range reads page with `cursor`; the docs say to keep `from` and `to`
on every page. A 409 with `recovery.action: restart_pagination` means start the window
again. `modified` and `removed` are for BankSync's incremental-sync mode, which we don't
use (we always read by date range so a re-run is deterministic).

**Errors.** Body `{success: false, error, code, recovery, referenceId, details,
reconnectUrl}`. Transactions can return 400 (bad cursor), 401, 403, 404, 409 (reconnect or
restart pagination), 423 (provider restricted the connection), 425 (data not ready), 429,
500, 502, 503. Balances can return 501 (the provider doesn't report balances). Accounts
returns 409 `reauth_required` rather than an empty list when a bank needs reconnecting.

**Rate limits** (<https://banksync.io/docs/api/rest-api#rate-limits>). Per workspace, a
rolling 60 seconds: Standard 10, Professional 20, Business 30 requests a minute. Every
`/v1` request counts, including failures. All keys in a workspace share one budget. A 429
carries `Retry-After` (seconds), `X-RateLimit-Limit` and `X-RateLimit-Policy`, with no
"remaining" header. The docs' advice is to space requests `60 / limit` seconds apart plus
a margin, and after a 429 to wait, retry the same request and carry on, not restart the
pass. Free and Starter answer only `whoami`.

**Caching.** Account, transaction and balance reads may be served from a cache up to 6
hours old. `X-BankSync-Cache` is `hit`, `miss` or `bypass`, and `Age` is seconds. The
docs give no way to force a miss. Balances also carry `balanceAsOf` (when the upstream
refreshed it; null means unknown) and `retrievedAt`.

**Request budget for one sync**, with 10 banks and about 15 accounts: 1 (`/banks`) + 10
(accounts) + 15 (transactions, usually one page each for a 14-day window) + 15
(balances) = about 41 requests. At 20 a minute that's just over 2 minutes, well inside
the `sync` job's 30-minute timeout. A 12-month backfill adds roughly 4 windows × 15
accounts × a few pages, so about 10 minutes the first time.

## 2. Pending transactions in comparable tools

- **Plaid** doesn't update a pending row in place. It creates a new posted transaction
  whose `pending_transaction_id` points at the pending one, and removes the pending one.
  Sometimes it fails to link them, and the posted row arrives with no
  `pending_transaction_id` while the pending row just disappears
  ([Plaid docs](https://plaid.com/docs/transactions/transactions-data/)). BankSync's
  `pendingTransactionId` field has the same name and shape.
- **Actual Budget** skips unbooked transactions unless the "import pending" option is on,
  and fuzzy-matches posted rows to existing ones within about 5 days when no imported id
  exists ([how reconciliation works](https://medium.com/actualbudget/how-transaction-reconciliation-works-8dc5749bbd21),
  [code overview](https://deepwiki.com/actualbudget/actual/6.3-bank-synchronization-and-import)).
  Its users report pending duplicates that never clear because pending ids change on
  posting ([feature request](https://lunchflow.featurebase.app/p/option-to-update-pending-status-of-duplicates-in-actualbudget),
  [actual#2562](https://www.github.com/actualbudget/actual/issues/2562), where the fuzzy
  match wrongly merged two real rows).
- **YNAB** lists duplicate imports as a known support problem
  ([YNAB support](https://support.ynab.com/en_us/my-transactions-are-importing-more-than-once-ByyZUaPge.md)).

Lesson for M2: rely on provider ids, never fuzzy-merge two booked rows, replace a pending
row when its posted row names it, and delete pending rows that vanish from a later read
of the same window. A pending row is never allowed to linger next to its posted twin.

## 3. Transfers between own accounts

- **Firefly III** has no automatic transfer detection. It decides a transaction is a
  transfer only when both sides map to the user's own asset accounts during import, and
  lists "transfers imported twice" as a known problem
  ([Firefly III: importing transfers](https://docs.firefly-iii.org/how-to/data-importer/import/transfers/),
  [duplicates](https://docs.firefly-iii.org/how-to/data-importer/import/duplicates/)).
- **Finary** detects internal transfers automatically and excludes them from analysis, with
  manual correction ([Finary help](https://help.finary.com/en/articles/11572132-internal-transfers-automatic-detection-and-exclusion-from-analysis)).
- **Goodbudget** tells users that a card payment shows up twice, once on each account, and
  that they must mark it as a transfer by hand
  ([Goodbudget help](https://goodbudget.com/help/automatic-bank-sync/i-have-two-imported-transactions-what-should-i-do/)).

Lesson for M2: the spec's rule (opposite sign, other own account, within 5 days, within
2% after FX) is the common approach. The failure that hurts is a confident wrong pair, so
the matcher pairs only when the choice is unambiguous on both sides, and anything with a
rival goes to the review inbox.

## 4. FX: Frankfurter and the ECB

Source: <https://frankfurter.dev/> and live calls made on 2026-11-28.

- Base URL `https://api.frankfurter.dev`. No key and no quota, but rate-limited against
  abuse. `/v1` is ECB-only and deprecated, "available indefinitely". `/v2` blends 112
  sources unless you pass `providers=ecb`.
- `GET /v2/rates?from=2026-11-06&to=2026-11-10&base=EUR&quotes=GBP&providers=ecb` returned
  `[{"date":"2026-11-06","base":"EUR","quote":"GBP","rate":0.83415},
  {"date":"2026-11-09",...},{"date":"2026-11-10",...}]`. The weekend (7 and 8 November)
  is simply absent.
- `GET /v1/2026-11-21?base=GBP` (a Saturday) returned `"date":"2026-11-20"`, the previous
  business day.
- With `base=EUR` the rates carry the ECB's published precision (`0.83415`, `5.3405`).
  With `base=GBP` Frankfurter returns a derived cross rate already rounded to 4 or 5
  significant digits (`"EUR":1.1942`). So we fetch EUR-based rates and derive
  `rate_to_gbp` ourselves in `Decimal`: for EUR it is `EURGBP`, and for another currency X
  it is `EURGBP / EURX`.
- Rates arrive as JSON numbers, so they are parsed with `parse_float=Decimal`, like
  BankSync's amounts.
- The ECB publishes once a business day at around 16:00 CET. A transaction booked today
  has no rate until then.

## 5. Library versions

- `httpx` 0.29.0 was released on 2026-11-26 (PyPI). 0.28.1 is the previous stable.
  `httpx.MockTransport` covers unit tests, so no `respx`. Architecture section 12 already
  names `httpx` for provider APIs.
- No other new runtime dependency is needed. `zoneinfo` (stdlib) covers `Europe/London`.

## 6. What BankSync documents for `category`, `type` and `providerCategory` (M2-5)

Gathered on 2026-11-29 for the flow-kind hints (#19, correction #101). The classifier may
take a hint only from a value BankSync documents, so this note records exactly what the
documentation says, and where it is silent.

Sources, all read on 2026-11-29:
- the OpenAPI 3.1 document, <https://banksync.io/docs/api/reference/openapi.json>, the
  item schema of `GET /v1/banks/{bid}/accounts/{aid}/transactions` (`data[]` and
  `modified[]`);
- the full documentation text, <https://banksync.io/docs/llms-full.txt>, which bundles
  every docs page, including the webhooks page's "Per-data-type payloads" table for
  `transactions.delta` and the feeds pages' "Available Transaction Fields" lists;
- <https://banksync.io/docs/api/resources>, <https://banksync.io/docs/api/rest-api> and
  <https://banksync.io/docs/api/reference>.

**The OpenAPI schema** gives all three fields as a bare `{"type": "string"}`, with no
`enum`, no description and no examples. `category` and `type` are required, and
`providerCategory` is optional. No enum anywhere in the document lists transfer, fee,
interest, refund or payment values.

**`type`** is the only one of the three with documented values. The webhooks page's
`transactions.delta` table says "`type` | string? | debit / credit / transfer / fee." The
feeds page lists "**Type** — Debit, credit, transfer". The webhook rows are the same
camelCase transaction rows the REST API returns (the same field names and notes), so we
read the REST `type` with the same meaning. `debit` and `credit` only give the direction,
which we already take from `debitAmount` and `creditAmount`, so they give no hint.
`transfer` and `fee` do.

**`category`** is documented only as "Categorization" (resources page) and "Auto-categorized
type" or "Transaction category" (feeds pages), with no list of values. The docs show it
holding user-facing labels that enrichments can set (examples: "Transportation",
"Dining", "Fees", "Transfer"), so its values belong to whoever configured the workspace,
not to BankSync. It gives no hint.

**`providerCategory`** is documented only as "The provider's own category, before
enrichment", and the webhooks page adds that "Field availability varies by provider
(Plaid / Fiskil / SaltEdge / SnapTrade)". Its values are the upstream aggregator's own
taxonomy, which BankSync doesn't list. It gives no hint.

**What this means for M2-5.** The BankSync connector maps `type` case-folded:
`transfer` gives the `transfer` hint and `fee` gives the `fee` hint. Every other value,
including `debit`, `credit` and anything undocumented (the test fixtures use `card`),
gives no hint, and so does every `category` and `providerCategory` value. BankSync
documents nothing that means interest, repayment or refund, so its rows never carry those
hints: interest paid or charged counts by its sign, and an unpaired credit on a card or
loan is a `debt_repayment` sent to review (spec §4.7, correction #101). If BankSync
documents more values later, only the mapping in `connections/domain/banksync.py` changes.
