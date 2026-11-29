#!/usr/bin/env python3
"""Keep a pool of single-use GitHub runner sandboxes alive on this host.

Each sandbox is a fresh container, under gVisor or Kata, that registers one just-in-time
runner, takes one job and exits. The supervisor mints those runner configs with the GitHub
App key in /etc/spending-runner/app.pem. That key is effectively admin on the repo, so only
this root process reads it, and nothing it mints or exchanges for it is ever logged.

Before it adopts or starts any sandbox it checks that the host firewall is in place and
that the isolation runtime really is the configured one, and it stops everything if either
check ever fails. A crash loop is held back by a cap on mints per minute and by backing
off whenever a sandbox dies within a minute of starting.

Standard library only, plus `openssl` for the RS256 signature, so the host needs no venv.

    supervisor.py run                   run the pool until SIGTERM, then drain
    supervisor.py daemon-json RUNTIME…  print the dockerd "runtimes" block for those runtimes
    supervisor.py daemon-config PATH RUNTIME…
                                        print PATH's daemon.json merged with ours
"""

from __future__ import annotations

import base64
import collections
import contextlib
import itertools
import json
import logging
import os
import re
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Container, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

LOG = logging.getLogger("spending-runner")

REPO = "eduardanghel/spending"
API = "https://api.github.com"
BASE_LABELS = ("self-hosted", "linux", "x64", "spending")
# Each runner carries exactly one pool label, and every job asks for one, so long agent
# jobs can't starve short control jobs and heavy CI can't take every CPU.
POOL_LABELS = ("control", "general", "ci")
# Default slots, memory and guest vCPUs per pool: 8 sandboxes and 21 GB. Kata commits a
# guest's memory once it's touched, so this leaves the host and the VMMs about 8 GB of
# the box's 31 (docs/research/2026-11-29-runner-spike.md, fourth spike).
POOL_DEFAULTS: dict[str, tuple[int, str, int]] = {
    "control": (3, "2g", 1),
    "general": (3, "3g", 3),
    "ci": (2, "3g", 3),
}
RUNNER_GROUP_ID = 1
NAME_PREFIX = "spending-"

TOKEN_MARGIN = 300.0  # refresh an installation token 5 minutes before it expires
BASE_BACKOFF = 5.0
MAX_BACKOFF = 300.0
QUICK_EXIT = 60.0  # a sandbox gone sooner than this counts as a failure
MINTS_PER_MINUTE = 6
CLEAN_EVERY = 600.0
PIDS_LIMIT = 4096
# Each container's rootfs is capped on the host. This needs overlay2 on an xfs data root
# mounted with pquota, which install.sh sets up.
ROOTFS_SIZE = "12G"
# Every subprocess gets a deadline, so a hung docker or iptables can't hang the pool.
COMMAND_TIMEOUT = 60
STOP_TIMEOUT = 25 + 60  # docker stop's own grace period, plus room for docker itself
STOP_GRACE = 25  # seconds docker gives a runner to report its job before SIGKILL

MTU = 1500  # OVH's
CACHE_MIRROR = "http://10.255.255.1:5000"  # the pull-through cache, see registry-cache.sh
SLOT_LABEL = "spending-runner.slot"
DISK_DIR = Path("/var/lib/spending-runner/disks")
DAEMON_JSON = Path("/etc/docker/daemon.json")
DISK_BYTES = 10 * 1024**3  # Kata's per-sandbox /var/lib/docker, sparse
FIREWALL = "/opt/spending-runner/firewall.sh"


@dataclass(frozen=True)
class Runtime:
    """Everything one isolation runtime needs, in one place.

    `daemon` goes into /etc/docker/daemon.json under `runtimes`, `run_args` onto every
    `docker run`, and `check` is a command that must succeed before any sandbox starts.
    Memory and CPUs come from the sandbox's pool, as `--memory` and `--cpus`.

    `disk` says where the sandbox's /var/lib/docker lives. Kata can't put overlayfs on its
    virtio-fs rootfs, so it gets a fresh 10 GB loop-backed disk that's deleted afterwards
    and costs no guest memory. gVisor only takes tmpfs as an overlay upper layer, so there
    it's a tmpfs inside the sandbox, which counts against the cap: half the cap goes to it.
    """

    docker_runtime: str
    daemon: dict[str, Any]
    run_args: tuple[str, ...]
    check: tuple[str, ...]
    disk: bool = False
    # vCPUs the runtime gives a guest on top of --cpus. Kata's default_vcpus = 1 is added.
    extra_vcpus: int = 0

    def cpus_args(self, vcpus: int) -> list[str]:
        quota = vcpus - self.extra_vcpus
        return ["--cpus", str(quota)] if quota > 0 else []


