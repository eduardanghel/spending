"""The API's write endpoints and the sync trigger on the deployed stack.

Each test mints a token, uses synthetic rows and removes what it wrote. Messages carry
ids and status codes only, never merchants or amounts.
"""

import datetime as dt
import uuid
from typing import Any

from tests.acceptance.conftest import Fetch
from tests.acceptance.insights_data import (
    add_transaction,
    new_tag,
    synthetic_account,
    synthetic_category,
)

# Far in the future: budgets roll forward from earlier months only, so a limit here can't
# leak into any real month's read, even if the test dies before cleanup. The API accepts
# years up to 2999.
BUDGET_MONTH = dt.date(2999, 12, 1)


def auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def test_patch_category_on_staging(fetch: Fetch, api_token: str) -> None:
    from django.utils import timezone

    from ledger.domain.rules import fold
    from ledger.models import Rule, Transaction

    merchant = f"Acceptance Learner {new_tag()}"
    with (
        synthetic_category("Acceptance Edited") as category,
        synthetic_account("Edits Category") as account,
    ):
        row = add_transaction(
            account,
            amount=-1234,
            day=timezone.localdate(),
            merchant=merchant,
            category_review=True,
        )
        try:
            resp = fetch(
                f"/api/v1/transactions/{row.id}",
                headers=auth(api_token),
                json_body={"category": category.id, "apply_to_similar": True},
                method="PATCH",
            )
            assert resp.status == 200, f"PATCH got {resp.status}"
            assert resp.body["id"] == row.id
            assert resp.body["category"]["id"] == category.id
            assert resp.body["needs_review"] is False
            row.refresh_from_db()
            assert row.category_id == category.id
            assert row.category_source == Transaction.CategorySource.MANUAL
            assert not row.category_review
            rules = list(
                Rule.objects.filter(source=Rule.Source.LEARNED, match_merchant_exact=fold(merchant))
            )
            assert len(rules) == 1, f"expected one learned rule, found {len(rules)}"
            assert rules[0].set_category_id == category.id
        finally:
            Rule.objects.filter(
                source=Rule.Source.LEARNED, match_merchant_exact=fold(merchant)
            ).delete()


def test_budget_put_on_staging(fetch: Fetch, api_token: str) -> None:
    from django.conf import settings

    from insights.models import Budget

    path = f"/api/v1/budgets?month={BUDGET_MONTH:%Y-%m}"
    assert not Budget.objects.filter(month=BUDGET_MONTH).exists(), (
        f"{BUDGET_MONTH:%Y-%m} already has budgets; the test's month is not free"
    )
    with synthetic_category("Acceptance Limited") as category:
        try:
            resp = fetch(
                path,
                headers=auth(api_token),
                json_body={"limits": {str(category.id): 45000}},
                method="PUT",
            )
            assert resp.status == 200, f"PUT got {resp.status}"
            expected = {"amount": 45000, "currency": settings.REPORTING_CURRENCY}

            def limit_of(body: Any) -> Any:
                lines = {line["category"]["id"]: line for line in body["lines"]}
                return lines[category.id]["limit"]

            assert limit_of(resp.body) == expected
            got = fetch(path, headers=auth(api_token))
            assert got.status == 200, f"GET got {got.status}"
            assert limit_of(got.body) == expected
            assert type(limit_of(got.body)["amount"]) is int

            # null removes the limit again.
            resp = fetch(
                path,
                headers=auth(api_token),
                json_body={"limits": {str(category.id): None}},
                method="PUT",
            )
            assert resp.status == 200, f"PUT null got {resp.status}"
            # A removal can leave a row with no limit behind, so check what the app shows.
            after = fetch(path, headers=auth(api_token))
            assert after.status == 200, f"GET after null got {after.status}"
            lines = {line["category"]["id"]: line for line in after.body["lines"]}
            assert lines.get(category.id, {}).get("limit") is None
            assert not Budget.objects.filter(
                month=BUDGET_MONTH, category=category, limit__isnull=False
            ).exists()
        finally:
            # The first PUT on a month copies rolled-forward limits in; remove them all.
            Budget.objects.filter(month=BUDGET_MONTH).delete()


def test_sync_endpoint_on_staging(fetch: Fetch, api_token: str) -> None:
    # SyncRequest rows are deliberately left behind: each is the record of a real job
    # start (or a refusal) and the hourly limit counts them.
    from django.utils import timezone

    from ops.models import SyncRequest

    before = timezone.now()
    first = fetch("/api/v1/sync", headers=auth(api_token), method="POST")
    assert first.status in (202, 429), f"first POST got {first.status}"
    if first.status == 202:
        execution = first.body["execution"]
        assert execution, "202 without an execution name"
        # A 202 refuses any other start within the hour, so this is the one row it wrote.
        (stored,) = SyncRequest.objects.filter(
            requested_at__gte=before, status=SyncRequest.Status.STARTED
        )
        assert stored.execution == execution, (
            f"202 said {execution!r} but the row stores {stored.execution!r}"
        )
    else:
        assert int(first.headers["Retry-After"]) > 0
    # Even if the first started nothing, a request made in the last hour blocks this one.
    second = fetch("/api/v1/sync", headers=auth(api_token), method="POST")
    assert second.status == 429, f"second POST got {second.status}"
    assert int(second.headers["Retry-After"]) > 0
    assert second.body == {"code": "rate_limited"}


def test_stale_pending_sync_request_is_cleared_on_staging(fetch: Fetch, api_token: str) -> None:
    # A row left pending by an API that died mid-call. Backdated past the cutoff but inside
    # the hour, so if it still counted it would refuse the call on its own.
    from django.utils import timezone

    from ops.models import SyncRequest
    from ops.services import PENDING_CUTOFF, SYNC_GAP, sync_wait

    stale = SyncRequest.objects.create(
        requested_at=timezone.now() - PENDING_CUTOFF - dt.timedelta(minutes=1),
        status=SyncRequest.Status.PENDING,
        execution=f"acceptance-stale-{uuid.uuid4().hex[:8]}",
    )
    assert stale.requested_at > timezone.now() - SYNC_GAP
    try:
        response = fetch("/api/v1/sync", headers=auth(api_token), method="POST")
        assert response.status in (202, 429), f"POST got {response.status}"
        stale.refresh_from_db()
        assert stale.status == SyncRequest.Status.FAILED, f"stale row is {stale.status}"
        if response.status == 429:
            # Refused for another reason: the limits still refuse with the stale row gone.
            assert sync_wait(timezone.now()) is not None, "429 caused only by the stale row"
    finally:
        SyncRequest.objects.filter(pk=stale.pk).delete()


def test_device_register_on_staging(fetch: Fetch, api_token: str) -> None:
    from notify.models import Device

    token = uuid.uuid4().hex + uuid.uuid4().hex  # 64 hex characters
    try:
        resp = fetch(
            "/api/v1/devices",
            headers=auth(api_token),
            json_body={"apns_token": token},
            method="POST",
        )
        assert resp.status == 201, f"POST got {resp.status}"
        device = Device.objects.get(apns_token=token)
        assert device.is_active
        again = fetch(
            "/api/v1/devices",
            headers=auth(api_token),
            json_body={"apns_token": token},
            method="POST",
        )
        assert again.status == 200, f"second POST got {again.status}"
    finally:
        # There is no DELETE endpoint (a ruling), so remove the row directly.
        Device.objects.filter(apns_token=token).delete()
