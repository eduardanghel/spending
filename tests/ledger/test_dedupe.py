import datetime as dt
from typing import Any

import pytest

from ledger.domain.dedupe import dedupe_hash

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
