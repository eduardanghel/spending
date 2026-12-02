"""A card refund links to its purchase through the real stages, checked on the deployed stack."""

import datetime as dt
from typing import TYPE_CHECKING

from django.db.backends.base.base import BaseDatabaseWrapper

from tests.acceptance.api_helpers import money
from tests.acceptance.conftest import Fetch
from tests.acceptance.insights_data import (
    add_raw_transaction,
    add_transaction,
    foreign_currency,
    manual_refund_link,
    new_tag,
    run_stages,
    synthetic_account,
    synthetic_category,
)

if TYPE_CHECKING:
    from ledger.pipeline import Stage


def test_refund_links_on_staging(db_connection: BaseDatabaseWrapper) -> None:
    from django.utils import timezone

    from ledger.models import Category, RefundLink, Rule, Transaction
    from ledger.stages import (
        CategoriseStage,
        FlowKindStage,
        FxStage,
        RefundsStage,
        TransfersStage,
    )

    merchant = f"Acceptance Shop {new_tag()}"
    category = Category.objects.get(parent__name="Shopping", name="General merchandise")
    today = timezone.localdate()
    with synthetic_account("Refunds", kind="card", connector_type="file") as card:
        purchase = add_raw_transaction(
            card, amount=-4000, day=today - dt.timedelta(days=10), merchant=merchant
        )
        credit = add_raw_transaction(card, amount=1500, day=today, merchant=merchant)
        rule = Rule.objects.create(
            source=Rule.Source.MANUAL, match_merchant_exact=merchant, set_category=category
        )
        try:
            # The rule categorises the rows, so the model has nothing to do. Building none
            # keeps the test off Vertex: no paid call, and nothing that can flake.
            built: list[None] = []

            def no_model() -> None:
                built.append(None)

            categorise = CategoriseStage(categoriser_factory=no_model)
            stages = (FxStage(), TransfersStage(), FlowKindStage(), categorise, RefundsStage())

            first = run_stages(card.connection_id, *stages)
            assert first["refunds"]["linked"] == 1, "the credit was not linked to its purchase"
            assert first["categorise"]["rule_applied"] >= 1, "the rule did not categorise the rows"
            # With no model, a row the rule missed would go to review instead: none did.
            assert first["categorise"]["disabled_review"] == 0, "a row was left for the model"

            second = run_stages(card.connection_id, *stages)
            assert len(built) == 2, "the categorise stage did not run on the injected factory"
            assert second["categorise"]["disabled_review"] == 0, "a row was left for the model"
            assert second["refunds"]["linked"] == 0, "a second run linked again"
            assert second["refunds"]["kept"] == 1, "a second run did not keep the link"
            assert second["refunds"]["removed"] == 0, "a second run removed the link"

            links = list(RefundLink.objects.filter(refund_txn=credit))
            assert len(links) == 1, "the credit should have exactly one refund link"
            assert links[0].original_txn_id == purchase.id
            assert links[0].method == "auto"
            got = Transaction.objects.get(id=credit.id)
            assert got.flow_kind == "refund", "the linked credit did not become a refund"
            assert got.category_id == category.id, "the refund did not take the purchase's category"
            assert got.category_source == Transaction.CategorySource.REFUND
            assert (got.review_reason, got.needs_review) == ("", False)
            bought = Transaction.objects.get(id=purchase.id)
            assert (bought.flow_kind, bought.category_id) == ("spend", category.id)
        finally:
            rule.delete()


# --- currencies, locks and manual links (#215) ----------------------------------------------
# These use the sync lock, so a real sync can't relink or recategorise the rows mid-test.

# The first run skips categorise. Once linked, the credit's category comes from its purchase
# and categorise leaves it alone. Categorise builds no model, so no row goes to Vertex.
# Transfers is left out: it could pair a synthetic credit with a real row elsewhere.
FIRST_RUN = ("flow_kind", "refunds")
SYNC_RUN = ("flow_kind", "categorise", "refunds")


def _stages(names: tuple[str, ...]) -> list["Stage"]:
    """The named stages, in the order given. Categorise builds no model."""
    from ledger.stages import CategoriseStage, FlowKindStage, RefundsStage

    stages = (FlowKindStage(), CategoriseStage(categoriser_factory=lambda: None), RefundsStage())
    by_name = {s.name: s for s in stages}
    return [by_name[name] for name in names]


