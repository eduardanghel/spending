import os

from tests.acceptance.conftest import Get


def test_health_reports_the_deployed_version(get: Get) -> None:
    status, body = get("/health")
    assert status == 200
    assert body["status"] == "ok"
    assert body["version"] == os.environ["APP_VERSION"]