RUNTIMES: dict[str, Runtime] = {
    # docs/research/2026-11-29-runner-spike.md, section 1 and the second spike.
    "runsc": Runtime(
        docker_runtime="runsc",
        daemon={
            "path": "/usr/bin/runsc",
            "runtimeArgs": [
                "--platform=systrap",
                "--net-raw",
                "--allow-packet-socket-write",
                # The rootfs overlay lives in sandbox memory rather than a host file, so
                # the memory cap bounds what a job can write and the host disk can't fill.
                "--overlay2=root:memory",
                # The sandbox sees as many CPUs as its --cpus quota, so tools size to it.
                "--cpu-num-from-quota",
            ],
        },
        run_args=("--cap-add=all", "--security-opt", "seccomp=unconfined"),
        check=("/usr/bin/runsc", "--version"),
    ),
    # The third and fourth spikes: Cloud Hypervisor, sized guests, no --privileged.
    "kata": Runtime(
        docker_runtime="kata-clh",
        daemon={
            "runtimeType": "/opt/kata/runtime-rs/bin/containerd-shim-kata-v2",
            "options": {
                "ConfigPath": "/opt/kata/share/defaults/kata-containers/runtime-rs/"
                "configuration-clh-runtime-rs.toml"
            },
        },
        run_args=(
            "--cap-add=all",
            "--security-opt",
            "seccomp=unconfined",
            "--security-opt",
            "apparmor=unconfined",
            "--security-opt",
            "systempaths=unconfined",
        ),
        check=("test", "-x", "/opt/kata/runtime-rs/bin/containerd-shim-kata-v2"),
        disk=True,
        extra_vcpus=1,
    ),
}


def daemon_runtimes(names: Sequence[str]) -> dict[str, Any]:
    return {"runtimes": {RUNTIMES[n].docker_runtime: RUNTIMES[n].daemon for n in names}}


def merge_daemon_config(current: Mapping[str, Any], names: Sequence[str]) -> dict[str, Any]:
    """/etc/docker/daemon.json with our runtimes and limits, and the rest left alone.

    Runtimes are ours only, so a leftover (the spikes' kata-fc, say) can't be picked by
    mistake. Logs are capped. The overlay2 graph driver, not the containerd image store,
    is what makes --storage-opt size work.
    """
    features = {**current.get("features", {}), "containerd-snapshotter": False}
    return {
        **current,
        **daemon_runtimes(names),
        "log-driver": "json-file",
        "log-opts": {"max-size": "10m", "max-file": "3"},
        "storage-driver": "overlay2",
        "features": features,
    }


def mebibytes(size: str) -> int:
    """Docker's memory sizes ("4g", "4096m"), in MiB."""
    match = re.fullmatch(r"(\d+)([mg])", size.strip().lower())
    if not match:
        raise ValueError(f"memory size must look like 4g or 4096m, not {size!r}")
    return int(match[1]) * (1024 if match[2] == "g" else 1)


def describe(exc: BaseException) -> str:
    """A one-line reason for the journal. Our own errors never carry secrets."""
    return f"{type(exc).__name__}: {exc}"


class Fatal(Exception):
    """Running any sandbox would be unsafe: the firewall or the runtime isn't right."""


# The pool


@dataclass(frozen=True)
class Slot:
    """One place for a sandbox, in one pool. Slot n always uses bridge sbx<n>.

    A finished sandbox is replaced in the same slot, so no pool changes size.
    """

    n: int
    pool: str
    memory: str = "4g"
    cpus: int = 2

    @property
    def labels(self) -> list[str]:
        return [*BASE_LABELS, self.pool]


def default_slots(
    sizes: Mapping[str, tuple[int, str, int]] = POOL_DEFAULTS,
) -> list[Slot]:
    found: list[Slot] = []
    for pool in POOL_LABELS:
        count, memory, cpus = sizes[pool]
        found += [Slot(len(found) + 1 + i, pool, memory, cpus) for i in range(count)]
    return found


@dataclass(frozen=True)
class Minted:
    """A registered runner and its single-use config. The config never shows in a repr."""

    name: str
    runner_id: int
    config: str = field(repr=False)


@dataclass
class Running:
    cid: str
    name: str  # empty for a sandbox adopted from an earlier supervisor
    started: float
    proven: bool = False  # stayed up past QUICK_EXIT