def test_cross_currency_manual_link_leaves_room_on_staging(sync_lock: None) -> None:
    from decimal import Decimal

    from django.utils import timezone

    from ledger.models import RefundLink

    other = foreign_currency()
    today = timezone.localdate()
    merchant = f"Acceptance Shop {new_tag()}"
    with synthetic_account("Refund Currencies", kind="card") as card:
        purchase = add_transaction(
            card, amount=-4000, day=today - dt.timedelta(days=10), merchant=merchant
        )
        foreign = add_transaction(
            card,
            amount=3500,
            day=today - dt.timedelta(days=5),
            merchant=merchant,
            currency=other,
            amount_reporting=3000,
            fx_rate=Decimal("0.8571"),
            fx_source="ecb",
            flow_kind="refund",
        )
        manual_refund_link(foreign.id, purchase.id)
        # 4000 pence of room is left: the 3500 cents of the manual link are another unit.
        credit = add_transaction(card, amount=4000, day=today, merchant=merchant)
        run_stages(card.connection_id, *_stages(("refunds",)))

        link = RefundLink.objects.filter(refund_txn=credit).first()
        assert link is not None, "the cross-currency manual link used up the purchase's room"
        assert (link.original_txn_id, link.method) == (purchase.id, "auto")
        assert RefundLink.objects.get(refund_txn=foreign).method == "manual"


def test_lock_as_refund_keeps_link_and_category_on_staging(sync_lock: None) -> None:
    from django.utils import timezone

    from ledger.models import RefundLink, Transaction
    from ledger.services.review import set_kind

    today = timezone.localdate()
    merchant = f"Acceptance Shop {new_tag()}"
    with (
        synthetic_category("Acceptance Refund Lock") as category,
        synthetic_account("Refund Locks", kind="card") as card,
    ):
        purchase = add_transaction(
            card,
            amount=-4000,
            day=today - dt.timedelta(days=10),
            merchant=merchant,
            category=category,
            category_source="manual",
        )
        credit = add_transaction(card, amount=1500, day=today, merchant=merchant)
        run_stages(card.connection_id, *_stages(FIRST_RUN))
        assert RefundLink.objects.filter(refund_txn=credit, original_txn=purchase).exists(), (
            "the credit was not linked before the lock"
        )

        set_kind(credit.id, "refund", require_pending=False)
        run_stages(card.connection_id, *_stages(SYNC_RUN))

        link = RefundLink.objects.filter(refund_txn=credit).first()
        assert link is not None, "a sync dropped the link of a row locked as refund"
        assert (link.original_txn_id, link.method) == (purchase.id, "auto")
        got = Transaction.objects.get(id=credit.id)
        assert (got.flow_kind, got.flow_kind_locked) == ("refund", True)
        assert (got.category_id, got.category_source) == (category.id, "refund"), (
            "a sync cleared the category of a row locked as refund"
        )


def test_manual_link_nets_category_spend_on_staging(
    sync_lock: None, fetch: Fetch, api_token: str
) -> None:
    from django.conf import settings
    from django.utils import timezone

    from ledger.models import Transaction

    today = timezone.localdate()
    month = today.replace(day=1)
    with (
        synthetic_category("Acceptance Hand Linked") as category,
        synthetic_account("Refund Manual Links", kind="card") as card,
    ):
        purchase = add_transaction(
            card,
            amount=-5000,
            day=today,
            merchant=f"Acceptance Shop {new_tag()}",
            category=category,
            category_source="manual",
        )
        # A different merchant, so only Eddie's hand link ties it to the purchase.
        credit = add_transaction(
            card, amount=1500, day=today, merchant=f"Acceptance Returns {new_tag()}"
        )
        manual_refund_link(credit.id, purchase.id)
        run_stages(card.connection_id, *_stages(FIRST_RUN))
        run_stages(card.connection_id, *_stages(SYNC_RUN))

        got = Transaction.objects.get(id=credit.id)
        assert got.flow_kind == "refund"
        assert (got.category_id, got.category_source) == (category.id, "refund"), (
            "the hand-linked refund did not take its purchase's category"
        )

        path = f"/api/v1/budgets?month={month:%Y-%m}"
        resp = fetch(path, headers={"Authorization": f"Bearer {api_token}"})
        assert resp.status == 200, f"{path} got {resp.status}"
        lines = {line["category"]["id"]: line for line in resp.body["lines"]}
        assert category.id in lines, "the category is missing from /budgets"
        assert lines[category.id]["spent"] == money(3500, settings.REPORTING_CURRENCY), (
            "the category's month spend did not net the hand-linked refund"
        )


