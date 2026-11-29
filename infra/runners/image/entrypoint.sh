#!/usr/bin/env bash
# Runs as root inside one sandbox. It starts the sandbox's own dockerd, then hands over to
# a single-use runner. The flags are the ones the runner spikes proved
# (docs/research/2026-11-29-runner-spike.md).
set -euo pipefail

: "${RUNNER_JIT_CONFIG:?the supervisor passes the runner config in RUNNER_JIT_CONFIG}"
jit="$RUNNER_JIT_CONFIG"
# Unsetting it keeps it out of job steps' environment, but it's still in run.sh's argv
# below, so a job can read it from /proc. That's accepted: it's single-use and only good
# for this one ephemeral runner, which is already running that same job.
unset RUNNER_JIT_CONFIG

runtime="${SANDBOX_RUNTIME:-runsc}"
mtu="${SANDBOX_MTU:-1500}"

# Docker's embedded resolver at 127.0.0.11 doesn't work in either runtime, and nothing on
# the host or a private network should answer DNS for a job.
printf 'nameserver %s\n' 1.1.1.1 8.8.8.8 >/etc/resolv.conf

# Container logs are capped so a noisy job can't fill the sandbox's storage.
dockerd_args=(--mtu="$mtu" --group docker --log-opt max-size=10m --log-opt max-file=3)
if [[ -n "${SANDBOX_REGISTRY_MIRROR:-}" ]]; then
  dockerd_args+=(--registry-mirror="$SANDBOX_REGISTRY_MIRROR"
    --insecure-registry="${SANDBOX_REGISTRY_MIRROR#http://}")
fi

mkdir -p /var/lib/docker
case "$runtime" in
  runsc)
    # gVisor only takes tmpfs as an overlay upper layer, and its netstack can't run
    # dockerd's own iptables, so NAT for nested containers is set up by hand. The tmpfs
    # counts against the sandbox's memory cap; the supervisor gives it half.
    mount -t tmpfs -o size="${SANDBOX_DOCKER_TMPFS:-2048m}" tmpfs /var/lib/docker
    echo 1 >/proc/sys/net/ipv4/ip_forward
    addr="$(ip -4 -o addr show dev eth0 | awk '{print $4}' | cut -d/ -f1 | head -n1)"
    iptables-legacy -t nat -A POSTROUTING -o eth0 -j SNAT --to-source "$addr" -p tcp
    iptables-legacy -t nat -A POSTROUTING -o eth0 -j SNAT --to-source "$addr" -p udp
    dockerd_args+=(--iptables=false --ip6tables=false)
    ;;
  kata)
    # The guest's virtio-fs rootfs can't hold an overlay upper layer, so the supervisor
    # attaches a fresh sparse disk for it.
    mkfs.ext4 -q -F /dev/sbxdisk
    mount /dev/sbxdisk /var/lib/docker
    # The host's Docker hands the guest a read-only cgroupfs, and nested runc then can't
    # make its cgroups. It's the guest kernel's own cgroupfs, so this gives the job
    # nothing on the host (fourth spike).
    mount -o remount,rw /sys/fs/cgroup
    ;;
  *)
    echo "unknown SANDBOX_RUNTIME: $runtime" >&2
    exit 1
    ;;
esac

dockerd "${dockerd_args[@]}" >/var/log/dockerd.log 2>&1 &
for _ in $(seq 60); do
  docker info >/dev/null 2>&1 && break
  sleep 0.5
done
if ! docker info >/dev/null 2>&1; then
  echo "dockerd didn't start" >&2
  tail -n 50 /var/log/dockerd.log >&2
  exit 1
fi

cd /home/runner
exec setpriv --reuid=runner --regid=runner --init-groups \
  env HOME=/home/runner ./run.sh --jitconfig "$jit"
