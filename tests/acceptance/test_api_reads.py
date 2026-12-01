"""The first API reads on the deployed stack: the month summary, a transaction page, and 401s."""

import uuid
from typing import Any
from urllib.parse import urlparse

import pytest

from tests.acceptance.conftest import Fetch, assert_canonical_next

SUMMARY_ATTEMPTS = 3


def expected_summary(month: Any) -> dict[str, Any]:
    """What the API should say, flattened to ints and ids so differences are easy to print."""
    from django.utils import timezone

    from insights.selectors import month_summary, review_count

    s = month_summary(month, today=timezone.localdate())
    return {
        "currency": s.currency,
        "spend": s.totals.spend,
        "income": s.totals.income,
        "moved": dict(s.totals.moved),
        "saved": s.totals.saved,
        "previous_spend_to_date": s.previous_spend_to_date,
        "unconverted": s.totals.unconverted,
        "pending_excluded": s.totals.pending_excluded,
        "uncategorised": s.uncategorised,
        "review_count": review_count(),
        "top_categories": [[cid, spend] for cid, spend in s.top_categories],
        "budgets": [[b.category_id, b.limit, b.spent, b.percent, b.status] for b in s.budgets],
    }


def actual_summary(body: dict[str, Any]) -> dict[str, Any]:
    def amount(money: dict[str, Any]) -> int:
        value = money["amount"]
        assert type(value) is int, f"money amount {value!r} is not an int"
        return value

    return {
        "currency": body["currency"],
        "spend": amount(body["spend"]),
        "income": amount(body["income"]),
        "moved": {kind: amount(m) for kind, m in body["moved"].items()},
        "saved": amount(body["saved"]),
        "previous_spend_to_date": amount(body["previous_spend_to_date"]),
        "unconverted": body["unconverted"],
        "pending_excluded": body["pending_excluded"],
        "uncategorised": body["uncategorised"],
        "review_count": body["review_count"],
        "top_categories": [[c["id"], amount(c["spend"])] for c in body["top_categories"]],
        "budgets": [
            [
                b["category"]["id"],
                amount(b["limit"]),
                amount(b["spent"]),
                b["percent"],
                b["status"],
            ]
            for b in body["budgets"]
        ],
    }


def test_summary_matches_selector_on_staging(fetch: Fetch, api_token: str) -> None:
    from django.utils import timezone

    month = timezone.localdate().replace(day=1)
    headers = {"Authorization": f"Bearer {api_token}"}
    differing: dict[str, tuple[Any, Any]] = {}
    # Staging can change under the test (the scheduled sync), so look again before failing.
    for _ in range(SUMMARY_ATTEMPTS):
        want = expected_summary(month)
        resp = fetch(f"/api/v1/summary?month={month:%Y-%m}", headers=headers)
        assert resp.status == 200, f"/summary with a minted token got {resp.status}"
        assert resp.body["month"] == f"{month:%Y-%m}"
        # `saved` is Money like `spend`: the same keys, and the summary's currency.
        assert set(resp.body["saved"]) == set(resp.body["spend"]), resp.body["saved"]
        assert resp.body["saved"]["currency"] == resp.body["currency"]
        got = actual_summary(resp.body)
        differing = {k: (want[k], got[k]) for k in want if want[k] != got[k]}
        if not differing:
            return
    shown = "; ".join(f"{k}: selector {w!r} vs API {g!r}" for k, (w, g) in differing.items())
    raise AssertionError(f"the summary differs from the selector after retries: {shown}")


def test_transactions_page_on_staging(fetch: Fetch, api_token: str, api_url: str) -> None:
    import datetime as dt

    from django.conf import settings
    from django.utils import timezone

    from connections.models import Account, Connection, Institution
    from ledger.models import Transaction

    token = uuid.uuid4().hex[:12]
    institution = Institution.objects.create(
        name=f"Acceptance Reads {token}", country="", connector_type="file"
    )
    try:
        connection = Connection.objects.create(
            institution=institution, status=Connection.Status.ACTIVE
        )
        account = Account.objects.create(
            connection=connection,
            external_id=f"acceptance-reads-{token}",
            name="Synthetic current",
            type=Account.Type.CURRENT,
            currency=settings.REPORTING_CURRENCY,
        )
        today = timezone.localdate()
        days = [today, today, today - dt.timedelta(days=1)]
        rows = [
            Transaction.objects.create(
                account=account,
                dedupe_hash=f"acceptance-reads-{token}-{n}",
                booked_on=day,
                amount=-(100 * (n + 1)),
                currency=settings.REPORTING_CURRENCY,
                merchant=f"Acceptance Shop {token}",
            )
            for n, day in enumerate(days)
        ]
        # Newest first: by date, then id, both descending.
        expected = [t.id for t in sorted(rows, key=lambda t: (t.booked_on, t.id), reverse=True)]

        headers = {"Authorization": f"Bearer {api_token}"}
        first = fetch(f"/api/v1/transactions?account={account.id}&limit=2", headers=headers)
        assert first.status == 200, f"page 1 got {first.status}"
        assert len(first.body["results"]) == 2, "page 1 should hold 2 rows"
        # The link starts with the api's own URL, never with a host the request named.
        link = assert_canonical_next(first.body["next"], api_url, "/api/v1/transactions")
        # Google's front end lets a Host with a port through to Django, and the port must
        # not reach the link either.
        ported = {**headers, "Host": f"{urlparse(api_url).hostname}:8080"}
        again = fetch(f"/api/v1/transactions?account={account.id}&limit=2", headers=ported)
        assert again.status == 200, f"page 1 with a ported Host got {again.status}"
        assert again.body["next"] == link, f"a ported Host changed next to {again.body['next']}"

        # `next` is an absolute URL, which fetch takes as it is.
        second = fetch(link, headers=headers)
        assert second.status == 200, f"page 2 got {second.status}"
        assert len(second.body["results"]) == 1, "page 2 should hold 1 row"
        assert second.body["next"] is None, "page 2 still had a next link"

        got = [r["id"] for r in first.body["results"] + second.body["results"]]
        assert got == expected, f"rows came back as {got}, expected {expected} newest first"
    finally:
        Transaction.objects.filter(account__connection__institution=institution).delete()
        Account.objects.filter(connection__institution=institution).delete()
        Connection.objects.filter(institution=institution).delete()
        institution.delete()


@pytest.mark.parametrize("path", ["/api/v1/summary", "/api/v1/transactions", "/api/v1/connections"])
def test_unauthenticated_401_on_staging(fetch: Fetch, path: str) -> None:
    resp = fetch(path)
    assert resp.status == 401, f"{path} without a token got {resp.status}, expected 401"
