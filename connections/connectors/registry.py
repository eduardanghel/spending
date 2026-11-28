"""Maps a connector type to how the sync builds its connectors.

Most types register a plain factory: one connector per connection. A type whose
connections share something for the whole run (BankSync's key, rate-limited client and
discovery) registers a run setup instead. The ingest stage calls it once per run and gets
back a `RunPlan`. A plain factory registered for a type takes precedence over its run setup.
"""

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Protocol

from connections.connectors.base import Connector
from connections.models import Connection, ConnectorType

ConnectorFactory = Callable[[Connection], Connector]


@dataclass(frozen=True, slots=True)
class ConnectionFailure:
    code: str  # becomes Connection.last_error and the sync_issue code
    status: str | None = None  # a Connection.Status value; None lets the code decide


@dataclass(frozen=True, slots=True)
class RunPlan:
    """What one run does with a connector type's connections.

    factory: builds each connection's connector; None leaves them all untouched this run.
    failures: connections to record as failed instead of ingesting, by id.
    skipped: connections to leave alone this run, by id, with the count they add to.
    error: when set, every connection of the type fails with this code.
    counts: merged into the stage's counts.
    """

    factory: ConnectorFactory | None = None
    failures: Mapping[int, ConnectionFailure] = field(default_factory=dict)
    skipped: Mapping[int, str] = field(default_factory=dict)
    error: str | None = None
    counts: Mapping[str, int] = field(default_factory=dict)


class RunSetup(Protocol):
    def __call__(self, *, all_connections: bool) -> RunPlan:
        """Prepare a run. `all_connections` is False when the run names its connections."""
        ...


_FACTORIES: dict[str, ConnectorFactory] = {}
_RUN_SETUPS: dict[str, RunSetup] = {}


def register(connector_type: str, factory: ConnectorFactory) -> None:
    _FACTORIES[connector_type] = factory


def get_factory(connector_type: str) -> ConnectorFactory:
    """Return the factory for a connector type. Raises KeyError if none is registered."""
    return _FACTORIES[connector_type]


def register_run(connector_type: str, setup: RunSetup) -> None:
    _RUN_SETUPS[connector_type] = setup


def run_setups() -> dict[str, RunSetup]:
    """The run setups the stage should call: those whose type has no plain factory."""
    return {t: s for t, s in _RUN_SETUPS.items() if t not in _FACTORIES}


def _banksync(*, all_connections: bool) -> RunPlan:
    # Imported here because the discovery service imports this module for RunPlan.
    from connections.services.banksync_discovery import prepare_run

    return prepare_run(all_connections=all_connections)


register_run(ConnectorType.BANKSYNC, _banksync)
