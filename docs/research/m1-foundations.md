# M1 Foundations: research notes

Research for `docs/specs/m1-foundations.md`, done 2026-11-27. Each finding has its
source. Where a claim couldn't be checked against a primary source, it says so, and the
plan has a task that confirms it before relying on it.

## Money, transfers and comparable tools

- **Actual Budget** stores amounts as integer cents. A transfer is two ordinary
  transactions, one per account, each pointing at the other through `transfer_id`. A
  transfer between two on-budget accounts has no category, so it never counts as spend.
  The lesson for us is that the pair link must be symmetric, and editing or deleting one
  leg must update the other. Keep that rule in one service function.
  Source: <https://actualbudget.org/docs/> (transactions, transfers).
- **Firefly III** stores amounts as `DECIMAL` and models a transfer as one journal with a
  source and a destination account. Cross-currency transfers need a bolted-on
  `foreign_amount`. Our two-leg `TransferPair` handles different currencies and amounts
  per leg without that. Source: <https://docs.firefly-iii.org/>.
- **YNAB, Monarch, Copilot Money** auto-detect transfer pairs (YNAB uses a "Transfer :
  Account" payee), exclude them from spend and income, and let the user unlink a wrong
  match. The common misses are card repayments and transfers to untracked accounts. So a
  lone out-leg must stay visible in a review queue, never silently counted as spend. This
  matches the spec's inbox rule.
- **ISO 4217 exponents.** 0 decimals: JPY, KRW, ISK, CLP, VND, UGX, PYG, XAF, XOF, XPF,
  RWF. 3 decimals: BHD, KWD, JOD, OMR, TND, IQD, LYD. Everything we hold (GBP, EUR, RON,
  CHF, USD) is 2. `babel.numbers.get_currency_precision()` exposes CLDR digits, which can
  differ from ISO for cash rounding. `py-moneyed`'s last release was in 2022. **Ruling:** a
  hard-coded table in `spending/money.py`, with a test that pins it. Source:
  <https://www.six-group.com/en/products-services/financial-information/data-standards.html>
  (ISO 4217 maintenance agency), <https://babel.pocoo.org/en/latest/api/numbers.html>.
- **Frankfurter.** The current host is `api.frankfurter.dev`. `/v1/` is deprecated but
  still served, and `/v2/` is current. `base=GBP` works. A live check today returned CHF,
  EUR, JPY, RON and USD against GBP. A request for a Sunday returns the previous Friday's
  rate with that Friday's `date`, so we must store the returned date. Source:
  <https://frankfurter.dev>, <https://api.frankfurter.dev/v1/latest?base=GBP>. This matters
  for M2, and M1 only fixes the `FxRate` meaning ("GBP per one major unit").

## Django and Postgres pitfalls

- `CheckConstraint(condition=...)` is the Django 5.1+ spelling. A check whose condition is
  NULL passes, so nullable columns need explicit `IS NULL OR ...` handling. The existing
  models already do this. Source:
  <https://docs.djangoproject.com/en/6.1/ref/models/constraints/>.
- **Upsert against a partial unique index doesn't work** with
  `bulk_create(update_conflicts=True, unique_fields=...)`. Postgres needs the index's
  `WHERE` predicate repeated in `ON CONFLICT`, and Django can't emit it. Sources:
  <https://forum.djangoproject.com/t/unique-constraint-not-found-in-bulk-creates-unique-fields/42820>,
  <https://code.djangoproject.com/ticket/34943>. **Impact:** `Transaction`'s
  `(account, external_id)` unique index is partial, so ingest can't upsert on it. The M1
  model-fix chunk makes `(account, dedupe_hash)` (not partial) the single upsert key and
  derives `dedupe_hash` from the provider id when there is one.

## Library versions (PyPI, checked 2026-11-27)

| Package | Version | Released | Use |
| --- | --- | --- | --- |
| djangorestframework | 3.18.3 | 2026-10-06 | already a dependency |
| drf-spectacular | 0.30.0 | 2026-07-06 | OpenAPI schema (M5, not M1) |
| google-auth | 2.63.1 | 2026-11-21 | verify IAP JWTs (ES256 needs `cryptography`) |
| google-cloud-secret-manager | 2.32.0 | 2026-11-05 | `SecretManagerStore` |
| cloud-sql-python-connector | 1.24.1 | 2026-11-23 | not used (see below) |
| google-cloud-logging | 3.17.1 | 2026-11-22 | not used. A 40-line stdlib formatter does the job. |
| babel | 2.19.0 | 2026-11-24 | not used (see exponents) |

Source: <https://pypi.org/> project pages.

## Structured logging

- Cloud Run turns each JSON line on stdout into a structured entry. `severity` and
  `message` map to the entry's fields, `logging.googleapis.com/trace` and
  `logging.googleapis.com/spanId` map to trace fields, and everything else lands in
  `jsonPayload`. Source:
  <https://cloud.google.com/logging/docs/structured-logging#special-payload-fields>.
- A traceback must be inside the JSON string (escaped newlines). A raw multi-line
  traceback becomes one log entry per line.
- Gunicorn has its own `gunicorn.error` and `gunicorn.access` loggers. Pass the same
  formatter through `--logconfig-dict` (or a `gunicorn.conf.py`), or their lines stay plain
  text.
- Write to stdout. Cloud Run marks unstructured stderr lines as ERROR.
