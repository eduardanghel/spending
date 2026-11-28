import os
import secrets

import pytest
from google.cloud import secretmanager

from connections.secrets import SecretManagerStore, SecretStore, get_secret_store
from tests.acceptance.conftest import require_env


@pytest.fixture(scope="module")
def probe_ref(django_settings: None) -> str:
    """The throwaway secret these tests write to. Fails on staging if it isn't configured."""
    return require_env("SECRET_PROBE_REF")


@pytest.fixture(scope="module")
def store(probe_ref: str) -> SecretStore:
    """The store the deployed workload gets, so the SECRET_STORE setting is checked too."""
    store = get_secret_store()
    if os.environ.get("ENVIRONMENT") in ("staging", "prod"):
        assert isinstance(store, SecretManagerStore), f"SECRET_STORE gave {type(store).__name__}"
    return store


@pytest.fixture(scope="module")
def client() -> secretmanager.SecretManagerServiceClient:
    return secretmanager.SecretManagerServiceClient()


def test_probe_secret_round_trip(store: SecretStore, probe_ref: str) -> None:
    value = secrets.token_hex(16)
    store.write(probe_ref, value)
    assert store.read(probe_ref) == value


def test_at_most_two_live_versions(
    store: SecretStore,
    probe_ref: str,
    client: secretmanager.SecretManagerServiceClient,
) -> None:
    values = [secrets.token_hex(16) for _ in range(3)]
    names = [store.write(probe_ref, v) for v in values]

    request = {"parent": probe_ref, "filter": "state:ENABLED"}
    live = [v.name for v in client.list_secret_versions(request=request)]
    assert len(live) <= 2, f"{len(live)} versions are still enabled"
    # A bare count would pass if the writes had silently failed.
    assert names[-1] in live, "the newest version is not among the enabled ones"
    assert store.read(probe_ref) == values[-1]


def test_probe_uses_cmek(probe_ref: str, client: secretmanager.SecretManagerServiceClient) -> None:
    secret = client.get_secret(request={"name": probe_ref})
    key = secret.replication.user_managed.replicas[0].customer_managed_encryption.kms_key_name
    assert key.endswith("/keyRings/spending/cryptoKeys/secrets"), f"unexpected key {key!r}"
