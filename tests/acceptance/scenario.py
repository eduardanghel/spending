"""The synthetic month (plan task 3.5), and the checks run against it.

Five throwaway banks are served through the real BankSync connector on a mock transport,
run through every sync stage, and deleted afterwards. The staging acceptance tests and
CI's `tests/test_scenario_harness.py` both use this module, so the two can't drift.

The acceptance suite sets Django up in a fixture, after this module is imported, so
Django models, connectors and stages are only imported inside functions.
"""

from __future__ import annotations

import json
import logging
import re
import uuid
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal
from functools import reduce
from operator import or_
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx
import pytest

if TYPE_CHECKING:
    from django.db.models import Model, QuerySet

    from connections.connectors.banksync import BankSyncClient, BankSyncConnector
    from connections.models import Connection
    from ledger.pipeline import Stage, StageContext, StageResult

SCENARIO_DIR = Path(__file__).parent / "fixtures" / "banksync_month"
# Every scenario connection's external_id starts with this, so live checks can skip them.
CONNECTION_PREFIX = "acceptance-"
LOCK_WAIT_SECONDS = 600
PAGE_SIZE = 8  # small enough that the busiest account is served over two pages
# Expected-row keys that aren't columns of the row they describe.
_NOT_COLUMNS = frozenset({"row", "account", "as_of"})
# Columns that change on every write, so a rerun can't be expected to keep them.
_VOLATILE = frozenset({"created_at", "updated_at"})
_NUMBER_MARK = re.compile(r'"@@number:([-+0-9.Ee]+)@@"')


def _load(path: Path) -> dict[str, Any]:
    data: dict[str, Any] = json.loads(path.read_text(), parse_float=Decimal)
    return data


def load_expected(path: Path) -> dict[str, Any]:
    return _load(path)


def banksync_json(body: Any) -> bytes:
    """JSON with every Decimal written as a bare number, the way BankSync sends amounts."""

    def mark(value: Any) -> Any:
        if isinstance(value, Decimal):
            return f"@@number:{value}@@"
        if isinstance(value, dict):
            return {k: mark(v) for k, v in value.items()}
        if isinstance(value, list):
            return [mark(v) for v in value]
        return value

    return _NUMBER_MARK.sub(r"\1", json.dumps(mark(body))).encode()


def fx_rates(data: Mapping[str, Any]) -> dict[tuple[date, str], Decimal]:
    """The seeded rates into `fx_quote_currency`: every weekday of each range, per currency."""
    rates: dict[tuple[date, str], Decimal] = {}
    for span in data["fx_rates"]:
        day, last = date.fromisoformat(span["from"]), date.fromisoformat(span["to"])
        while day <= last:
            if day.weekday() < 5:
                for currency, rate in span["rates"].items():
                    rates[day, currency] = Decimal(rate)
            day += timedelta(days=1)
    return rates


def _scenario_rows(
    connection_ids: Sequence[int],
    institution_ids: Sequence[int],
    rates: Mapping[tuple[date, str], Decimal],
) -> dict[str, QuerySet[Any]]:
    """Every row the scenario can leave behind, in the order they must be deleted."""
    from django.db.models import Q

    from connections.models import Account, BalanceSnapshot, Connection, Institution, RawRecord
    from ledger.models import RefundLink, Transaction, TransferPair, Trip
    from notify.models import Notification

    txns = Transaction.objects.filter(account__connection_id__in=connection_ids)
    # Trips go before their rows: once the rows are gone, nothing ties a trip to the scenario.
    other_trips = (
        Transaction.objects.exclude(account__connection_id__in=connection_ids)
        .filter(trip__isnull=False)
        .values("trip_id")
    )
    notes = [Q(dedupe_key__startswith=f"sync_issue:{cid}:") for cid in connection_ids]
    return {
        "transfer_pairs": TransferPair.objects.filter(Q(out_txn__in=txns) | Q(in_txn__in=txns)),
        "refund_links": RefundLink.objects.filter(
            Q(refund_txn__in=txns) | Q(original_txn__in=txns)
        ),
        # Only auto trips, and only those holding nothing but the scenario's rows.
        "trips": Trip.objects.filter(
            source=Trip.Source.AUTO, id__in=txns.values("trip_id")
        ).exclude(id__in=other_trips),
        "transactions": txns,
        "snapshots": BalanceSnapshot.objects.filter(account__connection_id__in=connection_ids),
        "raw_records": RawRecord.objects.filter(connection_id__in=connection_ids),
        "notifications": (
            Notification.objects.filter(reduce(or_, notes))
            if notes
            else Notification.objects.none()
        ),
        "accounts": Account.objects.filter(connection_id__in=connection_ids),
        "connections": Connection.objects.filter(id__in=connection_ids),
        "institutions": Institution.objects.filter(id__in=institution_ids),
        "fx_rates": _fx_rows(rates),
    }


