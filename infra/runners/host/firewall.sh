#!/usr/bin/env bash
# Keep every sandbox off the host, private networks and every other sandbox.
#
# Each sandbox sits alone on a bridge named sbx<N>. A job can write raw frames, so every
# rule matches on those interfaces (sbx+) and never trusts what a packet claims. Under
# Kata the guest's tap device lives inside the sandbox's own network namespace, so the
# host still only sees the veth on sbx<N> and the same rules apply.
#
#   firewall.sh            apply the rules, then check them
#   firewall.sh --check    exit 1 unless our chains hold exactly the rules this script
#                          makes, and are jumped to first
#   firewall.sh --dry-run  print the rules instead, for the tests and for a human to read
#
# Applying is atomic: each chain is declared in one iptables-restore --noflush payload,
# which empties and refills it in a single commit, so there's never a moment without
# rules. Our chains are jumped to first from INPUT and FORWARD, ahead of Docker's own
# rules, and --check fails if anything (Docker restarting, say) has pushed them down, or
# if any rule in them was removed, changed or added. Rules are written the way
# `iptables -S` prints them, so the check is a plain comparison.
#
# The rules come from docs/research/2026-11-29-runner-spike.md, section 2, with one hole:
# the pull-through image cache's port on its own host address (see registry-cache.sh).
set -euo pipefail

SBX="sbx+"
IN=SPENDING-SBX-IN
FWD=SPENDING-SBX-FWD
V6=SPENDING-SBX6
CACHE_ADDR="${CACHE_ADDR:-10.255.255.1}"
CACHE_PORT="${CACHE_PORT:-5000}"
DAEMON_JSON="${DAEMON_JSON:-/etc/docker/daemon.json}"
# More ranges to keep sandboxes out of, if the OVH private network (vRack) is ever given
# public addresses. RFC1918 is already covered below.
EXTRA_DROP="${EXTRA_DROP:-}"

MODE=apply
case "${1:-}" in
  "") ;;
  --dry-run) MODE=dry ;;
  --check) MODE=check ;;
  *)
    sed -n '9,11p' "$0" >&2
    exit 2
    ;;
esac

die() {
  echo "firewall.sh: $*" >&2
  exit 1
}

# Private, shared, loopback, link-local, documentation (TEST-NET), benchmarking,
# multicast and reserved IPv4 space.
NON_PUBLIC=(
  0.0.0.0/8 10.0.0.0/8 100.64.0.0/10 127.0.0.0/8 169.254.0.0/16 172.16.0.0/12
  192.0.0.0/24 192.0.2.0/24 192.168.0.0/16 198.18.0.0/15 198.51.100.0/24 203.0.113.0/24
  224.0.0.0/4 240.0.0.0/4
)

# The jumps, exactly as `iptables -S` prints them.
IN_JUMP=(-j "$IN")
FWD_JUMP=(-i "$SBX" -j "$FWD")
V6_JUMP=(-i "$SBX" -j "$V6")

# Docker's nftables backend has no DOCKER-USER and its own forward chains, so these rules
# wouldn't be what stands between a sandbox and the network. Refuse it.
check_backend() {
  local driver
  driver="$(docker info --format '{{with .FirewallBackend}}{{.Driver}}{{end}}' 2>/dev/null || true)"
  if [[ "$driver" == nftables* ]] ||
    { [[ -f "$DAEMON_JSON" ]] && grep -Eq '"firewall-backend"[[:space:]]*:[[:space:]]*"nftables"' "$DAEMON_JSON"; }; then
    die "Docker uses its nftables firewall backend; these rules need the iptables one"
  fi
}

first_rule() {
  "$1" -S "$2" 2>/dev/null | sed -n 2p
}

# The chain's rules as `iptables -S` prints them, without the -N line.
chain_rules() {
  "$1" -S "$2" 2>/dev/null | grep -- '^-A ' || true
}

expect_chain() {
  local tool="$1" chain="$2" payload="$3"
  [[ "$(chain_rules "$tool" "$chain")" == "$(grep -- "^-A $chain " <<<"$payload")" ]] ||
    die "$tool $chain differs from the rules this script makes"
}

check_rules() {
  check_backend
  local v4 v6
  v4="$(v4_payload)"
  v6="$(v6_payload)"
  expect_chain iptables "$IN" "$v4"
  expect_chain iptables "$FWD" "$v4"
  expect_chain ip6tables "$V6" "$v6"
  [[ "$(first_rule iptables INPUT)" == "-A INPUT ${IN_JUMP[*]}" ]] ||
    die "INPUT doesn't jump to $IN first"
  [[ "$(first_rule iptables FORWARD)" == "-A FORWARD ${FWD_JUMP[*]}" ]] ||
    die "FORWARD doesn't jump to $FWD first"
  [[ "$(first_rule ip6tables INPUT)" == "-A INPUT ${V6_JUMP[*]}" ]] ||
    die "ip6tables INPUT doesn't jump to $V6 first"
  [[ "$(first_rule ip6tables FORWARD)" == "-A FORWARD ${V6_JUMP[*]}" ]] ||
    die "ip6tables FORWARD doesn't jump to $V6 first"
}

