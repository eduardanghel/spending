"""The host firewall keeps every sandbox off the host, private networks and each other.

A job can write raw frames (gVisor's --allow-packet-socket-write, or a real kernel under
Kata), so the rules match on the sandbox bridge interfaces rather than trusting anything a
sandbox puts in a packet. The pull-through image cache is the one host service a sandbox
may reach. Reloading the rules must never leave a moment without them, and the supervisor
must be able to tell when they aren't in place, for example after Docker put its own
FORWARD rules first.
"""

import ipaddress
import os
import re
import shlex
import shutil
import subprocess
from pathlib import Path

import pytest

HOST = Path(__file__).resolve().parents[2] / "infra" / "runners" / "host"
FIREWALL = HOST / "firewall.sh"
SCRIPTS = sorted([*HOST.glob("*.sh"), HOST.parent / "image" / "entrypoint.sh"])

# As `ip -o addr` lists them: the public address with its /24, a sandbox bridge, the
# image cache, loopback and IPv6.
HOST_ADDRS = "54.39.28.209/24 172.30.3.1/24 10.255.255.1/32 127.0.0.1/8 2001:db8::5/64"
CACHE = "10.255.255.1/32"
PUBLIC = ["1.1.1.1", "8.8.8.8", "140.82.112.3", "151.101.0.223"]


def dry_run(host_addrs: str = HOST_ADDRS) -> list[list[str]]:
    """The rules, as [tool, *args]. Lines of a restore payload are tagged with its tool."""
    done = subprocess.run(
        ["bash", str(FIREWALL), "--dry-run"],
        env={"PATH": "/usr/bin:/bin", "HOST_ADDRS": host_addrs},
        capture_output=True,
        text=True,
    )
    if done.returncode:
        raise subprocess.CalledProcessError(done.returncode, done.args, done.stdout, done.stderr)
    rules: list[list[str]] = []
    payload = None
    for line in done.stdout.splitlines():
        if line.startswith("# iptables-restore --noflush"):
            payload = "iptables"
        elif line.startswith("# ip6tables-restore --noflush"):
            payload = "ip6tables"
        elif line == "COMMIT":
            rules.append([payload or "", "COMMIT"])
            payload = None
        elif payload:
            rules.append([payload, *shlex.split(line)])
        elif line.strip():
            rules.append(shlex.split(line))
    return rules


def opt(rule: list[str], flag: str) -> str | None:
    return rule[rule.index(flag) + 1] if flag in rule else None


def appended(rules: list[list[str]], tool: str, chain: str) -> list[list[str]]:
    return [r for r in rules if r[0] == tool and r[1] == "-A" and r[2] == chain]


def jumps_into(rules: list[list[str]], tool: str, target: str) -> list[list[str]]:
    return [r for r in rules if r[0] == tool and r[1] == "-I" and opt(r, "-j") == target]


