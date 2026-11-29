"""The Vertex AI adapter: where it posts, how it authenticates, and how failures surface."""

import json
from decimal import Decimal

import google.auth
import google.auth.exceptions
import httpx
import pytest
from django.test import override_settings

from ledger.categoriser import GoogleToken, VertexCategoriser, make_categoriser, vertex_host
from ledger.domain.categorise import CategoriserError, CategoryAnswer, CategoryOption, CategoryQuery
from tests.fakes.categoriser import FakeCategoriser

QUERY = CategoryQuery("q0", "Corner Shop", -1250, "GBP", "GB", "5411")
OPTIONS = [CategoryOption(7, "Groceries / Supermarket"), CategoryOption(9, "Eating out / Cafe")]


def _reply(results: list[dict[str, object]]) -> dict[str, object]:
    return {
        "candidates": [
            {
                "finishReason": "STOP",
                "content": {"parts": [{"text": json.dumps({"results": results})}]},
            }
        ]
    }


def _adapter(handler: httpx.MockTransport, location: str = "eu") -> VertexCategoriser:
    return VertexCategoriser(
        http=httpx.Client(transport=handler),
        project="p",
        location=location,
        model="m",
        token=lambda: "tok",
    )


def test_posts_to_eu_rep_host_and_path() -> None:
    seen: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(
            200, json=_reply([{"ref": "q0", "category_id": 7, "confidence": 0.93}])
        )

    answers = _adapter(httpx.MockTransport(handle)).categorise([QUERY], OPTIONS)

    assert answers == [CategoryAnswer("q0", 7, Decimal("0.930"))]
    (request,) = seen
    assert request.method == "POST"
    assert str(request.url) == (
        "https://aiplatform.eu.rep.googleapis.com/v1/projects/p/locations/eu"
        "/publishers/google/models/m:generateContent"
    )
    assert request.headers["Authorization"] == "Bearer tok"
    body = json.loads(request.content)
    assert "systemInstruction" in body and "generationConfig" in body


def test_answers_only_for_offered_refs_and_ids() -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json=_reply(
                [
                    {"ref": "q0", "category_id": 99, "confidence": 0.9},
                    {"ref": "q5", "category_id": 7, "confidence": 0.9},
                ]
            ),
        )

    assert _adapter(httpx.MockTransport(handle)).categorise([QUERY], OPTIONS) == []


def test_vertex_host_global_and_region() -> None:
    assert vertex_host("eu") == "aiplatform.eu.rep.googleapis.com"
    assert vertex_host("us") == "aiplatform.us.rep.googleapis.com"
    assert vertex_host("global") == "aiplatform.googleapis.com"
    assert vertex_host("europe-west2") == "europe-west2-aiplatform.googleapis.com"


def test_http_500_raises_code_http_500() -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="Corner Shop -1250 leaked")

    with pytest.raises(CategoriserError) as caught:
        _adapter(httpx.MockTransport(handle)).categorise([QUERY], OPTIONS)
    assert caught.value.code == "http_500"
    assert str(caught.value) == "http_500"


def test_timeout_raises_timeout() -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out", request=request)

    with pytest.raises(CategoriserError) as caught:
        _adapter(httpx.MockTransport(handle)).categorise([QUERY], OPTIONS)
    assert caught.value.code == "timeout"
    assert caught.value.__cause__ is None


def test_connect_error_raises_network() -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no route", request=request)

    with pytest.raises(CategoriserError) as caught:
        _adapter(httpx.MockTransport(handle)).categorise([QUERY], OPTIONS)
    assert caught.value.code == "network"


def test_non_json_body_raises_bad_response() -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="<html>Corner Shop</html>")

    with pytest.raises(CategoriserError) as caught:
        _adapter(httpx.MockTransport(handle)).categorise([QUERY], OPTIONS)
    assert caught.value.code == "bad_response"


def test_json_that_is_not_an_object_raises_bad_response() -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=["Corner Shop"])

    with pytest.raises(CategoriserError) as caught:
        _adapter(httpx.MockTransport(handle)).categorise([QUERY], OPTIONS)
    assert caught.value.code == "bad_response"


def test_empty_batch_makes_no_call() -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no call expected")

    assert _adapter(httpx.MockTransport(handle)).categorise([], OPTIONS) == []


def test_close_closes_the_http_client() -> None:
    http = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(500)))
    adapter = VertexCategoriser(http=http, project="p", location="eu", model="m", token=str)
    adapter.close()
    assert http.is_closed


def test_token_is_fetched_per_call() -> None:
    tokens = iter(["one", "two"])
    seen: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers["Authorization"])
        return httpx.Response(200, json=_reply([]))

    adapter = VertexCategoriser(
        http=httpx.Client(transport=httpx.MockTransport(handle)),
        project="p",
        location="global",
        model="m",
        token=lambda: next(tokens),
    )
    adapter.categorise([QUERY], OPTIONS)
    adapter.categorise([QUERY], OPTIONS)
    assert seen == ["Bearer one", "Bearer two"]


@override_settings(CATEGORISER_MODEL="")
def test_disabled_when_model_blank() -> None:
    assert make_categoriser() is None


@override_settings(CATEGORISER_MODEL="m", CATEGORISER_LOCATION="eu", GCP_PROJECT="p")
def test_make_categoriser_builds_vertex_without_calling_google() -> None:
    # Credentials are loaded on the first call, not here, so this needs no network.
    assert isinstance(make_categoriser(), VertexCategoriser)


def test_fake_answers_by_merchant_and_records_calls() -> None:
    fake = FakeCategoriser({"Corner Shop": (7, Decimal("0.9"))})
    other = CategoryQuery("q1", "Unknown Ltd", -500, "GBP", "", "")

    answers = fake.categorise([QUERY, other], OPTIONS)

    assert answers == [CategoryAnswer("q0", 7, Decimal("0.9"))]
    assert fake.calls == [[QUERY, other]]


def test_fake_raises_its_failure_code() -> None:
    fake = FakeCategoriser({}, fail="http_503")
    with pytest.raises(CategoriserError) as caught:
        fake.categorise([QUERY], OPTIONS)
    assert caught.value.code == "http_503"
    assert fake.calls == [[QUERY]]


class _Creds:
    def __init__(self, valid: bool, fail: bool = False) -> None:
        self.valid, self.fail, self.token, self.refreshes = valid, fail, "t0", 0

    def refresh(self, request: object) -> None:
        if self.fail:
            raise google.auth.exceptions.RefreshError("secret detail")  # type: ignore[no-untyped-call]
        self.refreshes += 1
        self.token, self.valid = f"t{self.refreshes}", True


def test_google_token_loads_once_and_refreshes_only_when_invalid(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    creds = _Creds(valid=False)
    loads: list[object] = []

    def default(scopes: list[str]) -> tuple[_Creds, str]:
        loads.append(scopes)
        return creds, "p"

    monkeypatch.setattr(google.auth, "default", default)
    token = GoogleToken()
    assert loads == []  # nothing happens until the first call

    assert token() == "t1"
    assert token() == "t1"  # still valid, so no second refresh
    creds.valid = False
    assert token() == "t2"
    assert loads == [["https://www.googleapis.com/auth/cloud-platform"]]


def test_google_token_failure_raises_auth(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(google.auth, "default", lambda scopes: (_Creds(False, fail=True), "p"))
    with pytest.raises(CategoriserError) as caught:
        GoogleToken()()
    assert caught.value.code == "auth"
    assert "secret" not in str(caught.value)
