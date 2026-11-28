import logging
from unittest import mock

import pytest
from django.db import OperationalError
from django.test import Client


def test_health_returns_ok(client: Client) -> None:
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json()["status"] == "ok"


@pytest.mark.django_db
def test_health_never_queries_db(client: Client, django_assert_num_queries: object) -> None:
    with django_assert_num_queries(0):  # type: ignore[operator]
        assert client.get("/health").status_code == 200


@pytest.mark.django_db
def test_ready_ok_when_db_up(client: Client) -> None:
    response = client.get("/ready")
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "db": "ok"}


@pytest.mark.django_db
def test_ready_503_when_db_down(client: Client, caplog: pytest.LogCaptureFixture) -> None:
    with (
        caplog.at_level(logging.WARNING, logger="spending.health"),
        mock.patch(
            "spending.health.connection.cursor",
            side_effect=OperationalError("password=hunter2 host=10.0.0.5"),
        ),
    ):
        response = client.get("/ready")
    assert response.status_code == 503
    assert response.json() == {"status": "unavailable", "db": "error"}
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert warnings
    text = " ".join(r.getMessage() + str(getattr(r, "fields", "")) for r in warnings)
    assert "OperationalError" in text
    assert "hunter2" not in text
