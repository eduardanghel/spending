"""Find the banks linked in the BankSync workspace and keep a Connection for each.

Providers are data (architecture section 6, #91): every bank BankSync lists is synced,
whatever it's called. Institutions are found by BankSync's `institutionId`, else by the
name BankSync reports, else created from that data. Nothing is ever deleted.
"""

import logging
from collections.abc import Callable
from dataclasses import dataclass, field

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from connections.connectors.banksync import BankSyncClient, BankSyncConnector, make_http_client
from connections.connectors.base import Connector, ConnectorError
from connections.connectors.registry import ConnectionFailure, RunPlan
from connections.domain.banksync import BankInfo, connection_status, parse_banks
from connections.models import Connection, ConnectorType, Institution
from connections.secrets import SecretNotFound, get_secret_store

logger = logging.getLogger(__name__)

BANKSYNC = ConnectorType.BANKSYNC
_NAME_MAX = Institution._meta.get_field("name").max_length or 100


@dataclass(frozen=True, slots=True)
class DiscoveryResult:
    connection_ids: list[int]  # one per listed bank, in BankSync's order
    created: int  # connections
    institutions_created: int
    revoked: int
    # Banks BankSync reports as not connected: connection id -> (status, last_error).
    unavailable: dict[int, tuple[str, str]] = field(default_factory=dict)
    name_taken: int = 0  # banks skipped because no free institution name was left
    empty_bank_list: bool = False  # BankSync listed nothing, so nothing was changed


class NameTaken(Exception):
    """Every candidate institution name for a bank is already in use."""


def discover(client: BankSyncClient, *, secret_ref: str) -> DiscoveryResult:
    banks = parse_banks(client.get("/v1/banks").body)  # outside the transaction
    if not banks:
        # An empty list means BankSync glitched or the key lost its scope, not that every
        # bank was unlinked. Revoke and create nothing; ingest reads the known banks anyway.
        logger.warning("BankSync listed no banks; leaving every connection as it is")
        return DiscoveryResult([], 0, 0, 0, empty_bank_list=True)
    with transaction.atomic():
        ids: list[int] = []
        unavailable: dict[int, tuple[str, str]] = {}
        created = institutions_created = name_taken = 0
        for bank in banks:
            connection = (
                Connection.objects.filter(institution__connector_type=BANKSYNC, external_id=bank.id)
                .order_by("id")
                .first()
            )
            if connection is None:
                try:
                    institution, new = _institution_for(bank)
                except NameTaken:
                    logger.error("no free institution name for BankSync bank %s", bank.id)
                    name_taken += 1
                    continue
                institutions_created += new
                connection = Connection.objects.create(
                    institution=institution,
                    external_id=bank.id,
                    status=Connection.Status.ACTIVE,
                    secret_ref=secret_ref,
                )
                created += 1
            status, last_error = connection_status(bank.connection_status)
            _apply_status(connection, status, last_error, secret_ref)
            if status != Connection.Status.ACTIVE:
                unavailable[connection.id] = (status, last_error)
            ids.append(connection.id)
        revoked = (
            Connection.objects.filter(institution__connector_type=BANKSYNC)
            .exclude(external_id="")
            .exclude(status=Connection.Status.REVOKED)
            .exclude(id__in=ids)
            .update(status=Connection.Status.REVOKED, updated_at=timezone.now())
        )
    return DiscoveryResult(ids, created, institutions_created, revoked, unavailable, name_taken)


