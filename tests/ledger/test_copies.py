"""Finding and removing the extra rows pre-#210 reads of overlapping MT940 files left.

Each case books what a single import books today, then plants what the pre-#210
normaliser added for the same stored file, so the extras are known exactly.
"""

import base64
import io
import logging
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from django.conf import settings
from django.core.management import CommandError, call_command
from django.db.models import F, Sum

from connections.connectors.files.mt940 import Mt940Importer, parse_keeping_copies
from connections.domain.statements import Statement
from connections.models import Account, Connection, Institution, RawRecord
from ledger.models import Category, FlowKind, RefundLink, Transaction, TransferPair
from ledger.pipeline import StageContext
from ledger.services.copies import find_copies, remove_copies
from ledger.services.imports import ImportResult, import_statement
from ledger.services.normalise import normalise
from tests.acceptance.statements import NOW, plant_pre_210_rows
from tests.ledger.test_imports import held_sync_lock  # noqa: F401 (a fixture)

pytestmark = pytest.mark.django_db

FIXTURES = Path(__file__).parents[1] / "fixtures" / "mt940"
IN_ONE = (FIXTURES / "overlap_in_one.mt940").read_bytes()
SHIFTED = (FIXTURES / "overlap_shifted.mt940").read_bytes()
NOREF = (FIXTURES / "noref.mt940").read_bytes()
STATEMENT = (FIXTURES / "statement.mt940").read_bytes()
OVERLAP = (FIXTURES / "overlap.mt940").read_bytes()


def _import(data: bytes, name: str = "Bank", filename: str = "s.sta") -> ImportResult:
    return import_statement(filename=filename, data=data, new_institution=name, now=NOW)


def _rows(connection_id: int) -> list[tuple[Any, ...]]:
    """Every column normalise writes, plus the id, for the connection's rows."""
    return list(
        Transaction.objects.filter(account__connection_id=connection_id)
        .order_by("id")
        .values_list(
            "id",
            "dedupe_hash",
            "external_id",
            "booked_on",
            "amount",
            "currency",
            "description",
            "status",
        )
    )


def _total(connection_id: int) -> int:
    rows = Transaction.objects.filter(account__connection_id=connection_id)
    return int(rows.aggregate(total=Sum("amount"))["total"] or 0)


def _bookings(connection_id: int) -> list[tuple[date, int]]:
    rows = Transaction.objects.filter(account__connection_id=connection_id)
    return sorted(rows.values_list("booked_on", "amount"))


def _read_as_before_210(monkeypatch: pytest.MonkeyPatch) -> None:
    """From now until `monkeypatch.undo()`, MT940 files read keeping every copy."""

    def parse(self: Mt940Importer, data: bytes) -> Statement:
        return parse_keeping_copies(data)

    monkeypatch.setattr(Mt940Importer, "parse", parse)


# What a single import books today, and the copies the pre-#210 read added.
IN_ONE_BOOKINGS = [
    (date(2026, 10, 2), 250000),
    (date(2026, 10, 5), -4550),
    (date(2026, 10, 10), -30000),
    (date(2026, 10, 12), -1800),
]
SHIFTED_BOOKINGS = [
    (date(2026, 10, 2), 250000),
    (date(2026, 10, 5), -4550),
    (date(2026, 10, 5), -4550),
]
IN_ONE_EXTRAS = [(date(2026, 10, 5), -4550), (date(2026, 10, 10), -30000)]
SHIFTED_EXTRAS = [(date(2026, 10, 5), -4550)]
CASES = [
    (IN_ONE, IN_ONE_BOOKINGS, 213650, IN_ONE_EXTRAS),
    (SHIFTED, SHIFTED_BOOKINGS, 240900, SHIFTED_EXTRAS),
]
CASE_IDS = ["overlap_copies", "shifted_occurrence"]


@pytest.mark.parametrize(("data", "bookings", "total", "extras"), CASES, ids=CASE_IDS)
def test_planted_copies_are_found_and_removed(
    data: bytes, bookings: list[tuple[date, int]], total: int, extras: list[tuple[date, int]]
) -> None:
    result = _import(data)
    clean = _rows(result.connection_id)
    assert _bookings(result.connection_id) == bookings
    assert _total(result.connection_id) == total

    planted = plant_pre_210_rows(result.record_id)
    assert sorted(
        Transaction.objects.filter(id__in=planted).values_list("booked_on", "amount")
    ) == (extras)
    before = _rows(result.connection_id)

    report = find_copies()
    assert [(c.connection_id, sorted(c.ids), c.unreadable) for c in report.connections] == [
        (result.connection_id, sorted(planted), False)
    ]
    assert report.total == len(planted)
    assert _rows(result.connection_id) == before  # finding changes nothing

    removed = remove_copies(report)
    assert removed.counts["transactions"] == len(planted)
    assert _rows(result.connection_id) == clean
    assert _total(result.connection_id) == total

    # A later full re-normalise adds and changes nothing, and finds nothing more.
    counts = normalise(StageContext(since=date(2026, 9, 1)), today=NOW.date()).counts
    assert counts["changed"] == 0
    assert _rows(result.connection_id) == clean
    assert find_copies().total == 0


