import datetime as dt

import pytest
from drf_spectacular.generators import SchemaGenerator

from connections.models import Connection, ConnectorType
from tests.api.conftest import CheckedClient
from tests.factories import ConnectionFactory

pytestmark = [pytest.mark.django_db, pytest.mark.urls("tests.urlconfs.api")]

URL = "/api/v1/connections"


def _conn(name: str, **kw: object) -> Connection:
    return ConnectionFactory.create(institution__name=name, **kw)


def test_connections_hide_free_text_error(api_client: CheckedClient) -> None:
    free = _conn("A", status="error", last_error="Traceback (most recent call) user@example.com")
    code = _conn("B", status="error", last_error="banksync:AUTH_EXPIRED")
    empty = _conn("C", status="active", last_error="")
    long = _conn("D", status="error", last_error="x" * 65)
    spaced = _conn("E", status="error", last_error="AUTH_EXPIRED\n")
    _conn("F", **{"secret_ref": "projects/p/secrets/very-secret"})

    response = api_client.get(URL)
    body = response.json()
    by_id = {c["id"]: c for c in body}
    assert by_id[free.pk]["last_error_code"] == "unknown"
    assert by_id[code.pk]["last_error_code"] == "banksync:AUTH_EXPIRED"
    assert by_id[empty.pk]["last_error_code"] is None
    assert by_id[long.pk]["last_error_code"] == "unknown"
    assert by_id[spaced.pk]["last_error_code"] == "unknown"
    text = response.content.decode()
    assert "secret" not in text and "user@example.com" not in text and "Traceback" not in text


def test_shape_and_order(api_client: CheckedClient) -> None:
    b = _conn(
        "Beta",
        status="active",
        last_synced_at=dt.datetime(2026, 11, 20, 8, 0, tzinfo=dt.UTC),
        consent_expires_at=dt.datetime(2027, 1, 1, tzinfo=dt.UTC),
    )
    a = _conn("Alpha")
    body = api_client.get(URL).json()
    assert isinstance(body, list)
    assert [c["id"] for c in body] == [a.pk, b.pk]
    assert body[1] == {
        "id": b.pk,
        "institution": "Beta",
        "status": "active",
        "last_synced_at": "2026-11-20T08:00:00Z",
        "consent_expires_at": "2027-01-01T00:00:00Z",
        "last_error_code": None,
        "connector_type": "manual",
    }
    assert body[0]["last_synced_at"] is None


def test_connections_carry_connector_type(api_client: CheckedClient) -> None:
    kinds = {
        c.pk: kind
        for kind in ConnectorType.values
        for c in [_conn(f"Bank {kind}", institution__connector_type=kind)]
    }
    body = api_client.get(URL).json()
    assert {c["id"]: c["connector_type"] for c in body} == kinds
    doc = SchemaGenerator(urlconf="tests.urlconfs.api").get_schema(public=True)  # type: ignore[no-untyped-call]
    schemas = doc["components"]["schemas"]
    prop = schemas["ConnectionHealth"]["properties"]["connector_type"]
    enum = schemas[prop["$ref"].rsplit("/", 1)[1]]
    assert enum["enum"] == list(ConnectorType.values)
    assert "connector_type" in schemas["ConnectionHealth"]["required"]