class Pool:
    def __init__(
        self,
        slots: Sequence[Slot],
        mint: Callable[[Slot], Minted],
        start: Callable[[Slot, str], str],
        alive: Callable[[str], bool],
        *,
        stop: Callable[[Sequence[str]], None] = lambda cids: None,
        unregister: Callable[[Minted], None] = lambda minted: None,
        guard: Callable[[], None] = lambda: None,
        clean: Callable[[set[str]], object] = lambda live: None,
        now: Callable[[], float] = time.monotonic,
        mints_per_minute: int = MINTS_PER_MINUTE,
        clean_every: float = CLEAN_EVERY,
        exit_code: Callable[[str], int | None] = lambda cid: None,
    ) -> None:
        self.slots = list(slots)
        self.running: dict[int, Running] = {}
        self.draining = False
        self._mint, self._start, self._alive, self._stop = mint, start, alive, stop
        self._unregister, self._guard, self._clean, self._now = unregister, guard, clean, now
        self._rate, self._clean_every, self._exit_code = mints_per_minute, clean_every, exit_code
        self._mints: collections.deque[float] = collections.deque()
        # Backoff is kept per pool, so one pool failing doesn't hold the others back.
        self._failures: dict[str, int] = collections.defaultdict(int)
        self._retry_at: dict[str, float] = collections.defaultdict(float)
        self._next_clean: float | None = None

    def adopt(self, n: int, cid: str) -> None:
        """Take over a sandbox left running by an earlier supervisor."""
        self.running[n] = Running(cid, "", self._now(), proven=True)

    def live_names(self) -> set[str]:
        return {r.name for r in self.running.values() if r.name}

    def _fail(self, pool: str, reason: str) -> None:
        self._failures[pool] += 1
        delay = min(BASE_BACKOFF * 2 ** (self._failures[pool] - 1), MAX_BACKOFF)
        self._retry_at[pool] = self._now() + delay
        LOG.warning("%s; retrying the %s pool in %.0fs", reason, pool, delay)

    def _abort(self) -> None:
        self.draining = True
        cids = [r.cid for r in self.running.values()]
        if cids:
            LOG.error("stopping all %d sandboxes", len(cids))
            self._stop(cids)

    def _drop(self, minted: Minted) -> None:
        try:
            self._unregister(minted)
        except Exception as exc:
            LOG.warning("could not delete runner %s (%s)", minted.name, describe(exc))

    def tick(self) -> None:
        now = self._now()
        pool_of = {slot.n: slot.pool for slot in self.slots}
        for n, r in list(self.running.items()):
            lived = now - r.started
            pool = pool_of.get(n, "")
            if self._alive(r.cid):
                if not r.proven and lived >= QUICK_EXIT:
                    r.proven = True
                    self._failures[pool] = 0
                continue
            del self.running[n]
            # A short job ends quickly too: the runner then exits 0, which isn't a crash.
            if r.proven or lived >= QUICK_EXIT or self._exit_code(r.cid) == 0:
                self._failures[pool] = 0
                LOG.info("sandbox %d finished", n)
            else:
                self._fail(pool, f"sandbox {n} exited after {lived:.0f}s")
        if self.draining:
            return
        try:
            self._guard()
        except Fatal:
            self._abort()
            raise
        if self._next_clean is None:
            self._next_clean = now + self._clean_every
        elif now >= self._next_clean:
            self._next_clean = now + self._clean_every
            try:
                self._clean(self.live_names())
            except Exception as exc:
                LOG.warning("could not clean offline runners (%s)", describe(exc))
        for slot in self.slots:
            if slot.n in self.running or now < self._retry_at[slot.pool]:
                continue
            while self._mints and self._mints[0] <= now - 60:
                self._mints.popleft()
            if len(self._mints) >= self._rate:
                return
            self._mints.append(now)
            try:
                minted = self._mint(slot)
            except Exception as exc:
                self._fail(
                    slot.pool, f"could not mint a runner for sandbox {slot.n} ({describe(exc)})"
                )
                continue
            try:
                cid = self._start(slot, minted.config)
            except Fatal:
                self._drop(minted)
                self._abort()
                raise
            except Exception as exc:
                self._drop(minted)
                self._fail(slot.pool, f"could not start sandbox {slot.n} ({describe(exc)})")
                continue
            self.running[slot.n] = Running(cid, minted.name, now)
            LOG.info("sandbox %d started in the %s pool as %s", slot.n, slot.pool, minted.name)

    def drain(self) -> None:
        """Start nothing new, and stop the running sandboxes so GitHub sees them go."""
        self.draining = True
        cids = [r.cid for r in self.running.values()]
        if cids:
            LOG.info("draining %d sandboxes", len(cids))
            self._stop(cids)


# GitHub

Http = Callable[[str, str, dict[str, str], bytes | None], tuple[int, bytes]]


