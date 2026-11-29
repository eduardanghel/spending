"""Which machine each workflow job runs on.

Everything runs on our own runner VM except the jobs that hold prod credentials, which stay
on GitHub's runners. Until the pending infra/bootstrap change makes GCP refuse prod
credentials to self-hosted runners, these tests are the only thing that keeps prod off the
VM. The self-hosted jobs also mustn't upload caches to GitHub, because that traffic leaves
the VM as billed egress.
"""

import json
from pathlib import Path
from typing import Any

import yaml

WORKFLOWS = Path(__file__).resolve().parents[2] / ".github" / "workflows"
RUNNER = ["self-hosted", "spending"]
# The host registers three pools, and a runner carries exactly one of these labels. Heavy CI
# can't fill every slot, and long agent runs can't starve the short jobs that keep the loop
# moving.
POOLS = {"general", "ci", "control"}
GENERAL = [*RUNNER, "general"]
CI_POOL = [*RUNNER, "ci"]
CONTROL = [*RUNNER, "control"]
# Jobs on the ci and control pools, as (workflow file, job). Every other job is general.
IN_CI = {("ci.yml", "python"), ("ci.yml", "docker"), ("deploy-staging.yml", "build")}
IN_CONTROL = {
    *(("orchestrator.yml", j) for j in ("owner", "reconcile")),
    *(("agent.yml", j) for j in ("brief", "gcp", "publish", "hand-back")),
    *(
        ("ci.yml", j)
        for j in (
            "changes",
            "history",
            "wake",
            "terraform-token",
            "terraform-comment",
            "terraform-token-cleanup",
        )
    ),
    *(("rebase.yml", j) for j in ("rebase", "hand-back")),
    ("deploy-staging.yml", "wake"),
}
# Hosted by choice: they have to work when the runner VM doesn't.
HOSTED = {("digest.yml", "summary"), ("runner-watchdog.yml", "watch")}
# Reusable workflows, whose callers choose the runner through the `runs-on` input.
REUSABLE_RUNS_ON = "${{ fromJSON(inputs.runs-on) }}"


def _workflows() -> dict[str, dict[str, Any]]:
    found = {p.name: yaml.safe_load(p.read_text()) for p in sorted(WORKFLOWS.glob("*.yml"))}
    assert found, f"no workflows under {WORKFLOWS}"
    return found


def _jobs() -> list[tuple[str, str, dict[str, Any]]]:
    jobs = []
    for name, wf in _workflows().items():
        # Workflow-level env reaches every job, so a prod reference there counts for each.
        shared = json.dumps(wf.get("env", {}))
        for job_id, job in wf["jobs"].items():
            jobs.append((name, job_id, {**job, "_shared_env": shared}))
    return jobs


def _is_prod(job: dict[str, Any]) -> bool:
    """A job that names prod's GCP variables, or calls a reusable workflow for prod."""
    passed = job.get("with") or {}
    return (
        "GCP_PROD_" in json.dumps(job)
        or str(passed.get("env", "")).lower() == "prod"
        or str(passed.get("key", "")).upper() == "PROD"
    )


def _runs_on(job: dict[str, Any]) -> Any:
    """Where a job runs. For a call to a reusable workflow, the runs-on value it passes."""
    if "uses" in job:
        raw = (job.get("with") or {}).get("runs-on")
        return json.loads(raw) if raw else None
    return job.get("runs-on")


def _triggers(wf: dict[Any, Any]) -> Any:
    # PyYAML reads the bare key `on` as True.
    return wf.get("on", wf.get(True))


def _is_reusable(wf: dict[str, Any]) -> bool:
    triggers = _triggers(wf)
    return isinstance(triggers, dict) and "workflow_call" in triggers


def _self_hosted(name: str, job: dict[str, Any]) -> bool:
    runs_on = job.get("runs-on")
    if runs_on == REUSABLE_RUNS_ON:
        return True  # staging calls it on the VM, so it's held to the VM's rules
    return isinstance(runs_on, list) and runs_on[: len(RUNNER)] == RUNNER