INSTITUTION_PREFIX = "Acceptance "


def _delete_stale_runs(data: Mapping[str, Any]) -> None:
    """Delete what a killed earlier run left: only connections and banks matching both prefixes.

    The Residence such a run may have made goes too: by its marker, or for a run older
    than the marker, by its date and country next to the stale banks. Left behind, it
    would pass for Eddie's and give staging a home it never had.
    """
    from connections.models import Connection, Institution
    from ledger.models import Residence

    stale = Connection.objects.filter(
        external_id__startswith=CONNECTION_PREFIX,
        institution__connector_type="banksync",
        institution__name__startswith=INSTITUTION_PREFIX,
    )
    connection_ids = list(stale.values_list("id", flat=True))
    institution_ids = list(stale.values_list("institution_id", flat=True).distinct())
    _delete_marked_residences(data)
    if not connection_ids:
        return
    # No institution ids and no rates: the banks go below, the stale rates in `scenario`.
    for rows in _scenario_rows(connection_ids, [], {}).values():
        rows.delete()
    # A bank that somehow holds another connection stays, rather than lose that connection.
    Institution.objects.filter(id__in=institution_ids, connections__isnull=True).delete()
    Residence.objects.filter(since=data["since"], country=data["home"]).delete()


def _fx_rows(rates: Mapping[tuple[date, str], Decimal]) -> QuerySet[Any]:
    from ledger.models import FxRate

    return FxRate.objects.filter(date__in={d for d, _ in rates}, currency__in={c for _, c in rates})


# A Residence the scenario makes is marked by an institution of this name, created in the
# same transaction, whose `notes` hold the Residence's id. A run killed before its banks
# exist still leaves the marker, so the next run can tell its Residence from Eddie's.
RESIDENCE_MARKER = "Scenario residence "


def _residence_markers() -> QuerySet[Any]:
    from connections.models import Institution

    return Institution.objects.filter(
        name__startswith=RESIDENCE_MARKER,
        connector_type="manual",
        connections__isnull=True,
    )


def _marked_residences(data: Mapping[str, Any]) -> QuerySet[Any]:
    """The Residences the markers name, if they still have the date and home the scenario
    gives them. One Eddie has since edited is never matched."""
    from ledger.models import Residence

    notes = _residence_markers().values_list("notes", flat=True)
    ids = [int(n) for n in notes if n.isdigit()]
    return Residence.objects.filter(id__in=ids, since=data["since"], country=data["home"])


def _delete_marked_residences(data: Mapping[str, Any]) -> None:
    from django.db import transaction

    with transaction.atomic():
        _marked_residences(data).delete()
        _residence_markers().delete()


def _ensure_home(data: Mapping[str, Any], run_id: str) -> int | None:
    """Make sure the home on every scenario day is `data["home"]`, without changing Eddie's.

    When no Residence covers any of the days, one is made from the first day, marked, and
    its id returned for the cleanup to delete. When one does but says another country, the
    scenario's expected trips can't hold, so it fails rather than guess.
    """
    from django.db import transaction

    from connections.models import Institution
    from ledger.models import Residence

    since, until = date.fromisoformat(data["since"]), date.fromisoformat(data["until"])
    found = list(Residence.objects.filter(since__lte=until).values_list("since", "country"))
    if not found:
        with transaction.atomic():
            made = Residence.objects.create(country=data["home"], since=since)
            Institution.objects.create(
                name=f"{RESIDENCE_MARKER}{run_id}", connector_type="manual", notes=str(made.id)
            )
        return made.id
    on_first = max((r for r in found if r[0] <= since), default=None)
    homes = {country for day, country in found if day > since}
    homes.add(on_first[1] if on_first else "none")
    if homes != {data["home"]}:
        pytest.fail(
            f"the staging Residence rows give {sorted(homes)} as the home over {since} to "
            f"{until}; the scenario's trips need {data['home']} on every day"
        )
    return None


