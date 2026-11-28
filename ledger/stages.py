"""Stage wrappers the sync job runs. They live here because they need `ledger.pipeline`."""

import logging
from collections import Counter
from collections.abc import Callable, Iterator

from django.utils import timezone

from connections.connectors.base import Connector, ConnectorError
from connections.connectors.registry import get_factory
from connections.models import Connection
from connections.services.ingest import ingest_connection
from ledger.pipeline import StageContext, StageResult
from ledger.services.failures import record_connection_failure, record_connection_ok

logger = logging.getLogger(__name__)

INTERNAL_ERROR = "internal_error"


class IngestStage:
    """Ingest each connection in turn. One connection failing doesn't stop the others."""

    name = "ingest"

    def __init__(self, factory_for: Callable[[Connection], Connector] | None = None) -> None:
        self._factory_for = factory_for

    def _connections(
        self, ctx: StageContext
    ) -> Iterator[tuple[Connection, Callable[[Connection], Connector]]]:
        qs = (
            Connection.objects.exclude(status=Connection.Status.REVOKED)
            .select_related("institution")
            .order_by("id")
        )
        if ctx.connection_ids:
            qs = qs.filter(id__in=ctx.connection_ids)
        for connection in qs:
            if self._factory_for is not None:
                factory = self._factory_for
            else:
                try:
                    factory = get_factory(connection.institution.connector_type)
                except KeyError:
                    continue  # no connector for this type yet: not a failure
            yield connection, factory

    def run(self, ctx: StageContext) -> StageResult:
        today = timezone.localdate()
        counts: Counter[str] = Counter()
        for connection, factory in self._connections(ctx):
            code: str | None = None
            try:
                connector = factory(connection)
                outcome = ingest_connection(connection, connector, today=today, since=ctx.since)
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
            if code is None:
                record_connection_ok(connection.id, timezone.now())
                counts["connections_ok"] += 1
            else:
                record_connection_failure(connection.id, code, today=today)
                counts["connections_failed"] += 1
        return StageResult(self.name, ok=counts["connections_failed"] == 0, counts=dict(counts))


class PlaceholderStage:
    """Keeps a stage's slot in the sync order until its chunk replaces it."""

    def __init__(self, name: str) -> None:
        self.name = name

    def run(self, ctx: StageContext) -> StageResult:
        return StageResult(self.name, ok=True, counts={})