# The host's IPv4 addresses with their prefixes, as `ip -o addr` lists them.
host_v4_addrs() {
  local addrs="${HOST_ADDRS:-}"
  if [[ -z "$addrs" ]]; then
    addrs="$(ip -o addr show | awk '{print $4}')"
  fi
  local a
  for a in $addrs; do
    if [[ "$a" != *:* ]]; then
      echo "$a"
    fi
  done
}

# Fail closed: a host address we couldn't list is one a sandbox might reach.
HOST_V4=()
while read -r addr; do
  HOST_V4+=("$addr")
done < <(host_v4_addrs)
if ((${#HOST_V4[@]} == 0)); then
  die "couldn't list the host's IPv4 addresses; refusing to continue"
fi

# Each public host address, and the network it's on (OVH's neighbours and gateway on the
# host's /24). Addresses inside the non-public ranges are already dropped, and leaving
# them out keeps the rules the same as sandbox bridges come and go.
HOST_DROPS=()
while read -r net; do
  HOST_DROPS+=("$net")
done < <(python3 -I -c '
import ipaddress, sys
private = [ipaddress.ip_network(n) for n in sys.argv[1].split()]
seen = []
for item in sys.argv[2:]:
    iface = ipaddress.ip_interface(item)
    for net in (iface.network, ipaddress.ip_network(f"{iface.ip}/32")):
        if not any(net.subnet_of(p) for p in private) and net not in seen:
            seen.append(net)
            print(net)
' "${NON_PUBLIC[*]}" "${HOST_V4[@]}")

with_mask() {
  if [[ "$1" == */* ]]; then echo "$1"; else echo "$1/32"; fi
}

# Written in `iptables -S` order (-d, -i, -o, -p, -m, -j) so --check can compare exactly.
v4_payload() {
  echo "*filter"
  echo ":$IN - [0:0]"
  echo ":$FWD - [0:0]"
  # Traffic to the host itself: any address, any port, except the cache.
  echo "-A $IN -d $CACHE_ADDR/32 -i $SBX -p tcp -m tcp --dport $CACHE_PORT -j ACCEPT"
  echo "-A $IN -i $SBX -j DROP"
  # Nothing but sandboxes and the host itself talks to the cache.
  echo "-A $IN -d $CACHE_ADDR/32 ! -i lo -j DROP"
  # Traffic through the host: no other sandbox, no non-public range, no host address, no
  # SMTP. Everything else returns to Docker's own rules, which let it out.
  echo "-A $FWD -o $SBX -j DROP"
  local net
  for net in "${NON_PUBLIC[@]}"; do
    echo "-A $FWD -d $net -j DROP"
  done
  for net in "${HOST_DROPS[@]}"; do
    echo "-A $FWD -d $net -j DROP"
  done
  for net in $EXTRA_DROP; do
    echo "-A $FWD -d $(with_mask "$net") -j DROP"
  done
  echo "-A $FWD -p tcp -m tcp --dport 25 -j DROP"
  echo "-A $FWD -j RETURN"
  echo "COMMIT"
}

# The sandbox networks are IPv4 only. Drop any IPv6 they send, to the host or through it.
v6_payload() {
  echo "*filter"
  echo ":$V6 - [0:0]"
  echo "-A $V6 -j DROP"
  echo "COMMIT"
}

# Put exactly one copy of a jump at the top of a built-in chain. The new copy goes in
# before any old one is removed, so the chain is never without it.
jump_first() {
  local tool="$1" chain="$2"
  shift 2
  if [[ "$MODE" == dry ]]; then
    echo "$tool -I $chain 1 $*"
    return
  fi
  local want="-A $chain $*" n
  if [[ "$(first_rule "$tool" "$chain")" != "$want" ]]; then
    "$tool" -I "$chain" 1 "$@"
  fi
  for n in $("$tool" -S "$chain" | tail -n +3 | grep -nxF -- "$want" | cut -d: -f1 | sort -rn); do
    "$tool" -D "$chain" $((n + 1))
  done
}

if [[ "$MODE" == check ]]; then
  check_rules
  exit 0
fi

if [[ "$MODE" == dry ]]; then
  echo "# iptables-restore --noflush"
  v4_payload
  echo "# ip6tables-restore --noflush"
  v6_payload
else
  check_backend
  v4_payload | iptables-restore --noflush
  v6_payload | ip6tables-restore --noflush
fi
jump_first iptables INPUT "${IN_JUMP[@]}"
jump_first iptables FORWARD "${FWD_JUMP[@]}"
jump_first ip6tables INPUT "${V6_JUMP[@]}"
jump_first ip6tables FORWARD "${V6_JUMP[@]}"

if [[ "$MODE" == apply ]]; then
  check_rules
fi
