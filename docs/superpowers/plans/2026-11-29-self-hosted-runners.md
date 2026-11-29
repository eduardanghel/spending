# Self-hosted Runners Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Every non-prod GitHub Actions job runs on one self-healing spot VM in London, each job in a fresh gVisor sandbox, for about $65 a month.

**Architecture:**
- One `e2-standard-4` spot VM in a regional managed instance group (size 1, auto-healing), in a dedicated runner project.
- A supervisor on the host keeps up to 7 single-use runner sandboxes. It gets their configs from a private Cloud Run service, which alone holds the GitHub App key.
- The pipeline recognises jobs lost to a reclaim and starts them again without counting a try. Prod is refused to self-hosted runners at the WIF layer.

**Tech stack:** Terraform (google provider), GCE, Cloud Run, Secret Manager, gVisor (`runsc`), Docker, the GitHub Actions runner, Python 3.13 (supervisor and service, stdlib plus `google-auth` only), bash, pytest.

**Spec:** `docs/superpowers/specs/2026-11-29-self-hosted-runners-design.md`

## Global Constraints

- **Region and project:** region `europe-west2`, project `spending-runners-<suffix>`, which Eddie creates.
- **The VM:** `e2-standard-4` spot, a 100 GB `pd-balanced` disk, and termination action `DELETE`.
- **The instance group:** regional, size 1, distribution shape `ANY`, auto-healing on the supervisor's HTTP health check.
- **The only ingress rule:** `130.211.0.0/22` and `35.191.0.0/16` to the health port.
- **Limits:** at most 7 sandboxes, and `MAX_RUNS=5`.
- **Runner labels and `runs-on`:** runners register with `self-hosted, linux, x64, spending`. Workflows use `runs-on: [self-hosted, spending]`.
- **The GitHub App:** repository Administration: write only, installed on `spending` only. Its key lives only in the runner project's Secret Manager and is read only by the Cloud Run service.
- **Prod stays off the VM:** prod WIF bindings require `assertion.runner_environment == 'github-hosted'`. `deploy-prod.yml`, CI `terraform-prod` and the watchdog stay on `ubuntu-latest`.
- **Lost restarts:** at most 2 per item (`lost-N` labels), then the item is an ordinary failure.
- **Budget:** $100 a month, with alerts at 50% and 90%.
- **Human-only:** everything under `infra/runners/` and `infra/bootstrap/`, and the runner image and host files, are applied or built by Eddie. That keeps agents from changing what runs on the host. The host files are delivered through Terraform, and the image is pinned by digest.
- **Commits** follow CLAUDE.md "Writing > Commits". Shell passes `bash -n` and `shellcheck -S warning`, and Python passes `make lint type`.

## Review Focus

1. **A sandbox reaching the metadata server, the host, or another sandbox,** including over DNS and over raw sockets. Task 3's isolation test owns this.
2. **The supervisor dying while the VM lives.** The health check must fail so the instance group replaces the VM. Covered by Task 3's `test_health_fails_when_pool_is_empty_too_long`.
3. **The Cloud Run service being asked for anything but a JIT config or a clean-up,** for example other labels, another repo, or a runner count over the cap. It must refuse. Covered by Task 4's validation tests.
4. **A lost job misread as a code failure, or a code failure misread as lost.** Either one breaks the try accounting. Task 6's detector tests use the spike's recorded API shapes for both cases.
5. **A stale-lock unlock while a deploy is really running.** It must never unlock. Covered by Task 7's `test_lock_of_a_running_deploy_is_kept`.

---

### Task 1: Eddie sets up the project, then the spike

**Files:**
- Create: `docs/research/2026-11-29-runner-spike.md` (the findings)
- Create: `infra/runners/spike/` (throwaway scripts, deleted at the end of the task)

