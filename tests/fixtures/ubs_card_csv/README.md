# UBS card CSV fixtures

Everything here is synthetic. The account number is `1234 5678 9012`, the card is
`5100 00XX XXXX 0001`, the cardholder is invented, and every file is ISO-8859-1 with
`sep=;` as its first line and the 13 column headers after it.

| File | Contents |
| --- | --- |
| `card.csv` | Five CHF rows, then a blank line, a `Total` line and a sums line (see below) |
| `empty.csv` | The `sep=;` line and the header, no rows |
| `all_rejected.csv` | Two rows that are both rejected (one has neither debit nor credit, the other has both), then the blank line, `Total` and sums. Refused as `no_valid_rows` |
| `layout_changed.csv` | As `card.csv`, but the column `Purchase date` is called `Date of purchase`, so the importer must refuse it |

`card.csv` rows (purchase date, booked date, booking text, amount and original currency,
debit or credit in CHF):

| Purchase | Booked | Booking text | Amount | Orig. | Debit | Credit |
| --- | --- | --- | --- | --- | --- | --- |
| 03.10.2026 | 04.10.2026 | Café Zéro London | 18.00 | GBP | 20.00 | |
| 06.10.2026 | 07.10.2026 | Piata Mica Bucuresti | 230.00 | RON | 50.00 | |
| 08.10.2026 | 09.10.2026 | Kiosk Bern | 4.50 | CHF | 4.50 | |
| 08.10.2026 | 09.10.2026 | Kiosk Bern | 4.50 | CHF | 4.50 | |
| 11.10.2026 | 11.10.2026 | Payment received | 300.00 | CHF | | 300.00 |

The two Kiosk rows are identical, so they are occurrences 0 and 1. The last two lines
are `Total` and a sums line of 79.02 debit and 300.00 credit. Like the real export, the
sums are a couple of cents off the rows' own sums (79.00), so they can't be used as a
check, and the importer must not read either line as a row.
