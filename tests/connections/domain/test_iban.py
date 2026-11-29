import pytest

from connections.domain.iban import iban_is_valid


@pytest.mark.parametrize(
    "iban",
    [
        "CH5604835012345678009",  # the Alpian fixture's IBAN
        "CH9300762011623852957",
        "GB82WEST12345698765432",
        "DE89370400440532013000",
    ],
)
def test_valid_ibans_pass(iban: str) -> None:
    assert iban_is_valid(iban)


@pytest.mark.parametrize(
    "iban",
    [
        "CH5604835012345678008",  # last digit changed
        "CH6504835012345678009",  # check digits swapped
        "CH5604835012345687009",  # two digits transposed
        "GB82WEST12345698765433",
    ],
)
def test_a_wrong_checksum_fails(iban: str) -> None:
    assert not iban_is_valid(iban)


@pytest.mark.parametrize(
    "text",
    [
        "",
        "CH56",
        "ch5604835012345678009",  # lower case is not how a statement prints it
        "CH56 0483 5012 3456 7800 9",  # spaces: callers pass one token
        "5604835012345678009CH",
        "CH5604835012345678009" + "0" * 20,  # longer than 34 characters
        "CH5604835012345678-09",
        "CH5604835012345678\u066009",  # an Arabic-Indic zero
    ],
)
def test_malformed_text_fails(text: str) -> None:
    assert not iban_is_valid(text)


def test_check_digits_00_01_and_99_fail() -> None:
    # Check digits are 02-98 by construction, so these never come from a real IBAN, even
    # though some of them satisfy mod 97 for some account parts.
    for digits in ("00", "01", "99"):
        assert not iban_is_valid(f"CH{digits}04835012345678009")