def test_every_job_runs_on_the_runner_except_prod() -> None:
    wfs = _workflows()
    wrong = []
    for name, job_id, job in _jobs():
        if (name, job_id) in HOSTED:
            if job.get("runs-on") != "ubuntu-latest":
                wrong.append(f"{name}:{job_id} must stay on GitHub's runners")
            continue
        if _is_prod(job):
            continue  # test_prod_deploy_stays_hosted
        if "uses" in job:
            # A call to a reusable workflow; its jobs run where `runs-on` says.
            runs_on = _runs_on(job)
            if runs_on != GENERAL:
                wrong.append(f"{name}:{job_id} calls {job['uses']} with runs-on {runs_on}")
            continue
        if _is_reusable(wfs[name]):
            if job.get("runs-on") != REUSABLE_RUNS_ON:
                wrong.append(f"{name}:{job_id} must take its runner from inputs.runs-on")
            continue
        key = (name, job_id)
        want = CI_POOL if key in IN_CI else CONTROL if key in IN_CONTROL else GENERAL
        if job.get("runs-on") != want:
            wrong.append(f"{name}:{job_id} runs on {job.get('runs-on')!r}, not {want}")
    assert not wrong, "\n".join(wrong)


def test_prod_deploy_stays_hosted() -> None:
    # Found by what the jobs touch, not by name, so a new prod job in any file is held to it.
    prod = {(name, job_id): _runs_on(job) for name, job_id, job in _jobs() if _is_prod(job)}
    known = {
        ("deploy-prod.yml", "promote"),
        ("deploy-prod.yml", "deploy"),
        ("ci.yml", "terraform-prod"),
    }
    assert known <= prod.keys(), f"the prod check no longer finds {known - prod.keys()}"
    wrong = {job: runs_on for job, runs_on in prod.items() if runs_on != "ubuntu-latest"}
    assert not wrong, f"prod jobs off GitHub's runners: {wrong}"

    wfs = _workflows()

    # No default, so a caller that forgets the input fails instead of landing on the VM.
    runs_on_input = _triggers(wfs["_deploy.yml"])["workflow_call"]["inputs"]["runs-on"]
    assert runs_on_input == {"type": "string", "required": True}

    staging = wfs["deploy-staging.yml"]["jobs"]["deploy"]
    assert json.loads(staging["with"]["runs-on"]) == GENERAL


def test_heavy_ci_uses_the_ci_pool() -> None:
    wfs = _workflows()
    ci = wfs["ci.yml"]["jobs"]
    assert ci["python"]["runs-on"] == CI_POOL
    assert ci["docker"]["runs-on"] == CI_POOL
    assert wfs["deploy-staging.yml"]["jobs"]["build"]["runs-on"] == CI_POOL
    # The suite takes about 14 minutes alone on the runner, against 20 on a hosted one.
    assert ci["python"]["timeout-minutes"] >= 30

    # The host keeps at most 2 ci runners. Anything else in that pool would queue behind
    # the heavy jobs, or take a slot from them.
    in_pool = {
        (name, job_id)
        for name, job_id, job in _jobs()
        if isinstance(job.get("runs-on"), list) and "ci" in job["runs-on"]
    }
    assert in_pool == IN_CI


def test_every_self_hosted_job_is_in_exactly_one_pool() -> None:
    labels = [
        (f"{name}:{job_id}", _runs_on(job))
        for name, job_id, job in _jobs()
        if isinstance(_runs_on(job), list)
    ]
    assert labels
    wrong = [
        (job, runs_on)
        for job, runs_on in labels
        if runs_on[: len(RUNNER)] != RUNNER or len(POOLS & set(runs_on)) != 1
    ]
    assert not wrong, wrong


def _steps(job: dict[str, Any]) -> list[dict[str, Any]]:
    return list(job.get("steps", []))


def test_no_gha_cache_on_self_hosted() -> None:
    uploads = []
    for name, job_id, job in _jobs():
        if not _self_hosted(name, job):
            continue
        for step in _steps(job):
            uses = str(step.get("uses", ""))
            opts = step.get("with") or {}
            where = f"{name}:{job_id} {uses or step.get('name')}"
            if uses.startswith("astral-sh/setup-uv@") and opts.get("enable-cache") is not False:
                uploads.append(f"{where} must set enable-cache: false")
            if uses.startswith(("actions/cache@", "actions/cache/save@")):
                uploads.append(f"{where} saves a GitHub cache")
            if any("type=gha" in str(v) for v in opts.values()):
                uploads.append(f"{where} uses the GitHub Actions cache")
    assert not uploads, "\n".join(uploads)


def test_buildx_uses_the_sandbox_network() -> None:
    # Nested bridge networks inside a gVisor sandbox can barely download, so buildkit has to
    # use the sandbox's own network (docs/research/2026-11-29-runner-spike.md).
    missing = [
        f"{name}:{job_id}"
        for name, job_id, job in _jobs()
        if _self_hosted(name, job)
        for step in _steps(job)
        if str(step.get("uses", "")).startswith("docker/setup-buildx-action@")
        and "network=host" not in str((step.get("with") or {}).get("driver-opts", ""))
    ]
    assert not missing, f"setup-buildx-action without driver-opts: network=host in {missing}"
