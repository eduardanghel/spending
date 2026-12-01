import pytest

from connections.models import Account
from ledger.domain.accounts import ACCOUNT_TYPES, as_account_type


def test_domain_account_types_match_the_model() -> None:
    # The domain can't import Django, so it keeps its own list. A type added to or renamed
    # in `Account.Type` must change it too, or a real account would be refused.
    assert frozenset(Account.Type.values) == ACCOUNT_TYPES


@pytest.mark.parametrize("value", sorted(Account.Type.values))
def test_every_model_type_is_accepted(value: str) -> None:
    assert as_account_type(value) == value


@pytest.mark.parametrize("value", ["saving", "Savings", "", "credit"])
def test_unknown_type_is_refused(value: str) -> None:
    with pytest.raises(ValueError, match="account type"):
        as_account_type(value)
