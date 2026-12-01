"""The plain sentence shown for each reason a statement file is refused.

One table for every place that shows a refusal: the admin upload page and the app's
`POST /api/v1/imports`, so both say the same thing.
"""

from connections.domain.statements import StatementError

# One plain sentence per refusal code. `StatementError` carries only the code.
IMPORT_ERRORS = {
    "unknown_format": "This file isn't a statement format we can read.",
    "ambiguous_format": "This file matches more than one statement format, so we can't pick one.",
    "too_large": "This file is too large to import.",
    "bad_file": "This file couldn't be read as a statement.",
    "balance_mismatch": "The balances in this file don't add up, so nothing was imported.",
    "no_accounts": "This file has no accounts in it.",
    "no_valid_rows": (
        "Every row in this file was rejected or is still pending, so nothing was imported."
    ),
    "only_pending": (
        "Every row in this file is still pending, so nothing was imported. "
        "Import it again once they have posted."
    ),
    "unknown_account": "This file names an account we don't know, and there is nowhere to put it.",
    "account_conflict": "This file can't go into that connection.",
}
# One sentence per reason an `account_conflict` gives for where the file can't go.
ACCOUNT_CONFLICTS = {
    "other_connection": (
        "An account in this file already belongs to another connection, so the file can't go here."
    ),
    "two_homes": "Choose an existing connection or a new name, not both.",
    "no_connection": "The chosen connection doesn't exist.",
    "not_file": "That connection isn't a file import, so it can't take statement files.",
    "revoked": (
        "This connection is revoked, so nothing can be imported into it. Set its status "
        "back to active in the admin to import into it again."
    ),
    "name_taken": "An institution with that name already exists. Choose its connection instead.",
    "name_too_long": "The new institution name is too long.",
}
GENERIC_IMPORT_ERROR = "This file couldn't be imported."


def import_error_message(error: StatementError) -> str:
    if error.code == "account_conflict" and error.reason in ACCOUNT_CONFLICTS:
        return ACCOUNT_CONFLICTS[error.reason]
    return IMPORT_ERRORS.get(error.code, GENERIC_IMPORT_ERROR)
