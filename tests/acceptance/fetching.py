"""The acceptance tests' HTTP client for the deployed API.

It lives apart from conftest.py so unit tests can import it without loading the
acceptance fixtures and the Django imports they bring.
"""

import http.client
import json
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from typing import Any


class Headers(Mapping[str, str]):
    """Response headers, looked up without regard to case, as HTTP names are.

    Cloud Run sends them in lower case, so `headers["Retry-After"]` must still find
    `retry-after`.
    """

    def __init__(self, items: Mapping[str, str]) -> None:
        self._items = {name.lower(): value for name, value in items.items()}

    def __getitem__(self, name: str) -> str:
        return self._items[name.lower()]

    def __iter__(self) -> Iterator[str]:
        return iter(self._items)

    def __len__(self) -> int:
        return len(self._items)

    def __repr__(self) -> str:
        return f"Headers({self._items!r})"


@dataclass(frozen=True)
class Response:
    status: int
    headers: Mapping[str, str]
    body: Any  # parsed JSON, or text when the body isn't JSON

    def __post_init__(self) -> None:
        object.__setattr__(self, "headers", Headers(self.headers))


Get = Callable[[str], tuple[int, Any]]
Fetch = Callable[..., Response]


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


FETCH_ATTEMPTS = 3
FETCH_RETRY_PAUSE_SECONDS = 2
# What a dropped connection or a timeout raises. HTTPError is a URLError too, but `_send`
# turns it into a Response first, so a 4xx or 5xx is never retried. HTTPException covers
# a connection cut partway through the body (IncompleteRead), which `resp.read()` raises
# after the status has already arrived.
DROPPED = (urllib.error.URLError, TimeoutError, ConnectionError, http.client.HTTPException)
SAFE_METHODS = ("GET", "HEAD", "OPTIONS")


def make_fetch(api_url: str) -> Fetch:
    """GET a URL or path on the deployed API, or POST when json_body is given.

    `body` sends raw bytes instead (a multipart upload), with a POST unless `method` says otherwise.
    `method` overrides that (PATCH, PUT, or a bodiless POST).

    4xx and 5xx are returned, not raised. A dropped connection or a timeout is retried, but
    only for a GET (or HEAD, OPTIONS) or a call passing `retry_safe=True`: a write may have
    reached the server before the connection dropped, and sending it again could apply it
    twice.
    """

    def _fetch(
        url_or_path: str,
        *,
        headers: dict[str, str] | None = None,
        follow_redirects: bool = True,
        json_body: Any = None,
        body: bytes | None = None,
        method: str | None = None,
        retry_safe: bool = False,
    ) -> Response:
        if json_body is not None and body is not None:
            raise ValueError("pass json_body or body, not both")
        url = url_or_path if "://" in url_or_path else api_url + url_or_path
        send = {"Accept": "application/json", **(headers or {})}
        data = None
        if json_body is not None:
            data = json.dumps(json_body).encode()
            send["Content-Type"] = "application/json"
        elif body is not None:
            data = body  # the caller sets Content-Type, as a multipart upload must
        req = urllib.request.Request(url, data=data, headers=send, method=method)  # noqa: S310
        attempts = FETCH_ATTEMPTS if retry_safe or req.get_method() in SAFE_METHODS else 1
        for attempt in range(attempts):
            try:
                return _send(req, follow_redirects)
            except DROPPED:
                if attempt == attempts - 1:
                    raise
                time.sleep(FETCH_RETRY_PAUSE_SECONDS)
        raise AssertionError("unreachable")

    return _fetch


def _send(req: urllib.request.Request, follow_redirects: bool) -> Response:
    opener = urllib.request.build_opener(*([] if follow_redirects else [_NoRedirect]))
    try:
        resp = opener.open(req, timeout=30)
    except urllib.error.HTTPError as err:
        resp = err
    with resp:
        text = resp.read().decode()
        try:
            body: Any = json.loads(text)
        except json.JSONDecodeError:
            body = text
        return Response(resp.status, dict(resp.headers.items()), body)