**Steps:**
- [ ] **Step 1: Ask Eddie, as `blocked`, with exact commands.** Create project `spending-runners-<suffix>` in `europe-west2`, link billing, and enable `compute`, `run`, `secretmanager`, `artifactregistry`, `cloudbilling` and `billingbudgets`.
- [ ] **Step 2: Run the spike on a throwaway spot VM** in that project, from Eddie's local `gcloud` and `gh` (his credentials, used only for the spike). Install gVisor and Docker. Mint a JIT config with `gh api repos/eduardanghel/spending/actions/runners/generate-jitconfig` using labels `self-hosted,linux,x64,spike`. Run the runner in a `runsc` sandbox with its own `dockerd`.
- [ ] **Step 3: Run a scratch workflow on branch `spike/runner`.** It has the real `python` CI job (with the `services: postgres` block copied from `ci.yml:64-75`) and the real `docker` job (buildx with `docker-container`), on `runs-on: [self-hosted, spike]`. Record the flags each job needed. If either job can't pass under gVisor, **stop and ask Eddie** (Kata Containers or Firecracker on the same host is the fallback).
- [ ] **Step 4: Prove the isolation.** From inside the sandbox, `curl -m3 http://169.254.169.254/computeMetadata/v1/` and connections to the host and to a second sandbox must all fail. DNS must still resolve.
- [ ] **Step 5: Measure a lost job.** Start a 10-minute job, then delete the VM. Record the job's and run's `status`, `conclusion`, `runner_name`, timing, and check-run annotations from the API. Do it twice: once with the runner stopped by a shutdown script, and once with the runner killed outright.
- [ ] **Step 6: Measure memory and traffic.** Run 7 sandboxes running the `python` job at once. Record peak memory, and the egress of one CI run with and without `cache-to: type=gha`.
- [ ] **Step 7: Write up the findings, then clean up.** Write `docs/research/2026-11-29-runner-spike.md` with each finding, its evidence and the chosen flags. Then delete the spike VM, the `spike/runner` branch, the spike runners and `infra/runners/spike/`. Commit "Record what the runner spike proved".

### Task 2: The JIT-config service

**Files:**
- Create: `infra/runners/jit/app.py`, `infra/runners/jit/Dockerfile`
- Test: `tests/runners/test_jit.py`

**Interfaces:**
- **Produces:** an HTTP service with `POST /mint` → `{"encoded_jit_config": str, "runner_id": int}` and `POST /clean` → `{"deleted": int}`.
  - Both endpoints require a Google ID token whose email is the VM's service account (`RUNNER_SA` env).
  - `REPO` env is `eduardanghel/spending`. The labels are fixed in code as `["self-hosted","linux","x64","spending"]`, and runner names are `spending-<instance>-<n>`.
  - `/mint` refuses when the repo already has 7 or more `spending` runners online or busy.
- **Produces:** `github_app_token(app_id: str, key_pem: str, installation_id: str) -> str`, a JWT exchanged for an installation token, cached until 5 minutes before it expires.

- [ ] **Step 1: Write the failing tests** against a fake GitHub (an `http.server` fixture):
  - `test_mint_returns_one_config_with_fixed_labels`. A request body asking for other labels is ignored. GitHub receives exactly the fixed labels.
  - `test_mint_refuses_over_the_cap`. With 7 `spending` runners listed it returns 429, and GitHub's mint endpoint isn't called.
  - `test_clean_deletes_only_offline_spending_runners`. An offline `other` runner and an online `spending` runner are both kept.
  - `test_wrong_caller_is_refused`. An ID token for any other email returns 403, and so does a missing one.
  - `test_unknown_path_is_404`.
- [ ] **Step 2:** run `uv run pytest tests/runners/test_jit.py -q`. Expected: it fails, because there's no app yet.
- [ ] **Step 3: Implement `app.py`** with stdlib `http.server`. Verify ID tokens with `google.oauth2.id_token.verify_oauth2_token`. Sign the JWT with RS256, using the `cryptography` package that's already a dependency, or add it.
- [ ] **Step 4:** the tests pass, then `make lint type`.
- [ ] **Step 5: Commit** "Mint runner configs away from the runner VM".

### Task 3: The host: image, supervisor and isolation

**Files:**
- Create: `infra/runners/image/Dockerfile`, which is the official runner plus `dockerd`, `python3`, `gh`, `git`, `jq`, `curl`, and the flags from the spike.
- Create: `infra/runners/host/supervisor.py`, `infra/runners/host/startup.sh`, `infra/runners/host/shutdown.sh`, `infra/runners/host/firewall.sh`
- Test: `tests/runners/test_supervisor.py`, `tests/runners/test_host_scripts.py`

**Interfaces:**
- **Consumes:** Task 2's `/mint` and `/clean`.
- **Produces:**
  - `Pool(max_sandboxes: int, mint: Callable[[], str], start: Callable[[str], str], alive: Callable[[str], bool])` with `.tick() -> None` and `.drain() -> None`.
  - The health endpoint `GET :8081/health`. It returns 200 while the pool has filled at least once in the last 10 minutes, and 503 otherwise.

