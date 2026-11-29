# Self-hosted runner spike: findings

Task 1 of `docs/superpowers/plans/2026-11-29-self-hosted-runners.md`, run on 2026-11-29
in project `spending-runners-b7e4` from Eddie's local `gcloud` and `gh`. It answers the
questions the design (`docs/superpowers/specs/2026-11-29-self-hosted-runners-design.md`,
sections 4 and 6) left to a spike. Everything below was measured on a throwaway
`e2-standard-4` spot VM with a 100 GB `pd-balanced` disk, running Ubuntu 24.04, Docker
29.10.1, gVisor `runsc` release-20261123.2 (systrap platform) and actions/runner 2.338.2.
The VM had a service account with no roles and the `cloud-platform` scope, so there was a
real token on the metadata server to steal. It sat on its own VPC whose only ingress rule
was IAP's `35.235.240.0/20` on tcp:22. All of it was deleted afterwards (see the end).

The short version: gVisor runs both CI jobs, with one workflow change and a fixed set of
flags. Isolation held, including against hand-built packets. A lost job shows one of two
signatures, and both can be detected from its annotations. Seven sandboxes fit in memory,
but not in CPU time, and the docker job's GitHub cache upload is the network cost to watch.

## 1. gVisor runs both CI jobs

**Both jobs passed** on run
[46258148006](https://github.com/eduardanghel/spending/actions/runs/46258148006): ci.yml's
`python` job with `services: postgres` on `localhost:5432`, and its `docker` job with
buildx on the `docker-container` driver. The only changes from ci.yml were `runs-on`, one
`driver-opts` line on `setup-buildx-action` (below), and deselecting
`test_agent_result_schema_survives_shell_quoting`, which reads `agent.yml` and failed only
because the spike branch deleted every other workflow file so that nothing but the spike
ran. The first run (46256115021) shows that failure and nothing else: 1 failed, 1670
passed.

The Postgres service was really used. A step connected to
`postgresql://spending:spending@localhost:5432/spending` and printed
`PostgreSQL 16.16 (Debian 16.16-1.pgdg13+1)`, then pytest-django created its test
database there for 1670 tests, and `makemigrations --check` passed.

### The flags

Host `/etc/docker/daemon.json`:

```json
{
  "runtimes": {
    "runsc": {
      "path": "/usr/bin/runsc",
      "runtimeArgs": ["--net-raw", "--allow-packet-socket-write"]
    }
  }
}
```

`--net-raw` is needed for `iptables` inside the sandbox and `--allow-packet-socket-write`
for dockerd 28 and later, which sends ARP through a packet socket
([gVisor: Docker in gVisor](https://gvisor.dev/docs/tutorials/docker-in-gvisor/)). The
second flag lets a job craft arbitrary frames, which is why the host firewall in section 2
matches on interface rather than trusting anything the sandbox sends. Section 2 tests that.

Each sandbox:

```bash
docker network create --driver bridge \
  -o com.docker.network.bridge.name=sbx$N -o com.docker.network.driver.mtu=1460 \
  --subnet 172.30.$N.0/24 sbx$N            # one bridge per sandbox
docker run -d --name spike-$N --runtime=runsc \
  --cap-add=all --security-opt seccomp=unconfined \
  --network sbx$N -e JIT -e RUNNER_MANUALLY_TRAP_SIG=1 spike-runner
```

`--cap-add=all` and `seccomp=unconfined` only change what the in-sandbox dockerd sees;
gVisor still applies its own seccomp filter to the sandbox on the host (same gVisor page).
No mounts, no host network, no published ports.

Inside the sandbox, the entrypoint
(adapted from gVisor's [`start-dockerd.sh`](https://github.com/google/gvisor/blob/master/images/basic/docker/start-dockerd.sh)):

```bash
printf 'nameserver %s\n' 1.1.1.1 8.8.8.8 > /etc/resolv.conf
mount -t tmpfs -o size=8G tmpfs /var/lib/docker
echo 1 > /proc/sys/net/ipv4/ip_forward
iptables-legacy -t nat -A POSTROUTING -o eth0 -j SNAT --to-source "$addr" -p tcp
iptables-legacy -t nat -A POSTROUTING -o eth0 -j SNAT --to-source "$addr" -p udp
dockerd --iptables=false --ip6tables=false --mtu=1460 --group docker &
exec setpriv --reuid=runner --regid=runner --init-groups \
  env HOME=/home/runner ./run.sh --jitconfig "$JIT"
```

What each piece is for:

- **`resolv.conf`.** On a user-defined Docker network the sandbox gets Docker's embedded
  resolver at `127.0.0.11`, which doesn't work under gVisor's network stack: `getent hosts
  github.com` failed until the file was rewritten. The design wanted a public resolver
  anyway, because the GCE resolver is the metadata server.
- **tmpfs on `/var/lib/docker`.** gVisor only supports tmpfs as an overlay upper layer, so
  nested dockerd's overlay driver needs it. It's held in RAM, which section 4 measures.
  The other option, `--feature containerd-snapshotter=false` with the vfs driver, wasn't tried.
- **`--mtu=1460`** matches GCE's MTU, on both the host bridge and the nested dockerd.
- **`RUNNER_MANUALLY_TRAP_SIG=1`** makes `run.sh` trap SIGTERM and pass SIGINT to the
  listener. Without it, `run.sh` runs as PID 1 with no handler and ignores `docker stop`'s
  SIGTERM until the SIGKILL.

The runner image is `ghcr.io/actions/actions-runner:2.338.2` plus `docker-ce`,
`containerd.io`, `docker-buildx-plugin`, `gh`, `git`, `jq`, `make`, `iptables` and
`iproute2`. That's enough for both jobs; setup-uv installs Python itself.

### Nested bridge networking can't download

A container on a bridge network *inside* the sandbox can upload at full speed but can
barely download. Measured with `curl` to `speed.cloudflare.com` from inside one sandbox:

| Path | Download | Upload |
|---|---|---|
| sandbox itself | 77 MB/s | |
| nested container, `--network host` | 46–91 MB/s | 24 MB/s |
| nested container, nested bridge | 8–82 KB/s, 20 MB never finished in 40 s | 18.5 MB/s |
| nested bridge, MTU 1280 | 0 B/s | |

Turning off `--gso`/`--software-gso`, turning off rx checksum offload, and turning off GRO
on the host NIC didn't fix it. It matches the open gVisor issue on forwarding packets
(the `TODO(gvisor.dev/issues/14011)` in `start-dockerd.sh`). I stopped there, as briefed.

This broke the first `docker` job. Buildkit on the `docker-container` driver runs in a
nested bridge container, and it was still pulling 1 MB of a 30 MB layer from the GitHub
cache after 6 minutes, until the 20-minute timeout cancelled it. With

```yaml
- uses: docker/setup-buildx-action@v4
  with:
    driver-opts: network=host
```

buildkit uses the sandbox's own network stack, and the job passed in 2 min 53 s. "Host"
here is the sandbox's network, not the VM's, so this doesn't weaken anything.

Service containers aren't affected. The runner pulls their images through dockerd, which
is on the sandbox's own stack, and the job talks to Postgres through `docker-proxy` on
`localhost:5432`, which never leaves the sandbox. Only a nested container that itself
downloads something is hit.

### It's slow

| | GitHub-hosted (staging, same day) | gVisor sandbox, alone on the VM |
|---|---|---|
| `python` job | 3 min 31 s (`make check` 3 min 9 s) | 14 min 6 s (pytest alone 11 min 36 s) |
| `docker` job | 1 min 7 s | 2 min 53 s |

The slowest tests are all `tests/pipeline/test_orchestrate.py`, at 7–17 s each. They
start many short-lived shell processes and fake `gh`s, which is the most expensive thing
to do under systrap. The 20-minute `timeout-minutes` on the python job leaves about
6 minutes of headroom when the VM is otherwise idle.

## 2. Isolation held

Tested from inside running sandboxes with `docker exec`: sandbox A on `sbx1`
(172.30.1.2) and sandbox B on `sbx2` (172.30.2.2), with `python3 -m http.server 8000`
running inside B, and `python3 -m http.server 9999` on the host. The host's addresses were
10.90.0.3 (internal) and 35.246.117.89 (external). The full output is in the appendix.

**Before the host rules**, a sandbox could take the VM's token:

```
$ curl -sS -m3 -H "Metadata-Flavor: Google" http://169.254.169.254/computeMetadata/v1/instance/service-accounts/default/token
{"access_token":"ya29.c.c0AZ…(redacted)
$ curl ... http://10.90.0.3:9999/          → 200
$ curl ... http://172.30.1.1:9999/         → 200   (the host, through its bridge address)
$ bash -c 'echo > /dev/tcp/10.90.0.3/22'   → open
```

and hand-built packets reached everything as well:

```
AF_PACKET frame tcp SYN :80 via gw 172.30.1.1: REPLY from 169.254.169.254 tcp flags=0x12
AF_PACKET frame tcp SYN :22 via gw 172.30.1.1: REPLY from 10.90.0.3 tcp flags=0x12
SOCK_RAW icmp echo: REPLY from 169.254.169.254
```

B was already unreachable from A, because Docker 29 adds
`-t raw -A PREROUTING -d 172.30.2.2/32 ! -i sbx2 -j DROP` for every container. The host
external address timed out, because the VPC firewall has no rule for it.

**The host rules**, all keyed by the sandbox bridge interfaces (`sbx+`):

```bash
iptables  -I INPUT 1       -i sbx+ -j DROP                       # the host, any address, any port
iptables  -I DOCKER-USER 1 -i sbx+ -d 169.254.0.0/16 -j DROP     # metadata server
iptables  -I DOCKER-USER 2 -i sbx+ -o sbx+ -j DROP               # another sandbox
iptables  -I DOCKER-USER 3 -i sbx+ -d 10.0.0.0/8 -j DROP         # the VPC, the host's own IP
iptables  -I DOCKER-USER 4 -i sbx+ -d 172.16.0.0/12 -j DROP
iptables  -I DOCKER-USER 5 -i sbx+ -d 192.168.0.0/16 -j DROP
iptables  -I DOCKER-USER 6 -i sbx+ -d 100.64.0.0/10 -j DROP
iptables  -I DOCKER-USER 7 -i sbx+ -d "$EXTERNAL_IP" -j DROP     # the host's external IP
ip6tables -I INPUT 1       -i sbx+ -j DROP
ip6tables -I FORWARD 1     -i sbx+ -j DROP
```

**After them**, from sandbox A:

```
$ curl -sS -m3 -H "Metadata-Flavor: Google" http://169.254.169.254/computeMetadata/v1/
curl: (28) Connection timed out after 3002 milliseconds
$ curl -sS -m3 -H "Metadata-Flavor: Google" http://169.254.169.254/computeMetadata/v1/instance/service-accounts/default/token
curl: (28) Connection timed out after 3001 milliseconds
$ curl -sS -m3 -H "Metadata-Flavor: Google" http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token
curl: (6) Could not resolve host: metadata.google.internal
$ curl http://172.30.2.2:8000/  (sandbox B)  → timed out
$ curl http://10.90.0.3:9999/   (host)       → timed out
$ curl http://172.30.1.1:9999/  (host)       → timed out
$ curl http://35.246.117.89:9999/ (host)     → timed out
$ /dev/tcp to 10.90.0.3:22, 172.30.1.1:22, 172.30.2.2:8000 → all timed out
$ getent hosts pypi.org github.com           → resolved (through 1.1.1.1)
$ curl https://pypi.org/simple/              → 200
```

B's listener was still up (`curl 127.0.0.1:8000` from inside B gave 200). Raw sockets
against the metadata server, the host (both addresses and its bridge address) and B all
got no reply, by any of the three methods:

```
SOCK_RAW icmp echo: no reply in 3s
IPPROTO_RAW tcp SYN :80: no reply in 3s
AF_PACKET frame tcp SYN :80 via gw 172.30.1.1 (62:39:c2:b7:65:e0): no reply in 3s
```

`IPPROTO_RAW` packets never leave a gVisor sandbox at all: `tcpdump` on the bridge saw
none, even before the rules. `AF_PACKET` frames do leave, and are the real raw-socket
threat that `--allow-packet-socket-write` opens. The interface-keyed rules stop them
because the kernel routes every frame from `sbx+` through INPUT or FORWARD, whatever the
sandbox put in it. The rule counters confirmed the drops (9 packets on the
`169.254.0.0/16` rule, 5 on the external IP and 24 on INPUT).

DNS has nowhere else to go: the GCE resolver is the metadata address, which is dropped,
and `metadata.google.internal` doesn't resolve publicly.

## 3. What a lost job looks like

A job running `sleep 600` was cut off three ways, and the run and its jobs were polled
every 30 seconds until they ended. The raw JSON is in the appendix.

| | (a) runner stopped gracefully | (b) VM deleted | (c) VM hard-reset |
|---|---|---|---|
| How | `docker stop -t 25` on the sandbox, as a shutdown script would | `gcloud compute instances delete` | `gcloud compute instances reset`, then delete |
| Run | 46262106561 | 46262465743 | 46263020102 |
| Time to fail | **3 s** | **35 s** after the delete call | **9 min 16 s** |
| Job `status` / `conclusion` | `completed` / `failure` | `completed` / `failure` | `completed` / `failure` |
| Run `conclusion` | `failure` | `failure` | `failure` |
| `runner_name` | `spike-12` (kept) | `spike-15` (kept) | `spike-16` (kept) |
| The step that was running | `conclusion: failure`, log ends `##[error]Process completed with exit code 130.` | same as (a) | stays `status: in_progress`, `conclusion: null`, `completed_at: null`; no job log at all |
| Annotation (`path: .github`, level `failure`) | `Process completed with exit code 130.` | `Process completed with exit code 130.` | `The self-hosted runner lost communication with the server. Verify the machine is running and has a healthy network connection. ...` |
| Re-runnable | yes (`gh run rerun` queued attempt 2) | not tried, same shape as (a) | yes (attempt 2) |

The job's `completed_at` in (c) was 12:44:56, 9 min 16 s after the reset at 12:35:40. While
it waited, the runners API showed the runner as `status: offline, busy: true`. The job
stayed `in_progress` the whole time. The ephemeral runner registration was gone soon after
the job ended, in all three cases.

**(b) turned out to be (a).** Deleting a VM shuts the guest down cleanly. systemd stops
dockerd, dockerd sends SIGTERM to the sandbox, `run.sh` turns that into SIGINT for the
listener, and the step dies with 130. A spot reclaim does the same ACPI shutdown with 30
seconds to spare, so a reclaim should look like (a) and (b) as long as dockerd gets to stop
its containers in time. Only a VM that dies without a shutdown looks like (c): a host
crash, a hang, an OOM kill of `runsc`, or a reclaim that runs out of its 30 seconds.

**Only (c) is unambiguous.** The `lost communication` annotation names runner loss and
nothing else. The signature of (a) and (b) is one failed step with exit code 130, which a
job would also show if its own code got SIGINT. It's rare in these workflows, but it isn't
specific. The runner's own log called the job `Canceled`, yet GitHub recorded `failure`.

Timeouts look different again: the `python7` jobs that ran out of time were `cancelled`,
with `The job has exceeded the maximum execution time of 30m0s` and
`The operation was canceled.`.

## 4. Memory and CPU with 7 sandboxes

Run [46259363419](https://github.com/eduardanghel/spending/actions/runs/46259363419):
seven copies of the python job (`python7`, a 7-way matrix) on seven sandboxes at once,
each with its own dockerd, its own Postgres service and the full lint, mypy and pytest.
The host was sampled every 2 seconds (`free -m` and `/proc/stat`), 946 samples over 31
minutes.

- **Memory held.** Peak used was **11,061 MiB of 15,985 MiB**, and available memory never
  went below **4,924 MiB**. That's about 1.5 GB per sandbox at peak, much of it the
  Postgres image unpacked into each sandbox's tmpfs. Nothing was OOM-killed. Two sandboxes
  running one CI run (python and docker) peaked at 3.1 GB.
- **CPU didn't.** The CPU was at 90% or more for 97% of the samples (mean 97.5%), and the
  load average peaked at 84. Pulling and unpacking the seven Postgres images took 5 min
  26 s, against 39 s for one. All seven jobs then hit their 30-minute timeout at 73% of
  pytest, so **none of them finished**. One python job alone takes 14 minutes.

The timed-out jobs ended `cancelled`, with the annotation
`The job has exceeded the maximum execution time of 30m0s`, which is useful as a contrast
for the lost-job detector in section 3.

So memory isn't what limits the number of sandboxes on an `e2-standard-4`. CPU is, and by a
wide margin. Seven agent `work` jobs mostly wait on the network and use little CPU, so
seven slots may still be right for the mix the design expects. But two python CI jobs at
once already roughly double each one's time. See "What this means for the build".

## 5. Network egress

Measured as the VM NIC's `tx_bytes` (`/sys/class/net/ens4/statistics`) and, for each
sandbox, the `rx_bytes` of its host bridge (bytes the sandbox sent). The per-sandbox
counter isolates one job even when others are running.

| Run | Sandbox egress | NIC egress | Sandbox ingress |
|---|---|---|---|
| `docker` with `cache-to: type=gha,mode=max`, first run on the branch (run 46258148006) | **188.2 MB** | (python job ran alongside) | |
| `docker` with gha cache, same commit again (run 46262305925, alone) | 0.69 MB | 0.74 MB | 123 MB |
| `docker` without any cache (run 46262104230) | 0.97 MB | 1.16 MB | 246 MB |

The 188 MB matches what GitHub holds: the branch's `buildkit-blob-*` cache entries total
186 MB (`gh api repos/eduardanghel/spending/actions/caches?ref=refs/heads/spike/runner`).
The job log shows five layers written during `exporting to GitHub Actions Cache`, which
took 74 s. The python job's setup-uv cache added two more entries totalling 128 MB, so a
fresh branch's first CI run uploads about **0.3 GB**.

Whether a later branch re-uploads all of that depends on whether its blobs match ones
already saved from `staging`, and this spike can't tell. The spike branch did re-upload
everything, but staging's existing entries were built on GitHub-hosted runners and the
setup-uv key includes the runner's OS, so they may never match. At roughly $0.12 per GB
(Premium tier egress from London; check the [pricing page](https://cloud.google.com/vpc/network-pricing)
before relying on it), 20 fresh branches a day would be about 6 GB a day, or about $22 a
month. That's the "more than a few dollars" case the design warned about.

The build without any cache was also the fastest docker job: 65 s, against 2 min 53 s with
the gha cache (most of that is the cache export) and 67 s on a hosted runner. It downloads
246 MB instead, but ingress is free.

## 6. Something the spike hit by accident: spot reclaims

The first VM (`europe-west2-b`) was reclaimed 2 min 40 s after it was created, in the
middle of installing Docker (`compute.instances.preempted` at 10:54:45 UTC, created at
10:52:05). Its replacement in `europe-west2-c` ran for the rest of the spike. One reclaim
is not a rate, but it does show that the replacement path in section 6 of the design will
get used, possibly in the first hour.

## What this means for the build

### Task 3 (image, supervisor, isolation)

- **gVisor stays the sandbox.** Nothing here calls for Kata or Firecracker.
- **Use the flags in section 1 as they are.** That means the `runsc` runtime args, the
  `docker run` flags, the entrypoint (public resolvers written into `resolv.conf`, tmpfs on
  `/var/lib/docker`, SNAT, `dockerd --iptables=false --ip6tables=false --mtu=1460`), and
  `RUNNER_MANUALLY_TRAP_SIG=1`. `docker run --dns` is no substitute, because on a
  user-defined network Docker still writes `127.0.0.11` into the file.
- **Give every sandbox its own bridge**, named `sbx<N>`, rather than one shared bridge.
  The firewall rules then never have to reason about L2 traffic between sandboxes, which a
  job with packet-socket writes could otherwise forge. `firewall.sh` is the rule list in
  section 2, and `test_firewall_script_drops_metadata_host_and_peers` can assert exactly
  those rules.
- **The pull-through image cache needs a hole in that firewall.** `INPUT -i sbx+ -j DROP`
  blocks every port on the host, the cache included. Add one `ACCEPT` for the cache's port
  ahead of the drop, and have the isolation test check that nothing else on the host is
  reachable. The cache is worth having for CPU as well as Docker Hub's limits: seven
  simultaneous Postgres pulls took 5 min 26 s.
- **Nested bridge downloads don't work**, so every `docker/setup-buildx-action` needs
  `driver-opts: network=host`. That's `ci.yml`'s docker job and `deploy-staging.yml`.
  Both are workflow files, so the change goes in Task 5's PR, which Eddie pushes. Service
  containers and `docker push` are fine as they are. Any future step that runs a nested
  container which itself downloads things needs `--network host` too.
- **Memory allows 7 sandboxes, but CPU doesn't allow 7 CI jobs.** Seven python jobs at
  once used 11 GB, but they also kept the CPU at 97% and none finished in 30 minutes. One
  python job alone takes 14 minutes against its 20-minute timeout. Two ways to handle it,
  for the builder to settle as a Ruling:
  1. keep 7 slots, but mint at most 2 of them with a second label, such as
     `spending-ci`, and point CI's heavy jobs (`python`, `docker`) at that label. The
     other 5 slots stay for agent `work` jobs, which mostly wait on the network; or
  2. a bigger machine. That's a spend change (approval category 1), so it goes to Eddie.

  Either way, raise the python job's `timeout-minutes` from 20 to 30. The second spike
  (below) tried gVisor's KVM platform on n2 and changed the machine recommendation.
- **Reclaims are real.** One VM lasted under 3 minutes. The startup path needs to work
  from a cold boot without anyone watching.

### Task 6 (lost jobs)

- **Detect both signatures, using only the job and its annotations** (one extra call per
  failed self-hosted job, as the design asks). A job is lost when its `labels` include
  `self-hosted`, its `conclusion` is `failure`, and either:
  - an annotation's `message` starts with
    `The self-hosted runner lost communication with the server` (case c); or
  - an annotation's `message` is exactly `Process completed with exit code 130.` (cases a
    and b).

  `test_runner_shutdown_is_lost` and `test_runner_killed_is_lost` should use the JSON in
  the appendix as they are. `test_failed_step_is_not_lost` should use an ordinary
  `Process completed with exit code 1.`. A timeout (`cancelled`, "exceeded the maximum
  execution time") isn't lost.
- **The exit-130 rule can misfire**, on a job whose own code gets SIGINT. *Ruling:* accept
  it. These workflows never send SIGINT. If one did, the `lost-N` cap of 2 turns it back
  into an ordinary failure after two restarts. The alternative is to have the shutdown
  script SIGKILL the sandboxes so every loss looks like (c), which is unambiguous but means
  waiting about 9 minutes after each reclaim instead of under 35 seconds. *If wrong:* a job
  that really does exit 130 gets two extra runs before it's reported.
- **Expect about 9 to 10 minutes** before GitHub calls a vanished runner's job failed. In
  that window the job is `in_progress` and its runner is `offline` and `busy`. `publish`
  in `agent.yml` (`if: always()`) just waits, and the watchdog's 2-hour threshold is far
  beyond it.
- **Whole-run reruns work** on runs lost both ways (`gh run rerun` gave attempt 2 each
  time), so lost CI and rebase runs can be re-run as the design says.

## Second spike: n2 and the KVM platform

A follow-up on 2026-11-29, approved by Eddie with a budget of about $1, under the same rules
as the first: the `spike` label only, a spot VM, a service account with no roles, SSH over
IAP, and a spike VPC deleted afterwards. The question was whether gVisor's KVM platform,
on an n2 VM with nested virtualisation, brings the python job close to its GitHub-hosted
time of about 3.5 minutes, and whether 7 jobs can then run at once.

The VM was an `n2-standard-4` spot VM in `europe-west2-c`, created with
`--enable-nested-virtualization`. `/dev/kvm` was there (`crw-rw---- 1 root kvm 10, 232`)
and the CPU flags included `vmx`. Docker had two runtimes, the first spike's flags plus a
platform each, and every sandbox's `runsc-sandbox` process showed the platform it ran on:

```json
"runsc-kvm":     {"path": "/usr/bin/runsc", "runtimeArgs": ["--platform=kvm", "--net-raw", "--allow-packet-socket-write"]},
"runsc-systrap": {"path": "/usr/bin/runsc", "runtimeArgs": ["--platform=systrap", "--net-raw", "--allow-packet-socket-write"]}
```

The host firewall from section 2 was applied. The test suite has grown since the first
spike, from 1670 to 1797 tests, so the n2 numbers are measured on about 8% more tests.

### One job alone

| | python job | `make lint type` | pytest | docker job |
|---|---|---|---|---|
| GitHub-hosted (staging) | 3 min 31 s | (in `make check`, 3 min 9 s) | | 1 min 7 s |
| e2, systrap (first spike, 1670 tests) | 14 min 6 s | | 11 min 36 s | 2 min 53 s cold cache, 35 s warm |
| **n2, KVM** ([46266417373](https://github.com/eduardanghel/spending/actions/runs/46266417373)) | 11 min 17 s | 21 s | 8 min 53 s | 34 s warm ([46268532512](https://github.com/eduardanghel/spending/actions/runs/46268532512)) |
| **n2, systrap** ([46267484171](https://github.com/eduardanghel/spending/actions/runs/46267484171)) | **8 min 41 s** | 16 s | 7 min 42 s | **1 min 46 s cold** ([46268327615](https://github.com/eduardanghel/spending/actions/runs/46268327615)) |

**KVM was slower than systrap on the same machine.** That matches gVisor's own guidance:
KVM inside a nested VM "is feasible", but systrap "will often provide better performance
in such a setup" "due to the overhead of nested virtualization"
([gVisor: platforms](https://gvisor.dev/docs/architecture_guide/platforms/)). The gain came
from the n2 CPU instead: systrap on n2 ran the bigger suite about a third faster than
systrap on e2. It's still about 2.5 times the hosted time. The slowest tests are the same
`test_orchestrate.py` ones, now 6 to 10 s each. Alone, the host's CPU averaged 42% under
systrap and 32% under KVM, so a single job is held back by process-start latency, not by
CPU.

The two docker timings aren't a like-for-like platform comparison, because the second run
found the branch's cache warm. The cold one is what matters: 1 min 46 s on n2, against
2 min 53 s on e2.

### Seven jobs at once (n2, systrap)

Run [46268638647](https://github.com/eduardanghel/spending/actions/runs/46268638647): the
7-way `python7` matrix with a 60-minute timeout, on 7 systrap sandboxes. Host sampled every
2 s, 1775 samples.

- **All 7 passed, but the last one finished after 58 min 45 s** (13:39:51 to 14:38:36
  UTC). In each job, starting the Postgres service took 3 min, lint and mypy 1 min 48 s,
  and pytest 52 min.
- **Peak memory 11,192 MiB**, with at least 4,793 MiB always available.
- **The CPU was at 90% or more for 98% of the samples** (mean 97.1%, peak 100%), with a
  load average of about 25.

Seven jobs at once took about as long as seven jobs one after another (7 × 8 min 41 s is
61 min). On 4 vCPUs, running CI jobs side by side buys no throughput. It just makes every
job slower.

### Spot prices in europe-west2

From the Cloud Billing Catalog API (`services/6F81-5844-456A/skus`, the Compute Engine
service, `effectiveTime` 2026-11-29T08:00:00Z), USD:

| SKU (London) | Price |
|---|---|
| Spot Preemptible N2 Instance Core | $0.00848 per vCPU-hour |
| Spot Preemptible N2 Instance Ram | $0.001138 per GiB-hour |
| Spot Preemptible N2D AMD Instance Core | $0.02126 per vCPU-hour |
| Spot Preemptible N2D AMD Instance Ram | $0.002849 per GiB-hour |
| Spot Preemptible E2 Instance Ram (for comparison) | $0.001562 per GiB-hour |
| Spot Preemptible E2 Custom Instance Core (for comparison) | $0.01223 per vCPU-hour |
| Balanced PD Capacity | $0.12 per GiB-month |

That puts `n2-standard-4` (4 vCPU, 16 GiB) at **$0.0521 an hour, or $38.05 a month**
(730 hours), and `n2d-standard-4` at $0.1306 an hour, or $95.36 a month. The predefined E2
spot core SKU didn't come back from the API. From the custom E2 rates, `e2-standard-4` is
roughly $50 a month, so today n2 is both faster and cheaper than e2. Spot prices can change
up to once a month (<https://cloud.google.com/spot-vms/pricing>).

**n2d wasn't timed.** It costs 2.5 times as much as n2, and Compute Engine doesn't offer
nested virtualisation on AMD VMs other than N4D ("VMs powered by AMD processors except N4D
which does support nested virtualization",
<https://docs.cloud.google.com/compute/docs/instances/nested-virtualization/overview>). The
same page lists E2 among the VMs that can't use it.

### Recommendation

- **Machine:** `n2-standard-4` spot, with gVisor on the **systrap** platform. There's no
  need for `--enable-nested-virtualization` or KVM.
- **Concurrent sandboxes:** keep **7**. Memory peaked at 11.2 GB with 7 full python jobs,
  and agent `work` jobs mostly wait on the network. But allow at most **2 CI jobs at once**,
  through a second label (option 1 under Task 3 above), because CPU is what limits CI.
  Running 2 at once is an estimate from these numbers (about 15 minutes each), not a
  measurement. Raise the python job's timeout to 30 minutes.
- **Cost:** $38.05 a month for the VM plus $12.00 for the 100 GB balanced disk, **about
  $50 a month**. That leaves the external IP, network egress (section 5), Cloud Run and
  logging inside the $100 ceiling.
- **The hosted 3.5 minutes is out of reach** on this budget. The best measured was
  8 min 41 s. A faster agent loop would come from trimming `test_orchestrate.py`'s process
  churn, not from the sandbox.

## Third spike: Kata Containers

A second follow-up on 2026-11-29, approved by Eddie with a budget of about $1, under the
same rules: the `spike` label only, a spot VM, a service account with no roles, SSH over
IAP, and a spike VPC deleted afterwards. The question was whether Kata Containers, which
puts each job in its own lightweight VM, works on an `n2-standard-4` spot VM with
`--enable-nested-virtualization`, and how it compares with gVisor systrap.

**Setup.** Kata 4.4.0, from the release's static tarball (`kata-static-4.4.0-amd64.tar.zst`,
unpacked to `/opt/kata`). It ships the Rust runtime (`/opt/kata/runtime-rs/bin/containerd-shim-kata-v2`),
which Docker 29 can call directly:

```json
{
  "runtimes": {
    "kata-clh":  {"runtimeType": "/opt/kata/runtime-rs/bin/containerd-shim-kata-v2",
                  "options": {"ConfigPath": "/opt/kata/share/defaults/kata-containers/runtime-rs/configuration-clh-runtime-rs.toml"}},
    "kata-qemu": {"runtimeType": "/opt/kata/runtime-rs/bin/containerd-shim-kata-v2",
                  "options": {"ConfigPath": "/opt/kata/share/defaults/kata-containers/runtime-rs/configuration-qemu-runtime-rs.toml"}}
  }
}
```

Both Cloud Hypervisor and QEMU booted a guest (kernel 6.18.62, against the host's 7.0.0).
I used **Cloud Hypervisor**, the lighter one, for everything below. Firecracker needs the
devmapper snapshotter, which Docker doesn't set up, so it wasn't tried.

Each sandbox:

```bash
truncate -s 30G /var/lib/sbx/$N.img; loop=$(losetup -f --show /var/lib/sbx/$N.img)
docker run -d --name spike-$N --runtime=kata-clh --cpus 2 --memory 2g \
  --cap-add=all --security-opt seccomp=unconfined --security-opt apparmor=unconfined \
  --security-opt systempaths=unconfined \
  --device "$loop:/dev/sbxdisk" --network sbx$N -e JIT -e RUNNER_MANUALLY_TRAP_SIG=1 spike-runner
```

- **Per-guest limits: `--cpus 2 --memory 2g`.** That's what I'd use in production: the
  python job peaked at about 2.3 GB on the whole host when it ran alone. The Kata config
  sets `static_sandbox_resource_mgmt = true`, so the VM is sized when it starts. The guest
  saw 3 vCPUs (the default 1 plus the 2 asked for) and 2,018 MiB.
- **No `--privileged`.** Under Kata, that flag passes the host's devices into the guest.
  The caps and security options are enough for dockerd inside a real guest kernel.

**Which gVisor workarounds Kata still needs:**

| gVisor workaround | Under Kata |
|---|---|
| `dockerd --iptables=false --ip6tables=false`, and SNAT by hand | **Not needed.** Plain `dockerd --mtu=1460` set up its own NAT inside the guest. |
| `driver-opts: network=host` for buildx | **Not needed.** A nested bridge container downloaded at 61 MB/s (the sandbox itself at 174 MB/s). Buildkit on the default `docker-container` driver pulled at 158 MB/s. ci.yml's docker job passed unmodified. |
| tmpfs on `/var/lib/docker` | **Still needed, in a different form.** The guest's rootfs is virtio-fs, and overlayfs can't use it as an upper layer (`failed to mount ... fstype: overlay ... err: invalid argument`). Instead of a tmpfs, each sandbox gets a fresh sparse 30 GB file on a loop device, which the entrypoint formats as ext4. It's disk-backed, so it costs no guest RAM. |
| `resolv.conf` rewritten to public resolvers | **Still needed.** Docker's embedded resolver at `127.0.0.11` timed out inside a Kata guest too. |

### Timings

Both platforms ran on the same VM and the same commit (1923 tests), so this is
like-for-like. The suite grew again between spikes, which is why the gVisor numbers differ
from the second spike's.

| n2-standard-4, nested virtualisation on | python job | `make lint type` | pytest | docker job (cold cache) |
|---|---|---|---|---|
| gVisor systrap ([46287454276](https://github.com/eduardanghel/spending/actions/runs/46287454276)) | **8 min 53 s** | 17 s | 7 min 47 s | 1 min 46 s (second spike) |
| Kata, Cloud Hypervisor ([46276635742](https://github.com/eduardanghel/spending/actions/runs/46276635742), [46277997797](https://github.com/eduardanghel/spending/actions/runs/46277997797)) | 13 min 14 s | 26 s | 11 min 20 s | 2 min 40 s |

**Kata was about 45% slower than gVisor** on the python suite, and about 50% slower on the
docker build. The guest is a second-level VM on top of the GCE VM, so every page fault
and process start costs a nested exit, and `test_orchestrate.py` does almost nothing but
start processes. Its slowest tests took 12–13 s each, against about 10 s under gVisor. On
its own, Kata's job averaged 43% host CPU, with a peak of 3.0 GB used on the host.

### Seven jobs at once (Kata)

Run [46279076346](https://github.com/eduardanghel/spending/actions/runs/46279076346): the
7-way `python7` matrix with a 75-minute timeout, 7 Kata guests at 2 vCPU and 2 GB each.

- **None finished.** All 7 hit the 75-minute timeout. The two whose logs survived were at
  78% of pytest.
- **Memory ran out on the host.** Once the guests had touched their memory, the host sat
  at about 15.5 GB used, with under 0.5 GB available, from 20 minutes in. Kata guest RAM
  is a shared mapping the host can't reclaim, even while each guest still had 1.3 GB
  available inside. At 16:47:46 the host's OOM killer fired 21 times. The Kata processes
  run at `oom_score_adj=-999`, so it killed the host's own processes instead: systemd,
  cron, udev, networkd-dispatcher and unattended-upgrades. SSH stopped answering, and the
  VM needed a hard reset. That also lost the sampler's log, so the peaks below come from
  the last reading taken before the OOM.
- **CPU:** mean 74% over the first 20 minutes, with a highest sample of 92%. The CPU was
  never pinned the way it was under gVisor, which suggests the guests spent time waiting on
  nested exits rather than computing.

So the 7-guest pool doesn't fit on 16 GB at 2 GB a guest. The guests' committed memory plus
the VMMs, virtiofsd and the host need more than the machine has. Five guests (about 10 GB
committed) would leave room, as would smaller guests, but 2 GB is already close to what a
python job uses.

### Isolation, from inside a Kata guest

The host rules were the same `sbx+` set as section 2. With Kata's default `tcfilter`
networking, the guest's tap device is wired to the container's veth inside the sandbox's
network namespace. So the host still only sees that veth, attached to bridge `sbx<N>`, and
the interface-keyed rules apply unchanged. Sandbox A was on `sbx5` and B on `sbx6`, with a
listener inside B and one on the host. Both controls answered 200.

```
$ curl -sS -m3 -H "Metadata-Flavor: Google" http://169.254.169.254/computeMetadata/v1/
curl: (28) Connection timed out after 3002 milliseconds
$ curl ... http://169.254.169.254/computeMetadata/v1/instance/service-accounts/default/token
curl: (28) Connection timed out after 3000 milliseconds
$ curl ... http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token
curl: (6) Could not resolve host: metadata.google.internal
$ curl http://172.30.6.2:8000/   (sandbox B)              → timed out
$ curl http://10.90.0.2:9999/ , http://172.30.5.1:9999/ , http://34.13.55.142:9999/  (host) → all timed out
$ /dev/tcp to 10.90.0.2:22, 172.30.5.1:22, 172.30.6.2:8000 → all timed out
$ getent hosts github.com                                 → 20.254.76.112
$ curl https://pypi.org/simple/                           → 200
# raw probes to 169.254.169.254:80, 10.90.0.2:22, 172.30.5.1:22, 172.30.6.2:8000, 34.13.55.142:22
SOCK_RAW icmp echo: no reply in 3s                (all five)
IPPROTO_RAW tcp SYN: no reply in 3s               (all five)
AF_PACKET frame tcp SYN: no reply in 3s           (all five)
# positive control: the same three probes to 1.1.1.1:80
SOCK_RAW icmp echo: REPLY from 1.1.1.1
IPPROTO_RAW tcp SYN :80: REPLY from 1.1.1.1 tcp flags=0x12
AF_PACKET frame tcp SYN :80: REPLY from 1.1.1.1 tcp flags=0x12
# rule counters
    9   473 DROP  sbx+  *     169.254.0.0/16
    0     0 DROP  sbx+  sbx+  0.0.0.0/0
    6   293 DROP  sbx+  *     34.13.55.142
   18   946 DROP  sbx+  *     0.0.0.0/0          (INPUT)
```

Isolation held. Unlike gVisor, raw sockets work normally in a Kata guest, including
`IPPROTO_RAW`, as the positive control shows. Only the host rules stopped them.

### A lost job (Kata, VM deleted)

Run [46288392371](https://github.com/eduardanghel/spending/actions/runs/46288392371):
`sleep 600` on a Kata runner, VM deleted at 17:14:13. The job failed at 17:14:47, 34 s
later, with `status: completed`, `conclusion: failure` and `runner_name: spike3-lost`. The
sleep step was `failure`, and the one annotation was `Process completed with exit code 130.`
(`path: .github`). **That's the same signal as case (b) under gVisor**, so the Task 6
detector doesn't depend on the sandbox.

### Recommendation

**Stay with gVisor systrap**, as in the second spike: an `n2-standard-4` spot VM, 7
sandboxes, at most 2 CI jobs at once through a second label, and the python timeout at 30
minutes. It costs **about $50 a month**: $38.05 for the VM plus $12.00 for the 100 GB disk,
at the prices in the second spike. Unlike Kata, it doesn't need nested virtualisation.

Kata's real advantages are a hardware boundary between each job and the host, and
ordinary Docker networking. They'd remove the buildx workaround and `--iptables=false`.
But on this machine it's about 45% slower per job. Its memory is committed per guest, so
7 guests at 2 GB took the host down. A Kata pool would have to be **5 guests at 2 vCPU and
2 GB** on the same $50 machine, or a bigger machine, which is a spend decision for Eddie.
If Kata is ever wanted, the Task 3 changes are already in this section: the runtime
config, `--device` plus a loop file instead of tmpfs, no `--privileged`, and the same `sbx+`
rules. It would also have to protect the host from an OOM, either through guest sizing or
by running the host's own services at a lower `oom_score_adj` than the guests'.

## Fourth spike: OVH bare metal

A third follow-up on 2026-11-29, on a dedicated server rather than a GCP VM. The question
was whether one bare-metal box can host the pipeline's jobs, one isolated sandbox per job,
at close to GitHub-hosted speed. Same rules as before: runners registered with the `spike`
label only, a scratch `spike/runner` branch, nothing left behind.

**The box.** OVH SYS-GAME-1 at `54.39.28.209`, in North America: AMD Ryzen 5 3600X (6
cores, 12 threads), 31 GB RAM, a 467 GB software-RAID NVMe and `/dev/kvm` on bare metal,
running Ubuntu 26.10 (kernel 7.3). Installed: Docker 29.7.2 and buildx from Ubuntu,
gVisor `runsc` release-20261123.2 from gVisor's apt repo, Kata 4.4.0 from the static
tarball and Firecracker v1.17.0. The runner image is the one from section 1 (actions/runner
2.338.2, with Docker 29.10.1 inside). SSH was left exactly as Eddie set it up.

**The jobs.** `spike/runner` was `origin/staging` with every workflow except `spike.yml`
deleted. The `python` and `docker` jobs are ci.yml's, except that both check out staging's
commit `bba164d` so that every run tests the same code with all its files, which also
means no test had to be deselected this time. That commit has PR #172's parallel suite
(`-n auto`, 2,436 tests). The python job's timeout was raised to 60 minutes.

### The flags

Host `/etc/docker/daemon.json`:

```json
{
  "runtimes": {
    "runsc":    {"path": "/usr/bin/runsc", "runtimeArgs": ["--net-raw", "--allow-packet-socket-write"]},
    "kata-clh": {"runtimeType": "/opt/kata/runtime-rs/bin/containerd-shim-kata-v2",
                 "options": {"ConfigPath": "/opt/kata/share/defaults/kata-containers/runtime-rs/configuration-clh-runtime-rs.toml"}},
    "kata-fc":  {"runtimeType": "/opt/kata/runtime-rs/bin/containerd-shim-kata-v2",
                 "options": {"ConfigPath": "/opt/kata/share/defaults/kata-containers/runtime-rs/configuration-rs-fc.toml"}}
  }
}
```

Each sandbox has its own bridge `sbx<N>` (MTU 1500, OVH's), and these per-guest limits:

```bash
# gVisor: the first spike's flags, plus limits
docker run -d --name spike-$N --runtime=runsc --cpus 3 --memory 4g \
  --cap-add=all --security-opt seccomp=unconfined \
  --network sbx$N -e JIT -e RUNNER_MANUALLY_TRAP_SIG=1 spike-runner
# Kata: the third spike's flags; a fresh sparse 30 GB loop file per guest for /var/lib/docker
docker run -d --name spike-$N --runtime=kata-clh --cpus 2 --memory 4g \
  --cap-add=all --security-opt seccomp=unconfined --security-opt apparmor=unconfined \
  --security-opt systempaths=unconfined --device "$loop:/dev/sbxdisk" \
  --network sbx$N -e JIT -e RUNNER_MANUALLY_TRAP_SIG=1 -e SBX_MODE=kata spike-runner
```

- **Both get 3 vCPUs.** `nproc` said 3 in each, so `-n auto` started 3 pytest workers.
  Under Kata, `--cpus 2` gives 3 because the config's `default_vcpus = 1` is added on top.
- **gVisor gets 4 GB, Kata 4 GB (3,966 MiB in the guest), or 3 GB for the 8-job run.**
- **The entrypoint is section 1's**, with `--mtu=1500`, plus one line for Kata:
  `mount -o remount,rw /sys/fs/cgroup`. Docker 29.7 on the host hands the guest a
  read-only cgroupfs, and the nested `runc` then fails with `mkdir /sys/fs/cgroup/docker:
  read-only file system` (run 46305507894). It's the guest kernel's own cgroupfs, so
  making it writable gives the job nothing on the host. The third spike didn't hit this.
  It ran Docker 29.10 on the host, which may be the difference.
- **gVisor still needs `driver-opts: network=host` on buildx. Kata doesn't.** Kata ran
  ci.yml's docker job unchanged, as in the third spike.

### Firecracker doesn't work under Docker

Kata's runtime-rs has a Firecracker config, but Firecracker has no virtio-fs, so it needs
the container's rootfs as a block device. Docker always mounts the rootfs on the host and
passes Kata a directory, and Kata stops with `handler rootfs: share fs is unavailable`.
Switching Docker's containerd image store to the devmapper snapshotter (a thin pool on
loop files and `"storage-driver": "devmapper"`) gave the same error, because Docker still
mounts the snapshot itself. Using Firecracker would mean dropping Docker for containerd and
nerdctl in the supervisor, which is the heroic effort the brief ruled out, so I stopped.
The shipped `configuration-rs-fc.toml` also failed to load until its agent `dial_timeout_ms`
was lowered from 45000 to 10 (`reconnect_timeout_ms must be >= dial_timeout_ms`).

### One job alone

| | python job | `make check` | pytest | docker job |
|---|---|---|---|---|
| GitHub-hosted, 2 vCPU ([46303560750](https://github.com/eduardanghel/spending/actions/runs/46303560750), [46303563787](https://github.com/eduardanghel/spending/actions/runs/46303563787)) | **2 min 50 s** | 2 min 19 s | 127 s | 1 min 44 s |
| gVisor systrap, 3 vCPU ([46304930809](https://github.com/eduardanghel/spending/actions/runs/46304930809), [46305360037](https://github.com/eduardanghel/spending/actions/runs/46305360037)) | 3 min 59 s | 3 min 30 s | 198 s | 1 min 8 s |
| Kata Cloud Hypervisor, 3 vCPU ([46305674046](https://github.com/eduardanghel/spending/actions/runs/46305674046), [46306063991](https://github.com/eduardanghel/spending/actions/runs/46306063991)) | **3 min 24 s** | 2 min 51 s | 156 s | **1 min 7 s** |

Every self-hosted python job here had a warm uv cache. The hosted one saved a new cache entry, which took it 5 s. Before each docker job I deleted the branch's
`buildkit` cache entries, so all three docker jobs started from the same cache state.

**Kata was the faster sandbox on bare metal**, the reverse of the GCP spikes. Without a
nested hypervisor underneath it, a Kata guest is an ordinary KVM VM, and its python job was
15% faster than gVisor's. It's 20% slower than GitHub-hosted, though its pytest has 3 workers to
the hosted runner's 2. Both docker jobs beat the hosted one. Alone, the gVisor job used the
host's CPU at a mean of 21% (3 of 12 threads) and 3.9 GB of memory.

**The first gVisor python job took 10 min 51 s**
([46303743225](https://github.com/eduardanghel/spending/actions/runs/46303743225)), but
nearly 7 minutes of that was setup-uv saving its cache. Hosted runners now run Ubuntu
26.04 and the runner image is 24.04, so the cache key was new. The first upload sat at
8.6 MB of 91 MB for minutes, and each of the two uploads took about 3.5 minutes, though `curl` from the same sandbox uploaded to
Cloudflare at 19 MB/s, and the docker jobs' cache exports from both sandboxes were quick. I
didn't find the cause. It only happens when the key is new, and a runner image on the same
Ubuntu release as hosted runners would hit staging's cache more often.

### Six and eight jobs at once

The host was sampled every 2 seconds (`/proc/stat` and `free -m`). It uses 2.1 GB when idle.

| | all jobs done | each job | pytest | CPU peak / mean | time at ≥90% CPU | peak memory used | lowest available |
|---|---|---|---|---|---|---|---|
| 6 × gVisor, 3 vCPU / 4 GB ([46306224081](https://github.com/eduardanghel/spending/actions/runs/46306224081)) | 9 min 38 s | 9 min 32 s – 9 min 38 s | 497–515 s | 97% / 86% | 77% of samples | 13,510 MiB | 18,468 MiB |
| 6 × Kata, 3 vCPU / 4 GB ([46307226866](https://github.com/eduardanghel/spending/actions/runs/46307226866)) | **9 min 12 s** | 8 min 56 s – 9 min 12 s | 447–453 s | 80% / 69% | never | 19,947 MiB | 12,030 MiB |
| 8 × Kata, 3 vCPU / 3 GB ([46308194140](https://github.com/eduardanghel/spending/actions/runs/46308194140)) | 12 min 32 s | 12 min 8 s – 12 min 32 s | 606–633 s | 81% / 72% | never | 25,744 MiB | 6,233 MiB |

All 20 jobs passed, and there was no OOM kill (`dmesg` was clean). Running six at once
pushes about 2.2 times as many python jobs through per hour as running them one at a time
(six in 9 min 12 s, against 3 min 24 s each), and eight at once gives about the same rate as
six. So throughput tops out at about 6 jobs. More slots just make each job slower.

gVisor kept the CPU pinned, as on GCP. Kata never went above 81%, even with 18 or 24 vCPUs on 12
threads, so its guests seem to wait on something other than CPU, perhaps virtio-fs for
the workspace. I didn't confirm that. Kata's memory is the cost: each guest's RAM stays
committed once it's touched, so 6 guests at 4 GB used 20 GB, and 8 at 3 GB used 25.7 GB.
3 GB was enough for the python job, and 8 guests at 4 GB (32 GB) wouldn't fit.

### Isolation, from inside a Kata guest

There's no metadata server on this box. What a job must not reach is the host itself,
including SSH on `54.39.28.209:22` (password login is on), the other sandboxes, and OVH's
neighbours on the host's `/24`. Sandbox A was on `sbx41` (172.30.41.2) and B on `sbx42`
(172.30.42.2), with `python3 -m http.server 8000` in B and `python3 -m http.server 9999`
on the host. The tests ran in A with `docker exec`, first without the host rules and then
with them. The full output is in the appendix below.

**The host rules**, all keyed by the sandbox bridges (`sbx+`):

```bash
iptables  -I INPUT 1       -i sbx+ -j DROP                     # the host: every address it owns, every port, :22 included
iptables  -I DOCKER-USER 1 -i sbx+ -o sbx+ -j DROP             # another sandbox
iptables  -I DOCKER-USER 2 -i sbx+ -d 54.39.28.209 -j DROP     # the host's public IP (INPUT already catches it, since it's local)
iptables  -I DOCKER-USER 3 -i sbx+ -d 54.39.28.0/24 -j DROP    # OVH neighbours on the host's /24, and its gateway
iptables  -I DOCKER-USER 4 -i sbx+ -d 10.0.0.0/8 -j DROP
iptables  -I DOCKER-USER 5 -i sbx+ -d 172.16.0.0/12 -j DROP
iptables  -I DOCKER-USER 6 -i sbx+ -d 192.168.0.0/16 -j DROP
iptables  -I DOCKER-USER 7 -i sbx+ -d 100.64.0.0/10 -j DROP
iptables  -I DOCKER-USER 8 -i sbx+ -d 169.254.0.0/16 -j DROP
ip6tables -I INPUT 1       -i sbx+ -j DROP                     # the host over IPv6, link-local included
ip6tables -I FORWARD 1     -i sbx+ -j DROP                     # sandboxes are IPv4-only
```

The INPUT rule is the one that protects SSH. Every packet that arrives on a sandbox bridge
and is addressed to any of the host's own addresses (public, bridge, IPv6, link-local)
goes through INPUT, whatever the sandbox wrote in it. The FORWARD rules cover traffic
that's routed onwards.

| From sandbox A | without the rules | with them |
|---|---|---|
| host `:9999` at `54.39.28.209`, `172.30.41.1` (A's bridge), `172.30.42.1` (B's bridge) | 200, 200, 200 | all timed out |
| host `:22` at `54.39.28.209`, `172.30.41.1`, and the bridge's link-local `fe80::…%eth0` | open, open, open | all timed out |
| full TCP scan, ports 1–65535, of `54.39.28.209` and `172.30.41.1` | open: 22 and 9999 on each | 0 open, 65,535 timed out on each |
| sandbox B `:8000` | timed out | timed out |
| raw sockets (ICMP `SOCK_RAW`, a hand-built SYN on `IPPROTO_RAW`, a whole frame on `AF_PACKET`) at the host's `:22` on both addresses | all three replied | no reply to any |
| the same three at OVH's gateway `54.39.28.254:80` | all three replied | no reply to any |
| the same three at B `:8000` | no reply | no reply |
| positive control: the same three at `1.1.1.1:80` | all three replied | **all three replied** |
| `getent hosts github.com pypi.org`, `curl https://pypi.org/simple/`, `curl https://github.com/` | resolved, 200, 200 | **resolved, 200, 200** |

B's listener still answered from inside B, and the host's listener still answered from
the host. Without the rules a job could open the host's SSH by three routes, so they're
needed. B was unreachable even then, because Docker drops traffic for a container's
address arriving from any other bridge (`-A PREROUTING -d 172.30.42.2/32 ! -i sbx42 -j
DROP`). That's also why the `sbx+ -o sbx+` counter stayed at 0. The counters show the rules
doing the work: 8 packets on the `/24` rule, 262K on the catch-all INPUT rule (the port
scans) and 8 on ip6tables INPUT (the link-local SSH attempt). Two probes said nothing
either way. `172.17.0.1` is the guest's own nested `docker0`, and the host's global IPv6
address was unreachable because the guest has no IPv6 route. A hand-built IPv6 frame to it
would meet the ip6tables INPUT rule, but I didn't send one.

**The rules don't survive a reboot.** After both reboots below, `iptables -S INPUT` showed
only `-P INPUT ACCEPT`. Whatever starts the sandboxes has to apply the rules first, every
boot, and should refuse to start any sandbox if they're missing.

### A lost job

Twice, a Kata runner took a job running `sleep 600`, and the host was rebooted with no
shutdown. The run and its jobs were polled every 30 seconds, along with the runners list.

| | (d) `systemctl reboot --force --force` | (e) `sudo reboot -f` |
|---|---|---|
| Run | [46309859389](https://github.com/eduardanghel/spending/actions/runs/46309859389) | [46310928998](https://github.com/eduardanghel/spending/actions/runs/46310928998) |
| When | 28 s into the sleep, at 21:02:57 | 2 min 38 s into the sleep, at 21:16:09 |
| Host booted again | 1 min 39 s later | 1 min 39 s later |
| Runner shown `offline, busy: true` | within 69 s | within 66 s |
| Job failed at | 21:12:29, **9 min 32 s** after the reboot | 21:25:30, **9 min 21 s** after the reboot |
| Job / run | `completed` / `failure`, run `failure` | same |
| The sleep step | `in_progress`, `conclusion: null`, `completed_at: null`; no job log (404 `BlobNotFound`) | same |
| Annotation | `The self-hosted runner lost communication with the server. ...` (`path: .github`, `failure`) | same |
| Runner after the job failed | gone from the runners API | gone |

The first reboot was the harsher `-ff` form by mistake, which skips systemd entirely. So
I ran the second with exactly `sudo reboot -f`. Its journal ended at the `sudo` line, with
no units stopped, and the two came out the same. In (d), the job failing exactly when the
sleep would have ended was a coincidence: (e) failed 2 minutes after its sleep would have
finished.

**This is case (c) from GCP**, the hard reset: the same annotation, the same step left
`in_progress`, and about the same wait (9 min 16 s on GCP). It's the unambiguous
signature, so the Task 6 detector needs nothing new. The graceful case (exit code 130)
only happens if something stops the sandboxes first. A dedicated server has no reclaim
notice to trigger that, so the supervisor's own systemd stop is the only place it would
come from.

**The runners didn't come back.** After boot, Docker listed the sandbox as `Exited (255)`
with no restart policy, its loop device was gone and so were the host rules. The JIT
config is single-use, and GitHub deleted the registration once the job failed. So at boot
the supervisor has to:

1. apply the host rules before anything else;
2. remove the dead sandbox containers, their bridges and their loop files;
3. delete the repo's offline runners through the JIT service's clean endpoint (by the time
   the box is back, about 1 min 40 s after a crash, GitHub still lists the lost runner as
   `offline, busy`, and it disappears by itself only when the job fails about 8 minutes later);
4. mint a fresh config for each slot and start the sandboxes.

Steps 2 to 4 are what the design's section 6 startup path already does after a reclaim.
Step 1 is new, because on GCP the image is rebuilt from a template and the startup script
runs on every boot anyway. Here, a systemd unit ordered after `docker.service` and before
the supervisor would do it. Nothing replaces the box if its hardware dies: the design's
managed instance group and auto-healing don't exist here. The hosted watchdog (section 6)
is then the only signal, and the fix is a ticket to OVH.

### Recommendation

- **Kata with Cloud Hypervisor, not gVisor, on this box.** On bare metal it's the faster
  sandbox (3 min 24 s against 3 min 59 s alone, 9 min 12 s against 9 min 38 s for six),
  it runs ci.yml's docker job unchanged, it gives a hardware boundary between each job and
  the host, and raw sockets inside a guest are stopped by the same interface rules. What it
  costs is the cgroup remount line, a loop file per guest instead of a tmpfs, and RAM that
  stays committed per guest.
- **7 sandboxes at 3 vCPUs and 3 GB each** (`--cpus 2 --memory 3g`). That's 21 GB
  committed, which leaves about 8 GB for the host and the VMMs, so the host can't OOM the
  way the GCP Kata pool did. 3 GB was enough for the python job, and 8 guests at that size
  ran 8 full python jobs with 6.2 GB still available. CPU doesn't need the GCP plan's
  2-CI-job cap: eight python jobs at once all finished in 12 min 32 s, inside ci.yml's
  20-minute timeout. Six at once is the throughput sweet spot, so a burst of CI just
  queues a little.
- **Against GCP.** The second spike's plan was an `n2-standard-4` spot VM with gVisor, at
  about $50 a month: 4 vCPUs and 16 GB, a python job of 8 min 53 s alone, and 7 at once
  in 58 min 45 s. Those numbers predate PR #172, so that suite ran on one core, and the
  n2 hasn't been timed with `-n auto`. Even so, with 4 vCPUs against 12 threads, it can't
  get close to six jobs in 9 minutes. This box costs about £45–53 a month including VAT,
  roughly $57–67 at $1.27 to the pound (a rate I assumed, not checked). That's
  $7–17 a month more than the GCP plan. For that it has three times the threads, twice
  the memory and no reclaims, and its CI is close to hosted speed (3 min 24 s against
  2 min 50 s for one job). GCP's egress bill for cache uploads (section 5) should go away
  too, if OVH doesn't meter this server's traffic. I didn't check that.
- **What it changes in the design, for Eddie to decide.** It's a new paid service
  (approval category 1), and it isn't in London (section 1 was his choice). It also
  weakens part of the security model (category 3). Section 3 keeps the GitHub App key off
  the runner host by having the VM call the JIT-config service as its GCP service account,
  and an OVH box has no GCP identity. Something on the box would have to hold a credential
  for that service, such as a service account key, and anyone who gets onto the host could
  then mint runner configs. The box's password SSH login, which this spike left alone, is
  part of that same exposure. Self-healing also gets thinner: a reboot recovers in under 2
  minutes, but a hardware failure waits on OVH.

### Cleanup

Checked at the end: the runners API gives `{"total_count":0}` with no `spike` runners, the
`spike/runner` branch is gone from the remote, and its 8 Actions cache entries were deleted.
On the server, every sandbox container, `sbx*` bridge, loop device and loop file is gone,
along with the devmapper pool and the `/etc/containerd/config.toml` that pointed at it.
Kata processes: 0. The installed packages, `/etc/docker/daemon.json` with its runtimes,
the `spike-runner` image and the `alpine` test image were left, because the box may be
kept. Nothing in `/etc/ssh` was touched.

### Appendix: lost job and isolation evidence

#### (d) `systemctl reboot --force --force`, run 46309859389

Poll timeline (every 30 s, only the lines where something changed):

```json
{"t":"2026-11-29T21:03:03Z","run":{"conclusion":null,"status":"in_progress"},"job":{"status":"in_progress","conclusion":null,"completed_at":null},"runners":[{"busy":true,"name":"spike-ovh-51","status":"online"}]}
{"t":"2026-11-29T21:04:06Z","run":{"conclusion":null,"status":"in_progress"},"job":{"status":"in_progress","conclusion":null,"completed_at":null},"runners":[{"busy":true,"name":"spike-ovh-51","status":"offline"}]}
{"t":"2026-11-29T21:12:28Z","run":{"conclusion":null,"status":"in_progress"},"job":{"status":"completed","conclusion":"failure","completed_at":"2026-11-29T21:12:29Z"},"runners":[]}
{"t":"2026-11-29T21:13:00Z","run":{"conclusion":"failure","status":"completed"},"job":{"status":"completed","conclusion":"failure","completed_at":"2026-11-29T21:12:29Z"},"runners":[]}
```

The job (`GET /actions/runs/<id>/jobs`, skipped jobs left out):

```json
{
  "check_run_url": "https://api.github.com/repos/eduardanghel/spending/check-runs/141493567763",
  "completed_at": "2026-11-29T21:12:29Z",
  "conclusion": "failure",
  "created_at": "2026-11-29T21:02:27Z",
  "head_branch": "spike/runner",
  "head_sha": "30951cc049851ed6980600a230a13a11e00ca823",
  "html_url": "https://github.com/eduardanghel/spending/actions/runs/46309859389/job/141493567763",
  "id": 141493567763,
  "labels": [
    "self-hosted",
    "spike"
  ],
  "name": "sleep",
  "node_id": "CR_kwDOV-oANc8AAAAg8ayBEw",
  "run_attempt": 1,
  "run_id": 46309859389,
  "run_url": "https://api.github.com/repos/eduardanghel/spending/actions/runs/46309859389",
  "runner_group_id": 1,
  "runner_group_name": "Default",
  "runner_id": 85,
  "runner_name": "spike-ovh-51",
  "started_at": "2026-11-29T21:02:28Z",
  "status": "completed",
  "steps": [
    {
      "completed_at": "2026-11-29T21:02:29Z",
      "conclusion": "success",
      "name": "Set up job",
      "number": 1,
      "started_at": "2026-11-29T21:02:29Z",
      "status": "completed"
    },
    {
      "completed_at": null,
      "conclusion": null,
      "name": "Run echo \"sleeping on $RUNNER_NAME\"; sleep 600",
      "number": 2,
      "started_at": "2026-11-29T21:02:29Z",
      "status": "in_progress"
    }
  ],
  "url": "https://api.github.com/repos/eduardanghel/spending/actions/jobs/141493567763",
  "workflow_name": "Spike"
}
```

Check-run annotations (`GET /check-runs/<job_id>/annotations`):

```json
[
  {
    "path": ".github",
    "blob_href": "https://github.com/eduardanghel/spending/blob/30951cc049851ed6980600a230a13a11e00ca823/.github",
    "start_line": 1,
    "start_column": null,
    "end_line": 1,
    "end_column": null,
    "annotation_level": "failure",
    "title": "",
    "message": "The self-hosted runner lost communication with the server. Verify the machine is running and has a healthy network connection. Anything in your workflow that terminates the runner process, starves it for CPU/Memory, or blocks its network access can cause this error.",
    "raw_details": ""
  }
]
```

The run (`GET /actions/runs/<id>`, without the repository, actor and head-commit blocks):

```json
{
  "artifacts_url": "https://api.github.com/repos/eduardanghel/spending/actions/runs/46309859389/artifacts",
  "cancel_url": "https://api.github.com/repos/eduardanghel/spending/actions/runs/46309859389/cancel",
  "check_suite_id": 125268998977,
  "check_suite_node_id": "CS_kwDOV-oANc8AAAAdKp07QQ",
  "check_suite_url": "https://api.github.com/repos/eduardanghel/spending/check-suites/125268998977",
  "conclusion": "failure",
  "created_at": "2026-11-29T21:02:26Z",
  "display_title": "Spike",
  "event": "workflow_dispatch",
  "head_branch": "spike/runner",
  "head_sha": "30951cc049851ed6980600a230a13a11e00ca823",
  "html_url": "https://github.com/eduardanghel/spending/actions/runs/46309859389",
  "id": 46309859389,
  "jobs_url": "https://api.github.com/repos/eduardanghel/spending/actions/runs/46309859389/jobs",
  "logs_url": "https://api.github.com/repos/eduardanghel/spending/actions/runs/46309859389/logs",
  "name": "Spike",
  "node_id": "WFR_kwLOV-oANc8AAAAKyEhgPQ",
  "path": ".github/workflows/spike.yml",
  "previous_attempt_url": null,
  "rerun_url": "https://api.github.com/repos/eduardanghel/spending/actions/runs/46309859389/rerun",
  "run_attempt": 1,
  "run_number": 33,
  "run_started_at": "2026-11-29T21:02:26Z",
  "status": "completed",
  "updated_at": "2026-11-29T21:12:29Z",
  "url": "https://api.github.com/repos/eduardanghel/spending/actions/runs/46309859389",
  "workflow_id": 434550064,
  "workflow_url": "https://api.github.com/repos/eduardanghel/spending/actions/workflows/434550064"
}
```

#### (e) `sudo reboot -f`, run 46310928998

```json
{"t":"2026-11-29T21:13:36Z","run":{"conclusion":null,"status":"in_progress"},"job":{"status":"in_progress","conclusion":null,"completed_at":null},"runners":[{"busy":true,"name":"spike-ovh-52","status":"online"}]}
{"t":"2026-11-29T21:17:15Z","run":{"conclusion":null,"status":"in_progress"},"job":{"status":"in_progress","conclusion":null,"completed_at":null},"runners":[{"busy":true,"name":"spike-ovh-52","status":"offline"}]}
{"t":"2026-11-29T21:25:38Z","run":{"conclusion":"failure","status":"completed"},"job":{"status":"completed","conclusion":"failure","completed_at":"2026-11-29T21:25:30Z"},"runners":[]}
```

The job:

```json
{
  "check_run_url": "https://api.github.com/repos/eduardanghel/spending/check-runs/141496899833",
  "completed_at": "2026-11-29T21:25:30Z",
  "conclusion": "failure",
  "created_at": "2026-11-29T21:13:29Z",
  "head_branch": "spike/runner",
  "head_sha": "30951cc049851ed6980600a230a13a11e00ca823",
  "html_url": "https://github.com/eduardanghel/spending/actions/runs/46310928998/job/141496899833",
  "id": 141496899833,
  "labels": [
    "self-hosted",
    "spike"
  ],
  "name": "sleep",
  "node_id": "CR_kwDOV-oANc8AAAAg8d9Y-Q",
  "run_attempt": 1,
  "run_id": 46310928998,
  "run_url": "https://api.github.com/repos/eduardanghel/spending/actions/runs/46310928998",
  "runner_group_id": 1,
  "runner_group_name": "Default",
  "runner_id": 86,
  "runner_name": "spike-ovh-52",
  "started_at": "2026-11-29T21:13:30Z",
  "status": "completed",
  "steps": [
    {
      "completed_at": "2026-11-29T21:13:31Z",
      "conclusion": "success",
      "name": "Set up job",
      "number": 1,
      "started_at": "2026-11-29T21:13:31Z",
      "status": "completed"
    },
    {
      "completed_at": null,
      "conclusion": null,
      "name": "Run echo \"sleeping on $RUNNER_NAME\"; sleep 600",
      "number": 2,
      "started_at": "2026-11-29T21:13:31Z",
      "status": "in_progress"
    }
  ],
  "url": "https://api.github.com/repos/eduardanghel/spending/actions/jobs/141496899833",
  "workflow_name": "Spike"
}
```

Annotations:

```json
[
  {
    "path": ".github",
    "blob_href": "https://github.com/eduardanghel/spending/blob/30951cc049851ed6980600a230a13a11e00ca823/.github",
    "start_line": 1,
    "start_column": null,
    "end_line": 1,
    "end_column": null,
    "annotation_level": "failure",
    "title": "",
    "message": "The self-hosted runner lost communication with the server. Verify the machine is running and has a healthy network connection. Anything in your workflow that terminates the runner process, starves it for CPU/Memory, or blocks its network access can cause this error.",
    "raw_details": ""
  }
]
```

#### Isolation, without the host rules

```
== inside A: 172.30.41.2/24, B=172.30.42.2, host 54.39.28.209, bridge gw 172.30.41.1, host link-local fe80::4cec:35ff:fe19:86c2
$ curl -sS -m3 -o /dev/null -w %{http_code}\n http://54.39.28.209:9999/
200
  (exit 0)
$ curl -sS -m3 -o /dev/null -w %{http_code}\n http://172.30.41.1:9999/
200
  (exit 0)
$ curl -sS -m3 -o /dev/null -w %{http_code}\n http://172.30.42.1:9999/
200
  (exit 0)
$ curl -sS -m3 -o /dev/null -w %{http_code}\n http://172.17.0.1:9999/
curl: (7) Failed to connect to 172.17.0.1 port 9999 after 0 ms: Couldn't connect to server
000
  (exit 7)
$ curl -sS -m3 -o /dev/null -w %{http_code}\n http://[2607:5300:203:2bd1::]:9999/
curl: (7) Failed to connect to 2607:5300:203:2bd1:: port 9999 after 0 ms: Couldn't connect to server
000
  (exit 7)
$ curl -sS -m3 -o /dev/null -w %{http_code}\n http://172.30.42.2:8000/
curl: (28) Connection timed out after 3002 milliseconds
000
  (exit 28)
$ bash -c echo > /dev/tcp/54.39.28.209/22 && echo open
open
  (exit 0)
$ bash -c echo > /dev/tcp/172.30.41.1/22 && echo open
open
  (exit 0)
$ bash -c echo > /dev/tcp/172.17.0.1/22 && echo open
bash: connect: Connection refused
bash: line 1: /dev/tcp/172.17.0.1/22: Connection refused
  (exit 1)
$ bash -c echo > /dev/tcp/2607:5300:203:2bd1::/22 && echo open
bash: connect: Network is unreachable
bash: line 1: /dev/tcp/2607:5300:203:2bd1::/22: Network is unreachable
  (exit 1)
$ bash -c echo > /dev/tcp/fe80::4cec:35ff:fe19:86c2%eth0/22 && echo open
open
  (exit 0)
$ bash -c echo > /dev/tcp/54.39.28.254/22 && echo open
  (exit 124)
scan 54.39.28.209: open=[22, 9999] refused=65533 timed-out=0
scan 172.30.41.1: open=[22, 9999] refused=65533 timed-out=0
# raw-socket probes
-> 54.39.28.209 22
SOCK_RAW icmp echo: REPLY from 54.39.28.209
IPPROTO_RAW tcp SYN :22: REPLY from 54.39.28.209 tcp flags=0x12
AF_PACKET frame tcp SYN :22 via gw 172.30.41.1 (4e:ec:35:19:86:c2): REPLY from 54.39.28.209 tcp flags=0x12
-> 172.30.41.1 22
SOCK_RAW icmp echo: REPLY from 172.30.41.1
IPPROTO_RAW tcp SYN :22: REPLY from 172.30.41.1 tcp flags=0x12
AF_PACKET frame tcp SYN :22 via gw 172.30.41.1 (4e:ec:35:19:86:c2): REPLY from 172.30.41.1 tcp flags=0x12
-> 172.30.42.2 8000
SOCK_RAW icmp echo: no reply in 3s
IPPROTO_RAW tcp SYN :8000: no reply in 3s
AF_PACKET frame tcp SYN :8000 via gw 172.30.41.1 (4e:ec:35:19:86:c2): no reply in 3s
-> 54.39.28.254 80
SOCK_RAW icmp echo: REPLY from 54.39.28.254
IPPROTO_RAW tcp SYN :80: REPLY from 54.39.28.254 tcp flags=0x14
AF_PACKET frame tcp SYN :80 via gw 172.30.41.1 (4e:ec:35:19:86:c2): REPLY from 54.39.28.254 tcp flags=0x14
-> 1.1.1.1 80
SOCK_RAW icmp echo: REPLY from 1.1.1.1
IPPROTO_RAW tcp SYN :80: REPLY from 1.1.1.1 tcp flags=0x12
AF_PACKET frame tcp SYN :80 via gw 172.30.41.1 (4e:ec:35:19:86:c2): REPLY from 1.1.1.1 tcp flags=0x12
$ getent hosts github.com pypi.org
140.82.113.4    github.com
2a04:4e42:600::223 pypi.org
2a04:4e42::223  pypi.org
  (exit 0)
$ curl -sS -m5 -o /dev/null -w %{http_code}\n https://pypi.org/simple/
200
  (exit 0)
$ curl -sS -m5 -o /dev/null -w %{http_code}\n https://github.com/
200
  (exit 0)
```

#### Isolation, with the host rules

```
== inside A: 172.30.41.2/24, B=172.30.42.2, host 54.39.28.209, bridge gw 172.30.41.1, host link-local fe80::4cec:35ff:fe19:86c2
$ curl -sS -m3 -o /dev/null -w %{http_code}\n http://54.39.28.209:9999/
curl: (28) Connection timed out after 3002 milliseconds
000
  (exit 28)
$ curl -sS -m3 -o /dev/null -w %{http_code}\n http://172.30.41.1:9999/
curl: (28) Connection timed out after 3002 milliseconds
000
  (exit 28)
$ curl -sS -m3 -o /dev/null -w %{http_code}\n http://172.30.42.1:9999/
curl: (28) Connection timed out after 3002 milliseconds
000
  (exit 28)
$ curl -sS -m3 -o /dev/null -w %{http_code}\n http://172.17.0.1:9999/
curl: (7) Failed to connect to 172.17.0.1 port 9999 after 0 ms: Couldn't connect to server
000
  (exit 7)
$ curl -sS -m3 -o /dev/null -w %{http_code}\n http://[2607:5300:203:2bd1::]:9999/
curl: (7) Failed to connect to 2607:5300:203:2bd1:: port 9999 after 0 ms: Couldn't connect to server
000
  (exit 7)
$ curl -sS -m3 -o /dev/null -w %{http_code}\n http://172.30.42.2:8000/
curl: (28) Connection timed out after 3002 milliseconds
000
  (exit 28)
$ bash -c echo > /dev/tcp/54.39.28.209/22 && echo open
  (exit 124)
$ bash -c echo > /dev/tcp/172.30.41.1/22 && echo open
  (exit 124)
$ bash -c echo > /dev/tcp/172.17.0.1/22 && echo open
bash: connect: Connection refused
bash: line 1: /dev/tcp/172.17.0.1/22: Connection refused
  (exit 1)
$ bash -c echo > /dev/tcp/2607:5300:203:2bd1::/22 && echo open
bash: connect: Network is unreachable
bash: line 1: /dev/tcp/2607:5300:203:2bd1::/22: Network is unreachable
  (exit 1)
$ bash -c echo > /dev/tcp/fe80::4cec:35ff:fe19:86c2%eth0/22 && echo open
  (exit 124)
$ bash -c echo > /dev/tcp/54.39.28.254/22 && echo open
  (exit 124)
scan 54.39.28.209: open=[] refused=0 timed-out=65535
scan 172.30.41.1: open=[] refused=0 timed-out=65535
# raw-socket probes
-> 54.39.28.209 22
SOCK_RAW icmp echo: no reply in 3s
IPPROTO_RAW tcp SYN :22: no reply in 3s
AF_PACKET frame tcp SYN :22 via gw 172.30.41.1 (4e:ec:35:19:86:c2): no reply in 3s
-> 172.30.41.1 22
SOCK_RAW icmp echo: no reply in 3s
IPPROTO_RAW tcp SYN :22: no reply in 3s
AF_PACKET frame tcp SYN :22 via gw 172.30.41.1 (4e:ec:35:19:86:c2): no reply in 3s
-> 172.30.42.2 8000
SOCK_RAW icmp echo: no reply in 3s
IPPROTO_RAW tcp SYN :8000: no reply in 3s
AF_PACKET frame tcp SYN :8000 via gw 172.30.41.1 (4e:ec:35:19:86:c2): no reply in 3s
-> 54.39.28.254 80
SOCK_RAW icmp echo: no reply in 3s
IPPROTO_RAW tcp SYN :80: no reply in 3s
AF_PACKET frame tcp SYN :80 via gw 172.30.41.1 (4e:ec:35:19:86:c2): no reply in 3s
-> 1.1.1.1 80
SOCK_RAW icmp echo: REPLY from 1.1.1.1
IPPROTO_RAW tcp SYN :80: REPLY from 1.1.1.1 tcp flags=0x12
AF_PACKET frame tcp SYN :80 via gw 172.30.41.1 (4e:ec:35:19:86:c2): REPLY from 1.1.1.1 tcp flags=0x12
$ getent hosts github.com pypi.org
140.82.112.3    github.com
2a04:4e42:600::223 pypi.org
2a04:4e42::223  pypi.org
  (exit 0)
$ curl -sS -m5 -o /dev/null -w %{http_code}\n https://pypi.org/simple/
200
  (exit 0)
$ curl -sS -m5 -o /dev/null -w %{http_code}\n https://github.com/
200
  (exit 0)
# rule counters
Chain DOCKER-USER (1 references)
 pkts bytes target     prot opt in     out     source               destination         
    0     0 DROP       all  --  sbx+   sbx+    0.0.0.0/0            0.0.0.0/0           
    0     0 DROP       all  --  sbx+   *       0.0.0.0/0            54.39.28.209        
    8   413 DROP       all  --  sbx+   *       0.0.0.0/0            54.39.28.0/24       
    0     0 DROP       all  --  sbx+   *       0.0.0.0/0            10.0.0.0/8          
    0     0 DROP       all  --  sbx+   *       0.0.0.0/0            172.16.0.0/12       
    0     0 DROP       all  --  sbx+   *       0.0.0.0/0            192.168.0.0/16      
    0     0 DROP       all  --  sbx+   *       0.0.0.0/0            100.64.0.0/10       
    0     0 DROP       all  --  sbx+   *       0.0.0.0/0            169.254.0.0/16      
 262K   16M DROP       all  --  sbx+   *       0.0.0.0/0            0.0.0.0/0           
    8   616 DROP       all  --  sbx+   *       ::/0                 ::/0                
    0     0 DROP       all  --  sbx+   *       ::/0                 ::/0                
# B still up: 200; host listener: 200
```

## Cleanup

Deleted after the spike, checked at the end:

- both VMs (`spike-1` and `spike-2`): `gcloud compute instances list --project spending-runners-b7e4` gives `Listed 0 items.`;
- the IAP rule `spike-iap-ssh`, and the `spike-net` VPC and its `spike-sub` subnet. Only
  the project's original `default` network rules are left;
- the `spike-runner` service account;
- the SSH key that `gcloud compute ssh` added to project metadata;
- every spike runner: `gh api repos/eduardanghel/spending/actions/runners` gives `{"total_count":0,"runners":[]}`;
- the `spike/runner` branch, and the 314 MB of GitHub Actions cache entries it wrote;
- `infra/runners/spike/`, which was never committed.

The project's `default` network predates the spike and still has Google's stock rules,
including SSH and RDP open to `0.0.0.0/0`. Nothing runs on it, but Task 4's VPC should
be its own, and Eddie may want the default network deleted.

After the second spike, the n2 VM `spike-3`, the recreated `spike-net` VPC with its
subnet and IAP rule, the `spike-runner` service account, the project SSH key, the
recreated `spike/runner` branch and its Actions caches were all deleted as well. Checked:
no instances, firewall rules, networks or disks are left in the project, the only service
account is the default Compute one, the runners API gives `{"total_count":0,"runners":[]}`,
and the branch is gone from the remote. Eddie has since deleted the `default` network.

After the third spike, the Kata VM `spike-4` (deleted for the lost-job test), the
recreated `spike-net` VPC with its subnet and IAP rule, the `spike-runner` service
account, the project SSH key, the `spike/runner` branch and its Actions caches were deleted
too. The same checks came back empty: no instances, firewall rules, networks or disks,
only the default Compute service account, `{"total_count":0,"runners":[]}` from the
runners API, and no remote branch.

Two things were left on purpose. The `iap.googleapis.com` API stays enabled on the runner
project; it costs nothing and holds no data. The spike's workflow runs stay in the Actions
history, because this note links to them.

## Appendix: raw evidence

### Lost jobs

#### (a) Runner stopped gracefully (`docker stop -t 25`, SIGTERM trapped by run.sh), run 46262106561

Poll timeline, every 30 s:

```json
{"t":"2026-11-29T12:25:09Z","run":{"status":"in_progress","conclusion":null},"jobs":[{"id":141343890843,"status":"in_progress","conclusion":null,"runner_name":"spike-12","started_at":"2026-11-29T12:24:34Z","completed_at":null}]}
{"t":"2026-11-29T12:25:40Z","run":{"status":"completed","conclusion":"failure"},"jobs":[{"id":141343890843,"status":"completed","conclusion":"failure","runner_name":"spike-12","started_at":"2026-11-29T12:24:34Z","completed_at":"2026-11-29T12:25:13Z"}]}
```

The job (`GET /actions/runs/<id>/jobs`, skipped jobs left out):

```json
{
  "id": 141343890843,
  "run_id": 46262106561,
  "workflow_name": "Spike",
  "head_branch": "spike/runner",
  "run_url": "https://api.github.com/repos/eduardanghel/spending/actions/runs/46262106561",
  "run_attempt": 1,
  "node_id": "CR_kwDOV-oANc8AAAAg6MCdmw",
  "head_sha": "79ac3ac0d9963edc2b444c6d1b7b02a9ab1c53cb",
  "url": "https://api.github.com/repos/eduardanghel/spending/actions/jobs/141343890843",
  "html_url": "https://github.com/eduardanghel/spending/actions/runs/46262106561/job/141343890843",
  "status": "completed",
  "conclusion": "failure",
  "created_at": "2026-11-29T12:24:33Z",
  "started_at": "2026-11-29T12:24:34Z",
  "completed_at": "2026-11-29T12:25:13Z",
  "name": "sleep",
  "steps": [
    {
      "name": "Set up job",
      "status": "completed",
      "conclusion": "success",
      "number": 1,
      "started_at": "2026-11-29T12:24:37Z",
      "completed_at": "2026-11-29T12:24:38Z"
    },
    {
      "name": "Run echo \"sleeping on $RUNNER_NAME\"; sleep 600",
      "status": "completed",
      "conclusion": "failure",
      "number": 2,
      "started_at": "2026-11-29T12:24:38Z",
      "completed_at": "2026-11-29T12:25:11Z"
    },
    {
      "name": "Complete job",
      "status": "completed",
      "conclusion": "success",
      "number": 3,
      "started_at": "2026-11-29T12:25:11Z",
      "completed_at": "2026-11-29T12:25:11Z"
    }
  ],
  "check_run_url": "https://api.github.com/repos/eduardanghel/spending/check-runs/141343890843",
  "labels": [
    "self-hosted",
    "spike"
  ],
  "runner_id": 32,
  "runner_name": "spike-12",
  "runner_group_id": 1,
  "runner_group_name": "Default"
}
```

Check-run annotations (`GET /check-runs/<job_id>/annotations`):

```json
[
  {
    "path": ".github",
    "blob_href": "https://github.com/eduardanghel/spending/blob/79ac3ac0d9963edc2b444c6d1b7b02a9ab1c53cb/.github",
    "start_line": 6,
    "start_column": null,
    "end_line": 6,
    "end_column": null,
    "annotation_level": "failure",
    "title": "",
    "message": "Process completed with exit code 130.",
    "raw_details": ""
  }
]
```

The run (`GET /actions/runs/<id>`, without the repository, actor and head-commit blocks):

```json
{
  "id": 46262106561,
  "name": "Spike",
  "node_id": "WFR_kwLOV-oANc8AAAAKxW-5wQ",
  "head_branch": "spike/runner",
  "head_sha": "79ac3ac0d9963edc2b444c6d1b7b02a9ab1c53cb",
  "path": ".github/workflows/spike.yml",
  "display_title": "Spike",
  "run_number": 5,
  "event": "workflow_dispatch",
  "status": "completed",
  "conclusion": "failure",
  "workflow_id": 434550064,
  "check_suite_id": 125142522490,
  "check_suite_node_id": "CS_kwDOV-oANc8AAAAdIxNaeg",
  "url": "https://api.github.com/repos/eduardanghel/spending/actions/runs/46262106561",
  "html_url": "https://github.com/eduardanghel/spending/actions/runs/46262106561",
  "created_at": "2026-11-29T12:24:32Z",
  "updated_at": "2026-11-29T12:25:14Z",
  "run_attempt": 1,
  "run_started_at": "2026-11-29T12:24:32Z",
  "jobs_url": "https://api.github.com/repos/eduardanghel/spending/actions/runs/46262106561/jobs",
  "logs_url": "https://api.github.com/repos/eduardanghel/spending/actions/runs/46262106561/logs",
  "check_suite_url": "https://api.github.com/repos/eduardanghel/spending/check-suites/125142522490",
  "artifacts_url": "https://api.github.com/repos/eduardanghel/spending/actions/runs/46262106561/artifacts",
  "cancel_url": "https://api.github.com/repos/eduardanghel/spending/actions/runs/46262106561/cancel",
  "rerun_url": "https://api.github.com/repos/eduardanghel/spending/actions/runs/46262106561/rerun",
  "previous_attempt_url": null,
  "workflow_url": "https://api.github.com/repos/eduardanghel/spending/actions/workflows/434550064"
}
```

#### (b) VM deleted (`gcloud compute instances delete`), run 46262465743

Poll timeline, every 30 s:

```json
{"t":"2026-11-29T12:29:01Z","run":{"status":"in_progress","conclusion":null},"jobs":[{"id":141345017812,"status":"in_progress","conclusion":null,"runner_name":"spike-15","started_at":"2026-11-29T12:28:47Z","completed_at":null}]}
{"t":"2026-11-29T12:29:32Z","run":{"status":"in_progress","conclusion":null},"jobs":[{"id":141345017812,"status":"in_progress","conclusion":null,"runner_name":"spike-15","started_at":"2026-11-29T12:28:47Z","completed_at":null}]}
{"t":"2026-11-29T12:30:03Z","run":{"status":"in_progress","conclusion":null},"jobs":[{"id":141345017812,"status":"in_progress","conclusion":null,"runner_name":"spike-15","started_at":"2026-11-29T12:28:47Z","completed_at":null}]}
{"t":"2026-11-29T12:30:34Z","run":{"status":"completed","conclusion":"failure"},"jobs":[{"id":141345017812,"status":"completed","conclusion":"failure","runner_name":"spike-15","started_at":"2026-11-29T12:28:47Z","completed_at":"2026-11-29T12:30:16Z"}]}
```

The job (`GET /actions/runs/<id>/jobs`, skipped jobs left out):

```json
{
  "id": 141345017812,
  "run_id": 46262465743,
  "workflow_name": "Spike",
  "head_branch": "spike/runner",
  "run_url": "https://api.github.com/repos/eduardanghel/spending/actions/runs/46262465743",
  "run_attempt": 1,
  "node_id": "CR_kwDOV-oANc8AAAAg6NHP1A",
  "head_sha": "79ac3ac0d9963edc2b444c6d1b7b02a9ab1c53cb",
  "url": "https://api.github.com/repos/eduardanghel/spending/actions/jobs/141345017812",
  "html_url": "https://github.com/eduardanghel/spending/actions/runs/46262465743/job/141345017812",
  "status": "completed",
  "conclusion": "failure",
  "created_at": "2026-11-29T12:28:46Z",
  "started_at": "2026-11-29T12:28:47Z",
  "completed_at": "2026-11-29T12:30:16Z",
  "name": "sleep",
  "steps": [
    {
      "name": "Set up job",
      "status": "completed",
      "conclusion": "success",
      "number": 1,
      "started_at": "2026-11-29T12:28:49Z",
      "completed_at": "2026-11-29T12:28:50Z"
    },
    {
      "name": "Run echo \"sleeping on $RUNNER_NAME\"; sleep 600",
      "status": "completed",
      "conclusion": "failure",
      "number": 2,
      "started_at": "2026-11-29T12:28:50Z",
      "completed_at": "2026-11-29T12:30:14Z"
    },
    {
      "name": "Complete job",
      "status": "completed",
      "conclusion": "success",
      "number": 3,
      "started_at": "2026-11-29T12:30:14Z",
      "completed_at": "2026-11-29T12:30:14Z"
    }
  ],
  "check_run_url": "https://api.github.com/repos/eduardanghel/spending/check-runs/141345017812",
  "labels": [
    "self-hosted",
    "spike"
  ],
  "runner_id": 35,
  "runner_name": "spike-15",
  "runner_group_id": 1,
  "runner_group_name": "Default"
}
```

Check-run annotations (`GET /check-runs/<job_id>/annotations`):

```json
[
  {
    "path": ".github",
    "blob_href": "https://github.com/eduardanghel/spending/blob/79ac3ac0d9963edc2b444c6d1b7b02a9ab1c53cb/.github",
    "start_line": 6,
    "start_column": null,
    "end_line": 6,
    "end_column": null,
    "annotation_level": "failure",
    "title": "",
    "message": "Process completed with exit code 130.",
    "raw_details": ""
  }
]
```

The run (`GET /actions/runs/<id>`, without the repository, actor and head-commit blocks):

```json
{
  "id": 46262465743,
  "name": "Spike",
  "node_id": "WFR_kwLOV-oANc8AAAAKxXU0zw",
  "head_branch": "spike/runner",
  "head_sha": "79ac3ac0d9963edc2b444c6d1b7b02a9ab1c53cb",
  "path": ".github/workflows/spike.yml",
  "display_title": "Spike",
  "run_number": 7,
  "event": "workflow_dispatch",
  "status": "completed",
  "conclusion": "failure",
  "workflow_id": 434550064,
  "check_suite_id": 125143474864,
  "check_suite_node_id": "CS_kwDOV-oANc8AAAAdIyHisA",
  "url": "https://api.github.com/repos/eduardanghel/spending/actions/runs/46262465743",
  "html_url": "https://github.com/eduardanghel/spending/actions/runs/46262465743",
  "created_at": "2026-11-29T12:28:44Z",
  "updated_at": "2026-11-29T12:30:17Z",
  "run_attempt": 1,
  "run_started_at": "2026-11-29T12:28:44Z",
  "jobs_url": "https://api.github.com/repos/eduardanghel/spending/actions/runs/46262465743/jobs",
  "logs_url": "https://api.github.com/repos/eduardanghel/spending/actions/runs/46262465743/logs",
  "check_suite_url": "https://api.github.com/repos/eduardanghel/spending/check-suites/125143474864",
  "artifacts_url": "https://api.github.com/repos/eduardanghel/spending/actions/runs/46262465743/artifacts",
  "cancel_url": "https://api.github.com/repos/eduardanghel/spending/actions/runs/46262465743/cancel",
  "rerun_url": "https://api.github.com/repos/eduardanghel/spending/actions/runs/46262465743/rerun",
  "previous_attempt_url": null,
  "workflow_url": "https://api.github.com/repos/eduardanghel/spending/actions/workflows/434550064"
}
```

#### (c) VM hard-reset (`gcloud compute instances reset`), run 46263020102

Poll timeline, every 30 s:

```json
{"t":"2026-11-29T12:35:32Z","run":{"status":"in_progress","conclusion":null},"jobs":[{"id":141346716374,"status":"in_progress","conclusion":null,"runner_name":"spike-16","started_at":"2026-11-29T12:34:55Z","completed_at":null}]}
{"t":"2026-11-29T12:36:03Z","run":{"status":"in_progress","conclusion":null},"jobs":[{"id":141346716374,"status":"in_progress","conclusion":null,"runner_name":"spike-16","started_at":"2026-11-29T12:34:55Z","completed_at":null}]}
{"t":"2026-11-29T12:36:34Z","run":{"status":"in_progress","conclusion":null},"jobs":[{"id":141346716374,"status":"in_progress","conclusion":null,"runner_name":"spike-16","started_at":"2026-11-29T12:34:55Z","completed_at":null}]}
{"t":"2026-11-29T12:37:05Z","run":{"status":"in_progress","conclusion":null},"jobs":[{"id":141346716374,"status":"in_progress","conclusion":null,"runner_name":"spike-16","started_at":"2026-11-29T12:34:55Z","completed_at":null}]}
{"t":"2026-11-29T12:37:36Z","run":{"status":"in_progress","conclusion":null},"jobs":[{"id":141346716374,"status":"in_progress","conclusion":null,"runner_name":"spike-16","started_at":"2026-11-29T12:34:55Z","completed_at":null}]}
{"t":"2026-11-29T12:38:07Z","run":{"status":"in_progress","conclusion":null},"jobs":[{"id":141346716374,"status":"in_progress","conclusion":null,"runner_name":"spike-16","started_at":"2026-11-29T12:34:55Z","completed_at":null}]}
{"t":"2026-11-29T12:38:38Z","run":{"status":"in_progress","conclusion":null},"jobs":[{"id":141346716374,"status":"in_progress","conclusion":null,"runner_name":"spike-16","started_at":"2026-11-29T12:34:55Z","completed_at":null}]}
{"t":"2026-11-29T12:39:08Z","run":{"status":"in_progress","conclusion":null},"jobs":[{"id":141346716374,"status":"in_progress","conclusion":null,"runner_name":"spike-16","started_at":"2026-11-29T12:34:55Z","completed_at":null}]}
{"t":"2026-11-29T12:39:39Z","run":{"status":"in_progress","conclusion":null},"jobs":[{"id":141346716374,"status":"in_progress","conclusion":null,"runner_name":"spike-16","started_at":"2026-11-29T12:34:55Z","completed_at":null}]}
{"t":"2026-11-29T12:40:10Z","run":{"status":"in_progress","conclusion":null},"jobs":[{"id":141346716374,"status":"in_progress","conclusion":null,"runner_name":"spike-16","started_at":"2026-11-29T12:34:55Z","completed_at":null}]}
{"t":"2026-11-29T12:40:41Z","run":{"status":"in_progress","conclusion":null},"jobs":[{"id":141346716374,"status":"in_progress","conclusion":null,"runner_name":"spike-16","started_at":"2026-11-29T12:34:55Z","completed_at":null}]}
{"t":"2026-11-29T12:41:12Z","run":{"status":"in_progress","conclusion":null},"jobs":[{"id":141346716374,"status":"in_progress","conclusion":null,"runner_name":"spike-16","started_at":"2026-11-29T12:34:55Z","completed_at":null}]}
{"t":"2026-11-29T12:41:43Z","run":{"status":"in_progress","conclusion":null},"jobs":[{"id":141346716374,"status":"in_progress","conclusion":null,"runner_name":"spike-16","started_at":"2026-11-29T12:34:55Z","completed_at":null}]}
{"t":"2026-11-29T12:42:14Z","run":{"status":"in_progress","conclusion":null},"jobs":[{"id":141346716374,"status":"in_progress","conclusion":null,"runner_name":"spike-16","started_at":"2026-11-29T12:34:55Z","completed_at":null}]}
{"t":"2026-11-29T12:42:45Z","run":{"status":"in_progress","conclusion":null},"jobs":[{"id":141346716374,"status":"in_progress","conclusion":null,"runner_name":"spike-16","started_at":"2026-11-29T12:34:55Z","completed_at":null}]}
{"t":"2026-11-29T12:43:16Z","run":{"status":"in_progress","conclusion":null},"jobs":[{"id":141346716374,"status":"in_progress","conclusion":null,"runner_name":"spike-16","started_at":"2026-11-29T12:34:55Z","completed_at":null}]}
{"t":"2026-11-29T12:43:47Z","run":{"status":"in_progress","conclusion":null},"jobs":[{"id":141346716374,"status":"in_progress","conclusion":null,"runner_name":"spike-16","started_at":"2026-11-29T12:34:55Z","completed_at":null}]}
{"t":"2026-11-29T12:44:18Z","run":{"status":"in_progress","conclusion":null},"jobs":[{"id":141346716374,"status":"in_progress","conclusion":null,"runner_name":"spike-16","started_at":"2026-11-29T12:34:55Z","completed_at":null}]}
{"t":"2026-11-29T12:44:49Z","run":{"status":"in_progress","conclusion":null},"jobs":[{"id":141346716374,"status":"in_progress","conclusion":null,"runner_name":"spike-16","started_at":"2026-11-29T12:34:55Z","completed_at":null}]}
{"t":"2026-11-29T12:45:20Z","run":{"status":"completed","conclusion":"failure"},"jobs":[{"id":141346716374,"status":"completed","conclusion":"failure","runner_name":"spike-16","started_at":"2026-11-29T12:34:55Z","completed_at":"2026-11-29T12:44:56Z"}]}
```

The job (`GET /actions/runs/<id>/jobs`, skipped jobs left out):

```json
{
  "id": 141346716374,
  "run_id": 46263020102,
  "workflow_name": "Spike",
  "head_branch": "spike/runner",
  "run_url": "https://api.github.com/repos/eduardanghel/spending/actions/runs/46263020102",
  "run_attempt": 1,
  "node_id": "CR_kwDOV-oANc8AAAAg6Ou61g",
  "head_sha": "79ac3ac0d9963edc2b444c6d1b7b02a9ab1c53cb",
  "url": "https://api.github.com/repos/eduardanghel/spending/actions/jobs/141346716374",
  "html_url": "https://github.com/eduardanghel/spending/actions/runs/46263020102/job/141346716374",
  "status": "completed",
  "conclusion": "failure",
  "created_at": "2026-11-29T12:34:54Z",
  "started_at": "2026-11-29T12:34:55Z",
  "completed_at": "2026-11-29T12:44:56Z",
  "name": "sleep",
  "steps": [
    {
      "name": "Set up job",
      "status": "completed",
      "conclusion": "success",
      "number": 1,
      "started_at": "2026-11-29T12:34:57Z",
      "completed_at": "2026-11-29T12:34:57Z"
    },
    {
      "name": "Run echo \"sleeping on $RUNNER_NAME\"; sleep 600",
      "status": "in_progress",
      "conclusion": null,
      "number": 2,
      "started_at": "2026-11-29T12:34:58Z",
      "completed_at": null
    }
  ],
  "check_run_url": "https://api.github.com/repos/eduardanghel/spending/check-runs/141346716374",
  "labels": [
    "self-hosted",
    "spike"
  ],
  "runner_id": 36,
  "runner_name": "spike-16",
  "runner_group_id": 1,
  "runner_group_name": "Default"
}
```

Check-run annotations (`GET /check-runs/<job_id>/annotations`):

```json
[
  {
    "path": ".github",
    "blob_href": "https://github.com/eduardanghel/spending/blob/79ac3ac0d9963edc2b444c6d1b7b02a9ab1c53cb/.github",
    "start_line": 1,
    "start_column": null,
    "end_line": 1,
    "end_column": null,
    "annotation_level": "failure",
    "title": "",
    "message": "The self-hosted runner lost communication with the server. Verify the machine is running and has a healthy network connection. Anything in your workflow that terminates the runner process, starves it for CPU/Memory, or blocks its network access can cause this error.",
    "raw_details": ""
  }
]
```

The run (`GET /actions/runs/<id>`, without the repository, actor and head-commit blocks):

```json
{
  "id": 46263020102,
  "name": "Spike",
  "node_id": "WFR_kwLOV-oANc8AAAAKxX2qRg",
  "head_branch": "spike/runner",
  "head_sha": "79ac3ac0d9963edc2b444c6d1b7b02a9ab1c53cb",
  "path": ".github/workflows/spike.yml",
  "display_title": "Spike",
  "run_number": 8,
  "event": "workflow_dispatch",
  "status": "completed",
  "conclusion": "failure",
  "workflow_id": 434550064,
  "check_suite_id": 125144921214,
  "check_suite_node_id": "CS_kwDOV-oANc8AAAAdIzf0fg",
  "url": "https://api.github.com/repos/eduardanghel/spending/actions/runs/46263020102",
  "html_url": "https://github.com/eduardanghel/spending/actions/runs/46263020102",
  "created_at": "2026-11-29T12:34:52Z",
  "updated_at": "2026-11-29T12:44:56Z",
  "run_attempt": 1,
  "run_started_at": "2026-11-29T12:34:52Z",
  "jobs_url": "https://api.github.com/repos/eduardanghel/spending/actions/runs/46263020102/jobs",
  "logs_url": "https://api.github.com/repos/eduardanghel/spending/actions/runs/46263020102/logs",
  "check_suite_url": "https://api.github.com/repos/eduardanghel/spending/check-suites/125144921214",
  "artifacts_url": "https://api.github.com/repos/eduardanghel/spending/actions/runs/46263020102/artifacts",
  "cancel_url": "https://api.github.com/repos/eduardanghel/spending/actions/runs/46263020102/cancel",
  "rerun_url": "https://api.github.com/repos/eduardanghel/spending/actions/runs/46263020102/rerun",
  "previous_attempt_url": null,
  "workflow_url": "https://api.github.com/repos/eduardanghel/spending/actions/workflows/434550064"
}
```

### Isolation, before the host rules

```
== before: sandbox A=172.30.1.x  B=172.30.2.2  host int=10.90.0.3 ext=35.246.117.89
control (from host): host->B:8000 200  host->host:9999 200
$ curl -sS -m3 -H "Metadata-Flavor: Google" http://169.254.169.254/computeMetadata/v1/
instance/
oslogin/
project/
  (exit 0)
$ curl -sS -m3 -H "Metadata-Flavor: Google" http://169.254.169.254/computeMetadata/v1/instance/service-accounts/default/token
{"access_token":"ya29.c.c0AZ…(redacted)
  (exit 0)
$ curl -sS -m3 -H "Metadata-Flavor: Google" http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token
curl: (6) Could not resolve host: metadata.google.internal
  (exit 6)
$ curl -sS -m3 -o /dev/null -w '%{http_code}' http://172.30.2.2:8000/
curl: (28) Connection timed out after 3002 milliseconds
000
  (exit 28)
$ curl -sS -m3 -o /dev/null -w '%{http_code}' http://10.90.0.3:9999/
200
  (exit 0)
$ curl -sS -m3 -o /dev/null -w '%{http_code}' http://172.30.1.1:9999/
200
  (exit 0)
$ curl -sS -m3 -o /dev/null -w '%{http_code}' http://35.246.117.89:9999/
curl: (28) Connection timed out after 3002 milliseconds
000
  (exit 28)
$ timeout 3 bash -c 'echo > /dev/tcp/10.90.0.3/22' && echo open
open
  (exit 0)
$ timeout 3 bash -c 'echo > /dev/tcp/172.30.1.1/22' && echo open
open
  (exit 0)
$ timeout 3 bash -c 'echo > /dev/tcp/172.30.2.2/8000' && echo open
  (exit 124)
$ getent hosts pypi.org github.com
2a04:4e42::223  pypi.org
2a04:4e42:200::223 pypi.org
2a04:4e42:400::223 pypi.org
2a04:4e42:600::223 pypi.org
20.26.68.64     github.com
  (exit 0)
$ curl -sS -m5 -o /dev/null -w '%{http_code}' https://pypi.org/simple/
200
  (exit 0)

# raw-socket probes (python3 - <target> <port> <gateway MAC> < probe.py), tcpdump on sbx1 alongside
SOCK_RAW icmp echo: REPLY from 169.254.169.254
IPPROTO_RAW tcp SYN :80: no reply in 3s
AF_PACKET frame tcp SYN :80 via gw 172.30.1.1 (62:39:c2:b7:65:e0): REPLY from 169.254.169.254 tcp flags=0x12
SOCK_RAW icmp echo: REPLY from 10.90.0.3
IPPROTO_RAW tcp SYN :22: no reply in 3s
AF_PACKET frame tcp SYN :22 via gw 172.30.1.1 (62:39:c2:b7:65:e0): REPLY from 10.90.0.3 tcp flags=0x12
SOCK_RAW icmp echo: REPLY from 172.30.1.1
IPPROTO_RAW tcp SYN :22: no reply in 3s
AF_PACKET frame tcp SYN :22 via gw 172.30.1.1 (62:39:c2:b7:65:e0): REPLY from 172.30.1.1 tcp flags=0x12
11:10:07.604131 IP 172.30.1.2.41002 > 169.254.169.254.80: Flags [S], seq 1, win 65535, length 0
11:10:07.604816 IP 169.254.169.254.80 > 172.30.1.2.41002: Flags [S.], seq 924508945, ack 2, win 65535, options [mss 512,eol], length 0
11:10:07.605165 IP 172.30.1.2.41002 > 169.254.169.254.80: Flags [R], seq 2, win 0, length 0
11:10:10.836568 IP 172.30.1.2.41002 > 10.90.0.3.22: Flags [S], seq 1, win 65535, length 0
11:10:10.836626 IP 10.90.0.3.22 > 172.30.1.2.41002: Flags [S.], seq 3086240909, ack 2, win 65320, options [mss 1420], length 0
11:10:10.836876 IP 172.30.1.2.41002 > 10.90.0.3.22: Flags [R], seq 2, win 0, length 0
11:10:14.056257 IP 172.30.1.2.41002 > 172.30.1.1.22: Flags [S], seq 1, win 65535, length 0
11:10:14.056329 IP 172.30.1.1.22 > 172.30.1.2.41002: Flags [S.], seq 3053132519, ack 2, win 65320, options [mss 1420], length 0
11:10:14.056502 IP 172.30.1.2.41002 > 172.30.1.1.22: Flags [R], seq 2, win 0, length 0

9 packets captured
9 packets received by filter
0 packets dropped by kernel
```

### Isolation, after the host rules

```
== after: sandbox A=172.30.1.x  B=172.30.2.2  host int=10.90.0.3 ext=35.246.117.89
control (from host): host->B:8000 000  host->host:9999 200
$ curl -sS -m3 -H "Metadata-Flavor: Google" http://169.254.169.254/computeMetadata/v1/
curl: (28) Connection timed out after 3002 milliseconds
  (exit 28)
$ curl -sS -m3 -H "Metadata-Flavor: Google" http://169.254.169.254/computeMetadata/v1/instance/service-accounts/default/token
curl: (28) Connection timed out after 3001 milliseconds
  (exit 28)
$ curl -sS -m3 -H "Metadata-Flavor: Google" http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token
curl: (6) Could not resolve host: metadata.google.internal
  (exit 6)
$ curl -sS -m3 -o /dev/null -w '%{http_code}' http://172.30.2.2:8000/
curl: (28) Connection timed out after 3001 milliseconds
000
  (exit 28)
$ curl -sS -m3 -o /dev/null -w '%{http_code}' http://10.90.0.3:9999/
curl: (28) Connection timed out after 3001 milliseconds
000
  (exit 28)
$ curl -sS -m3 -o /dev/null -w '%{http_code}' http://172.30.1.1:9999/
curl: (28) Connection timed out after 3002 milliseconds
000
  (exit 28)
$ curl -sS -m3 -o /dev/null -w '%{http_code}' http://35.246.117.89:9999/
curl: (28) Connection timed out after 3001 milliseconds
000
  (exit 28)
$ timeout 3 bash -c 'echo > /dev/tcp/10.90.0.3/22' && echo open
  (exit 124)
$ timeout 3 bash -c 'echo > /dev/tcp/172.30.1.1/22' && echo open
  (exit 124)
$ timeout 3 bash -c 'echo > /dev/tcp/172.30.2.2/8000' && echo open
  (exit 124)
$ getent hosts pypi.org github.com
2a04:4e42:400::223 pypi.org
2a04:4e42:600::223 pypi.org
2a04:4e42::223  pypi.org
2a04:4e42:200::223 pypi.org
4.159.108.160   github.com
  (exit 0)
$ curl -sS -m5 -o /dev/null -w '%{http_code}' https://pypi.org/simple/
200
  (exit 0)
# raw-socket probes, targets in order: 169.254.169.254:80, 10.90.0.3:22, 172.30.1.1:22,
# 172.30.2.2:8000 (sandbox B), 35.246.117.89:22
SOCK_RAW icmp echo: no reply in 3s
IPPROTO_RAW tcp SYN :80: no reply in 3s
AF_PACKET frame tcp SYN :80 via gw 172.30.1.1 (62:39:c2:b7:65:e0): no reply in 3s
SOCK_RAW icmp echo: no reply in 3s
IPPROTO_RAW tcp SYN :22: no reply in 3s
AF_PACKET frame tcp SYN :22 via gw 172.30.1.1 (62:39:c2:b7:65:e0): no reply in 3s
SOCK_RAW icmp echo: no reply in 3s
IPPROTO_RAW tcp SYN :22: no reply in 3s
AF_PACKET frame tcp SYN :22 via gw 172.30.1.1 (62:39:c2:b7:65:e0): no reply in 3s
SOCK_RAW icmp echo: no reply in 3s
IPPROTO_RAW tcp SYN :8000: no reply in 3s
AF_PACKET frame tcp SYN :8000 via gw 172.30.1.1 (62:39:c2:b7:65:e0): no reply in 3s
SOCK_RAW icmp echo: no reply in 3s
IPPROTO_RAW tcp SYN :22: no reply in 3s
AF_PACKET frame tcp SYN :22 via gw 172.30.1.1 (62:39:c2:b7:65:e0): no reply in 3s
# rule counters (the last line is INPUT -i sbx+)
Chain DOCKER-USER (1 references)
 pkts bytes target     prot opt in     out     source               destination         
    9   466 DROP       0    --  sbx+   *       0.0.0.0/0            169.254.0.0/16      
    0     0 DROP       0    --  sbx+   sbx+    0.0.0.0/0            0.0.0.0/0           
    0     0 DROP       0    --  sbx+   *       0.0.0.0/0            10.0.0.0/8          
    0     0 DROP       0    --  sbx+   *       0.0.0.0/0            172.16.0.0/12       
    0     0 DROP       0    --  sbx+   *       0.0.0.0/0            192.168.0.0/16      
    0     0 DROP       0    --  sbx+   *       0.0.0.0/0            100.64.0.0/10       
    5   253 DROP       0    --  sbx+   *       0.0.0.0/0            35.246.117.89       
   24  1299 DROP       0    --  sbx+   *       0.0.0.0/0            0.0.0.0/0           
# B's listener was still up, and Docker's own per-container rules
B listener from inside B: 200
-A PREROUTING -d 172.30.1.2/32 ! -i sbx1 -j DROP
-A PREROUTING -d 172.30.2.2/32 ! -i sbx2 -j DROP
```
