"""Starts the `sync` Cloud Run job through the Run Admin API (`jobs.run`, no overrides).

An adapter like `ledger.categoriser`: errors carry a code and the HTTP status only. The
response body never reaches an exception message or a log line.
"""

from collections.abc import Callable
from typing import Any

import google.auth
import google.auth.exceptions
import google.auth.transport.requests
import httpx
from django.conf import settings

from spending.errors import SafeError

SCOPES = ["https://www.googleapis.com/auth/cloud-platform"]
TIMEOUT_SECONDS = 10.0


class RunApiError(SafeError):
    """The Run API refused or couldn't be reached. `status` is its HTTP status, if any."""

    def __init__(self, code: str, status: int | None = None) -> None:
        super().__init__(code if status is None else f"{code} (http {status})")
        self.code = code
        self.status = status


def google_token() -> str:
    """An access token from Application Default Credentials (the API's service account)."""
    try:
        creds, _ = google.auth.default(scopes=SCOPES)
        creds.refresh(google.auth.transport.requests.Request())  # type: ignore[no-untyped-call]
    except google.auth.exceptions.GoogleAuthError:
        raise RunApiError("run_api_error") from None
    return str(creds.token)


def execution_name(operation: Any) -> str:
    """The execution's short name from a `jobs.run` reply, or "" if the reply has none.

    The reply is a long-running Operation whose `metadata` is the new Execution, so
    `metadata.name` is `projects/…/jobs/sync/executions/sync-abc12`. The top-level `name`
    is the fallback.
    """
    if not isinstance(operation, dict):
        return ""
    metadata = operation.get("metadata")
    for candidate in (
        metadata.get("name") if isinstance(metadata, dict) else None,
        operation.get("name"),
    ):
        if isinstance(candidate, str) and candidate:
            return candidate.rsplit("/", 1)[-1]
    return ""


def run_sync_job(
    *, http: httpx.Client | None = None, token: Callable[[], str] = google_token
) -> str:
    """Start one execution of the `sync` job and return its name.

    Any 2xx means the execution was created, even if the reply can't be read, so that
    case returns "" rather than raising: a raise would mark the request failed and let
    the app start a second execution.
    """
    project, region = settings.GCP_PROJECT, settings.GCP_REGION
    if not project:
        raise RunApiError("run_api_error")
    url = f"https://run.googleapis.com/v2/projects/{project}/locations/{region}/jobs/sync:run"
    client = http or httpx.Client(timeout=TIMEOUT_SECONDS)
    try:
        response = client.post(url, json={}, headers={"Authorization": f"Bearer {token()}"})
    except httpx.HTTPError:
        # Not chained: httpx messages can quote the URL and the reply.
        raise RunApiError("run_api_error") from None
    finally:
        if http is None:
            client.close()
    if not response.is_success:
        raise RunApiError("run_api_error", status=response.status_code)
    try:
        return execution_name(response.json())
    except (ValueError, RecursionError):
        return ""
