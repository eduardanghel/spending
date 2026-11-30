"""The budgeted-child acceptance check survives midnight at the end of a month.

Staging can't be made to cross midnight on demand, so this runs the acceptance test here
against the local API with a clock that rolls into the next month just before the first
read. Each read is answered once with a 503 first, so the check only passes if it retries.
"""

import datetime as dt
from typing import Any

import pytest
from django.contrib.auth.models import User
from django.utils import timezone
from rest_framework.test import APIClient

from identity.services import issue_tokens
from tests.acceptance import api_helpers, test_insights_budgets
from tests.acceptance.fetching import Response

pytestmark = [pytest.mark.django_db, pytest.mark.urls("tests.urlconfs.api")]

LAST_DAY = dt.date(2026, 11, 30)
NEXT_MONTH = dt.date(2026, 12, 1)


def test_budgeted_child_check_retries_across_a_month_rollover(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = {"today": LAST_DAY}
    monkeypatch.setattr(timezone, "localdate", lambda *a, **k: clock["today"])
    monkeypatch.setattr(api_helpers, "RETRY_PAUSE_SECONDS", 0)

    client = APIClient()
    requests: list[tuple[str, dt.date]] = []

    def fetch(path: str, *, headers: dict[str, str] | None = None, **_: Any) -> Response:
        clock["today"] = NEXT_MONTH  # midnight passed while the test was writing its rows
        requests.append((path, clock["today"]))
        auth = (headers or {}).get("Authorization", "")
        # Every other request is refused, so each check's first read fails and it must retry.
        if len(requests) % 2 == 1:
            return Response(503, {}, {"detail": "try again"})
        resp = client.get(path, HTTP_AUTHORIZATION=auth)
        return Response(resp.status_code, dict(resp.headers), resp.json())

    token = issue_tokens(User.objects.create_user("budgets-clock")).access
    test_insights_budgets.test_budgeted_child_spend_shows_once_on_staging(fetch, token)

    # Two checks, each refused once and then answered, all after the clock rolled over and
    # all asking for the month the rows were written in.
    assert len(requests) == 4
    assert {path for path, _ in requests} == {"/api/v1/budgets?month=2026-11"}
    assert {day for _, day in requests} == {NEXT_MONTH}
