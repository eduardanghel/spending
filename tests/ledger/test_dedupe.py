import dataclasses
import datetime as dt
from typing import Any

import pytest

from connections.domain.banksync import NormalisedTransaction
from connections.domain.statements import normalise_description
from ledger.domain.dedupe import Booking, dedupe_hash, keyed_by_reference, reference_keys

DAY = dt.date(2026, 11, 1)


def h(**overrides: Any) -> str:
    fields: dict[str, Any] = {
        "external_id": None,
        "booked_on": DAY,
        "amount": -1234,
        "currency": "GBP",
        "description": "x",
    }
    fields.update(overrides)
    return dedupe_hash(**fields)


def test_returns_64_hex() -> None:
    assert len(h()) == 64
    int(h(), 16)


def test_id_form_ignores_content() -> None:
    assert h(external_id="abc", amount=1, description="a") == h(
        external_id="abc", amount=2, description="b"
    )


def test_blank_external_id_uses_content() -> None:
    assert h(external_id="") == h(external_id=None)


def test_id_and_content_forms_never_collide() -> None:
    assert h(external_id="2026-11-01|-1234|GBP|x") != h()


def test_description_normalised() -> None:
    assert h(description="  TESCO   Store ") == h(description="tesco store")


def test_amount_sign_matters() -> None:
    assert h(amount=-1234) != h(amount=1234)


def test_identical_rows_differ_by_occurrence() -> None:
    assert h(occurrence=0) != h(occurrence=1)
    assert h(occurrence=1) == h(occurrence=1)


def test_occurrence_ignored_in_id_form() -> None:
    assert h(external_id="abc", occurrence=0) == h(external_id="abc", occurrence=1)


def test_negative_occurrence_rejected() -> None:
    with pytest.raises(ValueError):
        h(occurrence=-1)


# Keying rows that carry a bank reference against the rows already stored.


def ref_row(
    reference: str, *, unique: bool = True, day: int = 5, amount: int = -4550, text: str = "x"
) -> NormalisedTransaction:
    """A statement row with `reference`; `unique` is whether its file alone would key it."""
    return NormalisedTransaction(
        external_id=reference if unique else None,
        booked_on=dt.date(2026, 10, day),
        amount=amount,
        currency="CHF",
        description=text,
        merchant_raw=text,
        pending=False,
        pending_of=None,
        reference=reference,
    )


def key(row: NormalisedTransaction, *, by_reference: bool) -> str:
    return h(
        external_id=row.reference if by_reference else None,
        booked_on=row.booked_on,
        amount=row.amount,
        currency=row.currency,
        description=row.description,
        occurrence=row.occurrence,
    )


def stored(*rows: tuple[NormalisedTransaction, bool]) -> dict[str, Booking]:
    return {
        key(r, by_reference=b): (
            r.booked_on,
            r.amount,
            r.currency,
            normalise_description(r.description),
        )
        for r, b in rows
    }


def ids(rows: list[NormalisedTransaction]) -> list[str | None]:
    return [r.external_id for r in rows]


def test_nothing_stored_keeps_the_files_own_choice() -> None:
    rows = [ref_row("R1"), ref_row("R3", unique=False), ref_row("R3", unique=False, day=6)]
    assert ids(keyed_by_reference(rows, {})) == ["R1", None, None]


def test_rows_without_a_reference_are_untouched() -> None:
    row = dataclasses.replace(ref_row("R1", unique=False), reference="")
    assert keyed_by_reference([row], stored((row, False))) == [row]


def test_a_repeated_reference_finds_its_stored_row() -> None:
    bakery = ref_row("R3")
    bookshop = ref_row("R3", unique=False, day=1, amount=-1200)
    again = dataclasses.replace(bakery, external_id=None)
    # Either order: only the row whose content matches takes the stored key.
    assert ids(keyed_by_reference([bookshop, again], stored((bakery, True)))) == [None, "R3"]
    assert ids(keyed_by_reference([again, bookshop], stored((bakery, True)))) == ["R3", None]


def test_a_unique_reference_finds_its_stored_occurrence_key() -> None:
    bakery = ref_row("R3", unique=False)
    assert ids(keyed_by_reference([ref_row("R3")], stored((bakery, False)))) == [None]


def test_a_unique_reference_keeps_its_key_when_the_stored_booking_changed() -> None:
    # A parser fix re-normalised from the stored file must correct the row, not add one.
    corrected = ref_row("R3", day=6, amount=-4500)
    assert ids(keyed_by_reference([corrected], stored((ref_row("R3"), True)))) == ["R3"]


def test_a_repeated_reference_with_another_booking_does_not_take_the_key() -> None:
    other = ref_row("R3", unique=False, day=20, amount=-2500)
    assert ids(keyed_by_reference([other], stored((ref_row("R3"), True)))) == [None]


def test_the_row_with_the_stored_description_wins_the_key() -> None:
    bakery = ref_row("R3", text="Corner Bakery")
    bookshop = ref_row("R3", unique=False, text="Village Bookshop")
    again = dataclasses.replace(bakery, external_id=None, description="corner  BAKERY")
    keyed = keyed_by_reference([bookshop, again], stored((bakery, True)))
    assert ids(keyed) == [None, "R3"]


def test_a_description_change_keeps_the_reference_key() -> None:
    edited = ref_row("R3", text="edited by the bank")
    assert ids(keyed_by_reference([edited], stored((ref_row("R3"), True)))) == ["R3"]


def test_two_identical_rows_never_share_the_stored_key() -> None:
    first = ref_row("R3", unique=False)
    second = dataclasses.replace(first, occurrence=1)
    keyed = keyed_by_reference([first, second], stored((ref_row("R3"), True)))
    assert ids(keyed) == ["R3", None]
    assert len({key(r, by_reference=r.external_id is not None) for r in keyed}) == 2


def test_candidates_are_both_keys_of_each_referenced_row() -> None:
    row = ref_row("R3")
    plain = dataclasses.replace(ref_row("R9"), reference="")
    assert reference_keys([row, plain]) == {
        key(row, by_reference=True),
        key(row, by_reference=False),
    }
