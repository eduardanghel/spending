# Where CI and the agent pipeline could run more cheaply than GitHub-hosted Actions

Researched 2026-11-29. Unless a row says otherwise, I read every price on that date, from
the URL next to it. Where an official page wouldn't load (Scaleway, Vultr and Leaseweb
block automated fetches, and Google's pricing pages come back truncated), I used the
provider's public API, a localised copy of the official page, or a third party. Each of
those rows says which one I used. All prices exclude VAT unless marked. I convert EUR to
USD at an assumed **1 EUR = 1.16 USD**. That rate is my assumption and I didn't read it
from a source.

## The workload these numbers are for

These are the measurements from the brief. The derived figures are my arithmetic.

| Quantity | Value | How I got it |
|---|---|---|
| Real job-minutes a month | ~120,000 | measured (parallel mode) |
| GitHub-billed minutes a month | ~204,000 (280 an hour × 730 hours) | measured, rounded up per job |
| Billed-to-real ratio | 1.70 (1,740 / 1,026) | measured over 14 h, one thing at a time |
| Jobs a month | ~112,000 | 952 jobs in 14 h, scaled by the parallel factor 2.25 (280 / 124 billed min an hour) |
| Orchestrator jobs a month | ~39,000, a few seconds each | 333 in 14 h × 2.25 × 730 / 14 |
| Peak concurrent jobs | 10–15 | measured |
| Image pushes | 300 MB × 30 a day ≈ **270 GB a month** | brief |

Two things decide almost every result below.

1. **Most of the minutes are agent jobs waiting on the Claude API.** Any per-minute service
   charges for that waiting at the full CPU rate. A fixed-price box doesn't care.
2. **The ~39,000 tiny orchestrator jobs** each bill a whole minute on GitHub and on every
   per-minute service. That's about $234 a month at GitHub's $0.006 rate, on its own.
   Only per-second billing (Depot, Buildkite hosted, Cloud Build, EC2) or our own runner
   avoids it. Batching the orchestrator into fewer jobs would help on any platform.

**Image egress is cheap everywhere.** Data going *into* Google Cloud is free, so pushing to
Artifact Registry in London costs nothing on the GCP side. Artifact Registry storage is
$0.10 per GB-month after the first 0.5 GB, and transfer within the same region (Artifact
Registry to Cloud Run in europe-west2) is free. Sources: localised official pages
<https://cloud.google.com/artifact-registry/pricing?hl=es> and `?hl=ja` (read 2026-11-29;
the English page came back truncated). Keeping 30 × 300 MB images a day would grow by
about 9 GB a day, so a cleanup policy matters more than egress. The only provider below
that would charge for the 270 GB is AWS (RunsOn), at roughly $15–25 a month. That's my
estimate from AWS's usual ~$0.09 per GB internet egress, which I didn't re-read today.
buildx layer caching means real pushes will be smaller than 270 GB anyway.

**OIDC to GCP works on every GitHub Actions option here**, including self-hosted runners
on a third-party box. GitHub mints the token per job, so no long-lived GCP key has to live
on any machine. The keys that do have to live somewhere are listed per option.

**The repo is owned by a personal GitHub account** (`origin` points at a user, not an
org). Blacksmith and Depot runners support organisations only. Using them means moving
the repo into an organisation, which changes the WIF attribute conditions in
`infra/bootstrap/` (approval category 6).

---

## 1. Dedicated, bare-metal and VM servers (we run the runners)

On bare metal, `/dev/kvm` is the host's own KVM, so Firecracker or Kata work without any
nesting. On a VM it depends on the provider exposing nested virtualisation.

