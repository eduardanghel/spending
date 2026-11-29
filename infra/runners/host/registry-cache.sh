#!/usr/bin/env bash
# A pull-through cache of Docker Hub for the sandboxes' own dockerds.
#
# Every sandbox pulls from Docker Hub through this host's one IP, which would hit the
# anonymous pull limit, and seven fresh Postgres pulls at once took over five minutes in
# the spike. The cache listens only on its own address on a dummy interface, which the
# firewall lets sandboxes reach on this one port and nothing else reach at all.
#
# Its storage is its own fixed-size filesystem (a sparse image file, CACHE_SIZE), so a
# full cache can't fill the host's disk. The registry also expires blobs after a week.
set -euo pipefail

CACHE_ADDR="${CACHE_ADDR:-10.255.255.1}"
CACHE_PORT="${CACHE_PORT:-5000}"
CACHE_SIZE="${CACHE_SIZE:-20G}"
CACHE_IF="spcache0"
# registry:2.8.3, pinned by digest.
IMAGE="registry@sha256:a3d8aaa63ed8681a604f1dea0aa03f100d5895b6a58ace528858a7b332415373"
CACHE_UID=65534 # nobody
STORE=/var/lib/spending-runner/registry-cache.img
DATA=/var/lib/spending-runner/registry-cache
CONFIG=/opt/spending-runner/registry-cache.yml

if ! ip link show "$CACHE_IF" >/dev/null 2>&1; then
  ip link add "$CACHE_IF" type dummy
fi
ip addr replace "$CACHE_ADDR/32" dev "$CACHE_IF"
ip link set "$CACHE_IF" up

mkdir -p "$DATA"
if [[ ! -f "$STORE" ]]; then
  truncate -s "$CACHE_SIZE" "$STORE"
  mkfs.ext4 -q -F "$STORE"
fi
if ! mountpoint -q "$DATA"; then
  mount -o loop,nodev,nosuid,noexec "$STORE" "$DATA"
fi
chown "$CACHE_UID:$CACHE_UID" "$DATA"

docker rm -f spending-registry-cache >/dev/null 2>&1 || true
# Host networking so it binds only to the cache address. A published port would DNAT the
# sandboxes' traffic into Docker's bridge, which the firewall drops. It runs as nobody,
# read-only, with no capabilities.
exec docker run --rm --name spending-registry-cache --network host \
  --user "$CACHE_UID:$CACHE_UID" --read-only --tmpfs /tmp \
  --cap-drop=ALL --security-opt no-new-privileges \
  --log-opt max-size=10m --log-opt max-file=3 \
  -e REGISTRY_HTTP_ADDR="$CACHE_ADDR:$CACHE_PORT" \
  -v "$DATA:/var/lib/registry" \
  -v "$CONFIG:/etc/docker/registry/config.yml:ro" \
  "$IMAGE"
