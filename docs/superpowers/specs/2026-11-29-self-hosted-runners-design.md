# Run the pipeline on our own runner VM

## Why

Running the loop in parallel roughly tripled GitHub Actions use, from about 100 to about 280 billable minutes an hour. Pro includes 3,000 minutes a month, and the account went past 2,700 within a day. At that rate the overage would be about $1,200 a month. Eddie's ceiling for running the pipeline is **$100 a month**.

Jobs on self-hosted runners don't use Actions minutes. GitHub announced a $0.002/minute fee for self-hosted runners in private repos for March 2026, then postponed it indefinitely, and it isn't charged as of November 2026. So the workflows stay on GitHub Actions and only the machines change.

## Goals

- **Move every job onto one spot VM in London (europe-west2)** apart from the ones that hold prod credentials. Expected cost is about $65 a month, and it must never go over $100.
- **Run several jobs at once on that VM**, each in its own sandbox that is fresh for every job and thrown away afterwards. Parallel sessions share the machine; they don't add VMs.
- **Heal itself.**
  - A reclaimed or broken VM is replaced automatically.
  - Jobs lost with it start again without counting as an agent failure.
  - A staging deploy cut off halfway is recovered without Eddie.
  - A run that keeps getting lost eventually fails normally, so a broken runner can't loop forever.
- **Tell Eddie when no runner has been online for a while.** The pipeline can't report that itself when its own runner is gone.

## Non-goals

- Running jobs on Eddie's Mac.
- Leaving GitHub Actions. Cloud Build costs the same per minute, and a rewrite would lose the GitHub token model that the security design depends on.
- A VM per job (option B).
- Falling back to GitHub-hosted runners while the VM is down. Jobs wait in GitHub's queue, which holds them for up to 24 hours.

## Anti-goals

- **A job reaching anything outside its sandbox.** That includes:
  - the VM's service-account token (the metadata server);
  - the host;
  - another job's sandbox;
  - a Docker daemon it doesn't own.
- **Any credential on the VM that is worse than "can register runners for this repo".** In particular, the GitHub App's key never touches the VM.
- **Weakening the security model.** The agent `work` job still has no cloud credentials and only a read-only GitHub token.
- **Prod credentials on the VM.** This is enforced by GCP, not just by the workflow files.
- **A silent stall.**

## Constraints

- **Money:** $100 a month all-in, covering the VM, disk, IP, network, Cloud Run and logging. A billing budget on the runner project alerts Eddie at 50% and 90%.
- **Human-only pieces** (CLAUDE.md approval categories 1, 3, 5 and 6). Eddie does these by hand from exact steps:
  - creating the GCP project and linking billing;
  - creating the GitHub App and adding its key to Secret Manager;
  - applying `infra/runners/`;
  - the `infra/bootstrap/` WIF change;
  - every `.github/workflows/` change (pushed from his session as a PR).
- **Hosted minutes left this month: about 300.** The rollout must fit inside that. Agents stay paused until the runners are up.
- **x86 only.** The app image runs on Cloud Run.

## Approaches

These are the two ways of isolating jobs on Google Cloud. **Eddie picked A.**

- **A. One always-on VM with a fresh sandboxed container per job (chosen).**
  - Jobs start in seconds.
  - There's one machine, kept running by a managed instance group of size 1.
  - The cost is fixed no matter how many jobs run at once.
- **B. A fresh VM per job.**
  - The isolation is stronger.
  - But every job waits 40–60 seconds to boot, at about 80 jobs an hour.
  - It also adds a public webhook endpoint and more moving parts.

Ruled out earlier: Eddie's Mac (it sleeps, and it's his personal machine) and third-party runner providers (hundreds of dollars a month at this volume, or the Claude token handed to a vendor).

## Design

### 1. Region, size and limits (Eddie's choice: London)

- **The VM:** `e2-standard-4` spot (4 vCPU, 16 GB) with a 100 GB balanced disk, in `europe-west2`.
  - Image pushes go to the London Artifact Registry in the same region, so they cost almost nothing in network.
  - Expect about $60 a month for the VM and disk, and about $65 all-in.
- **`MAX_RUNS` drops from 10 to 5**, so long agent runs can't fill the machine.
- **The VM runs up to 7 sandboxes at once** *(my call)*. That covers five agent `work` jobs plus room for CI, the orchestrator, `publish`/`hand-back` and deploys.
  - Agent `work` jobs hold a slot for up to 5 hours, and everything else is short.
  - The `gcp` job's reader token lasts an hour. With 7 slots and `MAX_RUNS` at 5, a `work` job won't normally wait anywhere near that long.
  - The builder confirms memory holds up under 7 sandboxes, each with its own Docker daemon and Postgres. If it doesn't, the fallback is fewer sandboxes, not a bigger VM.
