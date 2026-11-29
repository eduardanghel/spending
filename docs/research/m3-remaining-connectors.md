# M3 research: remaining connectors

Research for the M3 plan (#52), 2026-11-29. Cited from the milestone design as R§n.

The sample statements Eddie put in `gs://setup-documents` (#6) were read by this run to
learn their layout only. Nothing from them is copied here or into fixtures: no names,
IBANs, card numbers, merchants or amounts. Fixtures are written from scratch.

## 1. What Eddie has already decided

- **Trading 212 comes through BankSync.** On #5 Eddie closed the Trading 212 key task:
  "no need for this any longer, banksync covers trading212, as mentioned in #1". The
  card-spend CSV sample was dropped with it.
- **Schwab comes through BankSync.** On #4: "no need for this any longer, banksync covers
  the US accounts". No Schwab developer app, no OAuth callback, no 7-day token.
- **Amex US and HSBC US come through BankSync** (#2, #3). M2 already moved their
  institutions (migration `0005_banksync_institutions`), and discovery creates any bank
  linked in BankSync's app. Nothing to build for them.
- **UBS is MT940 (current account) and CSV (card)** (#6, final answer 2026-11-28 17:53).
  Not camt.053 or camt.054.
- **Swisscard is CSV, Alpian is PDF only, Robinhood is a PDF statement** (#2, #6).
- Two branches that rewrote `docs/spec.md` for #4 and #5 were never opened as PRs, so the
  spec still lists the Trading 212 API and the Schwab Trader API. M3 amends it.

## 2. BankSync for brokers

BankSync's OpenAPI document (<https://banksync.io/docs/api/reference/openapi.json>,
fetched 2026-11-29):

- `GET /v1/banks/{bid}/accounts/{aid}/balances` returns `amount`, `availableBalance`,
  `pendingBalance`, `creditLimit`, `currency`, `accountType`, `balanceAsOf`,
  `retrievedAt`. Its description says aggregators refresh "often daily, and for
  brokerage accounts only once the institution posts an update". It doesn't say whether
  a brokerage account's `amount` is cash or total value.
- `GET /v1/banks/{bid}/accounts/{aid}/holdings` exists: per position `securityName`,
  `ticker`, `quantity`, `currentValue`, `currentPrice`, `costBasis`, `currency`,
  `isCashEquivalent`. There is no portfolio total. `/trades` and `/orders` also exist
  (read-only lists).
- BankSync's brokerage page (<https://banksync.io/product/brokerages>) names Charles
  Schwab and Robinhood (US). Trading 212 isn't on BankSync's own pages; a third-party
  directory lists it (<https://openbankingtracker.com/banksync/trading212>). Eddie says
  it works, and he has the BankSync app in front of him.
- The account types BankSync sends for brokers aren't documented. Our parser maps
  `investment` and `brokerage` to `broker`. Anything else is created inactive with a
  warning naming the raw type, and Eddie sets it in the admin (M2 behaviour).

**Conclusion.** Net worth needs one value per broker account. In Plaid, which BankSync
can sit on, an investment account's `current` balance is the total value of holdings plus
cash (<https://plaid.com/docs/api/accounts/#account-balances>). We take BankSync's
`amount` as the account's value and have Eddie check it against the broker apps once on
prod (human task). Holdings are not fetched in M3: nothing reads them, and adding a
sixth path widens the connector for a guess. If the check shows `amount` is cash only, a
follow-up adds `/holdings` and sums `currentValue`.

Plan size: BankSync Professional allows 15 connections. Ten UK/EU banks, Amex US, HSBC US,
Trading 212 and Schwab are 14. Robinhood US is on BankSync too, but Eddie's account is
with Robinhood UK and he gave a PDF statement, so it stays a file import.

## 3. The sample formats

### UBS current account: MT940 (`transactions.mt940`)

- SWIFT MT940, ASCII, CRLF. One statement: header blocks `{1:…}{2:…}{3:…}{4:`, then
  `:20:`, `:25:` (IBAN), `:28C:`, `:60F:` (opening balance), 358 `:61:` + `:86:` pairs,
  `:62F:` (closing balance), `-}{5:…}`.
- The export covers the whole account history (block 3's `{108:YYMMDD/YYMMDD}` spans
  several years). The opening balance is zero, and the first entry is a credit whose
  supplementary text is "Balance brought forward". So the export's start is a carried
  balance, not income.
- `:61:` lines have value date, entry date (MMDD), `C`/`D`, amount with a decimal comma,
  a SWIFT transaction type (`NTRF`, `NMSC`, `NCHG`, `NINT` seen), `NONREF` as customer
  reference and a bank reference after `//`. The bank references are unique across all
  358 entries. The supplementary details (subfield 9) sit on the next line.
- `:86:` starts with a bank code and `?` (for example `Z04?`, `K69?`), then free text.
  These codes are UBS's own, not the German `?20`–`?63` structure.
- **Opening balance plus the signed entries equals the closing balance exactly** in the
  sample. That gives every MT940 import a full check.
- The `mt-940` package (5.1.3, 2026-10-28, BSD-3, typed, no runtime dependencies,
  <https://pypi.org/project/mt-940/>) parsed the sample without changes: 358
  transactions, `Decimal` amounts, `bank_reference`, `id` (the type code), `entry_date`
  with a guessed year, and both balances.

### UBS card: CSV (`transactions.csv`)

- ISO-8859-1. First line `sep=;` (an Excel hint), then a header row and `;`-separated
  rows. Columns: `Account number; Card number; Account/Cardholder; Purchase date;
  Booking text; Sector; Amount; Original currency; Rate; Currency; Debit; Credit;
  Booked`.
- Dates are `dd.mm.yyyy`. `Debit` and `Credit` are magnitudes in the card currency
  (`Currency`, CHF in the sample). `Amount` and `Original currency` are the purchase in
  its own currency, with `Rate` between them. Every row has exactly one of `Debit` or
  `Credit`, and every row has a `Booked` date.
- `Sector` is a merchant-category description (no 4-digit MCC). `Booking text` is a
  fixed-width descriptor with the city and an alpha-3 country inside it.
- After the rows: a blank line, a `Total` line and a sums line. The sums differ from the
  rows' own sums by a few cents in the sample, so they can't serve as a check.

### Swisscard: CSV (`SC-Transactions_<timestamp>.csv`)

- UTF-8, `,`-separated, every field quoted. Columns: `Transaction date, Description,
  Merchant, Card number, Currency, Amount, Foreign Currency, Amount in foreign currency,
  Debit/Credit, Status, Merchant Category, Registered Category`.
- `Status` is `Posted` or `Pending`. **Pending rows have no `Currency` or `Amount`**, only
  the foreign amount, so they can't be booked in the card's currency.
- `Debit/Credit` gives the direction; `Amount` is mostly a magnitude, but two rows in the
  sample carry a minus sign. `Merchant` is a clean merchant name. `Registered Category`
  is a merchant-category description, not a code.
- No transaction id and no balances.

### Alpian: PDF statement

- A monthly "Account Statement" for one IBAN with sub-accounts in several currencies.
- Page 1 has an "Overview" table: per currency, start balance, total credits, total
  debits, end balance, plus the period (`from YYYY-MM-DD to YYYY-MM-DD`).
- Then one "Account Transactions - <CCY>" table per currency with activity: `Booking
  date, Value date, Type, Narrative, Debit, Credit, Balance`. Dates are ISO. `Type` wraps
  over two lines ("Outgoing Local" / "Payment"). Each row carries the running balance.
- `pdfplumber.extract_tables()` merges the wrapped cells into one, so the parser should
  work from words and their x positions (`extract_words`) rather than the table finder.
- Checks available: start + credits − debits = end per currency, and each row's running
  balance.

### Robinhood: PDF statement

- A monthly brokerage statement (9 pages). Page 1 has "Account Summary" with opening and
  closing "Portfolio Value" in USD, "Brokerage Cash Balance" and "Total Securities", and
  the period (`dd/mm/yyyy to dd/mm/yyyy`). The GBP cash balance is already counted inside
  the USD brokerage cash at the statement's FX rate.
- Later pages: Portfolio Summary (holdings), Account Activity, Executed Trades, FX
  Activity, Deposit Sweep. The sample's activity tables are empty, so their row layout is
  unknown.
- Check available: Total Securities + Brokerage Cash + Deposit Sweep = Portfolio Value.

## 4. Libraries

| Package | Version (date) | Use | Notes |
| --- | --- | --- | --- |
| `mt-940` | 5.1.3 (2026-10-28) | MT940 parsing | BSD-3, `py.typed`, no runtime dependencies |
| `pdfplumber` | 0.11.11 (2026-11-21) | PDF words with positions | MIT; pulls `pdfminer.six` 20260107, `pypdfium2` and `Pillow` (about 15 MB of wheels) |
| stdlib `csv` | — | both CSVs | `sep=` line handled by hand |

`defusedxml` (named in the old camt.053 draft) isn't needed: no XML format remains.
`pdfminer.six` alone would avoid `pypdfium2` and `Pillow`, but `pdfplumber`'s word
positions and cropping save writing a layout layer. Both PDF parsers run inline in the
admin service, so the import caps size (5 MB) and pages (20).

## 5. How comparable tools import files

- **Actual Budget** matches an imported row first by its `imported_id`, then by "the
  same amount, around the same date and a similar payee", looking back about 5 days
  (<https://actualbudget.org/docs/transactions/importing>,
  <https://medium.com/actualbudget/how-transaction-reconciliation-works-8dc5749bbd21>).
  The fuzzy step is known to merge real distinct rows
  (<https://github.com/actualbudget/actual/issues/2562>).
- **Firefly III's data importer** offers identifier-based detection (a unique column) or
  content-based detection (a hash of the row), and reports duplicates back rather than
  guessing (<https://docs.firefly-iii.org/references/data-importer/duplicate-detection/>).
- **YNAB** relies on the bank's id (FITID in OFX) and asks users to re-check when banks
  change ids (<https://support.ynab.com/en_us/my-transactions-are-importing-more-than-once-ByyZUaPge>).

**Conclusion.** Use the bank's id when the format has one (MT940's bank reference). Without
one, use a content hash plus an occurrence number within the file. `ledger.domain.dedupe`
already supports exactly that (`occurrence`), so two identical coffees on one day stay
two rows, and re-importing an overlapping export adds nothing. No fuzzy matching: a
missed duplicate shows up in the reconciliation, a wrong merge silently loses spend.

## 6. Pitfalls found

- **Pending card rows** (Swisscard) carry no amount in the card's currency, and they turn
  into posted rows without any link. Importing them would need an FX guess and a sweep.
- **A carried balance as the first MT940 entry** ("Balance brought forward") would count
  as income if treated as an ordinary credit.
- **Foreign spend on a CHF card in GBP.** Eddie lives in London and uses Swiss cards
  there: 21 of 61 Swisscard rows are GBP purchases. Converting CHF back to GBP at the ECB
  rate gives a number close to, but not equal to, the GBP he actually paid. Both card
  files give the purchase's own amount and currency, which is exact.
- **Masked card numbers** change format between exports in some banks; the account key
  should come from the account number where the file has one.
- **CSV encodings** differ (ISO-8859-1 for UBS, UTF-8 for Swisscard), and Excel-style
  `sep=` lines appear before the header.
- **PDF text** depends on the PDF producer's version. A layout change has to fail loudly
  (balance check), never produce wrong rows.
