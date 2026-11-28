from collections.abc import Iterator
from typing import Any

import pytest

from connections.secrets import (
    InMemorySecretStore,
    SecretNotFound,
    get_secret_store,
    validate_ref,
)

REF = "projects/demo-project/secrets/simplefin-access-url"


@pytest.fixture(autouse=True)
def _fresh_store_cache(settings: Any) -> Iterator[None]:
    settings.GCP_PROJECT = ""
    get_secret_store.cache_clear()
    yield
    get_secret_store.cache_clear()


def test_round_trip() -> None:
    store = InMemorySecretStore()
    first = store.write(REF, "one")
    second = store.write(REF, "two")
    assert store.read(REF) == "two"
    assert first == f"{REF}/versions/1"
    assert second == f"{REF}/versions/2"


def test_read_missing_raises_secret_not_found() -> None:
    with pytest.raises(SecretNotFound):
        InMemorySecretStore().read(REF)


@pytest.mark.parametrize(
    "ref",
    [
        f"{REF}/versions/1",
        "projects/other-project/secrets/simplefin-access-url",
        "",
        "enable-banking-key",
        f"{REF}\n",
    ],
)
def test_validate_ref_rejects(ref: str) -> None:
    with pytest.raises(ValueError):
        validate_ref(ref, "demo-project")


def test_validate_ref_accepts_and_empty_project_checks_shape_only() -> None:
    validate_ref(REF, "demo-project")
    validate_ref(REF, "")
    with pytest.raises(ValueError):
        validate_ref("enable-banking-key", "")


def test_in_memory_store_validates_refs(settings: Any) -> None:
    settings.GCP_PROJECT = "demo-project"
    store = InMemorySecretStore()
    with pytest.raises(ValueError):
        store.write("projects/other/secrets/x", "v")
    with pytest.raises(ValueError):
        store.read("nope")


def test_repr_has_no_values() -> None:
    store = InMemorySecretStore()
    store.write(REF, "s3cret-value")
    assert "s3cret-value" not in repr(store)


def test_get_secret_store_uses_setting(settings: Any) -> None:
    settings.SECRET_STORE = "connections.secrets.InMemorySecretStore"  # noqa: S105
    store = get_secret_store()
    assert isinstance(store, InMemorySecretStore)
    assert get_secret_store() is store