- **Raising either number later is a one-line change**, as long as the total stays under $100.

### 2. The runner project

- **A new, empty GCP project**, `spending-runners-<suffix>`, which Eddie creates and links to billing.
  - It holds no data.
  - It has no access to staging or prod, and nothing in staging or prod trusts it.
- **Terraform in a new `infra/runners/`**, applied by hand like `infra/bootstrap/`, with its state in a bucket in that project. It creates:
  - **The VM's service account.** Its only rights are invoking the JIT-config service (section 3) and writing logs.
  - **A VPC with one ingress rule only:** Google's health-check ranges (`130.211.0.0/22`, `35.191.0.0/16`) to the health port. The VM gets an ephemeral external IP for outbound traffic, which is cheaper than Cloud NAT.
  - **An instance template:** spot, with termination action `DELETE`, a startup script and a shutdown script.
  - **A regional managed instance group of size 1** across the region's zones, with distribution shape `ANY` so a reclaim in one zone can come back in another. It has **auto-healing** on an HTTP health check served by the supervisor *(Eddie: allow self-healing)*. A VM that is running but whose supervisor has died gets replaced.
  - **The JIT-config Cloud Run service** and its secret (section 3).
  - **A billing budget with alerts.**

### 3. Runner credentials stay off the VM (Eddie's choice)

- **The GitHub App.** Eddie creates it with repository **Administration: write**, which GitHub requires to mint just-in-time runner configs, and nothing else. He installs it on the `spending` repo only.
  - That permission is effectively repo admin: it can delete the repo, change branch protection and add collaborators.
  - So **its private key lives only in the runner project's Secret Manager and is read only by a small Cloud Run service**, never by the VM.
- **The JIT-config service.** Cloud Run, private, invokable only by the VM's service account. It has two endpoints:
  - **mint** (`POST /repos/{owner}/{repo}/actions/runners/generate-jitconfig`, labels `self-hosted, linux, x64, spending`), which returns one encoded single-use config;
  - **clean**, which deletes the repo's offline `spending` runners.

  It ignores every other request. Its cost is pennies.
- **What a compromised VM can and can't do.** It can ask for runner configs, so it could register runners for this repo and receive jobs (including their secrets). It can't administer the repo. That's the remaining risk, and gVisor sandboxing (section 4) is what stands between a job and the host.
- **Prod refuses self-hosted runners at the GCP layer.** The prod deployer's and prod reader's WIF bindings in `infra/bootstrap/` gain `assertion.runner_environment == 'github-hosted'` *(Eddie: yes)*. Even a misplaced `runs-on` can't get prod credentials onto the VM.

### 4. The host and its sandboxes

- **The supervisor.** A minimal Linux host runs Docker, gVisor (`runsc`) and a supervisor service. The supervisor:
  - keeps up to 7 sandboxes running;
  - asks the JIT-config service for a config for each new one;
  - serves the health check;
  - deletes offline runners at boot, through the service's clean endpoint.
- **One sandbox per job.** Each sandbox is a gVisor container from a **custom runner image**: the official runner plus `dockerd` and the tools the workflows expect from `ubuntu-latest` (`python3`, `gh`, `git`, `jq`, `curl`). It takes one job, then exits and is removed, and the supervisor starts a fresh one.
- **Each sandbox runs its own Docker daemon inside itself.** That's what `services: postgres`, buildx and `docker push` need. There's no shared socket and nothing is mounted from the host.
  - gVisor's documented Docker-in-gVisor mode needs `--iptables=false` and host networking inside the sandbox. The runner's default service-container networking (bridge plus `-p 5432:5432`) may then not work as is.
  - **The first build step is a spike that settles this.** On a throwaway VM, run the real `python` CI job (Postgres service) and the `docker` job (buildx). If gVisor can't do both, the builder stops and brings Eddie the alternative: Kata Containers or Firecracker microVMs per job on the same host. It doesn't quietly weaken the isolation.
- **Networking.**
  - Every sandbox has its own network namespace.
  - Host firewall rules, matched **by interface** because the sandbox may need raw sockets, drop sandbox traffic to the metadata server (`169.254.169.254`), the host and other sandboxes.
  - Because the metadata address is also GCE's DNS resolver, sandboxes get a public resolver instead.
- **Image cache.** A pull-through image cache on the host is **required**. Fresh sandboxes would otherwise hit Docker Hub's anonymous pull limit, because every pull comes from the VM's one IP. Sandboxes only read from it.
- **Build caches.** `cache-to: type=gha` and setup-uv's cache upload to GitHub, and that traffic is billed. The builder measures it in the first day. If it's more than a few dollars a month, it moves the Docker layer cache to the London registry (`type=registry`) or drops it.