def _settle_shared_trips(trip_ids: set[int]) -> None:
    """Give each auto trip that kept other rows the extent the next unscoped sync would.

    Once the scenario's rows are gone, a trip shared with other rows still has the dates and
    countries they gave it. The next sync would put that right and count it as its own
    work. So the trips stage runs over everything in a transaction, the shared trips' new
    values are read, and the run is rolled back. Only those trips are then written.
    """
    from django.db import transaction

    from ledger.models import Trip
    from ledger.pipeline import StageContext
    from ledger.stages import TripsStage

    shared = Trip.objects.filter(
        id__in=trip_ids, source=Trip.Source.AUTO, transactions__isnull=False
    ).distinct()
    if not shared.exists():
        return
    columns = ("name", "auto_name", "start", "end", "countries", "source")
    with transaction.atomic():
        TripsStage().run(StageContext())
        # A trip the run would delete stays as it is: deleting other rows' trip isn't ours.
        settled = list(Trip.objects.filter(id__in=shared.values("id")).values("id", *columns))
        transaction.set_rollback(True)
    for values in settled:
        Trip.objects.filter(id=values.pop("id")).update(**values)


@dataclass
class Scenario:
    connection_ids: tuple[int, ...]
    account_ids: dict[str, int]  # scenario key ("A".."E") -> Account.id
    canary: str  # "ZZCANARY" + uuid hex, substituted into "{canary}"
    institution_ids: tuple[int, ...] = ()
    _data: dict[str, Any] = field(default_factory=dict, repr=False)
    _banks: dict[str, str] = field(default_factory=dict, repr=False)  # bank id -> key
    _later: list[Stage] = field(default_factory=list, repr=False)
    _serving: int = field(default=0, repr=False)
    _client: BankSyncClient | None = field(default=None, repr=False)
    # Every trip that held a scenario row when the cleanup began.
    _trip_ids: set[int] = field(default_factory=set, repr=False)
    # The Residence the scenario made because staging had none for its days, if it did.
    _residence_id: int | None = field(default=None, repr=False)

    @property
    def ctx(self) -> StageContext:
        from ledger.pipeline import StageContext

        return StageContext(
            connection_ids=self.connection_ids,
            since=date.fromisoformat(self._data["since"]),
            until=date.fromisoformat(self._data["until"]),
        )

    def run_round(self, n: int) -> list[StageResult]:
        """Ingest round `n` through the mock BankSync, then run every later stage."""
        from ledger.stages import IngestStage

        if str(n) not in self._data["balances"]:
            raise ValueError(f"the scenario has no round {n}")
        self._serving = n
        ingested = IngestStage(factory_for=self._connector_for).run(self.ctx)
        return [ingested, *self.rerun_stages()]

    def rerun_stages(self) -> list[StageResult]:
        """Every stage after ingest, over the same window."""
        ctx = self.ctx
        results = []
        for stage in self._later:
            results.append(stage.run(ctx))
            if stage.name == "normalise":
                self._write_countries()
        return results

    def _write_countries(self) -> None:
        """Put each row's `country` on its stored row, as normalise would from a location.

        BankSync sends no location, so the mock never does either. Without a country no
        row is ever foreign, and the trips stage would have nothing to find.
        """
        from ledger.models import Transaction

        for row in self._data["transactions"]:
            if "country" in row:
                Transaction.objects.filter(
                    account_id=self.account_ids[row["account"]], external_id=row["id"]
                ).update(country=row["country"])

    def _connector_for(self, connection: Connection) -> BankSyncConnector:
        from connections.connectors.banksync import BankSyncClient, BankSyncConnector

        if self._client is None:
            http = httpx.Client(
                base_url=BankSyncClient.BASE_URL, transport=httpx.MockTransport(self._handle)
            )
            self._client = BankSyncClient(
                http, "scenario-key", requests_per_minute=60_000, sleep=lambda _: None
            )
        return BankSyncConnector(self._client, connection.external_id)

    def _handle(self, request: httpx.Request) -> httpx.Response:
        parts = request.url.path.strip("/").split("/")
        key = self._banks.get(parts[2]) if len(parts) >= 4 else None
        if request.method != "GET" or parts[:2] != ["v1", "banks"] or key is None:
            return httpx.Response(404, json={"success": False})
        account = self._data["accounts"][key]
        body: dict[str, Any] | None = None
        if parts[3:] == ["accounts"]:
            listed = {
                "id": account["external_id"],
                "accountName": account["name"],
                "accountType": account["accountType"],
                "currency": account["currency"],
            }
            body = {"success": True, "data": [listed]}
        elif parts[3:] == ["accounts", account["external_id"], "transactions"]:
            body = self._page(key, parts[2], request.url.params)
        elif parts[3:] == ["accounts", account["external_id"], "balances"]:
            body = {"success": True, "data": self._balance(key)}
        if body is None:
            return httpx.Response(404, json={"success": False})
        return httpx.Response(
            200, content=banksync_json(body), headers={"Content-Type": "application/json"}
        )

    def _page(self, key: str, bank_id: str, params: httpx.QueryParams) -> dict[str, Any]:
        since, until = date.fromisoformat(params["from"]), date.fromisoformat(params["to"])
        rows = [
            self._wire(row, bank_id)
            for row in self._data["transactions"]
            if row["account"] == key
            and self._serving in row.get("rounds", (1, 2))
            and since <= date.fromisoformat(row["date"]) <= until
        ]
        offset = int(params.get("cursor", "page-0").removeprefix("page-"))
        end = offset + PAGE_SIZE
        more = end < len(rows)
        meta = {
            "count": len(rows[offset:end]),
            "hasMore": more,
            "cursor": f"page-{end}" if more else None,
        }
        return {"success": True, "data": rows[offset:end], "meta": meta}

    def _wire(self, row: Mapping[str, Any], bank_id: str) -> dict[str, Any]:
        """One BankSync row: money out is a negative amount and a positive debitAmount."""
        account = self._data["accounts"][row["account"]]
        amount: Decimal = row["amount"]
        wire: dict[str, Any] = {
            "id": row["id"],
            "date": row["date"],
            "description": row["description"].replace("{canary}", self.canary),
            "amount": amount,
            "debitAmount": -amount if amount < 0 else 0,
            "creditAmount": amount if amount > 0 else 0,
            "currency": account["currency"],
            "type": row.get("type", "debit" if amount < 0 else "credit"),
            "pending": row.get("pending", False),
            "accountId": account["external_id"],
            "bankId": bank_id,
        }
        if "merchantName" in row:
            wire["merchantName"] = row["merchantName"]
        if "pendingTransactionId" in row:
            wire["pendingTransactionId"] = row["pendingTransactionId"]
        return wire

    def _balance(self, key: str) -> dict[str, Any]:
        """A card's balance is reported as a positive amount owed, as BankSync does."""
        reported = self._data["balances"][str(self._serving)]
        return {
            "amount": reported["amounts"][key],
            "currency": self._data["accounts"][key]["currency"],
            "balanceAsOf": reported["as_of"],
            "retrievedAt": f"{reported['as_of']}T06:00:00Z",
        }


