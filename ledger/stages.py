"""Stage wrappers the sync job runs. They live here because they need `ledger.pipeline`."""

import logging
from collections import Counter
from collections.abc import Callable, Iterator
from datetime import date, timedelta

import httpx
from django.utils import timezone

from connections.connectors import registry
from connections.connectors.base import Connector, ConnectorError
from connections.connectors.frankfurter import make_frankfurter_client
from connections.connectors.registry import ConnectionFailure, ConnectorFactory, RunPlan
from connections.models import Connection
from connections.services.ingest import ingest_connection
from ledger.categoriser import Categoriser, make_categoriser
from ledger.pipeline import StageContext, StageResult
from ledger.services.balances import snapshot_balances
from ledger.services.categorise import categorise_window
from ledger.services.failures import record_connection_failure, record_connection_ok
from ledger.services.flow import classify_window
from ledger.services.fx import convert_to_reporting, ensure_rates
from ledger.services.normalise import normalise
from ledger.services.refunds import link_window
from ledger.services.transfers import match_window
from ledger.services.trips import tag_trips

logger = logging.getLogger(__name__)

INTERNAL_ERROR = "internal_error"


class IngestStage:
    """Ingest each connection in turn. One connection failing doesn't stop the others.

    With no explicit `factory_for`, each connector type with a run setup (BankSync) is
    prepared once first: that reads its key, builds its shared client and, when the run
    doesn't name its connections, discovers them.
    """

    name = "ingest"

    def __init__(self, factory_for: Callable[[Connection], Connector] | None = None) -> None:
        self._factory_for = factory_for

    def _plans(self, ctx: StageContext, counts: Counter[str]) -> dict[str, RunPlan]:
        if self._factory_for is not None:
            return {}  # the caller chose the connectors: no keys, no discovery
        plans: dict[str, RunPlan] = {}
        for connector_type, setup in registry.run_setups().items():
            try:
                plan = setup(all_connections=not ctx.connection_ids)
            except Exception:
                logger.exception("%s run setup failed: %s", connector_type, INTERNAL_ERROR)
                plan = RunPlan(error=INTERNAL_ERROR, counts={"setup_failed": 1})
            counts.update(plan.counts)
            plans[connector_type] = plan
        return plans

    def _connections(
        self, ctx: StageContext, plans: dict[str, RunPlan], counts: Counter[str]
    ) -> Iterator[tuple[Connection, ConnectorFactory | ConnectionFailure]]:
        qs = (
            Connection.objects.exclude(status=Connection.Status.REVOKED)
            .select_related("institution")
            .order_by("id")
        )
        if ctx.connection_ids:
            qs = qs.filter(id__in=ctx.connection_ids)
        for connection in qs:
            if self._factory_for is not None:
                yield connection, self._factory_for
                continue
            plan = plans.get(connection.institution.connector_type)
            if plan is None:
                try:
                    factory = registry.get_factory(connection.institution.connector_type)
                except KeyError:
                    continue  # no connector for this type yet: not a failure
                yield connection, factory
            elif plan.error is not None:
                yield connection, ConnectionFailure(plan.error)
            elif connection.id in plan.skipped:
                key = plan.skipped[connection.id]
                logger.warning("connection %s skipped: %s", connection.id, key)
                counts[key] += 1
            elif connection.id in plan.failures:
                yield connection, plan.failures[connection.id]
            elif plan.factory is not None:
                yield connection, plan.factory
            # else: the type is skipped this run (for example, not configured)

    def run(self, ctx: StageContext) -> StageResult:
        today = timezone.localdate()
        counts: Counter[str] = Counter()
        plans = self._plans(ctx, counts)
        for connection, how in self._connections(ctx, plans, counts):
            status: str | None = None
            if isinstance(how, ConnectionFailure):
                code: str | None = how.code
                status = how.status
                logger.error("connection %s failed: %s", connection.id, code)
            else:
                code = self._ingest(connection, how, today=today, since=ctx.since, counts=counts)
            if code is None:
                record_connection_ok(connection.id, timezone.now())
                counts["connections_ok"] += 1
            else:
                record_connection_failure(connection.id, code, today=today, status=status)
                counts["connections_failed"] += 1
                counts[f"failed_{code}"] += 1  # codes are safe tokens: the run says why
        setups_ok = all(plan.error is None for plan in plans.values())
        ok = setups_ok and counts["connections_failed"] == 0
        return StageResult(self.name, ok=ok, counts=dict(counts))

    @staticmethod
    def _ingest(
        connection: Connection,
        factory: ConnectorFactory,
        *,
        today: date,
        since: date | None,
        counts: Counter[str],
    ) -> str | None:
        """Ingest one connection. Returns its failure code, or None when it went fine."""
        code: str | None = None
        try:
            connector = factory(connection)
            outcome = ingest_connection(connection, connector, today=today, since=since)
            counts.update(outcome.counts)
            if outcome.error is not None:
                code = outcome.error.code
                logger.error("connection %s failed: %s", connection.id, code)
        except ConnectorError as exc:  # raised while building the connector
            code = exc.code
            logger.error("connection %s failed: %s", connection.id, code)
        except Exception:
            # Isolation is the point: a bug or surprise in one connection's data must
            # not stop the others. The trace is kept (messages redacted in JSON logs).
            code = INTERNAL_ERROR
            logger.exception("connection %s failed: %s", connection.id, code)
        return code


