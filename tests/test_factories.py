"""The shared factories make rows the database accepts, and never collide with each other."""

from typing import Any

import pytest
from django.db.models import Model

from tests import factories as f

pytestmark = pytest.mark.django_db

EVERY_FACTORY: list[Any] = [
    f.InstitutionFactory,
    f.ConnectionFactory,
    f.AccountFactory,
    f.BalanceSnapshotFactory,
    f.RawRecordFactory,
    f.CategoryFactory,
    f.TripFactory,
    f.FxRateFactory,
    f.ResidenceFactory,
    f.TransactionFactory,
    f.TransferPairFactory,
    f.RefundLinkFactory,
    f.BudgetFactory,
    f.SubscriptionFactory,
    f.ManualValuationFactory,
    f.DebtTermsFactory,
    f.DeviceFactory,
    f.NotificationFactory,
    f.JobRunFactory,
    f.SyncRequestFactory,
    f.UserFactory,
    f.RefreshTokenFactory,
]


@pytest.mark.parametrize("factory", EVERY_FACTORY, ids=lambda x: x.__name__)
def test_two_rows_from_each_factory_both_save(factory: Any) -> None:
    first: Model = factory.create()
    second: Model = factory.create()
    first.full_clean()
    assert first.pk != second.pk


def test_every_model_has_a_factory() -> None:
    models = {fac._meta.model for fac in EVERY_FACTORY} | {f.RuleFactory._meta.model}
    from tests.test_models import our_models

    assert set(our_models()) <= models


def test_a_transaction_takes_its_accounts_currency() -> None:
    txn = f.TransactionFactory.create(account=f.AccountFactory.create(currency="EUR"))
    assert txn.currency == "EUR"


def test_a_transfer_pairs_two_accounts_and_a_refund_stays_in_one() -> None:
    pair = f.TransferPairFactory.create()
    assert pair.out_txn.account_id != pair.in_txn.account_id
    assert pair.out_txn.amount == -pair.in_txn.amount
    pair.full_clean()

    link = f.RefundLinkFactory.create()
    assert link.refund_txn.account_id == link.original_txn.account_id
    link.full_clean()


def test_a_converted_transaction_carries_its_own_amount_as_the_reporting_amount() -> None:
    txn = f.TransactionFactory.create(converted=True, amount=-250)
    txn.refresh_from_db()
    assert (txn.amount_reporting, txn.reporting_currency, txn.fx_source) == (-250, "GBP", "none")
    assert f.TransactionFactory.create().amount_reporting is None


def test_a_user_has_no_usable_password() -> None:
    assert not f.UserFactory.create().has_usable_password()


def test_generated_account_ids_never_clash_with_hand_picked_ones() -> None:
    # Tests hand-pick ids like "acc-1"; the factory's sequence must not reach them.
    f.AccountFactory.reset_sequence(0)  # type: ignore[no-untyped-call]  # factory_boy is untyped here
    picked = f.AccountFactory.create(external_id="acc-1")
    f.AccountFactory.create(connection=picked.connection)
    f.AccountFactory.create(connection=picked.connection)