**Steps:**
- [ ] **Step 1: Write the failing tests.**
  - `test_tick_fills_up_to_max`
  - `test_finished_sandbox_is_replaced`
  - `test_drain_stops_new_sandboxes`
  - `test_mint_failure_backs_off_and_retries`
  - `test_health_fails_when_pool_is_empty_too_long`
  - `test_firewall_script_drops_metadata_host_and_peers`, which parses the generated `iptables` rules. They match on the sandbox bridge interface, drop `169.254.169.254`, the host address and the sandbox subnet, and allow egress.
- [ ] **Step 2:** they fail.
- [ ] **Step 3: Implement.**
  - **`supervisor.py`:** the pool loop, `runsc` `docker run --rm` with the spike's flags, a public DNS resolver, no mounts and its own network, the health server, and `SIGTERM` → `drain`.
  - **`startup.sh`:** installs gVisor and Docker, applies `firewall.sh`, starts the pull-through image cache, calls `/clean`, then starts the supervisor.
  - **`shutdown.sh`:** sends SIGTERM to the supervisor and stops the runner containers, so GitHub sees them shut down.
- [ ] **Step 4:** the tests pass, and so do `bash -n` and `shellcheck`.
- [ ] **Step 5: Commit** "Run each job in its own throwaway sandbox".

### Task 4: Terraform for the runner project and the prod WIF guard

**Files:**
- Create: `infra/runners/{main,variables,outputs,versions}.tf`, `infra/envs/runners.tfvars.example`
- Modify: `infra/bootstrap/main.tf`, the prod reader and deployer WIF bindings (`google_service_account_iam_member` `reader_wif` and `deployer_wif`, around lines 115–127)

**Interfaces:**
- **Consumes:** Task 2's image and Task 3's host files. Those files are read with `file()` into the instance template's metadata. The runner image and the jit image are pinned by digest variables.
- **Produces:** the VM service account email (output `runner_sa`) and the jit service URL (output `jit_url`), passed to the supervisor through metadata.

**Steps:**
- [ ] **Step 1: Write the resources the spec's section 2 lists.**
  - The service account. Its only roles are `roles/run.invoker` on the jit service and `roles/logging.logWriter`.
  - The VPC, with only the health-check ingress rule.
  - The template, the regional instance group with `ANY` and auto-healing, and the health check.
  - An Artifact Registry repository for the two images.
  - The Cloud Run jit service, running as its own service account with `secretAccessor` on the key secret only.
  - The secret container, and the budget at $100 with 50% and 90% alerts.
- [ ] **Step 2: Add the prod WIF condition.** In bootstrap, append `&& assertion.runner_environment == 'github-hosted'` to the prod bindings' attribute condition, guarded by `var.env == "prod"`.
- [ ] **Step 3: Check it.** Run `terraform fmt -recursive infra` and `terraform validate` in `infra/runners`. Run `terraform plan -lock=false` in `infra/bootstrap` against prod's backend. If the agent's read-only credentials can't plan prod, write the exact command for Eddie. Expected: only the two bindings change.
- [ ] **Step 4: Commit** "Describe the runner project in Terraform".

### Task 5: Move the workflows onto the runner

**Files:**
- Modify:
  - every job's `runs-on` in `.github/workflows/{orchestrator,agent,ci,rebase,deploy-staging,digest,claude-mention}.yml`, except CI `terraform-prod`;
  - `.github/workflows/_deploy.yml`, which gets a new `runs-on` string input. `deploy-staging.yml` passes `'["self-hosted","spending"]'` and `deploy-prod.yml` passes `'"ubuntu-latest"'`. Use `fromJSON`.
  - `pipeline/scripts/orchestrate.sh` (`MAX_RUNS` default 5).
- Create: `.github/workflows/runner-watchdog.yml` (`ubuntu-latest`, `schedule: "23 */2 * * *"`, `permissions: actions: read, issues: write`)
- Test: `tests/pipeline/test_workflows.py`

