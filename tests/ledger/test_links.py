from ledger.domain.links import Leg, refund_link_errors, transfer_pair_errors


def test_valid_transfer_has_no_errors() -> None:
    assert transfer_pair_errors(Leg(1, -5000), Leg(2, 5000)) == []


def test_transfer_legs_must_be_on_different_accounts() -> None:
    assert transfer_pair_errors(Leg(1, -5000), Leg(1, 5000))


def test_transfer_out_leg_must_be_negative() -> None:
    assert transfer_pair_errors(Leg(1, 5000), Leg(2, 5000))
    assert transfer_pair_errors(Leg(1, 0), Leg(2, 5000))


def test_transfer_in_leg_must_be_positive() -> None:
    assert transfer_pair_errors(Leg(1, -5000), Leg(2, -5000))
    assert transfer_pair_errors(Leg(1, -5000), Leg(2, 0))


def test_transfer_reports_every_problem() -> None:
    assert len(transfer_pair_errors(Leg(1, 5000), Leg(1, -5000))) == 3


def test_refund_must_be_positive_and_original_negative() -> None:
    assert refund_link_errors(Leg(1, 500), Leg(1, -2000)) == []
    assert refund_link_errors(Leg(1, -500), Leg(1, -2000))
    assert refund_link_errors(Leg(1, 0), Leg(1, -2000))
    assert refund_link_errors(Leg(1, 500), Leg(1, 2000))
    assert len(refund_link_errors(Leg(1, -500), Leg(1, 2000))) == 2


def test_leg_uses_slots_so_unknown_attributes_are_refused() -> None:
    # Architecture §12: domain dataclasses are frozen=True, slots=True.
    leg = Leg(account_id=1, amount=-500)
    assert not hasattr(leg, "__dict__")
    assert Leg.__slots__ == ("account_id", "amount")
