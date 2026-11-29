import pytest

from ledger.domain.merchant import MAX_LENGTH, merchant_name


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("EXAMPLE SHOP", "EXAMPLE SHOP"),
        ("  CARD PAYMENT TO\tSYNTHETIC  STORES 2041   ", "CARD PAYMENT TO SYNTHETIC STORES 2041"),
        ("Synthetic Café\nLtd", "Synthetic Café Ltd"),
        # Nothing but whitespace changes: no prefixes, cities or casing rules.
        ("SQ *SYNTH ROASTERS PARIS FR", "SQ *SYNTH ROASTERS PARIS FR"),
        ("synthetic.co.uk", "synthetic.co.uk"),
    ],
)
def test_whitespace_is_collapsed_and_nothing_else_changes(raw: str, expected: str) -> None:
    assert merchant_name(raw) == expected


def test_long_value_is_truncated_to_the_column() -> None:
    assert merchant_name("WORD " * 200) == ("WORD " * 200).strip()[:MAX_LENGTH]
    assert len(merchant_name("X" * 400)) == MAX_LENGTH == 255


@pytest.mark.parametrize("raw", ["", "   ", "\n\t"])
def test_blank_stays_blank(raw: str) -> None:
    assert merchant_name(raw) == ""


def test_never_empty_for_non_blank_input() -> None:
    for raw in ["POS", "*", " 1 ", "GB"]:
        assert merchant_name(raw) == raw.strip()
