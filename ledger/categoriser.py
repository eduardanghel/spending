"""Gemini on Vertex AI, called over REST (spec S4.3).

An adapter like `connections.secrets`: the request and the reply check live in
`ledger.domain.categorise`, and this module only adds the HTTP call and the Google token.
Errors carry a code only. The response body and the request content never reach an
exception message or a log line, because both hold merchants and amounts.
"""

from collections.abc import Callable, Mapping, Sequence
from typing import Protocol

import google.auth
import google.auth.exceptions
import google.auth.transport.requests
import httpx
from django.conf import settings
from google.auth.credentials import Credentials

from ledger.domain.categorise import (
    CategoriserError,
    CategoryAnswer,
    CategoryOption,
    CategoryQuery,
    build_request,
    parse_response,
)

SCOPES = ["https://www.googleapis.com/auth/cloud-platform"]


class Categoriser(Protocol):
    def categorise(
        self, items: Sequence[CategoryQuery], options: Sequence[CategoryOption]
    ) -> list[CategoryAnswer]:
        """One answer per item the model could place; items it couldn't are left out."""
        ...


def vertex_host(location: str) -> str:
    """`eu` and `us` use the data-residency endpoints, `global` the global one."""
    if location in ("eu", "us"):
        return f"aiplatform.{location}.rep.googleapis.com"
    if location == "global":
        return "aiplatform.googleapis.com"
    return f"{location}-aiplatform.googleapis.com"


class VertexCategoriser:
    def __init__(
        self,
        http: httpx.Client,
        project: str,
        location: str,
        model: str,
        token: Callable[[], str],
    ) -> None:
        self._http = http
        self._token = token
        self._url = (
            f"https://{vertex_host(location)}/v1/projects/{project}/locations/{location}"
            f"/publishers/google/models/{model}:generateContent"
        )

    def __repr__(self) -> str:
        return f"<VertexCategoriser {self._url}>"

    def close(self) -> None:
        """Close the HTTP client. The categorise stage calls this when its run ends."""
        self._http.close()

    def categorise(
        self, items: Sequence[CategoryQuery], options: Sequence[CategoryOption]
    ) -> list[CategoryAnswer]:
        if not items:
            return []
        body = build_request(items, options)
        try:
            response = self._http.post(
                self._url, json=body, headers={"Authorization": f"Bearer {self._token()}"}
            )
        except httpx.TimeoutException:
            raise CategoriserError("timeout") from None
        except httpx.HTTPError:
            # Connection refused, DNS, TLS: no status to report, so one code for all.
            raise CategoriserError("network") from None
        if not response.is_success:
            raise CategoriserError(f"http_{response.status_code}")
        try:
            reply = response.json()
        except (ValueError, RecursionError):
            raise CategoriserError("bad_response") from None
        if not isinstance(reply, Mapping):
            raise CategoriserError("bad_response")
        return parse_response(reply, {q.ref for q in items}, {o.id for o in options})


class GoogleToken:
    """An access token from Application Default Credentials, loaded on first use.

    Loading is lazy so building the categoriser never touches the network, and the token
    is refreshed only once it has expired.
    """

    def __init__(self) -> None:
        self._creds: Credentials | None = None

    def __repr__(self) -> str:
        return "<GoogleToken>"

    def __call__(self) -> str:
        try:
            if self._creds is None:
                self._creds, _ = google.auth.default(scopes=SCOPES)
            if not self._creds.valid:
                self._creds.refresh(google.auth.transport.requests.Request())  # type: ignore[no-untyped-call]
        except google.auth.exceptions.GoogleAuthError:
            raise CategoriserError("auth") from None
        return str(self._creds.token)


def make_categoriser() -> Categoriser | None:
    """The configured categoriser, or None when `CATEGORISER_MODEL` is blank."""
    if not settings.CATEGORISER_MODEL:
        return None
    return VertexCategoriser(
        http=httpx.Client(timeout=30.0),
        project=settings.GCP_PROJECT,
        location=settings.CATEGORISER_LOCATION,
        model=settings.CATEGORISER_MODEL,
        token=GoogleToken(),
    )