def urllib_http(
    method: str, url: str, headers: dict[str, str], body: bytes | None
) -> tuple[int, bytes]:
    if not url.startswith(API + "/"):
        raise ValueError("only the GitHub API is called")
    request = urllib.request.Request(url, data=body, headers=headers, method=method)  # noqa: S310
    try:
        with urllib.request.urlopen(request, timeout=30) as response:  # noqa: S310
            return int(response.status), bytes(response.read())
    except urllib.error.HTTPError as err:
        return err.code, err.read()


class GitHubError(Exception):
    """A non-success reply. It carries only the status and GitHub's own short message."""

    def __init__(self, what: str, status: int, body: bytes) -> None:
        try:
            message = str(json.loads(body).get("message", ""))[:200]
        except (ValueError, AttributeError):
            message = ""
        super().__init__(f"{what} returned {status}" + (f": {message}" if message else ""))
        self.status = status


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def openssl_signer(key_path: str) -> Callable[[bytes], bytes]:
    def sign(data: bytes) -> bytes:
        return subprocess.run(
            ["openssl", "dgst", "-sha256", "-sign", key_path],
            input=data,
            capture_output=True,
            check=True,
            timeout=COMMAND_TIMEOUT,
        ).stdout

    return sign


def _headers(auth: str) -> dict[str, str]:
    return {
        "Accept": "application/vnd.github+json",
        "Authorization": auth,
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "spending-runner-supervisor",
        "Content-Type": "application/json",
    }


class AppToken:
    """Installation tokens for the GitHub App, cached until 5 minutes before expiry."""

    def __init__(
        self,
        app_id: str,
        installation_id: str,
        *,
        sign: Callable[[bytes], bytes],
        http: Http,
        now: Callable[[], float] = time.time,
        repo: str = REPO,
    ) -> None:
        self._app_id, self._installation_id = app_id, installation_id
        self._sign, self._http, self._now = sign, http, now
        self._repo_name = repo.split("/", 1)[1]
        self._token = ""
        self._expires = 0.0

    def _jwt(self) -> str:
        now = int(self._now())
        header = _b64url(json.dumps({"alg": "RS256", "typ": "JWT"}).encode())
        claims = _b64url(
            json.dumps({"iat": now - 60, "exp": now + 540, "iss": self._app_id}).encode()
        )
        signing_input = f"{header}.{claims}".encode()
        return f"{header}.{claims}.{_b64url(self._sign(signing_input))}"

    def token(self) -> str:
        if self._token and self._now() < self._expires - TOKEN_MARGIN:
            return self._token
        # Narrow the token to this one repo and the one permission minting needs.
        body = {"repositories": [self._repo_name], "permissions": {"administration": "write"}}
        status, reply = self._http(
            "POST",
            f"{API}/app/installations/{self._installation_id}/access_tokens",
            _headers(f"Bearer {self._jwt()}"),
            json.dumps(body).encode(),
        )
        if status != 201:
            raise GitHubError("installation token", status, reply)
        data = json.loads(reply)
        self._token = str(data["token"])
        self._expires = datetime.fromisoformat(data["expires_at"]).timestamp()
        LOG.info("got an installation token")
        return self._token


class GitHub:
    def __init__(self, repo: str, token: Callable[[], str], http: Http) -> None:
        self._repo, self._token, self._http = repo, token, http

    def _call(self, method: str, path: str, body: dict[str, Any] | None = None) -> Any:
        status, reply = self._http(
            method,
            f"{API}/repos/{self._repo}/{path}",
            _headers(f"Bearer {self._token()}"),
            json.dumps(body).encode() if body is not None else None,
        )
        if not 200 <= status < 300:
            raise GitHubError(f"{method} {path.split('?')[0]}", status, reply)
        return json.loads(reply) if reply else None

    def generate_jitconfig(self, name: str, labels: list[str]) -> tuple[int, str]:
        data = self._call(
            "POST",
            "actions/runners/generate-jitconfig",
            {
                "name": name,
                "runner_group_id": RUNNER_GROUP_ID,
                "labels": labels,
                "work_folder": "_work",
            },
        )
        return int(data["runner"]["id"]), str(data["encoded_jit_config"])

    def runners(self) -> list[dict[str, Any]]:
        found: list[dict[str, Any]] = []
        for page in itertools.count(1):
            batch = self._call("GET", f"actions/runners?per_page=100&page={page}")["runners"]
            found.extend(batch)
            if len(batch) < 100:
                return found
        raise AssertionError("unreachable")

    def delete_runner(self, runner_id: int) -> None:
        self._call("DELETE", f"actions/runners/{runner_id}")


