"""Static checks on the Cloud Run Terraform that the API validates only at apply time.

A plan succeeds without these, so a broken container layout first shows up as a
failed staging deploy. Checking the source here catches it in `make check`.
"""

import re
from pathlib import Path

RUN_TF = Path(__file__).resolve().parent.parent / "infra" / "app" / "run.tf"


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
    text = RUN_TF.read_text()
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
        "google_cloud_run_v2_job.migrate",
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