def no_network_fx() -> Stage:
    """An FX stage whose transport fails the test if called: the seeded rates must suffice."""
    from ledger.stages import FxStage

    def refuse(request: httpx.Request) -> httpx.Response:
        pytest.fail(
            f"the scenario's FX stage tried the network: {request.method} {request.url.path}"
        )

    def factory() -> httpx.Client:
        return httpx.Client(base_url="https://fx.invalid", transport=httpx.MockTransport(refuse))

    return FxStage(http_factory=factory)


class NoModelCategorise:
    """The categorise stage with the model switched off, so no run calls the LLM.

    Rows no rule matches go straight to review, as they do wherever the model is off. The
    scenario's expected values hold either way: they check kinds and review reasons, which
    the model never sets. `runs` counts how often the stage ran on this factory.
    """

    name = "categorise"

    def __init__(self) -> None:
        from ledger.stages import CategoriseStage

        self.runs = 0
        self._stage = CategoriseStage(categoriser_factory=self._no_model)

    def _no_model(self) -> None:
        self.runs += 1

    def run(self, ctx: StageContext) -> StageResult:
        return self._stage.run(ctx)


# Categorise counts that only move when a model was built and asked.
_MODEL_CALL_COUNTS = ("model_applied", "model_review", "model_failed", "bad_answer", "deferred")


def model_use(results: Sequence[StageResult]) -> list[str]:
    """Each categorise run's counts that show a model was asked. Empty when none was."""
    return [
        f"{name}={r.counts[name]}"
        for r in results
        if r.name == "categorise"
        for name in _MODEL_CALL_COUNTS
        if r.counts.get(name)
    ]


