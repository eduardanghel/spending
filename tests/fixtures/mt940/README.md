# MT940 fixtures

Everything here is synthetic. The account is the ISO 13616 example IBAN
`CH9300762011623852957` in CHF (`two_accounts` adds the Swiss example IBAN
`CH5604835012345678009`), and every description is invented. The bank references are
`REF0001` onwards, and each `:61:` carries its type code (`NTRF`, `NMSC`, `NCHG`, `NINT`).

| File | `:60F:` | Entries (value date, C/D, amount, type, ref) | `:62F:` |
| --- | --- | --- | --- |
| `statement.mt940` | C 2026-10-01 1000,00 | 10-02 C 2500,00 NTRF 0001, 10-05 D 45,50 NMSC 0002, 10-10 D 300,00 NTRF 0003, 10-15 D 5,00 NCHG 0004, 10-31 C 0,35 NINT 0005 | C 2026-10-31 3149,85 |
| `overlap.mt940` | C 2026-10-09 3454,50 | 0003, 0004 and 0005 as above, then 11-03 D 12,00 NMSC 0006 | C 2026-11-03 3137,85 |
| `bad_balance.mt940` | as `statement` | as `statement` | C 2026-10-31 3149,84 (one centime short) |
| `empty.mt940` | C 2026-11-01 1000,00 | none | C 2026-11-30 1000,00 |
| `noref.mt940` | C 2026-10-01 500,00 | 10-03 D 4,20 NMSC, 10-03 D 4,20 NMSC (identical), 10-07 D 60,00 NMSC, 10-20 C 100,00 NTRF; all `NONREF` | C 2026-10-20 531,60 |
| `noref_overlap.mt940` | C 2026-10-02 500,00 | all four `noref` entries, then 11-02 D 15,00 NMSC; all `NONREF` | C 2026-11-02 516,60 |
| `new_year.mt940` | C 2026-12-30 0,00 | value 12-31, entry 0102 (booked 2027-01-02), C 10,00 NMSC 0007 | C 2027-01-02 10,00 |
| `overlap_in_one.mt940` | C 2026-10-01 1000,00, then C 2026-10-04 3500,00 | two statements: 10-02 C 2500,00 NTRF 0101, 10-05 D 45,50 NMSC 0102, 10-10 D 300,00 NTRF 0103; then 0102 and 0103 again, and 10-12 D 18,00 NMSC reusing 0102 | C 2026-10-10 3154,50, then C 2026-10-12 3136,50 |
| `overlap_shifted.mt940` | C 2026-10-01 1000,00, then C 2026-10-04 3500,00 | two statements: 10-02 C 2500,00 NTRF 0101, 10-05 D 45,50 NMSC 0102; then 0102 again, and 10-05 D 45,50 NMSC `NONREF` with the same description | C 2026-10-05 3454,50, then C 2026-10-05 3409,00 |
| `two_accounts.mt940`, `…2957` | C 2026-11-03 3137,85 | 11-10 D 20,00 NMSC 0008 | C 2026-11-10 3117,85 |
| `two_accounts.mt940`, `…8009` | C 2026-11-01 250,00 | none | C 2026-11-10 250,00 |

In `statement` and `overlap` the entry date equals the value date. `overlap` starts with
the balance after entry 0002 (1000,00 + 2500,00 - 45,50), so it repeats three of
`statement`'s entries, as an overlapping export would.

`noref` and `noref_overlap` carry no `//` bank reference, so their rows are keyed by date,
amount, description and occurrence. The two identical coffees on 10-03 are occurrences 0
and 1, and `noref_overlap` repeats all four `noref` entries before one new one.

`empty` and the second account of `two_accounts` have balances but no movements. The
importer keeps such an account, so its closing balance is still written. `two_accounts`
starts `…2957` from `overlap`'s closing balance, so it imports cleanly after `statement`
and `overlap`.

`overlap_in_one` is one file holding two overlapping statements, as a bank's "last 30 days"
export can. The second repeats 0102 and 0103 unchanged, which are the same bookings, and
adds a pharmacy payment under 0102, which is a different booking the bank gave the same
reference. So the file holds four bookings.

`overlap_shifted` is the case the pre-#210 read got wrong in a second way. Its second
statement repeats the bakery payment 0102, then holds a second, genuine bakery payment with
no reference and the same date, amount and description. Read keeping every copy, that
second payment was the third of its kind (occurrence 2); with the copy dropped it is the
second. So the file holds three bookings, and a ledger normalised before #210 has a fourth
row under the old occurrence.