class NormaliseStage:
    """Turn stored transaction windows into ledger rows (spec S4.4)."""

    name = "normalise"

    def run(self, ctx: StageContext) -> StageResult:
        return normalise(ctx, today=timezone.localdate())


class BalancesStage:
    """Turn stored balance reads into daily snapshots (spec S4.4)."""

    name = "balances"

    def run(self, ctx: StageContext) -> StageResult:
        return snapshot_balances(ctx, today=timezone.localdate())


class PlaceholderStage:
    """Keeps a stage's slot in the sync order until its chunk replaces it."""

    def __init__(self, name: str) -> None:
        self.name = name

    def run(self, ctx: StageContext) -> StageResult:
        return StageResult(self.name, ok=True, counts={})


class FxStage:
    """Convert rows into the reporting currency, fetching the ECB rates it lacks (S4.5)."""

    name = "fx"

    def __init__(self, http_factory: Callable[[], httpx.Client] = make_frankfurter_client) -> None:
        self._http_factory = http_factory

    def run(self, ctx: StageContext) -> StageResult:
        with self._http_factory() as http:
            return convert_to_reporting(ctx, http=http, today=timezone.localdate())


class TransfersStage:
    """Pair the two legs of transfers between own accounts (spec S4.6)."""

    name = "transfers"

    def run(self, ctx: StageContext) -> StageResult:
        return match_window(ctx)


class FlowKindStage:
    """Decide each booked row's flow kind (spec S4.7)."""

    name = "flow_kind"

    def run(self, ctx: StageContext) -> StageResult:
        return classify_window(ctx)


class CategoriseStage:
    """Categorise booked rows with Eddie's rules, then the model (spec S4.2, S4.3).

    The categoriser is built once per run and closed when the run ends.
    """

    name = "categorise"

    def __init__(self, categoriser_factory: Callable[[], Categoriser | None] | None = None) -> None:
        self._factory = categoriser_factory or make_categoriser

    def run(self, ctx: StageContext) -> StageResult:
        categoriser = self._factory()
        try:
            return categorise_window(ctx, categoriser=categoriser)
        finally:
            close = getattr(categoriser, "close", None)
            if callable(close):
                close()


class RefundsStage:
    """Link credits to the purchase they reverse and net their category (spec S4.5)."""

    name = "refunds"

    def run(self, ctx: StageContext) -> StageResult:
        return link_window(ctx)


class TripsStage:
    """Find trips in foreign spend and tag their rows, keeping Eddie's edits (spec S4.7)."""

    name = "trips"

    def run(self, ctx: StageContext) -> StageResult:
        return tag_trips(ctx, today=timezone.localdate())


class FxRatesTask:
    """Daily: keep the last 14 days of ECB rates cached, even on a day with no new rows."""

    name = "fx_rates"
    DAYS = 14

    def __init__(self, http_factory: Callable[[], httpx.Client] = make_frankfurter_client) -> None:
        self._http_factory = http_factory

    def run(self, ctx: StageContext) -> StageResult:
        today = timezone.localdate()
        ok, written = True, 0
        with self._http_factory() as http:
            try:
                written = ensure_rates(http, today - timedelta(days=self.DAYS), today)
            except ConnectorError as exc:
                logger.error("fx rate fetch failed: %s", exc)
                ok = False
        return StageResult(self.name, ok=ok, counts={"rates_written": written})