**Steps:**
- [ ] **Step 1: Write the failing tests.**
  - `test_every_job_runs_on_the_runner_except_prod`, which parses each workflow's YAML.
  - `test_prod_deploy_stays_hosted`.
  - `test_watchdog_asks_eddie_when_no_runner_for_two_hours`, which drives the watchdog's script (`pipeline/scripts/runner-watchdog.sh`) with a fake `gh`. A queued job older than 2 hours and no online `spending` runner should produce one comment on the open pipeline issue, deduplicated by a marker.
- [ ] **Step 2:** they fail.
- [ ] **Step 3: Implement it,** and run actionlint.
- [ ] **Step 4:** the tests pass.
- [ ] **Step 5: Commit** "Run the pipeline's jobs on its own runner".

### Task 6: Start lost jobs again without counting a try

**Files:**
- Create: `pipeline/scripts/lost_job.py`, with `is_lost(job: dict, annotations: list[dict]) -> bool`
- Modify:
  - `.github/workflows/agent.yml` `publish`, which calls the detector on `work`'s job and passes `WORK_LOST=true|false` to Report;
  - `pipeline/scripts/agent-report.sh` (`WORK_LOST=true` → give the try back, add `lost-N`, comment once; at `lost-2` and beyond, report as now);
  - `pipeline/scripts/orchestrate.sh` (lost CI or rebase runs → whole-run rerun up to 2 times per head, tracked by a commit status `runner-lost` with the count).
- Test: `tests/pipeline/test_lost_job.py`, `tests/pipeline/test_agent_report.py`, `tests/pipeline/test_orchestrate.py`

**Steps:**
- [ ] **Step 1: Write the failing tests,** using the API shapes recorded in the spike doc.
  - `test_runner_shutdown_is_lost`
  - `test_runner_killed_is_lost`
  - `test_failed_step_is_not_lost`
  - `test_hosted_job_is_never_lost`
  - `test_lost_work_gives_the_try_back`
  - `test_third_loss_reports_as_a_failure`
  - `test_lost_ci_is_rerun_twice_then_fixed_normally`
- [ ] **Step 2:** they fail.
- [ ] **Step 3: Implement.**
- [ ] **Step 4:** the tests pass, then `make lint type`, shellcheck and actionlint.
- [ ] **Step 5: Commit** "Start jobs lost to a reclaimed runner again".

### Task 7: Recover a deploy cut off mid-run

**Files:**
- Create: `pipeline/scripts/stale-lock.sh`, run from `_deploy.yml` before `terraform apply`. It runs only for staging (`inputs.env == 'staging'`).
- Test: `tests/pipeline/test_stale_lock.py`

**Interfaces:**
- **Produces:** `stale-lock.sh STATE_BUCKET PREFIX`. It reads the GCS lock object's `Who`/`Info`, where `Info` carries the run ID: `terraform apply -lock-timeout` is run with `TF_LOCK_INFO`, or the builder records the run ID in the lock some other way.
  - It force-unlocks only when that run has completed.
  - It exits 0 when there's no lock, or after unlocking, and 1 when the lock is live or unknown.

**Steps:**
- [ ] **Step 1: Write the failing tests.**
  - `test_lock_of_a_finished_run_is_removed`
  - `test_lock_of_a_running_deploy_is_kept`
  - `test_unidentified_lock_is_kept`
  - `test_no_lock_is_fine`
- [ ] **Step 2:** they fail.
- [ ] **Step 3: Implement.**
- [ ] **Step 4:** the tests pass, then shellcheck.
- [ ] **Step 5: Commit** "Clear a staging deploy's stale state lock".

### Task 8: Ship and prove it

- [ ] **Step 1: Review the whole branch,** then fold the fixups.
- [ ] **Step 2: Hand Eddie the setup steps as `blocked`.**
  - Create the GitHub App: Administration write only, installed on `spending`.
  - Run `gcloud secrets versions add` for its key.
  - Build and push the two images by digest.
  - Apply `infra/runners` and the bootstrap change.
- [ ] **Step 3: Open the PR, then merge it once its CI passes on the `spending` runners.**
- [ ] **Step 4: Watch the first hour.**
  - Jobs land on `spending` runners.
  - Hosted minutes are flat.
  - Peak memory holds.
  - Egress per day is measured. If GitHub cache uploads cost more than $3 a month, move buildx to `type=registry`.
- [ ] **Step 5: Delete the VM on purpose.**
  - A replacement comes up.
  - A lost `work` job restarts with no try counted.
  - A deploy cut off mid-run clears its stale lock and finishes.