class Minter:
    """Mints one single-use runner config per sandbox, named spending-<host>-<serial>.

    The serial starts from the clock, so names never repeat across supervisor restarts
    while an older runner with the same name is still registered.
    """

    def __init__(self, github: GitHub, host: str, first_serial: int | None = None) -> None:
        self._github, self._host = github, host
        self._serial = itertools.count(int(time.time()) if first_serial is None else first_serial)

    def __call__(self, slot: Slot) -> Minted:
        name = f"{NAME_PREFIX}{self._host}-{next(self._serial)}"
        runner_id, config = self._github.generate_jitconfig(name, slot.labels)
        LOG.info("registered runner %s (id %d) for sandbox %d", name, runner_id, slot.n)
        return Minted(name, runner_id, config)


def clean_offline_runners(github: GitHub, host: str, keep: Container[str] = ()) -> int:
    """Delete this host's offline, idle runners, left behind by sandboxes that died.

    Runners from other hosts, busy ones (a job GitHub hasn't given up on yet) and the ones
    in `keep` (minted by this run for sandboxes still alive, which may not have connected
    yet) are left alone.
    """
    prefix = f"{NAME_PREFIX}{host}-"
    deleted = 0
    for runner in github.runners():
        name = str(runner.get("name", ""))
        if (
            not name.startswith(prefix)
            or runner.get("status") != "offline"
            or runner.get("busy", True)
            or name in keep
        ):
            continue
        try:
            github.delete_runner(int(runner["id"]))
        except GitHubError as exc:
            LOG.warning("could not delete offline runner %s (%s)", name, describe(exc))
            continue
        LOG.info("deleted offline runner %s", name)
        deleted += 1
    return deleted


# Docker

Run = Callable[..., "subprocess.CompletedProcess[str]"]


