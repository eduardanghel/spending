"""Provider secrets live in Secret Manager. The database holds only the `secret_ref`.

Secret values must never reach logs, exceptions or `repr()`.
"""

import logging
import re
from functools import cache
from typing import Protocol

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.utils.module_loading import import_string
from google.api_core import exceptions as gexc
from google.cloud import secretmanager
from google.cloud.secretmanager import SecretManagerServiceClient

logger = logging.getLogger(__name__)

_REF_RE = re.compile(r"^projects/([a-z0-9-]+)/secrets/[A-Za-z0-9_-]{1,255}$")


class SecretNotFound(LookupError):
    """No secret, or no usable version, exists at this ref."""


class SecretStoreError(RuntimeError):
    """Secret Manager failed. The message never carries the original error text."""


class SecretStore(Protocol):
    def read(self, ref: str) -> str:
        """Return the latest value of the secret at `ref`."""
        ...

    def write(self, ref: str, value: str) -> str:
        """Add a new version and return its version resource name."""
        ...


def validate_ref(ref: str, project: str) -> None:
    """Accept only `projects/<p>/secrets/<id>`, and `<p>` must match `project` if it's set."""
    match = _REF_RE.fullmatch(ref)
    if match is None:
        raise ValueError("secret ref must look like projects/<project>/secrets/<id>")
    if project and match.group(1) != project:
        raise ValueError("secret ref belongs to a different project")


class InMemorySecretStore:
    """For local runs and tests. It checks refs like the real store does."""

    def __init__(self) -> None:
        self._versions: dict[str, list[str]] = {}

    def __repr__(self) -> str:
        return f"<InMemorySecretStore secrets={len(self._versions)}>"

    def read(self, ref: str) -> str:
        validate_ref(ref, settings.GCP_PROJECT)
        versions = self._versions.get(ref)
        if not versions:
            raise SecretNotFound(ref)
        return versions[-1]

    def write(self, ref: str, value: str) -> str:
        validate_ref(ref, settings.GCP_PROJECT)
        versions = self._versions.setdefault(ref, [])
        versions.append(value)
        return f"{ref}/versions/{len(versions)}"


class SecretManagerStore:
    """Google Secret Manager. Keeps the newest `keep_versions` ENABLED versions.

    Client errors can quote the request, which holds the secret value. So they are
    replaced by `SecretStoreError` (naming only the operation, ref and exception class)
    and raised `from None`, so the original never reaches a message or traceback.
    """

    def __init__(
        self, client: SecretManagerServiceClient | None = None, keep_versions: int = 2
    ) -> None:
        if keep_versions < 1:
            raise ValueError("keep_versions must be at least 1")
        self._client = client
        self._keep = keep_versions

    def __repr__(self) -> str:
        return f"<SecretManagerStore keep_versions={self._keep}>"

    def _get_client(self) -> SecretManagerServiceClient:
        if self._client is None:
            self._client = secretmanager.SecretManagerServiceClient()
        return self._client

    def _check(self, ref: str) -> None:
        # With no project set, validate_ref can't pin the ref to ours, so refuse outright.
        if not settings.GCP_PROJECT:
            raise ImproperlyConfigured("GCP_PROJECT must be set to use SecretManagerStore")
        validate_ref(ref, settings.GCP_PROJECT)

    def read(self, ref: str) -> str:
        self._check(ref)
        client = self._get_client()
        try:
            response = client.access_secret_version(request={"name": f"{ref}/versions/latest"})
        except gexc.NotFound:
            raise SecretNotFound(ref) from None
        except gexc.GoogleAPIError as exc:
            raise SecretStoreError(f"read of {ref} failed: {type(exc).__name__}") from None
        try:
            return bytes(response.payload.data).decode("utf-8")
        except UnicodeDecodeError as exc:
            # The error's args hold the raw bytes, so drop it.
            raise SecretStoreError(f"read of {ref} failed: {type(exc).__name__}") from None

    def write(self, ref: str, value: str) -> str:
        self._check(ref)
        client = self._get_client()
        try:
            added = client.add_secret_version(
                request={"parent": ref, "payload": {"data": value.encode("utf-8")}}
            )
        except gexc.GoogleAPIError as exc:
            raise SecretStoreError(f"write to {ref} failed: {type(exc).__name__}") from None
        logger.debug("added secret version %s", added.name)
        self._prune(client, ref, added.name)
        return str(added.name)

    def _prune(self, client: SecretManagerServiceClient, ref: str, new_name: str) -> None:
        try:
            listed = list(
                client.list_secret_versions(request={"parent": ref, "filter": "state:ENABLED"})
            )
            # Check the state again in case the filter is ignored: only ENABLED counts.
            # The new version always survives and counts as one of the kept, even when
            # timestamps tie or the listing hasn't caught up with it yet.
            others = sorted(
                (
                    v
                    for v in listed
                    if v.name != new_name and v.state == secretmanager.SecretVersion.State.ENABLED
                ),
                key=lambda v: v.create_time,
                reverse=True,
            )
            for old in others[self._keep - 1 :]:
                try:
                    client.destroy_secret_version(request={"name": old.name})
                except (gexc.FailedPrecondition, gexc.NotFound):
                    pass  # already destroyed, or a concurrent writer got there first
                else:
                    logger.debug("destroyed secret version %s", old.name)
        except gexc.GoogleAPIError as exc:
            # The write already succeeded; the next write prunes again. Log only the
            # exception class, because its message can quote the request.
            logger.warning("pruning old versions of %s failed: %s", ref, type(exc).__name__)


@cache
def get_secret_store() -> SecretStore:
    store: SecretStore = import_string(settings.SECRET_STORE)()
    return store