def test_firewall_rules() -> None:
    rules = dry_run()

    # INPUT: a sandbox reaches no host address on any port, except the cache's one port.
    [into_input] = jumps_into(rules, "iptables", "SPENDING-SBX-IN")
    assert into_input[2:4] == ["INPUT", "1"]
    host_in = appended(rules, "iptables", "SPENDING-SBX-IN")
    drop_all = ["-i", "sbx+", "-j", "DROP"]
    assert drop_all in [r[3:] for r in host_in]
    accept = next(r for r in host_in if opt(r, "-j") == "ACCEPT")
    assert host_in.index(accept) < [r[3:] for r in host_in].index(drop_all)
    assert opt(accept, "-i") == "sbx+"
    assert opt(accept, "-d") == CACHE
    assert (opt(accept, "-p"), opt(accept, "--dport")) == ("tcp", "5000")

    # The cache port is the only ACCEPT anywhere.
    assert [r for r in rules if opt(r, "-j") == "ACCEPT"] == [accept]

    # FORWARD, jumped to first so Docker's own accept rules can't come ahead of it: no
    # other sandbox, no private, link-local or documentation range, no host address.
    [into_fwd] = jumps_into(rules, "iptables", "SPENDING-SBX-FWD")
    assert into_fwd[2:4] == ["FORWARD", "1"]
    assert opt(into_fwd, "-i") == "sbx+"
    fwd = appended(rules, "iptables", "SPENDING-SBX-FWD")
    assert all(opt(r, "-j") in {"DROP", "RETURN"} for r in fwd)
    assert ["-o", "sbx+", "-j", "DROP"] in [r[3:] for r in fwd]
    dropped = [ipaddress.ip_network(opt(r, "-d") or "") for r in fwd if opt(r, "-d")]
    for must in [
        "10.0.0.0/8",
        "172.16.0.0/12",
        "192.168.0.0/16",
        "169.254.0.0/16",
        "100.64.0.0/10",
        "127.0.0.0/8",
        "192.0.2.0/24",
        "198.51.100.0/24",
        "203.0.113.0/24",
        "54.39.28.209/32",
        "54.39.28.0/24",  # OVH's neighbours on the host's /24
        "54.39.28.254/32",  # and its gateway
        "172.30.2.2/32",  # another sandbox's address, inside 172.16.0.0/12
    ]:
        net = ipaddress.ip_network(must)
        assert any(net.subnet_of(d) for d in dropped), must  # type: ignore[arg-type]

    # No mail from sandboxes: outbound SMTP is how a hijacked runner gets the IP banned.
    assert ["-p", "tcp", "-m", "tcp", "--dport", "25", "-j", "DROP"] in [r[3:] for r in fwd]

    # Other egress to the public internet, DNS included, falls through to Docker's rules.
    assert fwd[-1][3:] == ["-j", "RETURN"]
    for addr in PUBLIC:
        assert not any(ipaddress.ip_address(addr) in d for d in dropped), addr
    unconditional = [r for r in fwd[:-1] if not ({"-d", "-o", "--dport"} & set(r))]
    assert unconditional == []

    # IPv6: sandboxes get none of it, to the host or through it.
    v6 = jumps_into(rules, "ip6tables", "SPENDING-SBX6")
    assert sorted(r[2] for r in v6) == ["FORWARD", "INPUT"]
    assert all(r[3] == "1" and opt(r, "-i") == "sbx+" for r in v6)
    assert appended(rules, "ip6tables", "SPENDING-SBX6") == [
        ["ip6tables", "-A", "SPENDING-SBX6", "-j", "DROP"]
    ]


def test_firewall_reloads_atomically() -> None:
    # Each chain is declared inside one restore payload, which flushes and refills it in a
    # single commit. A separate flush would leave a window with no rules at all.
    rules = dry_run()
    assert not any(r[1] in {"-F", "-X", "-D"} for r in rules)
    for tool, chain in [
        ("iptables", "SPENDING-SBX-IN"),
        ("iptables", "SPENDING-SBX-FWD"),
        ("ip6tables", "SPENDING-SBX6"),
    ]:
        first_add = rules.index(appended(rules, tool, chain)[0])
        declared = rules.index([tool, f":{chain}", "-", "[0:0]"])
        commit = rules.index([tool, "COMMIT"], first_add)
        assert declared < first_add < commit
        # The jump goes in only once the chain is full.
        jump = rules.index(jumps_into(rules, tool, chain)[0])
        assert jump > commit


def test_new_bridges_dont_change_the_rules() -> None:
    # The supervisor creates sbx<N> bridges after the rules are applied. Their addresses
    # are already covered by the private ranges, so --check must still match afterwards.
    assert dry_run() == dry_run(HOST_ADDRS + " 172.30.9.1/24 172.17.0.1/16")
    fwd = appended(dry_run(), "iptables", "SPENDING-SBX-FWD")
    dynamic = {"172.30.3.1/32", "172.30.3.0/24", "127.0.0.1/32", "10.255.255.1/32"}
    assert not dynamic & {opt(r, "-d") for r in fwd}


def test_firewall_refuses_without_host_addresses() -> None:
    # Only IPv6 found: no IPv4 address to drop, so it must stop rather than skip them.
    with pytest.raises(subprocess.CalledProcessError) as failed:
        dry_run(host_addrs="2001:db8::5")
    assert "refusing" in failed.value.stderr


