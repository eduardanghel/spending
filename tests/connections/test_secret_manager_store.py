import logging
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import pytest
from django.core.exceptions import ImproperlyConfigured
from google.api_core import exceptions as gexc
from google.cloud import secretmanager
from google.cloud.secretmanager import SecretManagerServiceClient

from connections.secrets import SecretManagerStore, SecretNotFound, SecretStoreError

REF = "projects/demo-project/secrets/simplefin-access-url"
State = secretmanager.SecretVersion.State
T0 = datetime(2026, 1, 1, tzinfo=UTC)


class FakeSecretManagerClient:
    """Hand-written stand-in for the four calls the store makes. No network."""

    def __init__(self, *, destroy_state: Any = State.DESTROYED, tick: bool = True) -> None:
        self.destroy_state = destroy_state
        self.tick = tick
        self.versions: dict[str, Any] = {}
        self.data: dict[str, bytes] = {}
        self.calls: list[str] = []
        self.fail_add: Exception | None = None
        self.stale_list: list[secretmanager.SecretVersion] | None = None
        self.ignore_filter = False
        self._n = 0

    def seed(self, parent: str, value: str, state: Any = State.ENABLED) -> str:
        self._n += 1
        name = f"{parent}/versions/{self._n}"
        self.versions[name] = secretmanager.SecretVersion(
            name=name, state=state, create_time=T0 + timedelta(minutes=self._n if self.tick else 0)
        )
        self.data[name] = value.encode()
        return name

    def enabled(self) -> list[str]:
        return [n for n, v in self.versions.items() if v.state == State.ENABLED]

    def access_secret_version(self, *, request: dict[str, Any]) -> Any:
        self.calls.append("access")
        name: str = request["name"]
        if name.endswith("/versions/latest"):
            parent = name.removesuffix("/versions/latest")
            live = [n for n in self.enabled() if n.startswith(parent + "/")]
            if not live:
                raise gexc.NotFound("no such secret version")
            name = max(live, key=lambda n: self.versions[n].create_time)
        return secretmanager.AccessSecretVersionResponse(
            name=name, payload=secretmanager.SecretPayload(data=self.data[name])
        )

    def add_secret_version(self, *, request: dict[str, Any]) -> Any:
        self.calls.append("add")
        if self.fail_add is not None:
            raise self.fail_add
        name = self.seed(request["parent"], request["payload"]["data"].decode())
        return self.versions[name]

    def list_secret_versions(self, *, request: dict[str, Any]) -> list[secretmanager.SecretVersion]:
        self.calls.append("list")
        assert request["filter"] == "state:ENABLED"
        if self.stale_list is not None:
            return self.stale_list
        found = [v for n, v in self.versions.items() if n.startswith(request["parent"] + "/")]
        if self.ignore_filter:
            return found
        return [v for v in found if v.state == State.ENABLED]

    def destroy_secret_version(self, *, request: dict[str, Any]) -> Any:
        self.calls.append("destroy")
        name = request["name"]
        if name not in self.versions:
            raise gexc.NotFound("gone")
        version = self.versions[name]
        if version.state == State.DESTROYED:
            raise gexc.FailedPrecondition("already destroyed")
        version.state = self.destroy_state
        return version


def make(fake: FakeSecretManagerClient, keep: int = 2) -> SecretManagerStore:
    return SecretManagerStore(cast(SecretManagerServiceClient, fake), keep_versions=keep)


@pytest.fixture(autouse=True)
def _project(settings: Any) -> None:
    settings.GCP_PROJECT = "demo-project"


def test_read_latest() -> None:
    fake = FakeSecretManagerClient()
    fake.seed(REF, "old")
    fake.seed(REF, "new")
    assert make(fake).read(REF) == "new"


def test_read_decodes_utf8() -> None:
    fake = FakeSecretManagerClient()
    fake.seed(REF, "pässwörd-£")
    assert make(fake).read(REF) == "pässwörd-£"


def test_read_missing_raises_secret_not_found() -> None:
    with pytest.raises(SecretNotFound) as info:
        make(FakeSecretManagerClient()).read(REF)
    assert info.value.__suppress_context__


@pytest.mark.parametrize("state", [State.DESTROYED, State.DISABLED])
def test_write_keeps_two_versions(state: Any) -> None:
    fake = FakeSecretManagerClient(destroy_state=state)
    store = make(fake)
    names = [store.write(REF, v) for v in ("one", "two", "three")]
    assert names == [f"{REF}/versions/{i}" for i in (1, 2, 3)]
    assert sorted(fake.enabled()) == names[1:]
    assert fake.versions[names[0]].state == state
    assert store.read(REF) == "three"


def test_write_is_idempotent_about_destroyed_versions() -> None:
    fake = FakeSecretManagerClient()
    a = fake.seed(REF, "a")
    b = fake.seed(REF, "b")
    fake.seed(REF, "c")
    # The listing shows all three as ENABLED, but a concurrent writer has since
    # destroyed `a` (FailedPrecondition) and `b` has vanished (NotFound).
    fake.stale_list = [
        secretmanager.SecretVersion(name=n, state=State.ENABLED, create_time=v.create_time)
        for n, v in fake.versions.items()
    ]
    fake.versions[a].state = State.DESTROYED
    del fake.versions[b]
    new = make(fake).write(REF, "d")
    assert new in fake.enabled()
    assert fake.calls.count("destroy") == 2


def test_write_leaves_disabled_versions_alone() -> None:
    fake = FakeSecretManagerClient()
    disabled = fake.seed(REF, "scheduled", state=State.DISABLED)
    fake.ignore_filter = True
    v2 = fake.seed(REF, "two")
    v3 = fake.seed(REF, "three")
    new = make(fake).write(REF, "four")
    assert fake.versions[disabled].state == State.DISABLED
    assert sorted(fake.enabled()) == sorted([v3, new])
    assert fake.versions[v2].state == State.DESTROYED