class Docker:
    def __init__(
        self,
        runtime: Runtime,
        image: str,
        *,
        run: Run = subprocess.run,
        mirror: str = CACHE_MIRROR,
        runtime_name: str | None = None,
        disk_dir: Path = DISK_DIR,
        daemon_json: Path = DAEMON_JSON,
    ) -> None:
        self.runtime, self.image, self._run, self._mirror = runtime, image, run, mirror
        self._disk_dir, self._daemon_json = disk_dir, daemon_json
        self.exit_codes: dict[str, int | None] = {}  # finished sandboxes, read once by Pool
        self._slot_of: dict[str, int] = {}
        self._name = runtime_name or next(k for k, v in RUNTIMES.items() if v is runtime)

    def _cmd(
        self, argv: list[str], *, check: bool = False, timeout: float = COMMAND_TIMEOUT
    ) -> subprocess.CompletedProcess[str]:
        return self._run(argv, capture_output=True, text=True, check=check, timeout=timeout)

    def _docker(
        self, *args: str, check: bool = True, timeout: float = COMMAND_TIMEOUT
    ) -> subprocess.CompletedProcess[str]:
        return self._cmd(["docker", *args], check=check, timeout=timeout)

    def check_runtime(self) -> None:
        """Docker must map the runtime to our binary and flags, and the runtime must answer.

        A daemon.json that points the name at another binary, or drops a flag such as
        --overlay2=root:memory, fails here rather than quietly weakening every sandbox.
        """
        name = self.runtime.docker_runtime
        try:
            info = self._docker("info", "--format", "{{json .Runtimes}}", check=False)
            works = self._cmd(list(self.runtime.check))
        except subprocess.TimeoutExpired as exc:
            raise Fatal(f"checking the {name} runtime timed out") from exc
        try:
            known = json.loads(info.stdout) if info.returncode == 0 else {}
        except ValueError:
            known = {}
        if name not in known:
            raise Fatal(f"docker info doesn't list the {name} runtime")
        # Docker reports path and runtimeArgs, but nothing for a containerd shim runtime
        # (runtimeType, options). Those are read from daemon.json itself, which only root
        # may write, so a changed shim or config path still stops everything.
        reported = known[name]
        on_disk = self._daemon_runtime(name)
        for key, want in self.runtime.daemon.items():
            have = reported[key] if key in reported else on_disk.get(key)
            if have != want:
                raise Fatal(f"docker's {name} runtime doesn't match daemon.json's ({key})")
        if works.returncode != 0:
            raise Fatal(f"`{' '.join(self.runtime.check)}` failed")

    def _daemon_runtime(self, name: str) -> dict[str, Any]:
        try:
            st = self._daemon_json.stat()
            if st.st_uid != os.geteuid() or st.st_mode & 0o022:
                raise Fatal(f"{self._daemon_json} must be owned by us and not writable by others")
            runtimes = json.loads(self._daemon_json.read_text()).get("runtimes", {})
        except (OSError, ValueError) as exc:
            raise Fatal(f"can't read {self._daemon_json}: {exc}") from exc
        found = runtimes.get(name, {})
        return found if isinstance(found, dict) else {}

    def verify_runtime(self, cid: str) -> None:
        """Remove a sandbox that isn't under the configured runtime, and stop."""
        try:
            found = self._docker("inspect", "--format", "{{.HostConfig.Runtime}}", cid, check=False)
        except subprocess.TimeoutExpired as exc:
            raise Fatal(f"checking sandbox {cid[:12]}'s runtime timed out") from exc
        actual = found.stdout.strip()
        if found.returncode == 0 and actual == self.runtime.docker_runtime:
            return
        with contextlib.suppress(subprocess.TimeoutExpired):
            self._docker("rm", "-f", cid, check=False)
        raise Fatal(
            f"sandbox {cid[:12]} is under {actual or 'an unknown runtime'}, "
            f"not {self.runtime.docker_runtime}; removed it"
        )

    def ensure_network(self, slot: Slot) -> None:
        """One bridge per sandbox, so the host firewall never reasons about L2 between them.

        A network left with other options, by hand or by an older version, is recreated.
        """
        name, subnet = f"sbx{slot.n}", f"172.30.{slot.n}.0/24"
        options = {
            "com.docker.network.bridge.name": name,
            "com.docker.network.driver.mtu": str(MTU),
            "com.docker.network.bridge.enable_icc": "false",
        }
        found = self._docker(
            "network",
            "inspect",
            "--format",
            "{{json .Options}} {{range .IPAM.Config}}{{.Subnet}}{{end}}",
            name,
            check=False,
        )
        if found.returncode == 0:
            have_json, _, have_subnet = found.stdout.strip().rpartition(" ")
            try:
                have = json.loads(have_json)
            except ValueError:
                have = {}
            if have_subnet == subnet and all(have.get(k) == v for k, v in options.items()):
                return
            LOG.warning("network %s has the wrong options; recreating it", name)
            if self._docker("network", "rm", name, check=False).returncode != 0:
                raise Fatal(f"network {name} has the wrong options and can't be removed")
        opts = [arg for k, v in options.items() for arg in ("-o", f"{k}={v}")]
        self._docker("network", "create", "--driver", "bridge", *opts, "--subnet", subnet, name)

    def _disk(self, n: int) -> Path:
        return self._disk_dir / f"sbx{n}.img"

    def _release_disk(self, n: int) -> None:
        path = self._disk(n)
        found = self._cmd(["losetup", "-j", str(path)])
        for line in found.stdout.splitlines():
            self._cmd(["losetup", "-d", line.split(":", 1)[0]])
        path.unlink(missing_ok=True)

    def _fresh_disk(self, n: int) -> str:
        self._release_disk(n)
        path = self._disk(n)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("wb") as f:
            f.truncate(DISK_BYTES)  # sparse; the entrypoint formats it as ext4
        return self._cmd(["losetup", "-f", "--show", str(path)], check=True).stdout.strip()

    def start(self, slot: Slot, jit: str) -> str:
        name = f"spending-sbx-{slot.n}"
        self._docker("rm", "-f", name, check=False)  # an exited one not yet removed
        # Created, checked, then started: a sandbox under the wrong runtime never runs.
        args = [
            "create",
            "--name",
            name,
            "--label",
            f"{SLOT_LABEL}={slot.n}",
            f"--runtime={self.runtime.docker_runtime}",
            *self.runtime.run_args,
            "--memory",
            slot.memory,
            *self.runtime.cpus_args(slot.cpus),
            "--pids-limit",
            str(PIDS_LIMIT),
            "--storage-opt",
            f"size={ROOTFS_SIZE}",
            "--network",
            f"sbx{slot.n}",
            # Values come from the environment below, so the config never shows in argv.
            "-e",
            "RUNNER_JIT_CONFIG",
            "-e",
            "RUNNER_MANUALLY_TRAP_SIG=1",
            "-e",
            f"SANDBOX_RUNTIME={self._name}",
            "-e",
            f"SANDBOX_MTU={MTU}",
            "-e",
            f"SANDBOX_REGISTRY_MIRROR={self._mirror}",
            "-e",
            f"PYTEST_XDIST_AUTO_NUM_WORKERS={slot.cpus}",
        ]
        if self.runtime.disk:
            args += ["--device", f"{self._fresh_disk(slot.n)}:/dev/sbxdisk"]
        else:
            args += ["-e", f"SANDBOX_DOCKER_TMPFS={mebibytes(slot.memory) // 2}m"]
        env = {**os.environ, "RUNNER_JIT_CONFIG": jit}
        try:
            done = self._run(
                ["docker", *args, self.image],
                env=env,
                capture_output=True,
                text=True,
                check=False,
                timeout=COMMAND_TIMEOUT,
            )
        except BaseException:
            if self.runtime.disk:
                self._release_disk(slot.n)
            raise
        if done.returncode != 0:
            if self.runtime.disk:
                self._release_disk(slot.n)
            raise RuntimeError(f"docker create failed: {done.stderr.strip()[:300]}")
        cid = done.stdout.strip()
        self._slot_of[cid] = slot.n
        self.verify_runtime(cid)
        started = self._docker("start", cid, check=False)
        if started.returncode != 0:
            self._docker("rm", "-f", cid, check=False)
            raise RuntimeError(f"docker start failed: {started.stderr.strip()[:300]}")
        return cid

    def alive(self, cid: str) -> bool:
        """Running means alive. An exited sandbox is removed so its name is free again.

        If docker itself can't answer, assume the sandbox is still there.
        """
        try:
            found = self._docker(
                "inspect", "--format", "{{.State.Running}} {{.State.ExitCode}}", cid, check=False
            )
        except subprocess.TimeoutExpired:
            return True
        state, _, code = found.stdout.strip().partition(" ")
        if found.returncode == 0 and state == "true":
            return True
        # Kept until now so the exit code can be read: 0 is a runner that ran its job.
        self.exit_codes[cid] = int(code) if found.returncode == 0 and code.isdigit() else None
        # Docker 29 says "no such object", older versions "No such container".
        if found.returncode != 0 and "no such" not in found.stderr.lower():
            return True
        if found.returncode == 0:
            self._docker("rm", "-f", cid, check=False)
        slot_n = self._slot_of.pop(cid, None)
        if self.runtime.disk and slot_n is not None:
            self._release_disk(slot_n)
        return False

    def existing(self) -> dict[int, str]:
        listed = self._docker(
            "ps",
            "-a",
            "--no-trunc",
            "--filter",
            f"label={SLOT_LABEL}",
            "--format",
            '{{.ID}} {{.Label "' + SLOT_LABEL + '"}}',
        )
        found: dict[int, str] = {}
        for line in listed.stdout.splitlines():
            cid, _, n = line.partition(" ")
            if n.strip().isdigit():
                found[int(n)] = cid
                self._slot_of[cid] = int(n)
        return found

    def stop(self, cids: Sequence[str]) -> None:
        # One call, so the sandboxes stop in parallel inside one grace period.
        self._docker("stop", "-t", str(STOP_GRACE), *cids, check=False, timeout=STOP_TIMEOUT)

    def clear_dead(self, slots: Sequence[Slot]) -> dict[int, str]:
        """Remove sandboxes that aren't running, and every loop disk not in use.

        After a reboot docker still lists the old sandboxes as exited, and their loop
        files are left on disk. The running ones are returned for adoption.
        """
        running: dict[int, str] = {}
        for n, cid in self.existing().items():
            if self.alive(cid):
                running[n] = cid
        if self.runtime.disk:
            for slot in slots:
                if slot.n not in running:
                    self._release_disk(slot.n)
        return running

    def stop_all(self) -> None:
        cids = list(self.existing().values())
        if cids:
            self.stop(cids)