def good_tables() -> dict[str, str]:
    """What `iptables -S` prints on a host where firewall.sh has just run."""
    done = subprocess.run(
        ["bash", str(FIREWALL), "--dry-run"],
        env={"PATH": "/usr/bin:/bin", "HOST_ADDRS": HOST_ADDRS},
        capture_output=True,
        text=True,
        check=True,
    )
    chains: dict[str, list[str]] = {}
    tool = ""
    for line in done.stdout.splitlines():
        if line.startswith("# ip"):
            tool = line.split()[1].removesuffix("-restore")
        elif line.startswith(":"):
            name = line[1:].split()[0]
            chains[f"{tool}.{name}"] = [f"-N {name}"]
        elif line.startswith("-A "):
            chains[f"{tool}.{line.split()[1]}"].append(line)
    return {
        **{name: "\n".join(lines) for name, lines in chains.items()},
        "iptables.INPUT": "-P INPUT ACCEPT\n-A INPUT -j SPENDING-SBX-IN\n-A INPUT -i lo -j ACCEPT",
        "iptables.FORWARD": "-P FORWARD DROP\n-A FORWARD -i sbx+ -j SPENDING-SBX-FWD\n"
        "-A FORWARD -j DOCKER-USER",
        "ip6tables.INPUT": "-P INPUT ACCEPT\n-A INPUT -i sbx+ -j SPENDING-SBX6",
        "ip6tables.FORWARD": "-P FORWARD DROP\n-A FORWARD -i sbx+ -j SPENDING-SBX6",
    }


def check(
    tmp_path: Path, backend: str = "iptables", **tables: str
) -> subprocess.CompletedProcess[str]:
    """Run firewall.sh --check against fake iptables, ip6tables and docker."""
    bin_dir, data = tmp_path / "bin", tmp_path / "tables"
    bin_dir.mkdir()
    data.mkdir()
    for name, text in {**good_tables(), **tables}.items():
        if text:
            (data / name).write_text(text + "\n")
    fake = '#!/bin/bash\nf="$FAKE_TABLES/$(basename "$0").$2"\n[[ -f "$f" ]] && cat "$f"\n'
    for tool in ("iptables", "ip6tables"):
        (bin_dir / tool).write_text(fake)
    (bin_dir / "docker").write_text(f"#!/bin/bash\necho {backend}\n")
    for script in bin_dir.iterdir():
        script.chmod(0o755)
    return subprocess.run(
        ["bash", str(FIREWALL), "--check"],
        env={
            "PATH": f"{bin_dir}:/usr/bin:/bin",
            "FAKE_TABLES": str(data),
            "DAEMON_JSON": str(tmp_path / "daemon.json"),
            "HOST_ADDRS": HOST_ADDRS,
        },
        capture_output=True,
        text=True,
    )


def edited(chain: str, edit: str) -> dict[str, str]:
    lines = good_tables()[chain].splitlines()
    if edit == "drop a rule":
        lines.remove("-A SPENDING-SBX-FWD -d 10.0.0.0/8 -j DROP")
    elif edit == "insert an accept":
        lines.insert(1, "-A SPENDING-SBX-FWD -d 54.39.28.209/32 -j ACCEPT")
    elif edit == "widen the cache hole":
        lines[1] = "-A SPENDING-SBX-IN -i sbx+ -j ACCEPT"
    return {chain: "\n".join(lines)}


def test_firewall_check_passes_when_the_rules_are_first(tmp_path: Path) -> None:
    done = check(tmp_path)
    assert done.returncode == 0, done.stderr


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        (
            {
                "iptables.FORWARD": "-P FORWARD DROP\n-A FORWARD -j DOCKER-USER\n"
                "-A FORWARD -i sbx+ -j SPENDING-SBX-FWD"
            },
            "FORWARD",
        ),
        ({"iptables.INPUT": "-P INPUT ACCEPT\n-A INPUT -i lo -j ACCEPT"}, "INPUT"),
        ({"iptables.SPENDING-SBX-FWD": ""}, "SPENDING-SBX-FWD"),
        (edited("iptables.SPENDING-SBX-FWD", "drop a rule"), "SPENDING-SBX-FWD differs"),
        (edited("iptables.SPENDING-SBX-FWD", "insert an accept"), "SPENDING-SBX-FWD differs"),
        (edited("iptables.SPENDING-SBX-IN", "widen the cache hole"), "SPENDING-SBX-IN differs"),
        ({"ip6tables.FORWARD": "-P FORWARD ACCEPT"}, "FORWARD"),
        ({"ip6tables.SPENDING-SBX6": "-N SPENDING-SBX6"}, "SPENDING-SBX6"),
    ],
)
def test_firewall_check_fails_closed(tmp_path: Path, change: dict[str, str], reason: str) -> None:
    done = check(tmp_path, **change)
    assert done.returncode == 1
    assert reason in done.stderr