@pytest.mark.parametrize(("data", "bookings", "total", "extras"), CASES, ids=CASE_IDS)
def test_a_file_normalised_before_210_is_cleaned_to_a_single_import(
    monkeypatch: pytest.MonkeyPatch,
    data: bytes,
    bookings: list[tuple[date, int]],
    total: int,
    extras: list[tuple[date, int]],
) -> None:
    # The real history: the file was read keeping its copies, then normalised again
    # after #210, which books nothing new and leaves the copies where they are.
    _read_as_before_210(monkeypatch)
    result = _import(data)
    monkeypatch.undo()
    normalise(StageContext(since=date(2026, 9, 1)), today=NOW.date())
    assert _bookings(result.connection_id) == sorted(bookings + extras)

    report = find_copies()
    assert report.total == len(extras)
    remove_copies(report)

    assert _bookings(result.connection_id) == bookings
    assert _total(result.connection_id) == total
    after = _rows(result.connection_id)
    counts = normalise(StageContext(since=date(2026, 9, 1)), today=NOW.date()).counts
    assert counts["changed"] == 0
    assert _rows(result.connection_id) == after
    assert find_copies().total == 0


def test_rows_of_a_clean_import_are_never_found() -> None:
    for data, name in (
        (IN_ONE, "A"),
        (SHIFTED.replace(b"9300762011623852957", b"5604835012345678009"), "B"),
    ):
        _import(data, name)
    _import(NOREF.replace(b"9300762011623852957", b"4431999123000889012"), "C")
    assert find_copies().total == 0


def _repeated_in_one_statement() -> bytes:
    """`statement` with the bakery payment, reference and all, booked twice."""
    entry = b":61:2610051005D45,50NMSC0002//REF0002\nCARD PAYMENT\n:86:Corner Bakery Sampleton\n"
    return STATEMENT.replace(entry, entry * 2).replace(b"C261031CHF3149,85", b"C261031CHF3104,35")


@pytest.mark.parametrize(
    "data",
    [NOREF, _repeated_in_one_statement()],
    ids=["without_reference", "with_reference"],
)
def test_an_entry_repeated_on_purpose_in_one_statement_is_never_removed(data: bytes) -> None:
    result = _import(data)
    before = _rows(result.connection_id)
    assert plant_pre_210_rows(result.record_id) == []  # one statement reads the same either way

    report = find_copies()
    remove_copies(report)

    assert report.total == 0
    assert _rows(result.connection_id) == before


def test_a_repeat_on_purpose_survives_next_to_overlap_copies() -> None:
    # Two coffees in each of two overlapping statements are the same two coffees: the
    # second statement's two are the copies, and both coffees stay.
    entry = b":61:2610101010D300,00NTRF0003//REF0003\nSTANDING ORDER\n:86:Savings top-up\n"
    first = STATEMENT.replace(entry, entry * 2).replace(b"C261031CHF3149,85", b"C261031CHF2849,85")
    second = OVERLAP.replace(entry, entry * 2).replace(b"C261103CHF3137,85", b"C261103CHF2837,85")
    result = _import(first + second)
    standing = Transaction.objects.filter(amount=-30000)
    assert standing.count() == 2

    planted = plant_pre_210_rows(result.record_id)
    assert len(planted) == 2 + 2  # 0003 twice, 0004 and 0005 once each
    remove_copies(find_copies())

    assert standing.count() == 2
    assert not Transaction.objects.filter(id__in=planted).exists()


def test_rows_on_a_connection_without_mt940_files_are_left_alone() -> None:
    card = (FIXTURES.parent / "swisscard_csv" / "card.csv").read_bytes()
    cards = import_statement(filename="c.csv", data=card, new_institution="Card", now=NOW)
    # Copies on a connection whose only file is no longer an MT940 one: not this command's.
    result = _import(IN_ONE)
    plant_pre_210_rows(result.record_id)
    record = RawRecord.objects.get(id=result.record_id)
    record.payload = {**record.payload, "format": "swisscard_csv"}
    record.save(update_fields=["payload"])
    before = _rows(cards.connection_id) + _rows(result.connection_id)

    report = find_copies()
    remove_copies(report)

    assert report.connections == ()
    assert _rows(cards.connection_id) + _rows(result.connection_id) == before