### 5. Which jobs move

- **Everything except prod moves to `runs-on: [self-hosted, spending]`:**
  - the orchestrator;
  - all `agent.yml` jobs;
  - CI, except `terraform-prod`;
  - `rebase.yml`;
  - staging deploys;
  - `digest.yml`;
  - `claude-mention.yml`.
- **`_deploy.yml` is shared by staging and prod**, so it gains a `runs-on` input. Staging passes the self-hosted labels, and `deploy-prod.yml` passes `ubuntu-latest`.
- **These stay on `ubuntu-latest`:** `deploy-prod.yml`, CI's `terraform-prod`, and the watchdog (section 6).
- **Staging deploys and the `gcp` reader token run on the VM.** Their short-lived staging credentials stay inside one sandbox *(my call)*.
- **The security model inside each job doesn't change.** A self-hosted runner gets the same per-job GitHub OIDC tokens. Staging's WIF trust doesn't change.

### 6. Self-healing

- **A reclaimed VM.** Google gives 30 seconds' notice. The shutdown script stops the supervisor starting new sandboxes and stops the runners, so GitHub sees them shut down rather than just vanish. The managed instance group then recreates the VM, in another zone if needed. The startup script brings the supervisor back, it cleans up offline runners, and the queued jobs run.
- **A broken VM.** Auto-healing replaces a VM whose health check fails.
- **How a lost job looks.**
  - GitHub's docs don't say exactly how a job whose runner vanished is reported (conclusion, annotation, timing). **The spike measures this on purpose:** it kills a VM mid-job and records what the API shows.
  - The detector is then built on what was seen. It must be specific to runner loss and cost at most one extra call per failed self-hosted job.
- **A lost agent run gets a fresh dispatch, not `gh run rerun`.** A rerun breaks on per-attempt artifact names, and the reader token and `brief` would already be gone or expired.
  - `publish` (which runs `if: always()`) recognises that `work` was lost to its runner. It then reports "lost to the runner" instead of "ended without a result".
  - `agent-report.sh` treats that like a usage limit: the try is given back, and the item is picked up again on the next pass.
  - The orchestrator counts lost-runner restarts per item with its own label (`lost-N`), not `run_attempt`, which already rises when CI is re-run. After 2 the item is treated as an ordinary failure, so the normal try caps and pipeline bug take over.
- **Lost CI and rebase runs** are re-run as whole runs, capped at 2 by the same kind of count.
- **A lost staging deploy.**
  - Deploys run one at a time (concurrency group `deploy-staging`). So a state lock held by a deploy run that is no longer running can only be stale.
  - The deploy job's first step checks the staging state lock. If the lock's owner names a run that has completed, it runs `terraform force-unlock`, logs that it did, and carries on.
  - Migrations are re-run by the normal `migrate` job. Django runs each migration in its own transaction on Postgres, so a cut-off run leaves the half-applied migration rolled back. The re-run applies the rest.
  - If the lock's owner is a run that is still going, or can't be identified, the deploy fails as it does today and files the deploy-failure bug. **Self-healing only takes stale locks** *(Eddie: allow self-healing)*.
- **When the VM can't come back**, for example because there's no spot capacity anywhere in the region:
  - A tiny hosted watchdog workflow (`ubuntu-latest`, every 2 hours, about 1 minute a run, about 360 minutes a month) checks that a `spending` runner is online, or that none has been needed.
  - If none has been online for over 2 hours while jobs are queued, it asks Eddie on the open pipeline issue.

### 7. Rollout

1. **Spike first** (section 4), on a throwaway VM in the runner project. It answers whether gVisor works for these jobs and what a lost job looks like. If gVisor fails, come back to Eddie.
2. **Eddie sets things up:**
   - creates the project and links billing;
   - creates and installs the GitHub App;
   - adds its key with the exact `gcloud secrets versions add` command;
   - applies `infra/runners/` and the `infra/bootstrap/` WIF condition.
3. **One PR switches the workflows over.** It changes `runs-on` across the workflows, lowers `MAX_RUNS`, and adds the lost-job handling, the stale-lock recovery and the watchdog. Its own CI runs on the new runners, which proves them.
4. **Unpause and watch the first hour.** Check that jobs land on `spending` runners, that hosted minutes stop climbing, and how much network traffic there is.
5. **Reclaim the VM on purpose** (delete it). Confirm that a replacement comes up, that lost jobs start again with no try counted, and that a deploy cut off mid-run recovers.

## Left to the builder

- The host OS and how the supervisor is written.
- The exact gVisor and in-sandbox Docker flags.
- The health-check port and path.
- How the watchdog checks the runner.
- How the JIT-config service authenticates and validates requests, within section 3's rules.
- The detector's exact signal, from the spike.