def test_write_never_destroys_the_new_version_on_ties() -> None:
    fake = FakeSecretManagerClient(tick=False)
    for v in ("a", "b", "c"):
        fake.seed(REF, v)
    new = make(fake).write(REF, "d")
    assert new in fake.enabled()
    assert len(fake.enabled()) == 2


def test_write_counts_new_version_even_if_listing_is_stale() -> None:
    fake = FakeSecretManagerClient()
    a = fake.seed(REF, "a")
    b = fake.seed(REF, "b")
    fake.stale_list = [fake.versions[a], fake.versions[b]]
    new = make(fake).write(REF, "c")
    assert sorted(fake.enabled()) == sorted([b, new])


def test_keep_versions_must_be_positive() -> None:
    with pytest.raises(ValueError):
        SecretManagerStore(keep_versions=0)


def test_errors_never_contain_the_value(caplog: pytest.LogCaptureFixture) -> None:
    value = "s3cret-value-xyz"
    caplog.set_level(logging.DEBUG)
    fake = FakeSecretManagerClient()
    # A client library that quotes the request back in its message.
    fake.fail_add = gexc.ServiceUnavailable(f"boom while sending {value!r}")
    store = make(fake)
    with pytest.raises(SecretStoreError) as info:
        store.write(REF, value)
    exc = info.value
    assert value not in str(exc)
    assert value not in repr(exc)
    assert REF in str(exc)
    assert "ServiceUnavailable" in str(exc)
    assert exc.__cause__ is None
    assert exc.__suppress_context__
    assert all(value not in r.getMessage() and value not in repr(r.args) for r in caplog.records)
    assert value not in caplog.text
    assert value not in repr(store)


def test_ref_validated_before_any_call() -> None:
    fake = FakeSecretManagerClient()
    store = make(fake)
    for bad in ("nope", "projects/other/secrets/x", f"{REF}/versions/1"):
        with pytest.raises(ValueError):
            store.read(bad)
        with pytest.raises(ValueError):
            store.write(bad, "v")
    assert fake.calls == []


def test_client_is_built_lazily_and_not_for_bad_refs(monkeypatch: pytest.MonkeyPatch) -> None:
    built: list[int] = []
    monkeypatch.setattr(
        secretmanager,
        "SecretManagerServiceClient",
        lambda: built.append(1),
    )
    store = SecretManagerStore()
    with pytest.raises(ValueError):
        store.read("nope")
    with pytest.raises(ValueError):
        store.write("nope", "v")
    assert built == []


def test_retry_error_never_leaks_the_value(caplog: pytest.LogCaptureFixture) -> None:
    value = "s3cret-value-xyz"
    caplog.set_level(logging.DEBUG)
    fake = FakeSecretManagerClient()
    fake.fail_add = gexc.RetryError(
        f"deadline exceeded sending {value!r}", gexc.ServiceUnavailable(f"cause {value!r}")
    )
    with pytest.raises(SecretStoreError) as info:
        make(fake).write(REF, value)
    exc = info.value
    assert value not in str(exc) + repr(exc) + caplog.text
    assert "RetryError" in str(exc)
    assert exc.__cause__ is None
    assert exc.__suppress_context__


def test_read_wraps_other_api_errors(caplog: pytest.LogCaptureFixture) -> None:
    value = "s3cret-value-xyz"
    caplog.set_level(logging.DEBUG)
    fake = FakeSecretManagerClient()

    def deny(*, request: dict[str, Any]) -> Any:
        raise gexc.PermissionDenied(f"denied {value!r}")

    fake.access_secret_version = deny  # type: ignore[method-assign]
    with pytest.raises(SecretStoreError) as info:
        make(fake).read(REF)
    exc = info.value
    assert value not in str(exc) + repr(exc) + caplog.text
    assert "PermissionDenied" in str(exc)
    assert exc.__cause__ is None
    assert exc.__suppress_context__


def test_prune_failure_does_not_fail_the_write(caplog: pytest.LogCaptureFixture) -> None:
    value = "s3cret-value-xyz"
    caplog.set_level(logging.DEBUG)
    fake = FakeSecretManagerClient()
    fake.seed(REF, "a")
    fake.seed(REF, "b")

    def broken(*, request: dict[str, Any]) -> Any:
        raise gexc.ServiceUnavailable(f"unavailable {value!r}")

    fake.destroy_secret_version = broken  # type: ignore[method-assign]
    new = make(fake).write(REF, value)
    assert new in fake.enabled()
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert REF in warnings[0].getMessage()
    assert "ServiceUnavailable" in warnings[0].getMessage()
    assert value not in caplog.text


def test_read_non_utf8_payload_does_not_leak() -> None:
    fake = FakeSecretManagerClient()
    name = fake.seed(REF, "x")
    fake.data[name] = b"\xff\xfeLEAKMARKER\xff"
    with pytest.raises(SecretStoreError) as info:
        make(fake).read(REF)
    assert "LEAKMARKER" not in str(info.value)
    assert "LEAKMARKER" not in repr(info.value)
    assert info.value.__suppress_context__


@pytest.mark.parametrize("op", ["read", "write"])
def test_refuses_to_run_without_a_project(settings: Any, op: str) -> None:
    settings.GCP_PROJECT = ""
    fake = FakeSecretManagerClient()
    store = make(fake)
    with pytest.raises(ImproperlyConfigured):
        if op == "read":
            store.read(REF)
        else:
            store.write(REF, "v")
    assert fake.calls == []