def test_firewall_refuses_dockers_nftables_backend(tmp_path: Path) -> None:
    # Docker's nftables backend has no DOCKER-USER and its own forward chains, which these
    # iptables rules don't cover.
    done = check(tmp_path, backend="nftables")
    assert done.returncode == 1
    assert "nftables" in done.stderr


def install(
    etc: Path, *args: str, owner: int | None = None, **env: str
) -> subprocess.CompletedProcess[str]:
    full_env = {"PATH": "/usr/bin:/bin", "SPENDING_RUNNER_ETC": str(etc), **env}
    if owner is not None:
        full_env["SPENDING_RUNNER_KEY_OWNER"] = str(owner)
    return subprocess.run(
        ["bash", str(HOST / "install.sh"), *args], env=full_env, capture_output=True, text=True
    )


def key_dir(tmp_path: Path, dir_mode: int = 0o700, key_mode: int | None = 0o600) -> Path:
    etc = tmp_path / "etc"
    etc.mkdir(parents=True)
    etc.chmod(dir_mode)
    if key_mode is not None:
        key = etc / "app.pem"
        key.write_text("synthetic, not a key")
        key.chmod(key_mode)
    return etc


@pytest.mark.parametrize(
    ("dir_mode", "key_mode", "reason"),
    [
        (0o700, None, "app.pem is missing"),
        (0o700, 0o644, "app.pem must have mode 600"),
        (0o700, 0o640, "app.pem must have mode 600"),
        (0o755, 0o600, "must have mode 700"),
    ],
)
def test_install_refuses_a_key_others_can_read(
    tmp_path: Path, dir_mode: int, key_mode: int | None, reason: str
) -> None:
    # The owner override makes this test's own files count as root's, so only the mode is
    # wrong. The check runs before anything else, so this is safe to run anywhere.
    done = install(key_dir(tmp_path, dir_mode, key_mode), owner=os.getuid())

    assert done.returncode == 1
    assert reason in done.stderr


@pytest.mark.skipif(os.getuid() == 0, reason="the test's files would really be root's")
def test_install_refuses_a_key_not_owned_by_root(tmp_path: Path) -> None:
    done = install(key_dir(tmp_path))

    assert done.returncode == 1
    assert "must be owned by root" in done.stderr


@pytest.mark.skipif(os.getuid() == 0, reason="it would go on to install")
def test_install_accepts_a_key_only_root_can_read(tmp_path: Path) -> None:
    # A good key gets past the check and stops at the next one, so the cases above fail
    # for the reason they name.
    done = install(key_dir(tmp_path), owner=os.getuid())

    assert done.returncode == 1
    assert "run as root" in done.stderr


def test_install_pins_the_kata_checksum(tmp_path: Path) -> None:
    # Kata is the default, so its tarball is always checked against a pinned sha256.
    text = (HOST / "install.sh").read_text()
    assert "KATA_SHA256:-ccbc0cbc591089d0c57012b78da64b23ef43e0bac0f869dc7bfebe8588c33986" in text
    done = install(key_dir(tmp_path), owner=os.getuid(), KATA_SHA256="not-a-digest")
    assert done.returncode == 1
    assert "KATA_SHA256" in done.stderr


@pytest.mark.parametrize("script", SCRIPTS, ids=lambda p: p.name)
def test_script_parses(script: Path) -> None:
    subprocess.run(["bash", "-n", str(script)], check=True)


@pytest.mark.skipif(shutil.which("shellcheck") is None, reason="shellcheck isn't installed")
def test_shellcheck() -> None:
    done = subprocess.run(
        ["shellcheck", "-S", "warning", *map(str, SCRIPTS)], capture_output=True, text=True
    )
    assert done.returncode == 0, done.stdout


def test_runner_image_has_the_tools_jobs_expect() -> None:
    # GitHub's hosted image ships these, and jobs call them without a setup step.
    # bubblewrap is what Claude Code needs to scrub env in review and arbitrate runs.
    dockerfile = (HOST.parent / "image" / "Dockerfile").read_text()
    for tool in ("make", "unzip", "git", "gh", "jq", "python3", "bubblewrap"):
        assert re.search(rf"\b{re.escape(tool)}\b", dockerfile), tool