def reporting_mismatch(path: Path) -> str | None:
    """Why the scenario's expected values can't apply here, or None when they can."""
    from django.conf import settings

    seeded = _load(path)["fx_quote_currency"]
    if seeded == settings.REPORTING_CURRENCY:
        return None
    return (
        f"the scenario's rates and expected values are in {seeded}, "
        f"but REPORTING_CURRENCY is {settings.REPORTING_CURRENCY}"
    )


@contextmanager
def _quiet_httpx() -> Iterator[None]:
    """httpx logs each request at INFO; on staging the mocked URLs would read as real calls."""
    logger = logging.getLogger("httpx")
    level = logger.level
    logger.setLevel(logging.WARNING)
    try:
        yield
    finally:
        logger.setLevel(level)


@contextmanager
def scenario(
    path: Path, *, stage_overrides: Mapping[str, Stage] | None = None
) -> Iterator[Scenario]:
    """Create the scenario's banks under the sync lock, and delete everything on the way out.

    `stage_overrides` swaps a later stage for another by name, for example an FX stage
    whose transport fails the test if it's called. Categorise always builds no model
    unless overridden: the synthetic merchants are never worth a paid, flaky model call.

    The live sync (the `acceptance_sync` fixture) must never run while this is open: its
    discovery would revoke the scenario's connections, which BankSync doesn't know. Today
    that's guaranteed because the session fixture first runs in `test_banksync_live.py`,
    which sorts before `test_scenario.py`.
    """
    from connections.models import Account, Connection, Institution
    from ledger.models import FxRate, Transaction
    from ops.locks import job_lock
    from ops.stages import SYNC_STAGES

    overrides: dict[str, Stage] = {"categorise": NoModelCategorise(), **(stage_overrides or {})}
    if unknown := sorted(overrides.keys() - {s.name for s in SYNC_STAGES}):
        raise ValueError(f"no sync stage named {unknown}")
    later = [overrides.get(s.name, s) for s in SYNC_STAGES if s.name != "ingest"]
    data = _load(path)
    rates = fx_rates(data)
    run_id = uuid.uuid4().hex
    with _quiet_httpx(), job_lock("sync", wait_seconds=LOCK_WAIT_SECONDS) as got:
        if not got:
            pytest.fail(
                f"another sync held the job lock for {LOCK_WAIT_SECONDS}s; the scenario "
                "can't run alongside it"
            )
        institution_ids: list[int] = []
        connection_ids: list[int] = []
        sc: Scenario | None = None
        residence_id: int | None = None
        trip_ids: set[int] = set()
        error: BaseException | None = None
        try:
            # Left by a run that died before its cleanup. No real rate is dated 2010.
            _delete_stale_runs(data)
            _fx_rows(rates).delete()
            residence_id = _ensure_home(data, run_id)
            FxRate.objects.bulk_create(
                FxRate(
                    date=day, currency=currency, quote_currency=data["fx_quote_currency"], rate=rate
                )
                for (day, currency), rate in rates.items()
            )
            account_ids: dict[str, int] = {}
            banks: dict[str, str] = {}
            for key, spec in data["accounts"].items():
                institution = Institution.objects.create(
                    name=f"Acceptance {key} {run_id}",
                    country=spec["country"],
                    connector_type="banksync",
                )
                institution_ids.append(institution.id)
                connection = Connection.objects.create(
                    institution=institution,
                    status=Connection.Status.PENDING,
                    external_id=f"{CONNECTION_PREFIX}{run_id}-{key}",
                )
                connection_ids.append(connection.id)
                banks[connection.external_id] = key
                account_ids[key] = Account.objects.create(
                    connection=connection,
                    external_id=spec["external_id"],
                    name=spec["name"],
                    type=spec["type"],
                    currency=spec["currency"],
                    history_start=date.fromisoformat(data["history_start"]),
                ).id
            sc = Scenario(
                connection_ids=tuple(connection_ids),
                account_ids=account_ids,
                canary=f"ZZCANARY{run_id}",
                institution_ids=tuple(institution_ids),
                _data=data,
                _banks=banks,
                _later=later,
                _residence_id=residence_id,
            )
            yield sc
        except BaseException as exc:
            error = exc
            raise
        finally:

            def held_trips() -> None:
                trip_ids.update(
                    Transaction.objects.filter(
                        account__connection_id__in=connection_ids, trip__isnull=False
                    ).values_list("trip_id", flat=True)
                )
                if sc is not None:
                    sc._trip_ids.update(trip_ids)

            steps: list[tuple[str, Callable[[], object]]] = [("find held trips", held_trips)]
            steps += [
                (f"delete {kind}", rows.delete)
                for kind, rows in _scenario_rows(connection_ids, institution_ids, rates).items()
            ]
            if residence_id is not None:
                rid = residence_id
                steps.append(("delete residence", lambda: _delete_home(rid)))
            # After the Residence goes, so the trips are judged as the next sync will judge them.
            steps.append(("settle shared trips", lambda: _settle_shared_trips(trip_ids)))
            _report_cleanup(_run_each(steps), error)


