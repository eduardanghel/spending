"""Provider secrets live in Secret Manager. The database holds only the `secret_ref`.

Secret values must never reach logs, exceptions or `repr()`.
"""

import re
from functools import cache
from typing import Protocol

from django.conf import settings
from django.utils.module_loading import import_string

_REF_RE = re.compile(r"^projects/([a-z0-9-]+)/secrets/[A-Za-z0-9_-]{1,255}$")


class SecretNotFound(LookupError):
    """No secret, or no usable version, exists at this ref."""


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


@cache
def get_secret_store() -> SecretStore:
    store: SecretStore = import_string(settings.SECRET_STORE)()
    return store
