"""Static checks on the Cloud Run Terraform that the API validates only at apply time.

A plan succeeds without these, so a broken container layout first shows up as a
failed staging deploy. Checking the source here catches it in `make check`.
"""

import re
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent.parent / "infra" / "app"
RUN_TF = APP_DIR / "run.tf"
IAP_TF = APP_DIR / "iap.tf"


def _read(path: Path) -> str:
    """A Terraform file with every run of spaces and tabs squeezed to one space.

    `terraform fmt` realigns a whole block when one key changes length, so the checks
    below read the file this way and never depend on how far apart things sit.
    """
    return re.sub(r"[ \t]+", " ", path.read_text())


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
    text = _read(RUN_TF) + _read(IAP_TF)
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
        "google_cloud_run_v2_job.sync_scheduled",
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
    assert re.search(r"(?m)^\s*max_instance_count\s*=\s*1\b", admin)
    # SERVICE_ROLE comes from the env map, so check the map the service uses.
    assert re.search(r'SERVICE_ROLE\s*=\s*"admin"', _read(IAP_TF))


def test_no_public_invoker_on_admin() -> None:
    # IAP is the only way in. An allUsers invoker would let anyone past the
    # Cloud Run edge, leaving only the in-app JWT check.
    for path in (RUN_TF, IAP_TF):
        text = _read(path)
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
        r'name\s*=\s*"ADMIN_SERVICE_ROLE"\s+value\s*=\s*local\.admin_env\.SERVICE_ROLE\b', job
    )


def test_jobs_get_categoriser_env() -> None:
    # Every job container reads its env from job_env, so the model settings must be
    # in that map and every job must use it. Otherwise one job runs without a model.
    main = _read(APP_DIR / "main.tf")
    (job_env,) = _blocks(main, r"job_env\s*=\s*merge\([^\n]*")
    assert re.search(r"(?m)^\s*CATEGORISER_MODEL\s*=\s*var\.categoriser_model\b", job_env)
    assert re.search(r"(?m)^\s*CATEGORISER_LOCATION\s*=\s*var\.categoriser_location\b", job_env)
    resources = _resources()
    for name in ("migrate", "sync", "sync_scheduled", "daily", "acceptance"):
        assert "for_each = local.job_env" in resources[f"google_cloud_run_v2_job.{name}"]


def test_api_runtime_can_invoke_only_sync() -> None:
    # POST /sync starts the sync job, so api-runtime may run that one job and nothing else.
    # A project-level Run role would let a stolen API token start migrate or daily too.
    grants = []
    for path in sorted(APP_DIR.glob("*.tf")):
        text = _read(path)
        for match in re.finditer(r'(?m)^resource\s+"(google_\w+_iam_\w+)"\s+"(\w+)"', text):
            body = _blocks(text[match.start() :], r"resource[^\n{]*")[0]
            if "google_service_account.api." in body:
                grants.append((path.name, match.group(1), match.group(2), body))
    run_grants = [g for g in grants if "roles/run." in g[3] or "cloud_run" in g[1]]
    assert len(run_grants) == 1, [g[:3] for g in run_grants]
    ((file, kind, _, body),) = run_grants
    assert (file, kind) == ("iam.tf", "google_cloud_run_v2_job_iam_member")
    assert "for_each" not in body
    assert re.search(r"(?m)^\s*name\s*=\s*google_cloud_run_v2_job\.sync\.name\s*$", body)
    assert re.search(r'(?m)^\s*role\s*=\s*"roles/run\.invoker"\s*$', body)
    assert re.search(r"(?m)^\s*member\s*=\s*google_service_account\.api\.member\s*$", body)
    # The api member reaches project-level roles only through the shared runtime_members map,
    # which carries the SQL roles. Guard that it never picks up a Run role there.
    iam = _read(APP_DIR / "iam.tf")
    (sql_locals,) = _blocks(iam, r"locals")
    assert "roles/run." not in sql_locals


def test_api_knows_its_region() -> None:
    # The Run API URL needs the region, and only the API calls it.
    main = _read(APP_DIR / "main.tf")
    (api_env,) = _blocks(main, r"api_env\s*=\s*merge\([^\n]*")
    assert re.search(r"(?m)^\s*GOOGLE_CLOUD_REGION\s*=\s*var\.region\b", api_env)


def _args(body: str) -> list[str]:
    match = re.search(r"(?m)^\s*args\s*=\s*\[([^\]]*)\]", body)
    assert match, f"no args in:\n{body}"
    return [a.strip().strip('"') for a in match.group(1).split(",") if a.strip()]


def job_command_args(resource: str) -> list[str]:
    """The args of a Cloud Run job's app container, as `spending.jobrun` receives them."""
    (app, *_) = _blocks(_resources()[f"google_cloud_run_v2_job.{resource}"], "containers")
    assert _container_name(app) == "app"
    return _args(app)