def _delete_home(residence_id: int) -> None:
    """Delete the Residence the run made, and its marker with it."""
    from django.db import transaction

    from ledger.models import Residence

    with transaction.atomic():
        Residence.objects.filter(id=residence_id).delete()
        _residence_markers().filter(notes=str(residence_id)).delete()


def _run_each(steps: Sequence[tuple[str, Callable[[], object]]]) -> list[tuple[str, Exception]]:
    """Run every step, even after one fails, and return each failure with its step's name."""
    failures: list[tuple[str, Exception]] = []
    for name, step in steps:
        try:
            step()
        except Exception as exc:
            failures.append((name, exc))
    return failures


def _report_cleanup(failures: Sequence[tuple[str, Exception]], error: BaseException | None) -> None:
    """Fail on the cleanup's errors, after the test's own error if it had one.

    When the test already failed, its error is the one raised, with each cleanup failure
    added to it as a note, so a teardown problem never hides the real cause.
    """
    for name, exc in failures:
        exc.add_note(f"in the scenario's cleanup step: {name}")
        if error is not None:
            error.add_note(
                f"The scenario's cleanup also failed at {name}: {type(exc).__name__}: {exc}"
            )
    # A skip shows no notes, so a cleanup that failed under one fails the test instead.
    if failures and (error is None or isinstance(error, pytest.skip.Exception)):
        raise ExceptionGroup("the scenario's cleanup failed", [exc for _, exc in failures])


def leftovers(sc: Scenario) -> dict[str, int]:
    """Rows of the scenario still in the database, by kind. Empty after a clean exit.

    `emptied_trips` counts trips that held scenario rows and now hold none, which the
    next unscoped trips run would delete and count as its own work.
    """
    from ledger.models import Residence, Trip

    rows = _scenario_rows(sc.connection_ids, sc.institution_ids, fx_rates(sc._data))
    counts = {name: qs.count() for name, qs in rows.items()}
    # A manual trip is never deleted, so one holding only scenario rows is left empty and
    # counted here: the check then fails. The scenario never makes one; a test that does
    # expects this.
    counts["emptied_trips"] = Trip.objects.filter(
        id__in=sc._trip_ids, transactions__isnull=True
    ).count()
    if sc._residence_id is not None:
        counts["residence"] = Residence.objects.filter(id=sc._residence_id).count()
    # Any run's, including one killed before it made a bank: the next run would delete it.
    counts["marked_residences"] = _marked_residences(sc._data).count()
    return {name: n for name, n in counts.items() if n}


def failed_stages(results: Sequence[StageResult]) -> list[str]:
    """Each failed stage with its counts. Counts carry no merchants or amounts."""
    return [f"{r.name}: {dict(r.counts)}" for r in results if not r.ok]


def _same(actual: Any, wanted: Any) -> bool:
    if isinstance(actual, date):
        return bool(actual.isoformat() == wanted)
    if isinstance(actual, Decimal) and wanted is not None:
        return actual == Decimal(str(wanted))
    return bool(actual == wanted)


def _field_mismatches(label: str, obj: Model, wanted: Mapping[str, Any]) -> list[str]:
    return [
        f"{label}: {name} is {getattr(obj, name)!r}, expected {value!r}"
        for name, value in wanted.items()
        if name not in _NOT_COLUMNS and not _same(getattr(obj, name), value)
    ]


def _transactions(sc: Scenario) -> QuerySet[Any]:
    from ledger.models import Transaction

    return Transaction.objects.filter(account_id__in=sc.account_ids.values())