def test_recategorising_a_purchase_moves_its_refunds_on_staging(
    sync_lock: None, fetch: Fetch, api_token: str
) -> None:
    """Both an auto-linked and a hand-linked refund follow a PATCH, with no sync between."""
    from django.utils import timezone

    from ledger.domain.rules import fold
    from ledger.models import RefundLink, Rule, Transaction

    today = timezone.localdate()
    merchant = f"Acceptance Shop {new_tag()}"
    with (
        synthetic_category("Acceptance Refund Before") as before,
        synthetic_category("Acceptance Refund After") as after,
        synthetic_account("Refund Follows", kind="card") as card,
    ):
        purchase = add_transaction(
            card,
            amount=-5000,
            day=today - dt.timedelta(days=10),
            merchant=merchant,
            category=before,
            category_source="manual",
        )
        auto = add_transaction(card, amount=1500, day=today, merchant=merchant)
        # A different merchant, so only Eddie's hand link ties it to the purchase.
        hand = add_transaction(
            card, amount=1000, day=today, merchant=f"Acceptance Returns {new_tag()}"
        )
        manual_refund_link(hand.id, purchase.id)
        run_stages(card.connection_id, *_stages(FIRST_RUN))
        assert RefundLink.objects.get(refund_txn=auto).original_txn_id == purchase.id, (
            "the credit was not linked to its purchase"
        )
        for refund in (auto, hand):
            got = Transaction.objects.get(id=refund.id)
            assert (got.category_id, got.category_source) == (before.id, "refund")

        try:
            path = f"/api/v1/transactions/{purchase.id}"
            resp = fetch(
                path,
                headers={"Authorization": f"Bearer {api_token}"},
                json_body={"category": after.id},
                method="PATCH",
            )
            assert resp.status == 200, f"PATCH {path} got {resp.status}"

            for refund, how in ((auto, "auto"), (hand, "hand")):
                got = Transaction.objects.get(id=refund.id)
                assert (got.category_id, got.category_source) == (after.id, "refund"), (
                    f"the {how}-linked refund kept its old category after the PATCH"
                )
        finally:
            # set_category learns from the purchase's merchant: take that rule away again.
            Rule.objects.filter(
                source=Rule.Source.LEARNED, match_merchant_exact=fold(merchant)
            ).delete()


def test_admin_category_on_a_linked_refund_survives_a_sync_on_staging(sync_lock: None) -> None:
    """Eddie's admin choice on a refund stays through the next refunds run (#269)."""
    from django.utils import timezone

    from ledger.models import RefundLink, Transaction
    from tests.acceptance.admin_pages import admin_client, open_form

    today = timezone.localdate()
    merchant = f"Acceptance Shop {new_tag()}"
    with (
        synthetic_category("Acceptance Refund Purchase") as bought_as,
        synthetic_category("Acceptance Refund Mine") as mine,
        synthetic_account("Refund Admin Category", kind="card") as card,
    ):
        purchase = add_transaction(
            card,
            amount=-4000,
            day=today - dt.timedelta(days=10),
            merchant=merchant,
            category=bought_as,
            category_source="manual",
        )
        credit = add_transaction(card, amount=1500, day=today, merchant=merchant)
        run_stages(card.connection_id, *_stages(FIRST_RUN))
        assert RefundLink.objects.filter(refund_txn=credit, original_txn=purchase).exists(), (
            "the credit was not linked to its purchase"
        )
        got = Transaction.objects.get(id=credit.id)
        assert (got.category_id, got.category_source) == (bought_as.id, "refund")

        url = f"/admin/ledger/transaction/{credit.id}/change/"
        with admin_client() as staff:
            form = open_form(staff, url)
            response = staff.post(url, {**form, "category": str(mine.id)})
        assert response.status_code == 302, f"the admin save answered {response.status_code}"
        got = Transaction.objects.get(id=credit.id)
        assert (got.category_id, got.category_source) == (mine.id, "manual")

        run_stages(card.connection_id, *_stages(SYNC_RUN))

        assert RefundLink.objects.filter(refund_txn=credit, original_txn=purchase).exists(), (
            "the sync dropped the refund link"
        )
        got = Transaction.objects.get(id=credit.id)
        assert (got.category_id, got.category_source) == (mine.id, "manual"), (
            "the sync put the purchase's category back over the admin's"
        )


def test_a_refund_link_added_in_the_admin_is_manual_on_staging(sync_lock: None) -> None:
    """Only the refunds stage makes `auto` links, so the admin offers no choice (#348)."""
    from django.utils import timezone

    from ledger.models import RefundLink
    from tests.acceptance.admin_pages import admin_client, open_form

    today = timezone.localdate()
    with synthetic_account("Refund Admin Link", kind="card") as card:
        purchase = add_transaction(
            card,
            amount=-4000,
            day=today - dt.timedelta(days=10),
            merchant=f"Acceptance Shop {new_tag()}",
        )
        credit = add_transaction(
            card, amount=1500, day=today, merchant=f"Acceptance Returns {new_tag()}"
        )

        url = "/admin/ledger/refundlink/add/"
        with admin_client() as staff:
            form = open_form(staff, url)
            assert "method" not in form, "the admin's link form offers a method"
            posted = {
                **form,
                "refund_txn": str(credit.id),
                "original_txn": str(purchase.id),
                "method": "auto",  # ignored: the field isn't on the form
            }
            response = staff.post(url, posted)
        assert response.status_code == 302, f"the admin save answered {response.status_code}"

        link = RefundLink.objects.get(refund_txn=credit)
        assert (link.original_txn_id, link.method) == (purchase.id, "manual"), (
            "a link added in the admin was not saved as manual"
        )