def firewall_guard(run: Run = subprocess.run) -> Callable[[], None]:
    """Fail closed: no sandbox starts or keeps running unless the host rules are in place."""

    def guard() -> None:
        try:
            done = run(
                [FIREWALL, "--check"],
                capture_output=True,
                text=True,
                check=False,
                timeout=COMMAND_TIMEOUT,
            )
        except subprocess.TimeoutExpired as exc:
            raise Fatal("the sandbox firewall check timed out") from exc
        if done.returncode != 0:
            reason = done.stderr.strip().splitlines()[-1:] or ["no reason given"]
            raise Fatal(f"the sandbox firewall isn't in place ({reason[0]})")

    return guard


# Running it


@dataclass(frozen=True)
class Settings:
    runtime: str
    slots: list[Slot]
    mints_per_minute: int
    host: str
    app_id: str
    installation_id: str
    key_path: str
    image: str
    tick_seconds: float

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> Settings:
        runtime = env.get("SANDBOX_RUNTIME", "kata")
        if runtime not in RUNTIMES:
            raise SystemExit(f"SANDBOX_RUNTIME must be one of {', '.join(sorted(RUNTIMES))}")
        sizes: dict[str, tuple[int, str, int]] = {}
        for pool, (count, memory, cpus) in POOL_DEFAULTS.items():
            key = pool.upper()
            memory = env.get(f"{key}_MEMORY", memory)
            try:
                mebibytes(memory)
            except ValueError as exc:
                raise SystemExit(f"{key}_MEMORY: {exc}") from exc
            sizes[pool] = (
                int(env.get(f"{key}_SLOTS", count)),
                memory,
                int(env.get(f"{key}_CPUS", cpus)),
            )
        return cls(
            runtime=runtime,
            slots=default_slots(sizes),
            mints_per_minute=int(env.get("MINTS_PER_MINUTE", MINTS_PER_MINUTE)),
            host=env.get("RUNNER_HOST") or socket.gethostname().split(".")[0],
            app_id=env.get("GITHUB_APP_ID", "5982100"),
            installation_id=env.get("GITHUB_APP_INSTALLATION_ID", "187241602"),
            key_path=env.get("GITHUB_APP_KEY", "/etc/spending-runner/app.pem"),
            image=env.get("RUNNER_IMAGE", "spending-runner:latest"),
            tick_seconds=float(env.get("TICK_SECONDS", "10")),
        )