def round_1_problems(sc: Scenario, expected: Mapping[str, Any]) -> list[str]:
    pending = set(_transactions(sc).filter(status="pending").values_list("external_id", flat=True))
    wanted = set(expected["after_round_1"]["pending"])
    return [] if pending == wanted else [f"pending rows {sorted(pending)}, expected {wanted}"]


def transaction_mismatches(sc: Scenario, expected: Mapping[str, Any]) -> list[str]:
    """Every difference between the scenario's rows and `expected["transactions"]`."""
    keys = {account_id: key for key, account_id in sc.account_ids.items()}
    rows = list(_transactions(sc))
    actual = {t.external_id: t for t in rows}
    problems = [] if len(actual) == len(rows) else ["an external id is on two accounts"]
    for ext, want in expected["transactions"].items():
        label = f"{ext} (row {want['row']})"
        txn = actual.get(ext)
        if txn is None:
            problems.append(f"{label}: missing")
            continue
        if keys[txn.account_id] != want["account"]:
            got = keys[txn.account_id]
            problems.append(f"{label}: on account {got}, expected {want['account']}")
        problems += _field_mismatches(label, txn, want)
    problems += [
        f"{ext}: unexpected {actual[ext].status} row"
        for ext in sorted(actual.keys() - expected["transactions"].keys())
    ]
    return problems


def pair_mismatches(sc: Scenario, expected: Mapping[str, Any]) -> list[str]:
    """Every difference between the scenario's transfer pairs and `expected["pairs"]`.

    An entry with `out` and `in` names its two legs. An entry with `row` is one of several
    interchangeable pairs among that row's legs: each must join an outflow to an inflow of
    the row, and between them every leg of the row is used exactly once.
    """
    from ledger.models import TransferPair

    txns = _transactions(sc)
    actual = list(TransferPair.objects.filter(out_txn__in=txns).select_related("out_txn", "in_txn"))
    rows = {ext: want["row"] for ext, want in expected["transactions"].items()}
    left = {p.id: p for p in actual}
    problems: list[str] = []

    def meta(label: str, pair: Any, want: Mapping[str, Any]) -> None:
        problems.extend(_field_mismatches(label, pair, {"method": want["method"]}))
        problems.extend(_field_mismatches(label, pair, {"confidence": want["confidence"]}))

    for want in (w for w in expected["pairs"] if "out" in w):
        label = f"pair {want['out']} -> {want['in']}"
        found = next(
            (
                p
                for p in left.values()
                if (p.out_txn.external_id, p.in_txn.external_id) == (want["out"], want["in"])
            ),
            None,
        )
        if found is None:
            problems.append(f"{label}: missing")
            continue
        del left[found.id]
        meta(label, found, want)

    by_row: dict[int, list[Mapping[str, Any]]] = {}
    for want in (w for w in expected["pairs"] if "row" in w):
        by_row.setdefault(want["row"], []).append(want)
    for row, wants in sorted(by_row.items()):
        label = f"row {row} pairs"
        mine = [
            p
            for p in left.values()
            if rows.get(p.out_txn.external_id or "") == row
            and rows.get(p.in_txn.external_id or "") == row
        ]
        for p in mine:
            del left[p.id]
        if len(mine) != len(wants):
            problems.append(f"{label}: {len(mine)} found, expected {len(wants)}")
            continue
        for p, want in zip(mine, wants, strict=True):
            meta(f"{label} ({p.out_txn.external_id} -> {p.in_txn.external_id})", p, want)
        legs = [leg for p in mine for leg in (p.out_txn.external_id, p.in_txn.external_id)]
        every = sorted(ext for ext, r in rows.items() if r == row)
        if sorted(e or "" for e in legs) != every:
            problems.append(f"{label}: legs used {sorted(e or '' for e in legs)}, expected {every}")
        outs = [p.out_txn.amount < 0 and p.in_txn.amount > 0 for p in mine]
        if not all(outs):
            problems.append(f"{label}: a pair doesn't join an outflow to an inflow")

    problems += [
        f"unexpected pair {p.out_txn.external_id} -> {p.in_txn.external_id} ({p.method})"
        for p in left.values()
    ]
    return problems


