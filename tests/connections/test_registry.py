import pytest

from connections.connectors import registry
from connections.connectors.base import ConnectorError, SkipAccount
from connections.models import Connection
from tests.fakes.connector import FakeConnector


@pytest.fixture(autouse=True)
def _isolated_registry() -> object:
    saved = dict(registry._FACTORIES)
    yield
    registry._FACTORIES.clear()
    registry._FACTORIES.update(saved)


def test_register_and_get() -> None:
    def factory(connection: Connection) -> FakeConnector:
        return FakeConnector()

    registry.register("fake", factory)
    assert registry.get_factory("fake") is factory


def test_unknown_type_raises_keyerror() -> None:
    with pytest.raises(KeyError):
        registry.get_factory("no-such-connector")


@pytest.mark.parametrize(
    ("kwargs", "expected"),
    [
        ({}, "auth_failed"),
        ({"status": 401}, "auth_failed (status 401)"),
        ({"reference": "r-1"}, "auth_failed (ref r-1)"),
        ({"status": 401, "reference": "r-1"}, "auth_failed (status 401, ref r-1)"),
    ],
)
def test_connector_error_message_is_code_and_status_only(
    kwargs: dict[str, object], expected: str
) -> None:
    error = ConnectorError("auth_failed", **kwargs)  # type: ignore[arg-type]
    assert str(error) == expected
    assert error.code == "auth_failed"


def test_skip_account_carries_reason() -> None:
    error = SkipAccount("status_425")
    assert error.reason == "status_425"
    assert str(error) == "status_425"
