"""Static checks on the Cloud Run Terraform that the API validates only at apply time.

A plan succeeds without these, so a broken container layout first shows up as a
failed staging deploy. Checking the source here catches it in `make check`.
"""

import re
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent.parent / "infra" / "app"
RUN_TF = APP_DIR / "run.tf"
IAP_TF = APP_DIR / "iap.tf"


def _blocks(text: str, header: str) -> list[str]:
    """Return the bodies of every `header {` block in text, matching braces."""
    bodies = []
    for match in re.finditer(rf"(?m)^\s*{header}\s*\{{", text):
        depth, start = 1, match.end()
        i = start
        while depth:
            depth += {"{": 1, "}": -1}.get(text[i], 0)
            i += 1
        bodies.append(text[start : i - 1])
    return bodies


def _container_name(body: str) -> str:
    match = re.search(r"(?m)^\s*name\s*=\s*(\S+)", body)
    assert match, f"container without a name:\n{body}"
    return match.group(1).strip('"')


def _depends_on(body: str) -> list[str]:
    match = re.search(r"(?m)^\s*depends_on\s*=\s*\[([^\]]*)\]", body)
    if not match:
        return []
    return [d.strip().strip('"') for d in match.group(1).split(",") if d.strip()]


def _resources() -> dict[str, str]:
    text = RUN_TF.read_text() + IAP_TF.read_text()
    out = {}
    for match in re.finditer(r'(?m)^resource\s+"(google_cloud_run_v2_\w+)"\s+"(\w+)"', text):
        (body,) = _blocks(text[match.start() :], r"resource[^\n{]*")[:1]
        out[f"{match.group(1)}.{match.group(2)}"] = body
    return out


def test_finds_every_cloud_run_workload() -> None:
    # Guards the parser: if it stops seeing a resource, the check below is hollow.
    workloads = {k for k, body in _resources().items() if _blocks(body, "containers")}
    assert workloads == {
        "google_cloud_run_v2_service.api",
        "google_cloud_run_v2_service.admin",
        "google_cloud_run_v2_job.migrate",
        "google_cloud_run_v2_job.sync",
        "google_cloud_run_v2_job.daily",
        "google_cloud_run_v2_job.acceptance",
    }


def test_container_dependencies_have_startup_probes() -> None:
    # Cloud Run rejects depends_on unless every container it names has a startup
    # probe ("Dependent container ... must have startup probe specified"). Issue #73.
    for resource, body in _resources().items():
        containers = {_container_name(c): c for c in _blocks(body, "containers")}
        for name, container in containers.items():
            for dep in _depends_on(container):
                assert dep in containers, f"{resource}: {name} depends on unknown {dep}"
                assert _blocks(containers[dep], "startup_probe"), (
                    f"{resource}: {name} depends on {dep}, which has no startup_probe"
                )


def test_admin_is_iap_only_with_its_own_role() -> None:
    admin = _resources()["google_cloud_run_v2_service.admin"]
    assert re.search(r"(?m)^\s*iap_enabled\s*=\s*true\b", admin)
    assert "max_instance_count = 1" in admin
    # SERVICE_ROLE comes from the env map, so check the map the service uses.
    assert re.search(r'SERVICE_ROLE\s*=\s*"admin"', IAP_TF.read_text())


def test_no_public_invoker_on_admin() -> None:
    # IAP is the only way in. An allUsers invoker would let anyone past the
    # Cloud Run edge, leaving only the in-app JWT check.
    for path in (RUN_TF, IAP_TF):
        text = path.read_text()
        pattern = r'(?m)^resource\s+"google_cloud_run_v2_service_iam_\w+"[^{]*\{'
        for match in re.finditer(pattern, text):
            body = _blocks(text[match.start() :], r"resource[^\n{]*")[0]
            if "service.admin" in body:
                assert "allUsers" not in body and "allAuthenticatedUsers" not in body


def test_acceptance_job_gets_the_admin_role_from_the_admin_env() -> None:
    # The admin /api/v1 acceptance check trusts this value, so it must be the one the
    # admin service runs with, not a copy that could drift.
    job = _resources()["google_cloud_run_v2_job.acceptance"]
    assert re.search(
        r'name\s*=\s*"ADMIN_SERVICE_ROLE"\s*\n\s*value\s*=\s*local\.admin_env\.SERVICE_ROLE\b', job
    )


def test_jobs_get_categoriser_env() -> None:
    # Every job container reads its env from job_env, so the model settings must be
    # in that map and every job must use it. Otherwise one job runs without a model.
    main = (APP_DIR / "main.tf").read_text()
    (job_env,) = _blocks(main, r"job_env\s*=\s*merge\([^\n]*")
    assert re.search(r"(?m)^\s*CATEGORISER_MODEL\s*=\s*var\.categoriser_model\b", job_env)
    assert re.search(r"(?m)^\s*CATEGORISER_LOCATION\s*=\s*var\.categoriser_location\b", job_env)
    resources = _resources()
    for name in ("migrate", "sync", "daily", "acceptance"):
        assert "for_each = local.job_env" in resources[f"google_cloud_run_v2_job.{name}"]
