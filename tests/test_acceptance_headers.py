"""Acceptance responses look headers up whatever case the server sent them in.

Cloud Run sends header names in lower case (`retry-after`), while code and docs spell them
`Retry-After`. A case-sensitive lookup failed the staging deploy of 0ac9f4b (issue #208).
"""

import pytest

from tests.acceptance.conftest import Response


def test_lowercase_header_found_by_its_usual_spelling() -> None:
    resp = Response(429, {"retry-after": "3600"}, {"code": "rate_limited"})
    assert resp.headers["Retry-After"] == "3600"
    assert resp.headers["RETRY-AFTER"] == "3600"
    assert "Retry-After" in resp.headers


def test_mixed_case_header_found_in_lower_case() -> None:
    resp = Response(302, {"X-Goog-IAP-Generated-Response": "true"}, "")
    assert resp.headers["x-goog-iap-generated-response"] == "true"
    assert resp.headers.get("X-GOOG-IAP-GENERATED-RESPONSE") == "true"


def test_missing_header_still_raises() -> None:
    resp = Response(202, {"content-type": "application/json"}, {"execution": "x"})
    with pytest.raises(KeyError):
        resp.headers["Retry-After"]
    assert resp.headers.get("Retry-After") is None
