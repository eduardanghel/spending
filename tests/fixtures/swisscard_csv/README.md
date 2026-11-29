# Swisscard CSV fixtures

Everything here is synthetic. The card is `3700 00**** *0002`, and every file has the 12
column headers on its first line, UTF-8, with every field quoted.

| File | Contents |
| --- | --- |
| `card.csv` | Three posted rows and one pending row (see below) |
| `card_bom_crlf.csv` | The same rows saved the way Excel does it: a UTF-8 BOM and CRLF line ends. It must import exactly like `card.csv` |
| `empty.csv` | The header and no rows |
| `all_rejected.csv` | Two posted rows that are both rejected (a `Sideways` direction, and a debit with a minus sign) and the pending row. Refused as `no_valid_rows` |
| `layout_changed.csv` | As `card.csv`, but `Transaction date` is called `Date of transaction`, so the importer must refuse it |

`card.csv` rows (all dates dd.mm.yyyy; `Amount` is in CHF; the foreign column is the
purchase's own amount):

| Date | Description | Merchant | Amount | Foreign | Direction | Status |
| --- | --- | --- | --- | --- | --- | --- |
| 03.10.2026 | Cafe Uno, LONDON | Cafe Uno | 3.00 | GBP 2.60 | Debit | Posted |
| 05.10.2026 | Corner Shop Bern | Corner Shop | 12.40 | | Debit | Posted |
| 07.10.2026 | Payment received | Payment received | -10.00 | | Credit | Posted |
| 09.10.2026 | Pending Cafe Due | Cafe Due | blank | GBP 5.00 | Debit | Pending |

The import keeps the posted rows as -300, -1240 and +1000 minor units, and counts the
pending row as `pending_skipped`, because it has no amount in the card's currency. Like
the real export, the credit's `Amount` carries a minus sign.
