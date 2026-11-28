"""Maps a connector type to the factory that builds its connector for a connection."""

from collections.abc import Callable

from connections.connectors.base import Connector
from connections.models import Connection

ConnectorFactory = Callable[[Connection], Connector]

_FACTORIES: dict[str, ConnectorFactory] = {}


def register(connector_type: str, factory: ConnectorFactory) -> None:
    _FACTORIES[connector_type] = factory


def get_factory(connector_type: str) -> ConnectorFactory:
    """Return the factory for a connector type. Raises KeyError if none is registered."""
    return _FACTORIES[connector_type]
