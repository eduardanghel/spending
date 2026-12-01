"""The account types the domain knows. Pure Python: no Django imports.

The values match `connections.models.Account.Type`; a test fails if the two drift. A closed
type matters because flow kinds and `saved` branch on the account type, and an unknown
value such as "saving" would otherwise read as an ordinary spending account.
"""

from typing import Literal, TypeIs, get_args

AccountType = Literal["current", "savings", "card", "loan", "broker", "pension"]
ACCOUNT_TYPES: frozenset[str] = frozenset(get_args(AccountType))


def is_account_type(value: object) -> TypeIs[AccountType]:
    return isinstance(value, str) and value in ACCOUNT_TYPES


def as_account_type(value: str) -> AccountType:
    """`value` as an AccountType, or ValueError if it isn't one."""
    if not is_account_type(value):
        raise ValueError(f"unknown account type {value!r}")
    return value