def test_only_scheduled_sync_runs_carry_the_scheduler_label() -> None:
    # Spec 4.12: a sync started without overrides, by POST /sync or by hand, records itself
    # as manual (the command's default). Neither the API's nor the scheduler's role allows
    # an args override, so the scheduler starts its own copy of the job, whose args say so.
    resources = _resources()
    (sync_app, _) = _blocks(resources["google_cloud_run_v2_job.sync"], "containers")
    (scheduled_app, _) = _blocks(resources["google_cloud_run_v2_job.sync_scheduled"], "containers")
    assert _args(sync_app) == ["sync"]
    assert _args(scheduled_app) == ["sync", "--trigger", "scheduler"]


def test_scheduled_sync_job_matches_the_sync_job() -> None:
    # Two copies of one job drift unless something checks them. Only the name and the
    # trigger may differ.
    resources = _resources()
    sync = resources["google_cloud_run_v2_job.sync"]
    scheduled = resources["google_cloud_run_v2_job.sync_scheduled"]
    assert re.search(r'(?m)^\s*name\s*=\s*"sync-scheduled"\s*$', scheduled)
    assert (
        scheduled.replace('"sync-scheduled"', '"sync"').replace(
            '"sync", "--trigger", "scheduler"', '"sync"'
        )
        == sync
    )


def _scheduler_targets() -> dict[str, str]:
    """The Cloud Scheduler job names and the Cloud Run job resource each one starts."""
    text = _read(APP_DIR / "scheduler.tf")
    (local_block,) = _blocks(text, "locals")
    (jobs,) = _blocks(local_block, r"scheduled_jobs\s*=")
    found = re.findall(r"(?m)^\s*(\w+)\s*=\s*\{\s*job\s*=\s*google_cloud_run_v2_job\.(\w+)", jobs)
    return dict(found)


def test_scheduler_starts_the_scheduled_sync_job_only() -> None:
    assert _scheduler_targets() == {"sync": "sync_scheduled", "daily": "daily"}
    text = _read(APP_DIR / "scheduler.tf")
    # The URL names the Cloud Run job, not the Scheduler job's key.
    assert "/jobs/${each.value.job.name}:run" in text
    assert "/jobs/${each.key}:run" not in text
    # The invoker grant follows the same map, so scheduler can't start the plain sync job.
    grant = _blocks(text, r'resource\s+"google_cloud_run_v2_job_iam_member"\s+"scheduler"')[0]
    assert "for_each = local.scheduled_jobs" in grant
    assert "name = each.value.job.name" in grant


def _env_local(name: str, path: Path) -> str:
    (body,) = _blocks(_read(path), rf"{name}\s*=\s*merge\([^\n]*")
    return body


API_HOST_LOCAL = 'api_host = "api-${data.google_project.this.number}.${var.region}.run.app"'


def test_api_answers_only_on_its_own_hosts() -> None:
    assert API_HOST_LOCAL in _read(APP_DIR / "main.tf")
    api_env = _env_local("api_env", APP_DIR / "main.tf")
    match = re.search(r"(?ms)^\s*ALLOWED_HOSTS\s*=\s*join\((.*?)\)\s*$", api_env)
    assert match, "api_env must pin ALLOWED_HOSTS"
    hosts = match.group(1)
    assert "local.api_host" in hosts
    assert "var.api_extra_hosts" in hosts
    assert "*" not in hosts


def test_api_links_and_acceptance_url_share_one_base() -> None:
    # The acceptance tests check every `next` link starts with API_URL, so both must be
    # the same https URL on the api's pinned host.
    assert 'api_base_url = "https://${local.api_host}"' in _read(APP_DIR / "main.tf")
    api_env = _env_local("api_env", APP_DIR / "main.tf")
    assert re.search(r"(?m)^\s*API_BASE_URL\s*=\s*local\.api_base_url\s*$", api_env)
    job = _resources()["google_cloud_run_v2_job.acceptance"]
    assert re.search(r'name\s*=\s*"API_URL"\s+value\s*=\s*local\.api_base_url', job)


def test_admin_answers_only_on_its_own_hosts() -> None:
    # admin_env merges api_env, so it must name its own hosts or it would take the api's.
    admin_env = _env_local("admin_env", IAP_TF)
    match = re.search(r"(?ms)^\s*ALLOWED_HOSTS\s*=\s*join\((.*?)\)\s*\)\s*$", admin_env)
    assert match, "admin_env must pin ALLOWED_HOSTS"
    hosts = match.group(1)
    assert '"admin-${data.google_project.this.number}.${var.region}.run.app"' in hosts
    assert "var.admin_extra_hosts" in hosts
    assert "*" not in hosts


def test_acceptance_job_knows_the_admin_hosts() -> None:
    job = _resources()["google_cloud_run_v2_job.acceptance"]
    assert re.search(
        r'name\s*=\s*"ADMIN_ALLOWED_HOSTS"\s+value\s*=\s*local\.admin_env\.ALLOWED_HOSTS',
        job,
    )


def test_acceptance_job_knows_the_api_hosts() -> None:
    job = _resources()["google_cloud_run_v2_job.acceptance"]
    assert re.search(
        r'name\s*=\s*"API_ALLOWED_HOSTS"\s+value\s*=\s*local\.api_env\.ALLOWED_HOSTS', job
    )
