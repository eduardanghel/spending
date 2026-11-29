# Research: can BankSync push data to us? (#162)

Gathered on 2026-11-29 for Eddie's issue #162 ("Data fetching"). He asked whether data from
BankSync only arrives when we poll, whether BankSync can push it (webhooks, say), and how
both would sit with rate limits and the time of the last pull.

Sources, all read on 2026-11-29:
- the full documentation bundle, <https://banksync.io/docs/llms-full.txt>, in particular
  the webhooks developer reference (<https://banksync.io/docs/api/webhooks-reference>), the
  webhook destinations guide (<https://banksync.io/docs/integrations/webhooks>), scheduled
  feeds (<https://banksync.io/docs/bank-feeds/scheduling-feeds>), sync jobs
  (<https://banksync.io/docs/bank-feeds/managing-sync-jobs>), the REST API page
  (<https://banksync.io/docs/api/rest-api>), the resources page
  (<https://banksync.io/docs/api/resources>), the UK banks page
  (<https://banksync.io/docs/connecting-banks/uk-banks>) and the plans page
  (<https://banksync.io/docs/account-billing/managing-your-plan>);
- the OpenAPI document, <https://banksync.io/docs/api/reference/openapi.json>;
- the API key scope list, <https://banksync.io/docs/api/api-keys>.

## 1. Today we only poll, and polling never asks the bank for anything new

Yes, today every byte from BankSync arrives because the `sync` job asks for it: every 6
hours from Cloud Scheduler, and (once #143 lands) when the app calls `POST /sync`. The
connector sends GETs to five paths and nothing else.

The REST docs say something we hadn't recorded before: **"A read never asks the bank for
new data, however often you repeat it."** A read returns what BankSync's upstream
provider already fetched. New data reaches BankSync in two ways only:

- **On the provider's own schedule.** For UK and European banks that is "usually about
  once a day".
- **When a BankSync feed runs.** "A feed sync asks the provider to fetch from the bank
  before it reads, where the provider supports it." Starting a feed run is
  `POST /v1/feeds/{fid}/sync`, or **Sync now** in BankSync's app, or the feed's schedule.

A fetch that a feed run asks for has limits. For UK and European banks BankSync asks "at
most once per connection every 6 hours", the provider (Salt Edge) "can decline it", and
the run waits up to five minutes for it, after which the data "shows in API reads and
later syncs once it lands".

So our 6-hourly poll today sees each bank about once a day, whenever the provider decided
to refresh. Polling more often would not make the data any fresher.

## 2. BankSync can push: feeds with a webhook destination

A **feed** is BankSync's own sync job: it reads chosen accounts and one data type
(transactions, balances, holdings, trades, orders or loans) and writes them to a
destination. One destination is a **webhook**: BankSync POSTs signed JSON to an HTTPS URL
"every time a feed syncs". Points that matter for us:

- **Plan.** Webhook destinations need Standard or higher. Professional, which we pay for,
  allows unlimited feeds, 15 bank connections, and Hourly, Daily and Weekly schedules.
  There is no extra charge.
- **Set up in BankSync's app.** Integrations → Add Connection → Webhooks, enter the URL,
  copy the `whsec_` signing secret (shown once), then create a feed per data type that
  targets the endpoint and pick a schedule. Feeds can also be created over the API, but
  that needs `feeds:write`.
- **A feed's accounts are a snapshot.** A bank linked later is not added to an existing
  feed by itself; someone has to add its accounts.
- **Schedule.** Hourly runs at about the top of each hour. BankSync notes that banks
  "usually publish new transactions once or twice a day, so most hourly checks find nothing
  new", and the 6-hour fetch limit above still applies. So an hourly feed gets each
  connection fetched about every 6 hours, as often as BankSync allows.
- **Scheduled feed runs don't use our API budget.** "Feeds that sync on a schedule run
  inside BankSync and never use your API budget."
- **Pending rows.** By default feeds send posted rows only. With the feed's pending option
  set to "Sync all transactions", each pending row is sent once, and when it posts "it
  arrives again as a separate posted row; the pending row is not updated or removed" (Plaid
  posted rows name the pending row they replace in `pendingTransactionId`).
- **Deduplication.** BankSync keys each record on "the unique identifier issued by the bank
  provider" and skips records a feed already wrote, so a feed sends each row once (or again
  when it changes).

### The wire format (webhooks developer reference)

- **Envelope:** `id` (the delivery id, "stable across retries and replays", also the
  `webhook-id` header), `type`, `apiVersion` (`2026-06-01` today; new fields may be added
  without a bump, a breaking change bumps it), `createdAt`, `workspaceId`,
  `feed {id, name, dataType}`, `job {id, trigger}` (`scheduled`, `manual`, `api`, `test`,
  `redelivery`), `batch {sequence}` (1-based, per job and feed) and `data[]`.
- **Event types we'd use:** `transactions.delta` ("new or updated transactions since the
  last run. Upsert by `data[].id`"), `balances.snapshot` (the current balance per account,
  replace by `accountId`), `sync.completed` (end of a job: `status`, `rowsDelivered`,
  `batchesDelivered`; "the signal that a snapshot is complete") and `sync.failed` (the same
  with an `errorCategory`). Also `endpoint.test` (marked `"test": true`). Holdings, trades,
  orders and loans have snapshot events we don't need today.
- **Rows** are camelCase, money is JSON numbers ("parse with a decimal type"), and currency
  is ISO 4217. A `transactions.delta` row has the same fields as a REST transaction row
  (`id`, `date`, `authorizedDate`, `description`, `merchantName`, `amount`, `creditAmount`,
  `debitAmount`, `currency`, `category`, `providerCategory`, `type`, `reference`,
  `pending`, `pendingTransactionId`, `accountId`, `bankId`, ...), and documents the sign
  of `amount` as "positive = money in". A `balances.snapshot` row has `date` (the snapshot
  time, "not a bank timestamp"), `amount`, `availableBalance`, `pendingBalance`,
  `creditLimit`, `currency`, `accountId` and `bankId`. It has no `balanceAsOf`.
- **Signing:** Standard Webhooks (<https://www.standardwebhooks.com>). Headers
  `webhook-id`, `webhook-timestamp` (Unix seconds) and `webhook-signature`
  (`v1,<base64 HMAC-SHA256>` over `{webhook-id}.{webhook-timestamp}.{raw body}`, keyed by
  the base64-decoded part of the `whsec_` secret). During a rotation the header carries two
  space-separated signatures, and either may verify. A rotated secret keeps verifying for 24
  hours. "Reject any request whose webhook-timestamp is more than 5 minutes from now."
  "Don't require auth on the receiving route; verify the signature instead."
- **Delivery** is at least once. `2xx` is success. `408`, `425`, `429` and `5xx`, network
  errors and a 30-second timeout are retried with exponential backoff (`429` honours
  `Retry-After`, capped at 10 minutes). `410` disables the endpoint. Any other `4xx` or a
  `3xx` is a permanent rejection, not retried, and redirects aren't followed. "An endpoint
  that fails persistently is auto-disabled" (the screenshot shows 20 consecutive failures),
  and someone has to re-enable it in BankSync's app.
- **Re-sending:** there is no replay of feed data, only "run the feed again". The URL must
  be public HTTPS; private and metadata addresses are refused.

## 3. A manual "fetch the latest now"

Two different things could be meant:

1. **Re-read what BankSync holds.** That's our existing `POST /sync`, which reads the REST
   API. It picks up anything a feed run or the provider fetched since our last read.
2. **Make BankSync fetch from the bank now.** That is `POST /v1/feeds/{fid}/sync`, which
   needs the `jobs:write` scope ("Trigger manual syncs and cancel running jobs"). It can't
   beat the 6-hour per-connection limit: inside 6 hours of the last accepted fetch it reuses
   the data already held.

With an hourly feed, BankSync already asks for a fetch every hour, so every connection is
fetched as soon as the 6-hour limit lets it. A manual trigger from us would add nothing
except in the first minutes after a limit window opens. It would also be the connector's
first non-GET request, and `CLAUDE.md` says we never request write scopes. So the design
doesn't call it (Ruling 3 in `docs/specs/banksync-push.md`).

## 4. Rate limits, in one place

| Path | Limit | Counts against our API budget? |
| --- | --- | --- |
| Our REST reads (the poll) | 20 requests a minute per workspace on Professional, rolling 60 s, failures included | Yes. A full pass is about 41 requests, about 2 minutes |
| Scheduled feed runs (the push) | Hourly at most on Professional | No |
| Upstream fetches from the bank | At most once every 6 hours per UK/EU connection, and Salt Edge may decline | Neither: it's BankSync's limit on the bank |
| Webhook deliveries to us | Not stated. Our 2xx ends a delivery, and our 429 makes BankSync wait up to 10 minutes | No |

## 5. What the docs don't say

- **Whether a webhook row's `id` is the REST row's `id`.** Both are documented as the
  provider's stable id, and BankSync dedupes feeds on "the unique identifier issued by the
  bank provider", which is what REST returns as `id`. Nothing states that the two are equal
  in so many words. If they weren't, every pushed row would sit next to its pulled twin and
  double the spend. The design checks this on staging before anything is enabled, and keeps
  a standing guard (spec §4.5).
- **How large a batch can be.** Not stated.
- **Whether `sync.completed` arrives after every batch has been acknowledged.** It is
  described as the terminal event of a job, but retries of an earlier batch can still arrive
  after it.
- **Which accounts a delivery covers when the feed has none of a bank's accounts.**
  Nothing is sent for them; a missing account looks like a quiet one.