def prepare(
    docker: Docker,
    *,
    guard: Callable[[], None],
    clean: Callable[[], object],
    slots: Sequence[Slot],
) -> dict[int, str]:
    """Get the host ready, in this order, before any runner is minted.

    1. The firewall: nothing survives a reboot, the rules included, so they're checked
       before anything else (systemd's ExecStartPre has just applied them).
    2. The runtime, then the dead sandboxes and their loop files, then the bridges.
    3. The repo's offline spending-<host>-* runners.

    Returns the sandboxes still running, for adoption.
    """
    guard()
    docker.check_runtime()
    survivors = docker.clear_dead(slots)
    for cid in survivors.values():
        docker.verify_runtime(cid)
    for slot in slots:
        docker.ensure_network(slot)
    try:
        clean()
    except (GitHubError, OSError) as exc:
        LOG.warning("could not clean offline runners (%s)", describe(exc))
    return survivors


def run(settings: Settings) -> int:
    if not os.access(settings.key_path, os.R_OK):
        raise SystemExit(f"can't read the GitHub App key at {settings.key_path}")
    auth = AppToken(
        settings.app_id,
        settings.installation_id,
        sign=openssl_signer(settings.key_path),
        http=urllib_http,
    )
    github = GitHub(REPO, auth.token, urllib_http)
    docker = Docker(RUNTIMES[settings.runtime], settings.image, runtime_name=settings.runtime)
    minter = Minter(github, settings.host)
    guard = firewall_guard()
    pool = Pool(
        settings.slots,
        minter,
        docker.start,
        docker.alive,
        stop=docker.stop,
        exit_code=lambda cid: docker.exit_codes.pop(cid, None),
        unregister=lambda minted: github.delete_runner(minted.runner_id),
        guard=guard,
        clean=lambda live: clean_offline_runners(github, settings.host, keep=live),
        mints_per_minute=settings.mints_per_minute,
    )
    LOG.info(
        "starting: runtime %s, %s",
        settings.runtime,
        ", ".join(f"{p} {sum(s.pool == p for s in settings.slots)}" for p in POOL_LABELS),
    )

    def clean_at_start() -> None:
        LOG.info("deleted %d offline runners", clean_offline_runners(github, settings.host))

    try:
        existing = prepare(docker, guard=guard, clean=clean_at_start, slots=settings.slots)
        numbers = {slot.n for slot in settings.slots}
        for n, cid in existing.items():
            if n in numbers:
                LOG.info("adopting sandbox %d", n)
                pool.adopt(n, cid)
            else:
                docker.stop([cid])

        stopping = threading.Event()

        def on_signal(signum: int, frame: object) -> None:
            LOG.info("got signal %d, draining", signum)
            stopping.set()

        signal.signal(signal.SIGTERM, on_signal)
        signal.signal(signal.SIGINT, on_signal)
        while not stopping.is_set():
            pool.tick()
            stopping.wait(settings.tick_seconds)
    except Fatal as exc:
        LOG.error("refusing to run sandboxes: %s", exc)
        docker.stop_all()
        return 1
    pool.drain()
    LOG.info("drained")
    return 0


def main(argv: Sequence[str]) -> int:
    # The journal adds its own timestamps.
    logging.basicConfig(stream=sys.stderr, level=logging.INFO, format="%(levelname)s %(message)s")
    command = argv[1] if len(argv) > 1 else "run"
    if command == "run":
        return run(Settings.from_env(os.environ))
    if command == "daemon-json":
        print(json.dumps(daemon_runtimes(argv[2:] or ["runsc"]), indent=2, sort_keys=True))
        return 0
    if command == "daemon-config" and len(argv) > 3:
        path = Path(argv[2])
        current = json.loads(path.read_text()) if path.exists() else {}
        print(json.dumps(merge_daemon_config(current, argv[3:]), indent=2, sort_keys=True))
        return 0
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