def _institution_for(bank: BankInfo) -> tuple[Institution, bool]:
    """Find or create the bank's institution. The bool says whether it was created."""
    banksync = Institution.objects.filter(connector_type=BANKSYNC)
    if bank.institution_id:
        found = banksync.filter(external_id=bank.institution_id).first()
        if found is not None:
            return found, False
    adoptable = banksync.filter(external_id="", name__iexact=bank.name).order_by("id").first()
    if adoptable is not None:
        if bank.institution_id:
            adoptable.external_id = bank.institution_id
            adoptable.save(update_fields=["external_id"])
        return adoptable, False
    name = bank.name[:_NAME_MAX]
    if Institution.objects.filter(name=name).exists():
        name = _free_name(bank.name, f" ({bank.institution_id or bank.id})")
    institution = Institution.objects.create(
        name=name, connector_type=BANKSYNC, external_id=bank.institution_id, country=""
    )
    # Bank names aren't transaction data, so the name is safe to log.
    logger.warning(
        "created institution %s %r for a new BankSync bank; set its country in the admin",
        institution.id,
        institution.name,
    )
    return institution, True


def _free_name(base: str, suffix: str) -> str:
    """The first unused name: base + suffix, then base + " (2)" ... " (99)". Raises NameTaken."""
    candidates = [suffix, *(f" ({n})" for n in range(2, 100))]
    for tail in candidates:
        name = base[: max(_NAME_MAX - len(tail), 0)] + tail
        if not Institution.objects.filter(name=name[:_NAME_MAX]).exists():
            return name[:_NAME_MAX]
    raise NameTaken(base)


def _apply_status(connection: Connection, status: str, last_error: str, secret_ref: str) -> None:
    changed: list[str] = []
    if status != Connection.Status.ACTIVE:
        if (connection.status, connection.last_error) != (status, last_error):
            connection.status, connection.last_error = status, last_error
            changed += ["status", "last_error"]
    elif connection.status != Connection.Status.ACTIVE:
        # Reconnected or listed again. Ingest records how this run's sync goes.
        connection.status, connection.last_error = Connection.Status.ACTIVE, ""
        changed += ["status", "last_error"]
    if connection.secret_ref != secret_ref:
        connection.secret_ref = secret_ref
        changed.append("secret_ref")
    if changed:
        connection.save(update_fields=[*changed, "updated_at"])


def build_client(api_key: str) -> BankSyncClient:
    return BankSyncClient(
        make_http_client(), api_key, requests_per_minute=settings.BANKSYNC_REQUESTS_PER_MINUTE
    )


def prepare_run(
    *, all_connections: bool, build_client: Callable[[str], BankSyncClient] = build_client
) -> RunPlan:
    """Read the key once, build the run's one client and, for a full run, discover banks."""
    secret_ref = settings.BANKSYNC_SECRET_REF
    try:
        api_key = get_secret_store().read(secret_ref)
    except SecretNotFound:
        logger.warning("BankSync not configured")
        return RunPlan(counts={"skipped_unconfigured": 1})
    client = build_client(api_key)
    failures: dict[int, ConnectionFailure] = {}
    counts: dict[str, int] = {}
    if all_connections:
        try:
            result = discover(client, secret_ref=secret_ref)
        except ConnectorError as exc:
            logger.error("BankSync discovery failed: %s", exc)
            return RunPlan(error=exc.code, counts={"discovery_failed": 1})
        failures = {
            cid: ConnectionFailure(last_error, status)
            for cid, (status, last_error) in result.unavailable.items()
        }
        counts = {
            "connections_created": result.created,
            "institutions_created": result.institutions_created,
            "connections_revoked": result.revoked,
        }
        if result.empty_bank_list:
            counts["empty_bank_list"] = 1
        if result.name_taken:
            counts["name_taken"] = result.name_taken

    # A hand-made connection with no BankSync bank id can't be read, and failing it would
    # fail every scheduled sync until someone fixes the row. Leave it alone and say so.
    skipped = {
        cid: "skipped_no_external_id"
        for cid in Connection.objects.filter(institution__connector_type=BANKSYNC, external_id="")
        .exclude(status=Connection.Status.REVOKED)
        .values_list("id", flat=True)
    }

    def factory(connection: Connection) -> Connector:
        return BankSyncConnector(client, connection.external_id)

    return RunPlan(factory=factory, failures=failures, skipped=skipped, counts=counts)
