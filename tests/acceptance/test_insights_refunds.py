"""A card refund links to its purchase through the real stages, checked on the deployed stack."""

import uuid
from collections.abc import Mapping

from django.db.backends.base.base import BaseDatabaseWrapper

from tests.acceptance.conftest import Fetch


def test_refund_links_on_staging(db_connection: BaseDatabaseWrapper) -> None:
    import datetime as dt

    from django.conf import settings
    from django.utils import timezone

    from connections.models import Account, Connection, Institution
    from ledger.models import Category, RefundLink, Rule, Transaction
    from ledger.pipeline import StageContext
    from ledger.stages import (
        CategoriseStage,
        FlowKindStage,
        FxStage,
        RefundsStage,
        TransfersStage,
    )

    token = uuid.uuid4().hex[:12]
    merchant = f"Acceptance Shop {token}"
    category = Category.objects.get(parent__name="Shopping", name="General merchandise")
    institution = Institution.objects.create(
        name=f"Acceptance Refunds {token}", country="", connector_type="file"
    )
    rule: Rule | None = None
    try:
        connection = Connection.objects.create(
            institution=institution, status=Connection.Status.ACTIVE
        )
        card = Account.objects.create(
            connection=connection,
            external_id=f"acceptance-refunds-{token}",
            name="Synthetic card",
            type="card",
            currency=settings.REPORTING_CURRENCY,
        )
        today = timezone.localdate()
        purchase = Transaction.objects.create(
            account=card,
            dedupe_hash=f"acceptance-refunds-{token}-purchase",
            booked_on=today - dt.timedelta(days=10),
            amount=-4000,
            currency=settings.REPORTING_CURRENCY,
            merchant=merchant,
        )
        credit = Transaction.objects.create(
            account=card,
            dedupe_hash=f"acceptance-refunds-{token}-credit",
            booked_on=today,
            amount=1500,
            currency=settings.REPORTING_CURRENCY,
            merchant=merchant,
        )
        rule = Rule.objects.create(
            source=Rule.Source.MANUAL, match_merchant_exact=merchant, set_category=category
        )

        ctx = StageContext(connection_ids=(connection.id,))
        # The rule categorises the rows, so the model has nothing to do. Building none keeps
        # the test off Vertex: no paid call, and nothing that can flake.
        built: list[None] = []

        def no_model() -> None:
            built.append(None)

        categorise = CategoriseStage(categoriser_factory=no_model)
        stages = (FxStage(), TransfersStage(), FlowKindStage(), categorise, RefundsStage())

        def run_all() -> dict[str, Mapping[str, int]]:
            counts = {}
            for stage in stages:
                result = stage.run(ctx)
                assert result.ok, f"the {result.name} stage failed"
                counts[result.name] = result.counts
            return counts

        first = run_all()
        assert first["refunds"]["linked"] == 1, "the credit was not linked to its purchase"
        assert first["categorise"]["rule_applied"] >= 1, "the rule did not categorise the rows"
        # With no model, a row the rule missed would go to review instead: none did.
        assert first["categorise"]["disabled_review"] == 0, "a row was left for the model"

        second = run_all()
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
        if rule is not None:
            rule.delete()
        RefundLink.objects.filter(refund_txn__account__connection__institution=institution).delete()
        Transaction.objects.filter(account__connection__institution=institution).delete()
        Account.objects.filter(connection__institution=institution).delete()
        Connection.objects.filter(institution=institution).delete()
        institution.delete()


# --- currencies, locks and manual links (#215) ----------------------------------------------
# These use the sync lock, so a real sync can't relink or recategorise the rows mid-test.

# The first run skips categorise. Once linked, the credit's category comes from its purchase
# and categorise leaves it alone. Categorise builds no model, so no row goes to Vertex.
# Transfers is left out: it could pair a synthetic credit with a real row elsewhere.
FIRST_RUN = ("flow_kind", "refunds")
SYNC_RUN = ("flow_kind", "categorise", "refunds")


def _run_stages(connection_id: int, names: tuple[str, ...]) -> None:
    from ledger.pipeline import StageContext
    from ledger.stages import CategoriseStage, FlowKindStage, RefundsStage

    stages = (FlowKindStage(), CategoriseStage(categoriser_factory=lambda: None), RefundsStage())
    by_name = {s.name: s for s in stages}
    ctx = StageContext(connection_ids=(connection_id,))
    for name in names:
        result = by_name[name].run(ctx)
        assert result.ok, f"the {result.name} stage failed"


def _manual_link(refund_id: int, original_id: int) -> None:
    """Link two rows by hand the way the admin does: validate, then save."""
    from ledger.models import RefundLink

    link = RefundLink(refund_txn_id=refund_id, original_txn_id=original_id, method="manual")
    link.full_clean()
    link.save()


def test_cross_currency_manual_link_leaves_room_on_staging(sync_lock: None) -> None:
    import datetime as dt
    from decimal import Decimal

    from django.conf import settings
    from django.utils import timezone

    from ledger.models import RefundLink
    from tests.acceptance.insights_data import add_transaction, new_tag, synthetic_account

    home = settings.REPORTING_CURRENCY
    other = "EUR" if home != "EUR" else "USD"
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
        _manual_link(foreign.id, purchase.id)
        # 4000 pence of room is left: the 3500 cents of the manual link are another unit.
        credit = add_transaction(card, amount=4000, day=today, merchant=merchant)
        _run_stages(card.connection_id, ("refunds",))

        link = RefundLink.objects.filter(refund_txn=credit).first()
        assert link is not None, "the cross-currency manual link used up the purchase's room"
        assert (link.original_txn_id, link.method) == (purchase.id, "auto")
        assert RefundLink.objects.get(refund_txn=foreign).method == "manual"


def test_lock_as_refund_keeps_link_and_category_on_staging(sync_lock: None) -> None:
    import datetime as dt

    from django.utils import timezone

    from ledger.models import RefundLink, Transaction
    from ledger.services.review import set_kind
    from tests.acceptance.insights_data import (
        add_transaction,
        new_tag,
        synthetic_account,
        synthetic_category,
    )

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
        _run_stages(card.connection_id, FIRST_RUN)
        assert RefundLink.objects.filter(refund_txn=credit, original_txn=purchase).exists(), (
            "the credit was not linked before the lock"
        )

        set_kind(credit.id, "refund", require_pending=False)
        _run_stages(card.connection_id, SYNC_RUN)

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
    from tests.acceptance.insights_data import (
        add_transaction,
        new_tag,
        synthetic_account,
        synthetic_category,
    )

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
        _manual_link(credit.id, purchase.id)
        _run_stages(card.connection_id, FIRST_RUN)
        _run_stages(card.connection_id, SYNC_RUN)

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
        assert lines[category.id]["spent"] == {
            "amount": 3500,
            "currency": settings.REPORTING_CURRENCY,
        }, "the category's month spend did not net the hand-linked refund"