| Provider / plan | Monthly price | Setup fee | CPU | RAM | Traffic | KVM for Firecracker/Kata | Fits 10–15 jobs? | Source (read 2026-11-29) |
|---|---|---|---|---|---|---|---|---|
| **Hetzner AX41** (FSN1, HEL1) | €59.00 ≈ $68 (≈ $82 with 20% VAT) | €0 | AMD Ryzen 5 3600, 6 cores / 12 threads, dedicated | 64 GB DDR4 | Unlimited and free, 1 Gbit/s | Yes, bare metal | Yes on RAM. CPU is tight: Zen 2 with 12 threads | <https://www.hetzner.com/dedicated-rootserver/ax41/> |
| **Hetzner AX42** (FSN1, HEL1) | €99.00 ≈ $115, or €0.1586 an hour | €49 | AMD Ryzen 7 PRO 8700GE, 8 cores / 16 threads | 64 GB DDR5 ECC | Unlimited and free | Yes, bare metal | Yes, comfortably. Just over budget ex VAT | <https://www.hetzner.com/dedicated-rootserver/ax42/> |
| Hetzner AX102 / AX162 | €259 / €614 | €129 / €304 | Ryzen 9 7950X3D 16c / EPYC 9454P 48c | 128 GB+ | Unlimited | Yes | Over budget | <https://www.hetzner.com/dedicated-rootserver/matrix-ax/> |
| Hetzner server auction | "from €83.70 per month" | none | varies, used hardware | varies | Unlimited, 1 Gbit/s | Yes, bare metal | Depends on listing. No longer cheaper than AX41 | <https://www.hetzner.com/sb/>. Older third-party listings at €30–40 predate Hetzner's April and June 2026 price changes |
| Hetzner Cloud CPX42 | €59.49 (HEL1), €69.99 (FSN1/NBG1) | €0 | 8 *shared* AMD vCPU | 16 GB | 20 TB, then €1/TB | **No nesting** (third party, see note) | Only with gVisor or containers. RAM too small | <https://www.hetzner.com/cloud/regular-performance> |
| Hetzner Cloud CCX23 / CCX33 | €73.49 / €117.99 (HEL1) | €0 | 4 / 8 *dedicated* AMD vCPU | 16 / 32 GB | 20 / 30 TB | **No nesting** | CCX33 over budget | <https://www.hetzner.com/cloud/general-purpose> |
| **OVHcloud Rise-LE-1** | €34.99 ≈ $41 | €34.99 | AMD Ryzen 7 PRO 3700, 8 cores / 16 threads | 32–64 GB (64 GB costs extra, price not shown) | 1 Gbps public, unmetered | Yes, bare metal | Yes at 64 GB. About 8 jobs at 32 GB. Listed as "Soon available" | <https://eco.ovhcloud.com/en-ie/rise/> |
| OVHcloud So you Start | "From €21.99" | not shown | 6–24 cores | 32–512 GB | 500 Mbps | Yes, bare metal | Couldn't see individual models | <https://eco.ovhcloud.com/en-ie/compare/> |
| OVHcloud Kimsufi KS-LE-1 | €13.99 | €13.99 | Intel Xeon E3-1245v2 (2012), 4 cores / 8 threads | 16–32 GB | 500 Mbps | Yes, bare metal | No. Too slow for 10–15 jobs | <https://eco.ovhcloud.com/en-ie/kimsufi/> |
| Scaleway Elastic Metal EM-A215R-HDD | €36.99, or €0.101 an hour | One month's fee on monthly billing, none hourly | AMD Ryzen PRO 3600, 6 cores / 12 threads | 16 GB | 1 Gbps (from the EM range page) | Yes, bare metal | No. 16 GB is too little | Public catalogue API <https://api.scaleway.com/product-catalog/v2alpha1/public-catalog/products?product_types=elastic_metal> (the product page returns 403) |
| Scaleway Elastic Metal EM-A116X-SSD | €27.99, or €0.077 an hour | same | Xeon E3-1220, 4 cores / 4 threads | 32 GB | 500 Mbps | Yes | No. CPU too small | same API. Search snippet of <https://www.scaleway.com/en/elastic-metal/aluminium/> |
| Scaleway Dedibox Pro-4-S / Core-10-XS | €34.99 / €134.99 | one month's fee | Xeon E3-1245v5 4c/8t / EPYC 8024P 8c/16t | 32 / 64 GB | 300 Mbps–1 Gbps | Yes | Pro is too small. Core is over budget | Dedibox catalogue API (same endpoint, `dedibox`). Search snippets of scaleway.com Dedibox pages |
| Netcup RS 2000 G12.5 | €40.70 (12-month term; the page is unclear whether this includes VAT) | not stated | 8 dedicated AMD EPYC 9645/9655 cores | 16 GB | not stated | **No by default.** Netcup's FAQ warns against SVM. Third parties say it costs extra on request | No. RAM too small | <https://www.netcup.com/en/server/root-server>. Nesting: <https://www.netcup.com/en/helpcenter/documentation/server/faq> |
| Netcup RS 4000 G12.5 | €77.83 (12-month term) | not stated | 12 dedicated EPYC cores | 32 GB | not stated | same | Only with gVisor. No microVMs | same |
| Contabo Cloud VDS M / L | €54.40 / €76.80 **incl. VAT**, at the 24-month rate (20% off; month-to-month has no discount) | €0 | AMD EPYC 7282 (Zen 2, 2.8 GHz), 8 / 12 cores | 32 / 48 GB | Unlimited (fair use), 500 / 750 Mbit/s | **Yes.** Contabo says nesting works on VDS and dedicated, not on VPS | VDS L, yes. Slow cores and a long commitment | <https://contabo.com/en/vds/>. Nesting: <https://help.contabo.com/support/solutions/articles/103000271595-can-i-setup-nested-virtualization-on-my-server-> |
| Vultr Bare Metal vbm-4c-32gb | $120, or $0.164 an hour | none listed | Intel E3-1270, 4 cores / 8 threads | 32 GB | 5 TB | Yes, bare metal | Over budget and weak. Amsterdam only | Public API <https://api.vultr.com/v2/plans-metal> (vultr.com returns 403) |
| Vultr Bare Metal vbm-6c-32gb | $185 | none listed | Intel E-2286G, 6 cores / 12 threads | 32 GB | 5 TB | Yes | Over budget | same. Available in FRA, AMS, LHR and CDG |
| Vultr Optimized Cloud (CPU-optimised) | $80 (4 vCPU / 8 GB), $160 (8 vCPU / 16 GB) | none | dedicated AMD vCPU | 8 / 16 GB | 6–7 TB | Not documented. I couldn't confirm it | No | <https://api.vultr.com/v2/plans?type=voc-c> |
| Latitude.sh m4.metal.small | $296, or $0.41 an hour | not stated | AMD EPYC 4244P, 6 cores | 48 GB | 20 TB out, unlimited in | Yes, bare metal | Over budget | <https://www.latitude.sh/pricing> |
| Equinix Metal | **Shut down 30 June 2026** | n/a | n/a | n/a | n/a | n/a | n/a | <https://docs.equinix.com/metal/eos-faq> |
| Leaseweb | No public list price I could read. Third-party listings start around €99.99 | varies | varies | varies | varies | Yes on dedicated | Probably over budget | Third party: <https://www.whtop.com/plans/leaseweb.com/143395>. The official site returned an empty page |
| *Baseline: GCP n2-standard-4 spot (the runner spike)* | $38.05 VM + $12.00 for a 100 GB disk ≈ **$50** | €0 | 4 Intel vCPU, spot | 16 GB | GCP-internal, so pushes to Artifact Registry are free | GCP documents nested virtualisation for Intel VMs. E2 and AMD types are excluded. I didn't confirm whether spot is | No. One VM ran the suite in 8.7 min under gVisor. 10–15 jobs needs 3 or 4 VMs | `docs/research/2026-11-29-runner-spike.md`. Nesting: <https://docs.cloud.google.com/compute/docs/instances/nested-virtualization/overview> |

