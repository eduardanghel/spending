"""The statement upload endpoint on staging: synthetic MT940 and PDF files into throwaway
file connections, which are deleted afterwards. The fixtures are synthetic, so failures may
print their values.
"""

import os
import uuid

import pytest
from django.db.backends.base.base import BaseDatabaseWrapper

from tests.acceptance.fetching import Fetch, Response
from tests.acceptance.statements import (
    STATEMENTS_DIR,
    statement_account_ids,
    throwaway_import,
)

TOO_BIG = 6 * 1024 * 1024  # over IMPORT_MAX_BYTES (5 MB)


def _upload(
    fetch: Fetch,
    token: str | None,
    filename: str,
    data: bytes,
    fields: dict[str, str] | None = None,
) -> Response:
    """POST a multipart body with one `file` part and any text fields."""
    boundary = f"acceptance{uuid.uuid4().hex}"
    parts = [
        f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode()
        for name, value in (fields or {}).items()
    ]
    parts.append(
        f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{filename}"\r\n'
        "Content-Type: application/octet-stream\r\n\r\n".encode()
    )
    body = b"".join(parts) + data + f"\r\n--{boundary}--\r\n".encode()
    headers = {"Content-Type": f"multipart/form-data; boundary={boundary}"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return fetch("/api/v1/imports", headers=headers, body=body, method="POST")


def test_upload_flow_on_staging(
    db_connection: BaseDatabaseWrapper, fetch: Fetch, api_token: str
) -> None:
    if os.environ.get("ENVIRONMENT") == "prod":
        pytest.skip("the upload check writes rows, so it never runs on prod")
    statement = (STATEMENTS_DIR / "statement.mt940").read_bytes()
    keys = statement_account_ids("statement.mt940", statement)

    with throwaway_import(keys) as throwaway:
        first = _upload(
            fetch,
            api_token,
            "statement.mt940",
            statement,
            {"new_institution": throwaway.institution},
        )
        assert first.status == 201, (first.status, first.body)
        assert first.body["already_imported"] is False, first.body
        assert first.body["format"] == "mt940", first.body
        assert first.body["counts"]["rows"] > 0, first.body
        # `normalised` can be false when a sync held the lock; the next sync applies the file.
        assert throwaway.rows()["raw_records"].count() == 1

        again = _upload(
            fetch,
            api_token,
            "statement.mt940",
            statement,
            {"connection": str(first.body["connection_id"])},
        )
        assert again.status == 200, (again.status, again.body)
        assert again.body["already_imported"] is True, again.body
        assert again.body["connection_id"] == first.body["connection_id"], again.body
        assert throwaway.rows()["raw_records"].count() == 1

        garbage = _upload(fetch, api_token, "x.txt", b"not a statement")
        assert garbage.status == 400, (garbage.status, garbage.body)
        assert garbage.body["code"] == "unknown_format", garbage.body
        assert isinstance(garbage.body["detail"], str) and garbage.body["detail"], garbage.body

        too_big = _upload(fetch, api_token, "big.mt940", b"A" * TOO_BIG)
        assert too_big.status == 413, (too_big.status, str(too_big.body)[:200])
        assert too_big.body["code"] == "too_large", too_big.body

        anonymous = _upload(fetch, None, "statement.mt940", statement)
        assert anonymous.status == 401, (anonymous.status, anonymous.body)

    assert throwaway.leftovers() == {}


def test_pdf_upload_on_staging(
    db_connection: BaseDatabaseWrapper, fetch: Fetch, api_token: str
) -> None:
    """A PDF statement still imports through the API with the PDF libraries' logs turned
    down to CRITICAL."""
    if os.environ.get("ENVIRONMENT") == "prod":
        pytest.skip("the upload check writes rows, so it never runs on prod")
    statement = (STATEMENTS_DIR / "alpian.pdf").read_bytes()

    with throwaway_import(statement_account_ids("alpian.pdf", statement)) as throwaway:
        resp = _upload(
            fetch, api_token, "alpian.pdf", statement, {"new_institution": throwaway.institution}
        )
        assert resp.status == 201, (resp.status, resp.body)
        assert resp.body["format"] == "alpian_pdf", resp.body
        assert resp.body["counts"]["rows"] > 0, resp.body
        assert throwaway.rows()["raw_records"].count() == 1

    assert throwaway.leftovers() == {}