def test_a_connection_with_a_file_that_no_longer_parses_is_skipped_whole() -> None:
    result = _import(IN_ONE)
    planted = plant_pre_210_rows(result.record_id)
    second = import_statement(
        filename="n.sta", data=NOREF, connection_id=result.connection_id, now=NOW
    )
    broken = RawRecord.objects.get(id=second.record_id)
    content = base64.b64encode(b":20:X\n").decode("ascii")
    broken.payload = {**broken.payload, "content_b64": content}
    broken.save(update_fields=["payload"])

    report = find_copies()
    remove_copies(report)

    [found] = report.connections
    assert (found.connection_id, found.unreadable, found.ids) == (result.connection_id, True, ())
    assert report.unreadable == 1
    assert Transaction.objects.filter(id__in=planted).count() == len(planted)


def test_find_is_limited_to_the_connections_named() -> None:
    first = _import(IN_ONE, "A")
    other = SHIFTED.replace(b"9300762011623852957", b"5604835012345678009")
    second = _import(other, "B")
    plant_pre_210_rows(first.record_id)
    shifted = plant_pre_210_rows(second.record_id)

    report = find_copies([second.connection_id])

    assert [(c.connection_id, list(c.ids)) for c in report.connections] == [
        (second.connection_id, shifted)
    ]


def _savings() -> Account:
    """A GBP savings account on a BankSync connection, outside any file connection."""
    institution = Institution.objects.create(
        name="Synthetic Savings", country="GB", connector_type="banksync"
    )
    connection = Connection.objects.create(institution=institution, status="active")
    return Account.objects.create(
        connection=connection, external_id="sav", name="Savings", type="savings", currency="CHF"
    )


def _convert_all() -> None:
    """Give every row a reporting amount, as the FX stage would, so transfers can pair them."""
    Transaction.objects.update(
        amount_reporting=F("amount"),
        reporting_currency=settings.REPORTING_CURRENCY,
        fx_rate=Decimal(1),
        fx_source="ecb",
    )


def test_a_transfer_pair_on_a_removed_copy_is_made_again_on_the_surviving_row() -> None:
    result = _import(IN_ONE)
    planted = plant_pre_210_rows(result.record_id)
    savings_in = Transaction.objects.create(
        account=_savings(),
        dedupe_hash="sav-1",
        booked_on=date(2026, 10, 10),
        amount=30000,
        currency="CHF",
    )
    _convert_all()
    copy = Transaction.objects.get(id__in=planted, amount=-30000)
    TransferPair.objects.create(
        out_txn=copy, in_txn=savings_in, confidence=Decimal("0.9"), method=TransferPair.Method.AUTO
    )

    removed = remove_copies(find_copies())

    pair = TransferPair.objects.get()
    kept = Transaction.objects.get(account__connection_id=result.connection_id, amount=-30000)
    assert (pair.out_txn_id, pair.in_txn_id) == (kept.id, savings_in.id)
    assert removed.counts["transfer_pairs"] == 1
    assert removed.transfers["pairs_created"] == 1
    kept.refresh_from_db()
    savings_in.refresh_from_db()
    # Classified again as the pair's legs: money moved into savings.
    assert (kept.flow_kind, savings_in.flow_kind) == (FlowKind.SAVING_INVESTING,) * 2


def test_a_refund_of_a_removed_copy_is_linked_again_to_the_surviving_purchase() -> None:
    result = _import(IN_ONE)
    planted = plant_pre_210_rows(result.record_id)
    copy = Transaction.objects.get(id__in=planted, amount=-4550)
    refund = Transaction.objects.create(
        account=copy.account,
        dedupe_hash="refund-1",
        # Weeks after the copy: the refunds stage must still reach it.
        booked_on=date(2026, 10, 30),
        amount=4550,
        currency="CHF",
        description=copy.description,
        merchant=copy.merchant,
    )
    _convert_all()
    RefundLink.objects.create(refund_txn=refund, original_txn=copy, method="auto")

    removed = remove_copies(find_copies())

    assert removed.counts["refund_links"] == 1
    kept = Transaction.objects.exclude(id__in=planted).get(amount=-4550)
    link = RefundLink.objects.get()
    assert (link.refund_txn_id, link.original_txn_id) == (refund.id, kept.id)
    assert removed.refunds["linked"] == 1
    refund.refresh_from_db()
    assert refund.flow_kind == FlowKind.REFUND


