"""The runner supervisor keeps the right number of single-use sandboxes alive.

Each sandbox takes one job and is thrown away. If a pool under-fills, jobs queue; if one
pool can take another's slots, long agent jobs starve short control jobs or heavy CI takes
every CPU. A crash loop must not turn into a storm of runner registrations. The GitHub App
key behind it is effectively repo admin, so its tokens and the runner configs must never
reach the journal, and no sandbox may start unless the firewall and the isolation runtime
are really in place.
"""

import base64
import json
import logging
import shutil
import subprocess
import tempfile
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import supervisor
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from supervisor import (
    POOL_LABELS,
    RUNTIMES,
    AppToken,
    Docker,
    Fatal,
    GitHub,
    Minted,
    Minter,
    Pool,
    Slot,
    default_slots,
)

REPO = "eduardanghel/spending"
API = "https://api.github.com"


class Clock:
    def __init__(self, t: float = 0.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t


def slots(n: int, pool: str = "general") -> list[Slot]:
    return [Slot(i, pool) for i in range(1, n + 1)]


class Sandboxes:
    """Stands in for GitHub and Docker: mints, hands out container ids, finishes them."""

    def __init__(self, clock: Clock | None = None) -> None:
        self.clock = clock or Clock()
        self.minted: list[Minted] = []
        self.started: list[tuple[Slot, str]] = []
        self.finished: set[str] = set()
        self.stopped: list[str] = []
        self.unregistered: list[Minted] = []

    def mint(self, slot: Slot) -> Minted:
        minted = Minted(f"spending-box-{len(self.minted) + 1}", len(self.minted) + 1, "jit")
        self.minted.append(minted)
        return minted

    def start(self, slot: Slot, jit: str) -> str:
        cid = f"c{len(self.started) + 1}"
        self.started.append((slot, cid))
        return cid

    def alive(self, cid: str) -> bool:
        return cid not in self.finished

    def stop(self, cids: Sequence[str]) -> None:
        self.stopped.extend(cids)

    def unregister(self, minted: Minted) -> None:
        self.unregistered.append(minted)

    def pool(self, pool_slots: Sequence[Slot], **kwargs: Any) -> Pool:
        kwargs.setdefault("mints_per_minute", 100)
        return Pool(
            pool_slots,
            self.mint,
            self.start,
            self.alive,
            stop=self.stop,
            unregister=self.unregister,
            now=self.clock,
            **kwargs,
        )


class FakeHttp:
    """A fake GitHub API: routes (method, url) to canned (status, json) replies."""

    def __init__(self) -> None:
        self.routes: dict[tuple[str, str], Any] = {}
        self.calls: list[tuple[str, str, dict[str, str], Any]] = []

    def __call__(
        self, method: str, url: str, headers: dict[str, str], body: bytes | None
    ) -> tuple[int, bytes]:
        payload = json.loads(body) if body else None
        self.calls.append((method, url, headers, payload))
        reply = self.routes[(method, url)]
        status, data = reply(payload) if callable(reply) else reply
        return status, json.dumps(data).encode() if data is not None else b""

    def urls(self, method: str) -> list[str]:
        return [url for m, url, _, _ in self.calls if m == method]


def iso(t: float) -> str:
    return datetime.fromtimestamp(t, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def github_with_token(http: FakeHttp, clock: Clock, token: str = "ghs_tok") -> GitHub:
    http.routes[("POST", f"{API}/app/installations/187241602/access_tokens")] = (
        201,
        {"token": token, "expires_at": iso(clock.t + 3600)},
    )
    auth = AppToken("5982100", "187241602", sign=lambda data: b"sig", http=http, now=clock)
    return GitHub(REPO, auth.token, http)


# The pools


def test_tick_fills_up_to_max() -> None:
    boxes = Sandboxes()
    pool = boxes.pool(default_slots())

    pool.tick()
    pool.tick()

    assert [slot.n for slot, _ in boxes.started] == [1, 2, 3, 4, 5, 6, 7, 8]
    assert len(pool.running) == 8


def test_pools_have_their_own_sizes() -> None:
    by_pool: dict[str, list[Slot]] = {}
    for slot in default_slots():
        by_pool.setdefault(slot.pool, []).append(slot)

    assert {p: len(s) for p, s in by_pool.items()} == {"control": 3, "general": 3, "ci": 2}
    assert {(s.pool, s.memory, s.cpus) for s in default_slots()} == {
        ("control", "2g", 1),
        ("general", "3g", 3),
        ("ci", "3g", 3),
    }
    # Kata commits each guest's memory once it's touched, so the pools together must
    # leave the host and the VMMs room on the box's 31 GB: 21 GB, and never above 24.
    total = sum(supervisor.mebibytes(s.memory) for s in default_slots())
    assert total == 21 * 1024
    assert total <= 24 * 1024


def test_kata_is_the_default_runtime() -> None:
    # The fourth spike, on the box itself: Kata with Cloud Hypervisor beat gVisor.
    assert supervisor.Settings.from_env({}).runtime == "kata"
    assert supervisor.Settings.from_env({"SANDBOX_RUNTIME": "runsc"}).runtime == "runsc"


def test_no_runner_carries_two_pool_labels() -> None:
    # The pools are reserved by label: a runner in two of them would let one kind of job
    # take another's slot.
    boxes = Sandboxes()
    labels: list[list[str]] = []

    def mint(slot: Slot) -> Minted:
        labels.append(slot.labels)
        return boxes.mint(slot)

    Pool(default_slots(), mint, boxes.start, boxes.alive, mints_per_minute=100).tick()

    assert len(labels) == 8
    for each in labels:
        assert each[:4] == ["self-hosted", "linux", "x64", "spending"]
        assert sum(label in POOL_LABELS for label in each) == 1
    assert sorted(each[-1] for each in labels).count("ci") == 2


def test_ci_pool_capped() -> None:
    clock = Clock()
    boxes = Sandboxes(clock)
    pool = boxes.pool(default_slots())
    pool.tick()
    ci = [cid for slot, cid in boxes.started if slot.pool == "ci"]
    control = [cid for slot, cid in boxes.started if slot.pool == "control"]

    # A finished sandbox comes back in its own pool, so no pool grows however jobs land.
    clock.t += 120
    boxes.finished |= {ci[0], control[0]}
    pool.tick()

    assert sorted(slot.pool for slot, _ in boxes.started[8:]) == ["ci", "control"]
    live = [slot.pool for slot, cid in boxes.started if boxes.alive(cid)]
    assert (live.count("ci"), live.count("control"), live.count("general")) == (2, 3, 3)


def test_finished_sandbox_is_replaced() -> None:
    clock = Clock()
    boxes = Sandboxes(clock)
    pool = boxes.pool(slots(2))
    pool.tick()

    clock.t += 300
    boxes.finished.add("c1")
    pool.tick()

    assert [cid for _, cid in boxes.started] == ["c1", "c2", "c3"]
    assert boxes.started[2][0].n == 1
    assert sorted(r.cid for r in pool.running.values()) == ["c2", "c3"]


def test_drain_stops_new_sandboxes() -> None:
    boxes = Sandboxes()
    pool = boxes.pool(slots(2))
    pool.tick()

    pool.drain()
    boxes.finished.add("c1")
    pool.tick()

    assert sorted(boxes.stopped) == ["c1", "c2"]
    assert len(boxes.started) == 2


def test_mint_failure_backs_off() -> None:
    clock = Clock()
    boxes = Sandboxes(clock)
    attempts: list[float] = []
    fail = True

    def mint(slot: Slot) -> Minted:
        attempts.append(clock.t)
        if fail:
            raise OSError("github is down")
        return boxes.mint(slot)

    pool = Pool(slots(2), mint, boxes.start, boxes.alive, now=clock, mints_per_minute=100)
    base, cap = supervisor.BASE_BACKOFF, supervisor.MAX_BACKOFF

    # Each failure doubles the wait, and no attempt happens before it's over.
    expected = 0.0
    delay = base
    for _ in range(10):
        clock.t = expected - 0.1
        pool.tick()
        assert len(attempts) == len([a for a in attempts if a < expected])
        clock.t = expected
        pool.tick()
        assert attempts[-1] == expected
        expected += delay
        delay = min(delay * 2, cap)
    assert delay == cap

    # A sandbox that stays up past the quick-exit window resets the wait, so the next
    # outage starts again from the base delay.
    fail = False
    clock.t = expected
    pool.tick()
    assert len(pool.running) == 2
    clock.t += supervisor.QUICK_EXIT
    pool.tick()
    fail = True
    boxes.finished.add(pool.running[1].cid)
    pool.tick()
    count = len(attempts)
    clock.t += base - 0.1
    pool.tick()
    assert len(attempts) == count
    clock.t += 0.1
    pool.tick()
    assert len(attempts) == count + 1


def test_quick_exit_counts_as_a_failure() -> None:
    clock = Clock()
    boxes = Sandboxes(clock)
    pool = boxes.pool(slots(1))
    pool.tick()

    clock.t += 10
    boxes.finished.add("c1")
    pool.tick()  # it died after 10 s: back off rather than mint again at once

    assert len(boxes.minted) == 1
    clock.t += supervisor.BASE_BACKOFF
    pool.tick()
    assert len(boxes.minted) == 2


def test_crash_loop_is_rate_limited() -> None:
    # Six sandboxes that die at once, over and over, for half an hour.
    clock = Clock()
    boxes = Sandboxes(clock)
    pool = Pool(
        slots(6),
        boxes.mint,
        boxes.start,
        boxes.alive,
        stop=boxes.stop,
        now=clock,
        mints_per_minute=6,
    )
    mint_times: list[float] = []
    for _ in range(180):
        before = len(boxes.minted)
        pool.tick()
        mint_times += [clock.t] * (len(boxes.minted) - before)
        boxes.finished |= {cid for _, cid in boxes.started}
        clock.t += 10

    for t in mint_times:
        assert len([m for m in mint_times if t - 60 < m <= t]) <= 6
    # Without the cap and the backoff this would be about a thousand.
    assert len(mint_times) <= 60


def test_mints_per_minute_cap() -> None:
    clock = Clock()
    boxes = Sandboxes(clock)
    pool = boxes.pool(default_slots(), mints_per_minute=6)

    pool.tick()
    assert len(boxes.minted) == 6
    clock.t += 30
    pool.tick()
    assert len(boxes.minted) == 6
    clock.t += 30
    pool.tick()
    assert len(boxes.minted) == 8


def test_failed_start_deletes_the_runner_it_minted() -> None:
    boxes = Sandboxes()

    def start(slot: Slot, jit: str) -> str:
        raise RuntimeError("docker run failed")

    pool = Pool(slots(1), boxes.mint, start, boxes.alive, unregister=boxes.unregister)
    pool.tick()

    assert boxes.unregistered == boxes.minted
    assert len(boxes.minted) == 1


def test_missing_firewall_stops_everything() -> None:
    clock = Clock()
    boxes = Sandboxes(clock)
    rules_in_place = True

    def guard() -> None:
        if not rules_in_place:
            raise Fatal("the sandbox firewall isn't in place")

    pool = boxes.pool(slots(3), guard=guard)
    pool.tick()
    clock.t += 300
    boxes.finished.add("c1")
    rules_in_place = False

    with pytest.raises(Fatal):
        pool.tick()

    assert sorted(boxes.stopped) == ["c2", "c3"]
    assert len(boxes.minted) == 3
    assert pool.draining


def test_firewall_is_checked_before_the_first_sandbox() -> None:
    boxes = Sandboxes()

    def guard() -> None:
        raise Fatal("no rules")

    with pytest.raises(Fatal):
        boxes.pool(slots(2), guard=guard).tick()
    assert boxes.minted == []


def test_fatal_start_stops_everything() -> None:
    boxes = Sandboxes()
    calls = 0

    def start(slot: Slot, jit: str) -> str:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise Fatal("sandbox started under runc")
        return boxes.start(slot, jit)

    pool = Pool(
        slots(3),
        boxes.mint,
        start,
        boxes.alive,
        stop=boxes.stop,
        unregister=boxes.unregister,
        mints_per_minute=100,
    )
    with pytest.raises(Fatal):
        pool.tick()

    assert boxes.stopped == ["c1"]
    assert boxes.unregistered == [boxes.minted[1]]
    assert len(boxes.minted) == 2


def test_adopted_sandbox_is_kept() -> None:
    boxes = Sandboxes()
    pool = boxes.pool(slots(2))
    pool.adopt(2, "old")

    pool.tick()

    assert [slot.n for slot, _ in boxes.started] == [1]
    assert pool.running[2].cid == "old"


def test_offline_runners_are_cleaned_every_ten_minutes() -> None:
    clock = Clock()
    boxes = Sandboxes(clock)
    cleans: list[tuple[float, set[str]]] = []
    pool = boxes.pool(slots(2), clean=lambda live: cleans.append((clock.t, set(live))))

    for _ in range(130):
        pool.tick()
        clock.t += 10

    assert [t for t, _ in cleans] == [600, 1200]
    # Runners this run minted for sandboxes still alive are never touched.
    assert cleans[0][1] == {"spending-box-1", "spending-box-2"}


# GitHub


def test_installation_token_is_cached() -> None:
    clock = Clock(1_800_000_000)
    http = FakeHttp()
    issued = iter(["ghs_one", "ghs_two"])
    url = f"{API}/app/installations/187241602/access_tokens"
    http.routes[("POST", url)] = lambda body: (
        201,
        {"token": next(issued), "expires_at": iso(clock.t + 3600)},
    )
    expires = clock.t + 3600
    auth = AppToken("5982100", "187241602", sign=lambda data: b"sig", http=http, now=clock)

    assert auth.token() == "ghs_one"
    assert auth.token() == "ghs_one"
    clock.t = expires - 301
    assert auth.token() == "ghs_one"
    clock.t = expires - 299
    assert auth.token() == "ghs_two"

    assert http.urls("POST") == [url, url]
    _, _, headers, body = http.calls[0]
    # The token asked for is narrowed to this repo and the one permission minting needs.
    assert body == {"repositories": ["spending"], "permissions": {"administration": "write"}}
    jwt = headers["Authorization"].removeprefix("Bearer ")
    claims = json.loads(base64.urlsafe_b64decode(jwt.split(".")[1] + "=="))
    assert claims["iss"] == "5982100"
    assert claims["exp"] - claims["iat"] <= 600


@pytest.mark.skipif(shutil.which("openssl") is None, reason="openssl isn't installed")
def test_openssl_signer_makes_a_valid_rs256_signature(tmp_path: Path) -> None:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = tmp_path / "app.pem"
    pem.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )

    signature = supervisor.openssl_signer(str(pem))(b"header.payload")

    key.public_key().verify(signature, b"header.payload", padding.PKCS1v15(), hashes.SHA256())


def test_mint_asks_for_a_single_use_config_with_fixed_labels() -> None:
    clock = Clock(1_800_000_000)
    http = FakeHttp()
    gh = github_with_token(http, clock)
    url = f"{API}/repos/{REPO}/actions/runners/generate-jitconfig"
    http.routes[("POST", url)] = (201, {"runner": {"id": 7}, "encoded_jit_config": "JIT"})

    minter = Minter(gh, host="box", first_serial=40)
    assert minter(Slot(1, "ci")) == Minted("spending-box-40", 7, "JIT")
    assert minter(Slot(2, "control")).name == "spending-box-41"

    bodies = [body for m, u, _, body in http.calls if u == url]
    assert bodies[0] == {
        "name": "spending-box-40",
        "runner_group_id": 1,
        "labels": ["self-hosted", "linux", "x64", "spending", "ci"],
        "work_folder": "_work",
    }
    assert bodies[1]["labels"] == ["self-hosted", "linux", "x64", "spending", "control"]
    assert "JIT" not in repr(minter(Slot(3, "general")))


def test_clean_deletes_only_offline_spending_runners() -> None:
    clock = Clock(1_800_000_000)
    http = FakeHttp()
    gh = github_with_token(http, clock)
    runners = f"{API}/repos/{REPO}/actions/runners"
    page_one = [{"id": 1000 + i, "name": f"laptop-{i}", "status": "offline"} for i in range(99)]
    page_one.append({"id": 1, "name": "spending-box-1", "status": "offline", "busy": False})
    page_two = [
        {"id": 2, "name": "spending-box-2", "status": "online", "busy": False},
        {"id": 3, "name": "other", "status": "offline", "busy": False},
        {"id": 4, "name": "not-spending-box-5", "status": "offline", "busy": False},
        {"id": 5, "name": "spending-otherhost-9", "status": "offline", "busy": False},
        {"id": 6, "name": "spending-box-6", "status": "offline", "busy": True},
        {"id": 7, "name": "spending-box-7", "status": "offline", "busy": False},
        {"id": 8, "name": "spending-box-8", "status": "offline", "busy": False},
    ]
    http.routes[("GET", f"{runners}?per_page=100&page=1")] = (
        200,
        {"total_count": 107, "runners": page_one},
    )
    http.routes[("GET", f"{runners}?per_page=100&page=2")] = (
        200,
        {"total_count": 107, "runners": page_two},
    )
    for rid in (1, 8):
        http.routes[("DELETE", f"{runners}/{rid}")] = (204, None)

    # spending-box-7 was just minted by this run and its sandbox hasn't connected yet.
    assert supervisor.clean_offline_runners(gh, "box", keep={"spending-box-7"}) == 2

    assert http.urls("DELETE") == [f"{runners}/1", f"{runners}/8"]


def test_secrets_never_logged(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    clock = Clock(1_800_000_000)
    http = FakeHttp()
    token, jit = "ghs_s3cr3tInstallationToken", "eyJJITs3cr3tConfig"
    gh = github_with_token(http, clock, token=token)
    url = f"{API}/repos/{REPO}/actions/runners/generate-jitconfig"
    replies = iter(
        [
            (422, {"message": "Runner name already exists"}),
            (201, {"runner": {"id": 9}, "encoded_jit_config": jit}),
            (201, {"runner": {"id": 10}, "encoded_jit_config": jit}),
        ]
    )
    http.routes[("POST", url)] = lambda body: next(replies)
    boxes = Sandboxes(clock)
    given: list[str] = []

    def start(slot: Slot, config: str) -> str:
        given.append(config)
        return boxes.start(slot, config)

    pool = Pool(slots(2), Minter(gh, host="box", first_serial=1), start, boxes.alive, now=clock)
    pool.tick()  # the first mint fails and is logged
    clock.t += supervisor.BASE_BACKOFF
    pool.tick()

    assert given == [jit, jit]
    assert "Runner name already exists" in caplog.text
    assert "spending-box-2" in caplog.text
    assert token not in caplog.text
    assert jit not in caplog.text


# Docker


class FakeRun:
    """Answers the docker, losetup and runtime commands the supervisor runs."""

    def __init__(
        self,
        runtime: str = "runsc",
        running: str = "true",
        info_runtimes: Sequence[str] = ("runc", "runsc", "kata-clh"),
        version_rc: int = 0,
        network: tuple[str, int, str] = ("", 1, "Error: network sbx4 not found"),
    ) -> None:
        self.calls: list[tuple[list[str], dict[str, str] | None]] = []
        self.kwargs: list[dict[str, Any]] = []
        self.runtime, self.running, self.info_runtimes = runtime, running, info_runtimes
        self.version_rc, self.network = version_rc, network
        # As real docker reports them: path and runtimeArgs, but nothing for a shim runtime.
        self.info: dict[str, Any] = {
            r.docker_runtime: {k: v for k, v in r.daemon.items() if k in ("path", "runtimeArgs")}
            for r in RUNTIMES.values()
        } | {"runc": {"path": "runc"}}

    def reply(self, argv: list[str]) -> tuple[str, int, str]:
        if argv[:2] == ["losetup", "-f"]:
            return "/dev/loop7\n", 0, ""
        if argv[:2] == ["docker", "create"]:
            return "cid123\n", 0, ""
        if argv[:2] == ["docker", "inspect"]:
            fmt = argv[argv.index("--format") + 1]
            if "Runtime" in fmt:
                return self.runtime + "\n", 0, ""
            if self.running == "gone":
                return "", 1, "Error: No such object: cid123"
            if self.running == "gone-29":
                return "", 1, "error: no such object: cid123"
            if self.running == "daemon down":
                return "", 1, "Cannot connect to the Docker daemon"
            state = self.running if " " in self.running else f"{self.running} 0"
            return state + "\n", 0, ""
        if argv[:2] == ["docker", "info"]:
            known = {k: v for k, v in self.info.items() if k in self.info_runtimes}
            return json.dumps(known) + "\n", 0, ""
        if argv[:3] == ["docker", "network", "inspect"]:
            return self.network
        if argv[-1:] == ["--version"]:
            return "version 1\n", self.version_rc, ""
        return "", 0, ""

    def __call__(
        self, argv: list[str], env: dict[str, str] | None = None, **kwargs: Any
    ) -> subprocess.CompletedProcess[str]:
        self.calls.append((list(argv), env))
        self.kwargs.append(kwargs)
        out, rc, err = self.reply(list(argv))
        if kwargs.get("check") and rc:
            raise subprocess.CalledProcessError(rc, argv, out, err)
        return subprocess.CompletedProcess(argv, rc, stdout=out, stderr=err)

    def docker_run(self) -> tuple[list[str], dict[str, str] | None]:
        return next((argv, env) for argv, env in self.calls if argv[:2] == ["docker", "create"])

    def commands(self, *prefix: str) -> list[list[str]]:
        return [argv for argv, _ in self.calls if argv[: len(prefix)] == list(prefix)]


def daemon_file(runtimes: dict[str, Any] | None = None) -> Path:
    """A daemon.json as install.sh writes it, owned by the test's user."""
    path = Path(tempfile.mkdtemp()) / "daemon.json"
    if runtimes is None:
        runtimes = {r.docker_runtime: dict(r.daemon) for r in RUNTIMES.values()}
    path.write_text(json.dumps({"runtimes": runtimes}))
    path.chmod(0o644)
    return path


def docker(
    run: FakeRun,
    runtime: str = "runsc",
    tmp_path: Path | None = None,
    daemon_json: Path | None = None,
) -> Docker:
    return Docker(
        RUNTIMES[runtime],
        image="spending-runner:test",
        run=run,
        runtime_name=runtime,
        disk_dir=tmp_path or Path("/nonexistent"),
        daemon_json=daemon_json or daemon_file(),
    )


def test_jit_config_goes_in_the_environment_not_argv() -> None:
    run = FakeRun()

    assert docker(run).start(Slot(3, "general"), "eyJsecretJIT") == "cid123"

    argv, env = run.docker_run()
    assert not any("eyJsecretJIT" in arg for arg in argv)
    assert env is not None and env["RUNNER_JIT_CONFIG"] == "eyJsecretJIT"
    assert "RUNNER_JIT_CONFIG" in argv


@pytest.mark.parametrize("runtime", sorted(RUNTIMES))
def test_sandbox_has_no_host_mounts_and_its_own_bridge(runtime: str, tmp_path: Path) -> None:
    run = FakeRun(runtime=RUNTIMES[runtime].docker_runtime)

    docker(run, runtime, tmp_path).start(Slot(3, "general"), "jit")

    argv, _ = run.docker_run()
    joined = " ".join(argv)
    # No --rm: the container is kept until its exit code tells a finished job from a crash.
    assert argv[:2] == ["docker", "create"] and "--rm" not in argv
    assert f"--runtime={RUNTIMES[runtime].docker_runtime}" in argv
    assert argv[argv.index("--network") + 1] == "sbx3"
    for forbidden in ("-v", "--volume", "--mount", "--privileged", "--pid", "--ipc"):
        assert forbidden not in argv
    assert "host" not in argv
    assert "docker.sock" not in joined
    assert "app.pem" not in joined
    assert argv[-1] == "spending-runner:test"


@pytest.mark.parametrize("runtime", sorted(RUNTIMES))
def test_every_sandbox_has_memory_cpu_disk_and_pid_limits(runtime: str, tmp_path: Path) -> None:
    run = FakeRun(runtime=RUNTIMES[runtime].docker_runtime)

    docker(run, runtime, tmp_path).start(Slot(7, "ci", memory="3g", cpus=3), "jit")

    argv, _ = run.docker_run()
    assert argv.count("--memory") == 1
    assert argv[argv.index("--memory") + 1] == "3g"
    assert argv[argv.index("--pids-limit") + 1] == "4096"
    assert "PYTEST_XDIST_AUTO_NUM_WORKERS=3" in argv
    # The container's rootfs is capped on the host's xfs, so no job can fill its disk.
    assert argv.count("--storage-opt") == 1
    assert argv[argv.index("--storage-opt") + 1] == "size=12G"


@pytest.mark.parametrize(
    ("runtime", "vcpus", "cpus_flag"),
    [
        # Kata adds its default_vcpus = 1 on top of --cpus (the fourth spike: --cpus 2
        # gave nproc 3), so a pool's guest vCPUs map to one fewer.
        ("kata", 3, "2"),
        ("kata", 1, None),
        ("runsc", 3, "3"),
        ("runsc", 1, "1"),
    ],
)
def test_pool_vcpus_become_the_right_cpus_flag(
    runtime: str, vcpus: int, cpus_flag: str | None, tmp_path: Path
) -> None:
    run = FakeRun(runtime=RUNTIMES[runtime].docker_runtime)
    docker(run, runtime, tmp_path).start(Slot(1, "general", memory="3g", cpus=vcpus), "j")

    argv, _ = run.docker_run()
    if cpus_flag is None:
        assert "--cpus" not in argv
    else:
        assert argv[argv.index("--cpus") + 1] == cpus_flag
    assert f"PYTEST_XDIST_AUTO_NUM_WORKERS={vcpus}" in argv


def test_docker_tmpfs_leaves_room_for_the_job_under_the_cap() -> None:
    # Under gVisor the tmpfs holding /var/lib/docker is sandbox memory, so it and the job
    # share the cap. Half of it goes to the tmpfs.
    run = FakeRun()
    docker(run).start(Slot(1, "control", memory="2g", cpus=1), "j")

    argv, _ = run.docker_run()
    assert argv[argv.index("--memory") + 1] == "2g"
    assert "SANDBOX_DOCKER_TMPFS=1024m" in argv


def test_kata_keeps_docker_on_its_own_small_disk(tmp_path: Path) -> None:
    run = FakeRun(runtime="kata-clh")
    docker(run, "kata", tmp_path).start(Slot(1, "general"), "j")

    argv, _ = run.docker_run()
    assert not any(arg.startswith("SANDBOX_DOCKER_TMPFS") for arg in argv)
    assert argv[argv.index("--device") + 1] == "/dev/loop7:/dev/sbxdisk"
    assert (tmp_path / "sbx1.img").stat().st_size == 10 * 1024**3


def test_sandbox_is_checked_before_it_runs() -> None:
    run = FakeRun()
    docker(run).start(Slot(1, "general"), "j")

    order = [argv[1] for argv, _ in run.calls if argv[0] == "docker" and argv[1] != "rm"]
    assert order == ["create", "inspect", "start"]
    assert ["docker", "start", "cid123"] in run.commands("docker", "start")


def test_sandbox_created_under_the_wrong_runtime_never_runs() -> None:
    run = FakeRun(runtime="runc")

    with pytest.raises(Fatal, match="runc"):
        docker(run).start(Slot(1, "general"), "j")

    assert ["docker", "rm", "-f", "cid123"] in run.commands("docker", "rm")
    assert run.commands("docker", "start") == []


def test_adopted_sandbox_under_the_wrong_runtime_is_killed() -> None:
    run = FakeRun(runtime="runc")

    with pytest.raises(Fatal):
        docker(run).verify_runtime("old")

    assert ["docker", "rm", "-f", "old"] in run.commands("docker", "rm")
    docker(FakeRun()).verify_runtime("old")  # the right runtime passes


def test_runtime_must_be_installed_and_working() -> None:
    docker(FakeRun()).check_runtime()
    with pytest.raises(Fatal, match="docker info"):
        docker(FakeRun(info_runtimes=("runc",))).check_runtime()
    # The name maps to another binary, or the flags that bound memory are gone.
    other_binary = FakeRun()
    other_binary.info["runsc"] = {**RUNTIMES["runsc"].daemon, "path": "/usr/bin/runc"}
    with pytest.raises(Fatal, match=r"daemon\.json"):
        docker(other_binary).check_runtime()
    for dropped in ("--overlay2=root:memory", "--platform=systrap"):
        weaker = FakeRun()
        args = [a for a in RUNTIMES["runsc"].daemon["runtimeArgs"] if a != dropped]
        weaker.info["runsc"] = {**RUNTIMES["runsc"].daemon, "runtimeArgs": args}
        with pytest.raises(Fatal, match=r"daemon\.json"):
            docker(weaker).check_runtime()
    with pytest.raises(Fatal, match="runsc --version"):
        docker(FakeRun(version_rc=1)).check_runtime()
    run = FakeRun()
    docker(run, "kata").check_runtime()
    shim = RUNTIMES["kata"].daemon["runtimeType"]
    assert ["test", "-x", shim] in [argv for argv, _ in run.calls]


def test_kata_shim_and_config_are_checked_in_daemon_json() -> None:
    # Docker reports nothing for a shim runtime, so daemon.json is what's checked.
    kata = RUNTIMES["kata"].daemon
    other_config = {"ConfigPath": "/etc/kata/other.toml"}
    for key, wrong in (("runtimeType", "/usr/bin/runc"), ("options", other_config)):
        changed = daemon_file({"kata-clh": {**kata, key: wrong}})
        with pytest.raises(Fatal, match=key):
            docker(FakeRun(), "kata", daemon_json=changed).check_runtime()
    with pytest.raises(Fatal, match="runtimeType"):
        docker(FakeRun(), "kata", daemon_json=daemon_file({})).check_runtime()
    loose = daemon_file()
    loose.chmod(0o666)
    with pytest.raises(Fatal, match="not writable by others"):
        docker(FakeRun(), "kata", daemon_json=loose).check_runtime()


def test_alive_means_running() -> None:
    assert docker(FakeRun(running="true")).alive("c")
    assert not docker(FakeRun(running="gone")).alive("c")
    # Docker 29's wording, seen on the box: a removed sandbox must read as finished.
    assert not docker(FakeRun(running="gone-29")).alive("c")
    # Exited but not yet removed: it's done, and is cleared out so the name is free.
    exited = FakeRun(running="false")
    assert not docker(exited).alive("c")
    assert ["docker", "rm", "-f", "c"] in exited.commands("docker", "rm")
    # If docker can't answer, assume the sandbox is still there.
    assert docker(FakeRun(running="daemon down")).alive("c")


def good_network(n: int) -> tuple[str, int, str]:
    options = {
        "com.docker.network.bridge.name": f"sbx{n}",
        "com.docker.network.driver.mtu": str(supervisor.MTU),
        "com.docker.network.bridge.enable_icc": "false",
    }
    return json.dumps(options) + f" 172.30.{n}.0/24\n", 0, ""


def test_network_is_one_bridge_per_slot() -> None:
    run = FakeRun()
    docker(run).ensure_network(Slot(4, "general"))

    [create] = run.commands("docker", "network", "create")
    assert "com.docker.network.bridge.name=sbx4" in create
    assert "com.docker.network.bridge.enable_icc=false" in create
    assert "172.30.4.0/24" in create
    assert create[-1] == "sbx4"


def test_a_network_with_the_right_options_is_kept() -> None:
    run = FakeRun(network=good_network(4))
    docker(run).ensure_network(Slot(4, "general"))
    assert run.commands("docker", "network", "create") == []
    assert run.commands("docker", "network", "rm") == []


def test_a_network_with_wrong_options_is_recreated() -> None:
    out, rc, err = good_network(4)
    run = FakeRun(network=(out.replace('"false"', '"true"'), rc, err))
    docker(run).ensure_network(Slot(4, "general"))
    assert run.commands("docker", "network", "rm") == [["docker", "network", "rm", "sbx4"]]
    assert len(run.commands("docker", "network", "create")) == 1


def test_daemon_runtimes_come_from_the_same_table() -> None:
    runtimes = supervisor.daemon_runtimes(["runsc"])["runtimes"]
    assert runtimes == {"runsc": RUNTIMES["runsc"].daemon}
    args = runtimes["runsc"]["runtimeArgs"]
    assert "--allow-packet-socket-write" in args
    # Rootfs writes land in sandbox memory, so the memory cap bounds them too.
    assert "--overlay2=root:memory" in args
    # The sandbox sees as many CPUs as its --cpus quota.
    assert "--cpu-num-from-quota" in args


def test_pool_settings_come_from_the_environment() -> None:
    assert supervisor.Settings.from_env({}).slots == default_slots()
    custom = supervisor.Settings.from_env(
        {"CI_SLOTS": "1", "CI_MEMORY": "4g", "CONTROL_CPUS": "2", "MINTS_PER_MINUTE": "3"}
    )
    assert [(s.n, s.pool) for s in custom.slots][-1] == (7, "ci")
    assert custom.slots[-1].memory == "4g"
    assert {s.cpus for s in custom.slots if s.pool == "control"} == {2}
    assert custom.mints_per_minute == 3
    with pytest.raises(SystemExit):
        supervisor.Settings.from_env({"GENERAL_MEMORY": "lots"})


def test_firewall_guard_runs_the_check_and_fails_closed() -> None:
    calls: list[list[str]] = []

    def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        rc = 0 if len(calls) == 1 else 1
        return subprocess.CompletedProcess(argv, rc, "", "FORWARD doesn't jump first\n")

    guard = supervisor.firewall_guard(run)
    guard()
    with pytest.raises(Fatal, match="FORWARD doesn't jump first"):
        guard()
    assert calls[0] == [supervisor.FIREWALL, "--check"]


def test_every_command_has_a_timeout(tmp_path: Path) -> None:
    # A hung docker or losetup must not hang the supervisor with sandboxes still running.
    run = FakeRun(runtime="kata-clh", network=good_network(1))
    box = docker(run, "kata", tmp_path)
    box.check_runtime()
    box.ensure_network(Slot(1, "general"))
    box.start(Slot(1, "general"), "j")
    box.alive("cid123")
    box.existing()
    box.stop(["cid123"])

    assert len(run.kwargs) > 8
    assert all(kw.get("timeout", 0) > 0 for kw in run.kwargs)


def test_a_hung_firewall_check_is_fatal() -> None:
    def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        assert kwargs["timeout"] > 0
        raise subprocess.TimeoutExpired(argv, kwargs["timeout"])

    with pytest.raises(Fatal, match="timed out"):
        supervisor.firewall_guard(run)()


def test_a_hung_docker_means_the_sandbox_is_assumed_alive() -> None:
    class Hung(FakeRun):
        def __call__(
            self, argv: list[str], env: dict[str, str] | None = None, **kwargs: Any
        ) -> subprocess.CompletedProcess[str]:
            raise subprocess.TimeoutExpired(argv, kwargs["timeout"])

    assert docker(Hung()).alive("c")
    with pytest.raises(Fatal):
        docker(Hung()).check_runtime()
    with pytest.raises(Fatal):
        docker(Hung()).verify_runtime("c")


def test_backoff_is_per_pool() -> None:
    # CI failing to mint mustn't hold back the control pool.
    clock = Clock()
    boxes = Sandboxes(clock)

    def mint(slot: Slot) -> Minted:
        if slot.pool == "ci":
            raise OSError("no")
        return boxes.mint(slot)

    pool = Pool(default_slots(), mint, boxes.start, boxes.alive, now=clock, mints_per_minute=100)
    pool.tick()
    assert sorted({slot.pool for slot, _ in boxes.started}) == ["control", "general"]

    clock.t += 120
    boxes.finished.add(boxes.started[0][1])
    pool.tick()  # ci is still backing off; control's slot is refilled anyway
    assert boxes.started[-1][0].pool == "control"
    assert len(boxes.started) == 7


class Recorder:
    """A Docker stand-in that records the order of the startup steps."""

    def __init__(self, events: list[str], survivors: dict[int, str] | None = None) -> None:
        self.events, self.survivors = events, survivors or {}

    def check_runtime(self) -> None:
        self.events.append("check runtime")

    def clear_dead(self, slots: Sequence[Slot]) -> dict[int, str]:
        self.events.append("clear dead sandboxes")
        return self.survivors

    def verify_runtime(self, cid: str) -> None:
        self.events.append(f"verify {cid}")

    def ensure_network(self, slot: Slot) -> None:
        if "networks" not in self.events:
            self.events.append("networks")


def test_startup_puts_the_firewall_first_then_clears_then_cleans() -> None:
    # After a reboot nothing survives: no rules, dead containers, stale loop files and
    # offline runners. The order matters, and minting only comes after all of it.
    events: list[str] = []
    survivors = supervisor.prepare(
        Recorder(events),  # type: ignore[arg-type]
        guard=lambda: events.append("firewall"),
        clean=lambda: events.append("delete offline runners"),
        slots=default_slots(),
    )

    assert events == [
        "firewall",
        "check runtime",
        "clear dead sandboxes",
        "networks",
        "delete offline runners",
    ]
    assert survivors == {}


def test_startup_stops_before_anything_if_the_firewall_is_missing() -> None:
    events: list[str] = []

    def guard() -> None:
        raise Fatal("no rules")

    with pytest.raises(Fatal):
        supervisor.prepare(
            Recorder(events),  # type: ignore[arg-type]
            guard=guard,
            clean=lambda: events.append("delete offline runners"),
            slots=default_slots(),
        )
    assert events == []


def test_startup_checks_the_runtime_of_survivors() -> None:
    events: list[str] = []
    survivors = supervisor.prepare(
        Recorder(events, {2: "running"}),  # type: ignore[arg-type]
        guard=lambda: None,
        clean=lambda: None,
        slots=default_slots(),
    )
    assert "verify running" in events
    assert survivors == {2: "running"}


def test_clear_dead_removes_exited_sandboxes_and_their_disks(tmp_path: Path) -> None:
    class Exited(FakeRun):
        def reply(self, argv: list[str]) -> tuple[str, int, str]:
            if argv[:2] == ["docker", "ps"]:
                return "dead1 1\nlive2 2\n", 0, ""
            if argv[:2] == ["docker", "inspect"] and any("State.Running" in a for a in argv):
                return ("true 0" if argv[-1] == "live2" else "false 1") + "\n", 0, ""
            return super().reply(argv)

    for n in (1, 3):
        (tmp_path / f"sbx{n}.img").write_bytes(b"")  # left over from before the reboot
    run = Exited(runtime="kata-clh")

    survivors = docker(run, "kata", tmp_path).clear_dead(default_slots())

    assert survivors == {2: "live2"}
    assert ["docker", "rm", "-f", "dead1"] in run.commands("docker", "rm")
    assert not (tmp_path / "sbx1.img").exists()
    assert not (tmp_path / "sbx3.img").exists()


def test_daemon_config_keeps_only_our_runtimes() -> None:
    current = {
        "runtimes": {
            "runsc": {"path": "/usr/bin/runsc", "runtimeArgs": ["--net-raw"]},
            "kata-fc": {"runtimeType": "/opt/kata/runtime-rs/bin/containerd-shim-kata-v2"},
            "kata-clh": {"runtimeType": "old"},
        },
        "dns": ["9.9.9.9"],
        "data-root": "/var/lib/docker",
    }

    merged = supervisor.merge_daemon_config(current, ["kata", "runsc"])

    # The spike's runtimes go; ours are exactly the table's; docker's own config stays.
    assert merged["runtimes"] == {
        "kata-clh": RUNTIMES["kata"].daemon,
        "runsc": RUNTIMES["runsc"].daemon,
    }
    assert merged["dns"] == ["9.9.9.9"]
    assert merged["data-root"] == "/var/lib/docker"
    assert merged["log-opts"] == {"max-size": "10m", "max-file": "3"}
    # --storage-opt size needs the overlay2 graph driver, not the containerd store.
    assert merged["storage-driver"] == "overlay2"
    assert merged["features"]["containerd-snapshotter"] is False
    assert supervisor.merge_daemon_config(merged, ["kata", "runsc"]) == merged


def test_daemon_config_command_prints_the_merged_file(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "daemon.json"
    path.write_text(json.dumps({"runtimes": {"kata-fc": {}}, "dns": ["9.9.9.9"]}))

    assert supervisor.main(["supervisor.py", "daemon-config", str(path), "kata"]) == 0

    printed = json.loads(capsys.readouterr().out)
    assert printed == supervisor.merge_daemon_config(json.loads(path.read_text()), ["kata"])
    assert list(printed["runtimes"]) == ["kata-clh"]


def test_exit_code_of_a_finished_sandbox_is_kept_for_the_pool() -> None:
    d = docker(FakeRun(running="false 0"))
    assert not d.alive("c")
    assert d.exit_codes["c"] == 0
    crashed = docker(FakeRun(running="false 1"))
    assert not crashed.alive("c")
    assert crashed.exit_codes["c"] == 1


def test_a_short_job_that_exits_cleanly_is_not_a_crash() -> None:
    clock = [0.0]
    up = {"c1": True}
    codes = {"c1": 0}
    pool = Pool(
        [Slot(1, "control")],
        mint=lambda slot: Minted(f"r{slot.n}", 1, "jit"),
        start=lambda slot, jit: "c1",
        alive=lambda cid: up[cid],
        now=lambda: clock[0],
        exit_code=lambda cid: codes.pop(cid, None),
    )
    pool.tick()
    clock[0] = 20.0
    up["c1"] = False  # ran a 20-second job, exited 0
    pool.tick()
    # Replaced straight away: no backoff for a clean exit.
    assert 1 in pool.running