Hetzner Cloud nesting: Hetzner's own FAQ only says it runs KVM. "No nested virtualisation"
comes from a Hetzner community tutorial (<https://community.hetzner.com/tutorials/proxmox-on-cloud>)
and a May 2026 third-party check (<https://mvm-deployment-docs.pages.dev/providers/hetzner/>).

**What running our own box costs beyond the rent.** We'd run a small runner manager on
the host. For each job it would ask GitHub for a single-use just-in-time (JIT) runner
config, boot a Firecracker microVM with that config, and destroy the microVM afterwards.
The credential that mints JIT configs (a GitHub App key, or a fine-grained token with repo
Administration write) stays on the host and never enters a job VM. That meets the
"registration credential must not sit where jobs run" rule. It still means a powerful
GitHub credential on a third-party machine, which is the main security cost of this
option. No GCP key is needed there, because jobs use OIDC to WIF. Postgres would run
inside each microVM, or as a per-job sidecar VM.

**How big the box needs to be** (my estimate). Agent jobs mostly sit idle, so 10–15 of
them fit in about 2 GB each. The CPU load is the test bursts. A 6–8 core box with 64 GB,
running pytest-xdist inside microVMs without gVisor's overhead, should do a suite run in
a few minutes. Several suites running at once will queue on CPU, and that's the price of
a fixed box. The AX42's 16 Zen 4 threads give about twice the headroom of the AX41's 12
Zen 2 threads.

## 2. Managed runner services that keep the workflows as they are

These only need a `runs-on:` label change. "At our workload" assumes every job on a
2-vCPU runner. Per-minute services bill about 204,000 minutes, the same rounding as
GitHub. Per-second services bill about 120,000. Moving CI jobs to 4 vCPU raises those
jobs' cost proportionally.

| Service | 2 / 4 / 8 vCPU per minute (Linux x64) | Free tier | Billing | Isolation | At our workload, per month | Source (read 2026-11-29) |
|---|---|---|---|---|---|---|
| **Ubicloud** | Standard $0.00125 / $0.0025 / $0.005. Premium (the default for new users) $0.002 / $0.004 / $0.008 | $2.50 a month credit (1,250 min) | Per minute | A fresh KVM + Cloud Hypervisor VM per job, on Hetzner bare metal, mostly EU. Dedicated CPU | **~$253** (standard) or **~$406** (premium) | <https://www.ubicloud.com/docs/about/pricing>. Isolation: <https://www.ubicloud.com/docs/github-actions-integration/security> |
| Blacksmith | $0.004 for 2 vCPU. Docs say "exactly half GitHub's" per vCPU, so about $0.008 / $0.016 for 4 / 8 (a third party says the rate doubles per size step) | 3,000 2-vCPU min | Per minute. A third party quotes the docs as "rounded to the nearest minute". Not confirmed | Firecracker microVM per job on bare metal. KVM available on x64 | **~$470–800.** Organisations only | <https://www.blacksmith.sh/pricing>, <https://docs.blacksmith.sh/blacksmith-runners/overview.md>. Third party: <https://dev.to/kalemi/blacksmith-ci-pricing-explained-271g> |
| WarpBuild (cloud) | $0.004 / $0.008 / $0.016 | No fixed allowance | Per minute | Ephemeral VM per job | **~$816** | <https://www.warpbuild.com/pricing> |
| WarpBuild BYOC (our AWS/GCP account) | $0.002 a minute platform fee, plus our own cloud compute | — | Per minute | VM per job in our account | **~$408 + compute** | same |
| Depot | $0.006 / $0.012 / $0.024 | Developer plan $20 with 2,000 min | **Per second, no one-minute minimum** | EC2 instances. Per-job isolation not stated | **~$728** (Developer). Organisations only | <https://depot.dev/pricing>, <https://depot.dev/docs/github-actions/runner-types>. A third party claims a $0.004 rate since Jan 2026 that the official page doesn't show |
| RunsOn (our AWS account) | Licence plus AWS spot: m8a.large about $0.0007, m8a.xlarge $0.0013, c8id.2xlarge $0.0022 (us-east-1 averages) | Free only for non-commercial use | Licence is a flat yearly fee. EC2 bills per second (AWS has a 60 s minimum) | One fresh EC2 instance per job | **~$190–270**: Growth licence €900 a year ≈ $87 a month (we're over Starter's 50k jobs), ~$84 compute, ~$40–80 for per-job boot overhead, ~$7 control plane, ~$15–25 egress | <https://runs-on.com/pricing/> |
| Namespace | Prepaid $0.002 / $0.004 / $0.008. Overage $0.003 / $0.006 / $0.012 | 30-day trial | Per minute. 1 min minimum | VM per job, own kernel | **~$487–612** (Business $250 with 250k unit-min, or Team $100 with 100k, plus overage) | <https://namespace.so/pricing>. Isolation: <https://namespace.so/blog/defense-in-depth-how-we-think-about-security> |
| BuildJet | Was $0.004 / $0.008 / $0.016 | — | — | — | **Closed. Stopped running jobs on 31 March 2026** | Third party: <https://runs-on.com/blog/buildjet-shutting-down-runson-alternative/>, <https://warpbuild.com/blog/buildjet-shutting-down>. Its pricing page still loads |
| Cirrus Runners | Flat **$150 per runner per month**, unlimited minutes. A Linux x86 runner has 16 vCPU and 48 GB, with KVM | — | Per runner (concurrency) | Not described | **$150+**, and more if one runner can't absorb 10–15 jobs | <https://cirrus-runners.app/pricing/> |

**Long-lived credentials.** None of these needs a cloud key, because OIDC to WIF still
works. Each one does hold a GitHub App installation that can register runners and see
the repo's jobs. RunsOn and WarpBuild BYOC keep that inside our own AWS or GCP account.

## 3. GitHub Actions itself

| Item | Value | Source (read 2026-11-29) |
|---|---|---|
| Linux 2-core x64 (standard) | $0.006 a minute | <https://docs.github.com/en/billing/reference/actions-runner-pricing> |
| Linux 4 / 8 / 16-core (larger runners) | $0.012 / $0.022 / $0.042. Team or Enterprise Cloud orgs only | same |
| GitHub Pro (personal account) | $18 of included compute a month (≈ 3,000 Linux 2-core minutes), 1 GB of artifacts | <https://docs.github.com/en/billing/concepts/product-billing/github-actions>. The plan's own price wasn't on <https://github.com/pricing> today. It's been $4 a month |
| Rounding | Each job is rounded up to a whole minute. Our measurement shows it: 1,026 real minutes billed as 1,740 | measured. Wording quoted on Depot's site from GitHub's docs |
| Self-hosted runner platform fee | **Not charged.** GitHub announced $0.002 a minute from 1 March 2026 in December 2025, then postponed it with no new date. The billing docs still list self-hosted runners as usage that "remains free" | <https://docs.github.com/en/billing/concepts/product-billing/github-actions>. History: <https://github.blog/changelog/2025-12-16-coming-soon-simpler-pricing-and-a-better-experience-for-github-actions/>, <https://www.theregister.com/2025/12/17/github_charge_dev_own_hardware/> |
| **This workload on hosted runners** | 204,000 × $0.006 = $1,224, less $18 included, plus the $4 plan ≈ **$1,210 a month** | my arithmetic |

## 4. Leaving GitHub Actions altogether

What every move breaks: the pipeline is built on `GITHUB_TOKEN` (comments, labels, PRs,
pushes), `workflow_dispatch` (the orchestrator dispatching agent runs), and GitHub's OIDC
issuer trusted by the WIF pool in `infra/bootstrap/`. Each alternative needs a new token
model, a new dispatch mechanism and a new WIF provider. All three touch
`.github/workflows/` and `infra/bootstrap/` (approval category 6), and the security
model (category 3). Moving the repository itself (GitLab, Bitbucket) also moves the
issue and PR workflow Eddie uses to answer questions.

| Platform | Price model | At our workload, per month | What breaks | Source (read 2026-11-29) |
|---|---|---|---|---|
| GitLab.com SaaS | Free (5 users, 400 compute min). Premium $29 per user a month (10,000 min). Extra minutes $10 per 1,000 | ~$1,170–1,200 on hosted minutes (120k, less the free 400 or Premium's 10k, at $0.01) | Repo, issues and MRs move, or we mirror. Mirroring CI for external repos is a Premium feature. GitLab has its own OIDC `id_tokens`, so WIF needs a new provider. No `GITHUB_TOKEN`. Dispatch becomes the pipeline trigger API | <https://about.gitlab.com/pricing/> |
| GitLab with our own runners | Runs on our runners don't use compute minutes and are unlimited | Rent only (as in section 1) + $0 on Free | Same as above, except minutes | same |
| CircleCI | Free: 30,000 credits a month, 5 users, 5 self-hosted runner concurrency. Performance from $15 a month, then $15 per 25,000 credits. Linux medium is 10 credits a minute ($0.006) | Hosted ≈ $700 (120k × $0.006, less the free 30k credits). Self-hosted runners have no minute charge (Free caps them at 5 concurrent, Performance at 20) | Works with GitHub repos, but every workflow is rewritten. CircleCI has its own OIDC, so a new WIF provider. Agent dispatch goes through its API | <https://circleci.com/pricing/>. Credits per minute: <https://circleci.com/docs/credits> |
| Buildkite | Free: 5 users, 10 concurrent jobs, 2,000 hosted vCPU-min. Pro: $30 per active user a month, 10 self-hosted agents included then $3.50 per agent. Hosted Linux $0.004 per vCPU-min, per second | Self-hosted on Pro: $30 + 5 × $3.50 = **~$48 + our hardware**. Hosted 2 vCPU: ~$950 | Pipelines rewritten. Repo stays on GitHub. Agents get OIDC tokens (`buildkite-agent oidc`), so a new WIF provider. No `GITHUB_TOKEN`: we'd need our own GitHub App token | <https://buildkite.com/pricing/> |
| Bitbucket Pipelines | Standard $3.65 / Premium $8 per user a month. Extra minutes $10 per 1,000. Self-hosted runner builds don't count against build minutes, and a free self-hosted option stays. Premium self-hosted runners are $15 per concurrent slot | Hosted minutes ~$1,200. Self-hosted: $3.65 + hardware | Repo, PRs and issues move to Bitbucket. Bitbucket has OIDC, so a new WIF provider. Everything is rewritten | <https://www.atlassian.com/software/bitbucket/pricing>. Runners: <https://support.atlassian.com/bitbucket-cloud/kb/bitbucket-runners-comparison/>, <https://www.atlassian.com/blog/bitbucket/announcing-the-next-chapter-for-bitbucket-pipelines-runners> |
| Woodpecker CI (self-hosted) | Free, open source | Hardware only | Workflows rewritten. Woodpecker has no OIDC issuer that I could find, so a **long-lived GCP key** on the box would replace WIF. That's a negative. Manual and API triggers exist, but not `workflow_dispatch` semantics. We'd also run and patch the CI server | Not priced (free software). OIDC point is from my own knowledge |
| Drone (self-hosted) | Free open-source edition. Harness maintains it | Hardware only | Same as Woodpecker, with less active development | not priced |
| Google Cloud Build | Default pool e2-standard-2 at $0.006 a build-minute, partial minutes billed by the second. 2,500 free minutes a month (e2-standard-2 only). e2-highcpu-8 about $0.016 | ~$705 (117,500 × $0.006) | Native GCP service accounts, so no WIF and no keys. That's the one security upside. GitHub triggers exist, but no `GITHUB_TOKEN`, no `workflow_dispatch`, no job graph. The orchestrator and agent loop would need re-engineering | Localised official pages: <https://cloud.google.com/build/pricing?hl=de> and `?hl=id`. The English page was truncated, and `custom-workers` pages show higher regional rates |

Leaving Actions doesn't save anything on its own. Every hosted option costs $700–1,200 at
this workload, and the cheap versions (GitLab, Buildkite or Bitbucket on our own runners)
still need the same hardware as section 1, plus a large rewrite and new trust plumbing.

---

## Shortlist: the 3 best options under $100

1. **Hetzner AX41 as a self-hosted runner box, with one Firecracker microVM per job.
   €59 ≈ $68 a month (≈ $82 with 20% VAT), no setup fee.** Everything stays on
   GitHub Actions. Prod deploys stay on GitHub-hosted, along with a few deploy jobs that
   fit in Pro's $18 allowance. The orchestrator's tiny jobs move to the box, which ends
   the rounding penalty. Bare metal gives real KVM, and traffic is unlimited. *Trade-off:*
   we build and operate the runner manager, the box is a single point of failure, and a
   GitHub runner-registration credential lives on a third-party host (though outside the
   job VMs). 6 Zen 2 cores will queue when several test suites run at once. The AX42
   (8c/16t Zen 4, €99 + €49 setup ≈ $115) is the better box if the budget stretches.
2. **OVHcloud Rise-LE-1 in the same setup. €34.99 ≈ $41 a month, plus €34.99 setup.**
   8 cores / 16 threads, bare-metal KVM, unmetered 1 Gbps. It's the cheapest box that can
   take the load. *Trade-off:* it's listed as "Soon available", so stock isn't certain.
   The base 32 GB caps us at about 8 concurrent jobs until we pay an upgrade (price not
   shown). It has the same do-it-yourself and credential costs as option 1.
3. **Stay on GCP: two n2-standard-4 spot runner VMs, the spike's design. ≈ $100 a
   month** ($50 each, from the spike's measured SKUs). Nothing leaves our cloud. WIF and
   Artifact Registry stay inside GCP, with no third-party box and no egress. It's also
   already proven. *Trade-off:* it's at the budget ceiling for only 8 vCPUs, spot reclaims
   kill jobs, and gVisor made the suite 2.5 times slower than GitHub (8.7 min against
   3.5). Switching to nested-KVM microVMs on N2 might fix that, but I haven't verified
   that spot VMs allow it.

Just outside the budget: **Ubicloud standard runners (~$253 a month)** are the cheapest
service that needs no infrastructure work at all. They give a VM per job in the EU, so
they'd suit a "pay to not operate it" decision. They're also a sensible fallback if the
self-hosted box is down.