def _manual_pair(copy: Transaction) -> Transaction:
    """Pair `copy` by hand with a savings leg on another connection. Returns that leg."""
    savings_in = Transaction.objects.create(
        account=_savings(),
        dedupe_hash="sav-manual",
        booked_on=copy.booked_on,
        amount=-copy.amount,
        currency=copy.currency,
    )
    TransferPair.objects.create(
        out_txn=copy, in_txn=savings_in, confidence=Decimal(1), method=TransferPair.Method.MANUAL
    )
    return savings_in


def _manual_category(copy: Transaction) -> None:
    category = Category.objects.create(name="Copies test manual")
    Transaction.objects.filter(id=copy.id).update(
        category=category, category_source=Transaction.CategorySource.MANUAL
    )


def _manual_refund(copy: Transaction) -> None:
    refund = Transaction.objects.create(
        account=copy.account,
        dedupe_hash="refund-manual",
        booked_on=date(2026, 10, 30),
        amount=-copy.amount,
        currency=copy.currency,
    )
    RefundLink.objects.create(refund_txn=refund, original_txn=copy, method="manual")


@pytest.mark.parametrize(
    "edit",
    [
        _manual_pair,
        _manual_category,
        _manual_refund,
        lambda copy: Transaction.objects.filter(id=copy.id).update(flow_kind_locked=True),
        lambda copy: Transaction.objects.filter(id=copy.id).update(trip_locked=True),
    ],
    ids=["manual_pair", "manual_category", "manual_refund", "kind_locked", "trip_locked"],
)
def test_a_copy_eddie_edited_by_hand_is_held_not_removed(edit: Any) -> None:
    result = _import(IN_ONE)
    planted = plant_pre_210_rows(result.record_id)
    copy = Transaction.objects.get(id__in=planted, amount=-30000)
    other = Transaction.objects.get(id__in=planted, amount=-4550)
    edit(copy)
    pairs = list(TransferPair.objects.values_list("id", "out_txn_id", "in_txn_id", "method"))
    links = list(RefundLink.objects.values_list("id", "refund_txn_id", "original_txn_id"))

    report = find_copies()
    removed = remove_copies(report)

    [found] = report.connections
    assert (list(found.ids), list(found.held)) == ([other.id], [copy.id])
    assert (report.total, report.held) == (1, 1)
    assert removed.counts["transactions"] == 1
    assert Transaction.objects.filter(id=copy.id).exists()
    assert not Transaction.objects.filter(id=other.id).exists()
    # Eddie's pair and link are his: neither goes, nor is replaced.
    assert list(
        TransferPair.objects.filter(method="manual").values_list(
            "id", "out_txn_id", "in_txn_id", "method"
        )
    ) == [p for p in pairs if p[3] == "manual"]
    assert list(RefundLink.objects.values_list("id", "refund_txn_id", "original_txn_id")) == links


def test_a_copy_edited_by_hand_after_the_report_is_still_kept() -> None:
    result = _import(IN_ONE)
    planted = plant_pre_210_rows(result.record_id)
    report = find_copies()
    copy = Transaction.objects.get(id__in=planted, amount=-30000)
    _manual_category(copy)

    removed = remove_copies(report)

    assert removed.counts["transactions"] == 1
    assert Transaction.objects.filter(id=copy.id).exists()


def test_remove_locks_the_copies_before_checking_them_for_manual_edits(
    django_assert_max_num_queries: Any,
) -> None:
    # An admin pair or link inserted mid-run must wait for the delete, or be seen by it.
    result = _import(IN_ONE)
    planted = plant_pre_210_rows(result.record_id)

    with django_assert_max_num_queries(1000) as queries:
        remove_copies(find_copies())

    sql = [query["sql"] for query in queries.captured_queries]
    locked = next(i for i, text in enumerate(sql) if "FOR UPDATE" in text)
    deleted = next(i for i, text in enumerate(sql) if text.startswith("DELETE"))
    assert locked < deleted
    assert all(str(txn_id) in sql[locked] for txn_id in planted)


def test_a_copy_with_only_automatic_state_is_still_removed() -> None:
    result = _import(IN_ONE)
    planted = plant_pre_210_rows(result.record_id)
    copy = Transaction.objects.get(id__in=planted, amount=-4550)
    category = Category.objects.create(name="Copies test model")
    Transaction.objects.filter(id=copy.id).update(
        category=category,
        category_source=Transaction.CategorySource.MODEL,
        flow_kind=FlowKind.SPEND,
        needs_review=True,
        review_reason=Transaction.ReviewReason.TRANSFER_AMBIGUOUS,
    )

    report = find_copies()
    remove_copies(report)

    assert report.held == 0
    assert not Transaction.objects.filter(id__in=planted).exists()