def pairs_touching(sc: Scenario, rows: Sequence[int], expected: Mapping[str, Any]) -> list[str]:
    """Pairs with a leg in any of the given scenario rows."""
    from django.db.models import Q

    from ledger.models import TransferPair

    ids = [ext for ext, want in expected["transactions"].items() if want["row"] in rows]
    txns = _transactions(sc).filter(external_id__in=ids)
    found = TransferPair.objects.filter(Q(out_txn__in=txns) | Q(in_txn__in=txns))
    return [f"{p.out_txn.external_id} -> {p.in_txn.external_id}" for p in found]


def snapshot_mismatches(sc: Scenario, expected: Mapping[str, Any]) -> list[str]:
    from connections.models import BalanceSnapshot

    keys = {account_id: key for key, account_id in sc.account_ids.items()}
    snapshots = BalanceSnapshot.objects.filter(account_id__in=sc.account_ids.values())
    actual = {(keys[s.account_id], s.as_of.isoformat()): s for s in snapshots}
    problems: list[str] = []
    for want in expected["snapshots"]:
        label = f"snapshot {want['account']} {want['as_of']}"
        snapshot = actual.pop((want["account"], want["as_of"]), None)
        if snapshot is None:
            problems.append(f"{label}: missing")
        else:
            problems += _field_mismatches(label, snapshot, want)
    problems += [f"snapshot {key} {as_of}: unexpected" for key, as_of in sorted(actual)]
    return problems


def scenario_trips(sc: Scenario) -> QuerySet[Any]:
    """Every trip holding a scenario row."""
    from ledger.models import Trip

    return Trip.objects.filter(transactions__account_id__in=sc.account_ids.values()).distinct()


def trip_mismatches(sc: Scenario, expected: Mapping[str, Any]) -> list[str]:
    """Every difference between the scenario's trips and `expected["trips"]`.

    Each expected trip is found by the scenario rows it holds, then compared field by field.
    """
    left = {}
    for trip in scenario_trips(sc):
        ids = _transactions(sc).filter(trip=trip).values_list("external_id", flat=True)
        left[tuple(sorted(e or "" for e in ids))] = trip
    problems: list[str] = []
    for want in expected["trips"]:
        key = tuple(sorted(want["rows"]))
        label = f"trip of {', '.join(key)}"
        trip = left.pop(key, None)
        if trip is None:
            problems.append(f"{label}: missing")
            continue
        problems += _field_mismatches(label, trip, {k: v for k, v in want.items() if k != "rows"})
    problems += [f"unexpected trip of {', '.join(key)}" for key in sorted(left)]
    return problems


def pending_rule_problems(sc: Scenario) -> list[str]:
    """Rows 15 and 16: the booked row 15 replaced its pending twin, and row 16 was swept."""
    txns = _transactions(sc)
    row_15 = list(txns.filter(description="STREAMBOX").values_list("status", flat=True))
    problems = [] if row_15 == ["booked"] else [f"row 15 rows {row_15}, expected ['booked']"]
    if row_16 := txns.filter(description="RIDELY").count():
        problems.append(f"{row_16} row 16 row(s) left, expected none")
    return problems


def _plain_rows(qs: QuerySet[Any]) -> list[tuple[Any, ...]]:
    names = [f.attname for f in qs.model._meta.concrete_fields if f.name not in _VOLATILE]
    return list(qs.order_by("id").values_list(*names))


def _pair_state(sc: Scenario) -> list[tuple[Any, ...]]:
    from ledger.models import TransferPair

    pairs = TransferPair.objects.filter(out_txn__in=_transactions(sc)).select_related(
        "out_txn", "in_txn"
    )
    return sorted(
        (p.out_txn.external_id, p.in_txn.external_id, p.method, p.confidence) for p in pairs
    )


def _kind_state(sc: Scenario) -> list[tuple[Any, ...]]:
    rows = _transactions(sc).order_by("external_id")
    return list(rows.values_list("external_id", "flow_kind", "review_reason", "needs_review"))


def state(sc: Scenario) -> dict[str, list[tuple[Any, ...]]]:
    """Every column a stage may write, for the scenario's rows (ids included)."""
    rows = _scenario_rows(sc.connection_ids, sc.institution_ids, {})
    kinds = ["transfer_pairs", "refund_links", "transactions", "snapshots", "accounts"]
    columns = {kind: _plain_rows(rows[kind]) for kind in [*kinds, "connections"]}
    # Pairs by external id (not row id), so a rerun that swapped two interchangeable pairs shows.
    return {**columns, "pairs": _pair_state(sc), "kinds": _kind_state(sc)}