def test_remove_with_nothing_found_does_nothing() -> None:
    _import(IN_ONE)
    removed = remove_copies(find_copies())
    assert removed.counts == {"transactions": 0, "transfer_pairs": 0, "refund_links": 0}
    assert (removed.transfers, removed.flow_kind, removed.refunds) == ({}, {}, {})


def _command(*args: str) -> str:
    out = io.StringIO()
    call_command("mt940_copies", *args, stdout=out)
    return out.getvalue()


def _planted_pair() -> tuple[ImportResult, list[int], ImportResult, list[int]]:
    """Both cases on their own connections, each with its planted copies."""
    first = _import(IN_ONE, "A")
    second = _import(SHIFTED.replace(b"9300762011623852957", b"5604835012345678009"), "B")
    return first, plant_pre_210_rows(first.record_id), second, plant_pre_210_rows(second.record_id)


def test_the_command_only_reports_unless_told_to_apply() -> None:
    first, _, second, _ = _planted_pair()
    before = _rows(first.connection_id) + _rows(second.connection_id)

    out = _command()

    assert out.splitlines() == [
        f"connection={first.connection_id} files=1 copies=2 held=0 unreadable=False",
        f"connection={second.connection_id} files=1 copies=1 held=0 unreadable=False",
        "total connections=2 copies=3 held=0 unreadable=0",
        "report only: nothing was removed (run with --apply to remove them)",
    ]
    assert _rows(first.connection_id) + _rows(second.connection_id) == before


def test_the_command_applies_to_the_connections_named() -> None:
    first, _, second, shifted = _planted_pair()

    out = _command("--connection", str(first.connection_id), "--apply")

    lines = out.splitlines()
    assert lines[:2] == [
        f"connection={first.connection_id} files=1 copies=2 held=0 unreadable=False",
        "total connections=1 copies=2 held=0 unreadable=0",
    ]
    assert lines[2] == "removed transactions=2 transfer_pairs=0 refund_links=0"
    assert lines[3].startswith("transfers pairs_created=0 ")
    assert lines[4].startswith("flow_kind classified=")
    assert lines[5].startswith("refunds linked=0 ")
    assert _bookings(first.connection_id) == IN_ONE_BOOKINGS
    assert _total(first.connection_id) == 213650
    assert Transaction.objects.filter(id__in=shifted).count() == 1  # not named, so kept

    _command("--connection", str(second.connection_id), "--connection", "0", "--apply")
    assert _bookings(second.connection_id) == SHIFTED_BOOKINGS
    assert _total(second.connection_id) == 240900


def test_the_command_logs_counts_only(caplog: pytest.LogCaptureFixture) -> None:
    _planted_pair()
    with caplog.at_level(logging.INFO):
        _command("--apply")
    text = " ".join(record.getMessage() for record in caplog.records)
    for content in ("Bakery", "bakery", "4550", "45.50", "45,50", "30000", "Savings"):
        assert content not in text


def test_the_command_refuses_to_apply_while_a_sync_runs(request: pytest.FixtureRequest) -> None:
    _, in_one, _, _ = _planted_pair()
    request.getfixturevalue("held_sync_lock")  # another session's sync starts now

    with pytest.raises(CommandError, match="sync"):
        _command("--apply")

    assert Transaction.objects.filter(id__in=in_one).count() == 2


def test_the_command_says_why_it_kept_a_copy_eddie_edited() -> None:
    first, in_one, _, _ = _planted_pair()
    copy = Transaction.objects.get(id__in=in_one, amount=-30000)
    _manual_pair(copy)

    lines = _command("--apply").splitlines()

    assert f"connection={first.connection_id} files=1 copies=1 held=1 unreadable=False" in lines
    assert "total connections=2 copies=2 held=1 unreadable=0" in lines
    assert (
        "kept 1 copies because they carry manual edits (a pair, refund link, category or "
        "lock); resolve them by hand" in lines
    )
    assert "removed transactions=2 transfer_pairs=0 refund_links=0" in lines
    assert Transaction.objects.filter(id=copy.id).exists()


def test_the_command_prints_every_stage_line_even_with_nothing_removed() -> None:
    _import(IN_ONE)
    lines = _command("--apply").splitlines()
    assert lines[-4:] == [
        "removed transactions=0 transfer_pairs=0 refund_links=0",
        "transfers (not run)",
        "flow_kind (not run)",
        "refunds (not run)",
    ]
