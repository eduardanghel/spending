#!/usr/bin/env bash
# Install or update the spending runner host. Run as root over SSH by a human, never by an
# agent. It's idempotent: run it again after pulling new code.
#
#   install.sh [--runtime kata|runsc]
#
#   --runtime NAME      set SANDBOX_RUNTIME in /etc/spending-runner/supervisor.env
#                       (kata, with Cloud Hypervisor, is the default)
#
# It installs Docker, Kata and gVisor, moves /var/lib/docker onto its own size-capped
# xfs filesystem, removes the runner spikes' leftovers, builds the runner image from
# ../image, and installs the firewall, the image cache and the supervisor as systemd
# units. Restarting the supervisor stops every sandbox, so running jobs are lost.
# SSH config is left alone.
set -euo pipefail

# gVisor's release, and the sha512 of its gvisor.tar.zstd, which that release publishes
# beside it. Change both together.
RUNSC_RELEASE="20261123.2"
RUNSC_TARBALL_SHA512="124075661a9a40451f3e8c4ba363778a538bfb36521fbebb96a4945f261920383ccce2c6e39081f355907d4767730de48abe548f978cffe19a640353e96dd84d"
# Kata's release, as the fourth spike ran it on this box, and the sha256 GitHub records for
# its kata-static-4.4.0-amd64.tar.zst. Change both together.
KATA_VERSION="4.4.0"
KATA_SHA256="${KATA_SHA256:-ccbc0cbc591089d0c57012b78da64b23ef43e0bac0f869dc7bfebe8588c33986}"
# registry:2.8.3, the same digest registry-cache.sh runs.
CACHE_IMAGE="registry@sha256:a3d8aaa63ed8681a604f1dea0aa03f100d5895b6a58ace528858a7b332415373"
# /var/lib/docker lives on its own xfs filesystem in a sparse file on /, mounted with
# project quotas, so each container's rootfs can be capped (--storage-opt size) and all
# of them together can't fill the host's disk.
DOCKER_ROOT=/var/lib/docker
DOCKER_XFS=/var/lib/spending-runner/docker.xfs
DOCKER_XFS_GB=200
RUNNER_IMAGE="spending-runner:latest"

# Both overrides are only for the tests; the units read /etc/spending-runner as root.
ETC="${SPENDING_RUNNER_ETC:-/etc/spending-runner}"
KEY_OWNER="${SPENDING_RUNNER_KEY_OWNER:-0}"
KEY="$ETC/app.pem"
OPT=/opt/spending-runner
UNITS=/etc/systemd/system
DAEMON_JSON=/etc/docker/daemon.json
KATA_SHIM=/opt/kata/runtime-rs/bin/containerd-shim-kata-v2

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
IMAGE_DIR="$HERE/../image"

die() {
  echo "install.sh: $*" >&2
  exit 1
}

# Every download has a deadline, so a stalled mirror fails the install instead of hanging it.
fetch() {
  curl -fsSL --connect-timeout 20 --max-time 600 --retry 2 "$@"
}

usage() {
  sed -n '2,/^set -euo/p' "$0" | sed '$d' | sed 's/^# \{0,1\}//'
}

RUNTIME=""
while (($#)); do
  case "$1" in
    --runtime)
      RUNTIME="${2:-}"
      shift
      ;;
    -h | --help)
      usage
      exit 0
      ;;
    *)
      usage >&2
      exit 2
      ;;
  esac
  shift
done
case "$RUNTIME" in
  "" | runsc | kata) ;;
  *) die "--runtime must be runsc or kata" ;;
esac
if [[ ! "$KATA_SHA256" =~ ^[0-9a-f]{64}$ ]]; then
  die "KATA_SHA256 must be the Kata release tarball's sha256"
fi

# The key is effectively admin on the repo. Refuse to run unless only root can read it.
check_key() {
  [[ -d "$ETC" && ! -L "$ETC" ]] || die "$ETC is missing; put the GitHub App key at $KEY first"
  [[ -n "$(find "$ETC" -maxdepth 0 -type d -user "$KEY_OWNER")" ]] ||
    die "$ETC must be owned by root"
  [[ -n "$(find "$ETC" -maxdepth 0 -type d -perm 0700)" ]] ||
    die "$ETC must have mode 700"
  [[ -f "$KEY" && ! -L "$KEY" ]] || die "$KEY is missing"
  [[ -n "$(find "$KEY" -maxdepth 0 -type f -user "$KEY_OWNER")" ]] ||
    die "$KEY must be owned by root"
  [[ -n "$(find "$KEY" -maxdepth 0 -type f -perm 0600)" ]] ||
    die "$KEY must have mode 600"
}
check_key

((EUID == 0)) || die "run as root"
openssl pkey -in "$KEY" -noout 2>/dev/null || die "$KEY isn't a readable private key"

export DEBIAN_FRONTEND=noninteractive

install_packages() {
  apt-get update -q
  apt-get install -y -q ca-certificates curl gnupg iptables iproute2 jq python3 openssl zstd \
    e2fsprogs xfsprogs util-linux
}

install_docker() {
  if command -v dockerd >/dev/null; then
    return
  fi
  install -m 0755 -d /etc/apt/keyrings
  fetch https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc
  local codename
  codename="$(. /etc/os-release && echo "$VERSION_CODENAME")"
  # Docker publishes new Ubuntu releases late; noble's packages run fine on later ones.
  if ! fetch -I "https://download.docker.com/linux/ubuntu/dists/$codename/Release" >/dev/null; then
    codename=noble
  fi
  echo "deb [arch=amd64 signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/ubuntu $codename stable" \
    >/etc/apt/sources.list.d/docker.list
  apt-get update -q
  apt-get install -y -q docker-ce docker-ce-cli containerd.io docker-buildx-plugin
  systemctl enable --now docker
}

# The release ships runsc, its containerd shim and the sidecar binaries runsc loads from
# gvisor-bin/ next to itself. Every file is compared with the tarball's copy and replaced
# if it differs, whatever version an installed runsc reports.
install_runsc() {
  local tmp url name
  tmp="$(mktemp -d)"
  url="https://storage.googleapis.com/gvisor/releases/release/$RUNSC_RELEASE/x86_64"
  fetch "$url/gvisor.tar.zstd" -o "$tmp/gvisor.tar.zstd"
  fetch "$url/gvisor.tar.zstd.sha512" -o "$tmp/gvisor.tar.zstd.sha512"
  [[ "$(cut -d' ' -f1 "$tmp/gvisor.tar.zstd.sha512")" == "$RUNSC_TARBALL_SHA512" ]] ||
    die "gVisor $RUNSC_RELEASE's published sha512 isn't the pinned one"
  echo "$RUNSC_TARBALL_SHA512  $tmp/gvisor.tar.zstd" | sha512sum -c - >/dev/null ||
    die "gvisor.tar.zstd doesn't match its sha512"
  mkdir -p "$tmp/x"
  tar --zstd -xf "$tmp/gvisor.tar.zstd" -C "$tmp/x"
  [[ -x "$tmp/x/runsc" && -x "$tmp/x/containerd-shim-runsc-v1" && -d "$tmp/x/gvisor-bin" ]] ||
    die "the gVisor tarball isn't laid out as expected"
  install -d -m 0755 /usr/bin/gvisor-bin
  (cd "$tmp/x" && find . -type f) | while read -r name; do
    name="${name#./}"
    if ! cmp -s "$tmp/x/$name" "/usr/bin/$name"; then
      # Install beside it and rename, so a running sandbox's binary is never overwritten.
      install -m 0755 "$tmp/x/$name" "/usr/bin/$name.new"
      mv -f "/usr/bin/$name.new" "/usr/bin/$name"
      echo "installed /usr/bin/$name from gVisor $RUNSC_RELEASE"
    fi
  done
  rm -rf "$tmp"
  /usr/bin/runsc --version | head -n 1
}

install_kata() {
  [[ -e /dev/kvm ]] || die "Kata needs /dev/kvm"
  if [[ -x "$KATA_SHIM" ]] && grep -qx "$KATA_VERSION" /opt/kata/VERSION 2>/dev/null; then
    return
  fi
  local tmp tarball
  tmp="$(mktemp -d)"
  tarball="kata-static-$KATA_VERSION-amd64.tar.zst"
  # It's about 1 GB, so it gets longer than fetch's usual deadline.
  fetch --max-time 3600 -o "$tmp/$tarball" \
    "https://github.com/kata-containers/kata-containers/releases/download/$KATA_VERSION/$tarball"
  echo "$KATA_SHA256  $tmp/$tarball" | sha256sum -c -
  mkdir -p "$tmp/x"
  tar --zstd -xf "$tmp/$tarball" -C "$tmp/x"
  [[ -x "$tmp/x/opt/kata/runtime-rs/bin/containerd-shim-kata-v2" ]] ||
    die "the Kata tarball has no runtime-rs shim"
  rm -rf /opt/kata
  mv "$tmp/x/opt/kata" /opt/kata
  echo "$KATA_VERSION" >/opt/kata/VERSION
  rm -rf "$tmp"
}

# The runner spikes left a test image, an alpine image and runtimes in daemon.json
# (configure_docker drops those). Remove them; it's a no-op once they're gone.
remove_spike_leftovers() {
  local repo ids
  ids="$(docker ps -aq --filter 'name=^spike-')"
  if [[ -n "$ids" ]]; then
    # shellcheck disable=SC2086 # one id per word
    docker rm -f $ids >/dev/null
  fi
  for repo in spike-runner alpine; do
    ids="$(docker images -q "$repo" | sort -u)"
    if [[ -n "$ids" ]]; then
      # shellcheck disable=SC2086
      docker rmi -f $ids >/dev/null
      echo "removed the spike's $repo image"
    fi
  done
}

docker_root_is_ours() {
  findmnt -no FSTYPE,OPTIONS "$DOCKER_ROOT" 2>/dev/null | grep -Eq '^xfs .*(prjquota|pquota)'
}

# Move /var/lib/docker onto the capped xfs filesystem, once. What was there before is
# moved aside, not deleted: images are rebuilt or pulled again, and Eddie can remove
# the old directory when he's happy.
setup_docker_root() {
  local dropin=/etc/systemd/system/docker.service.d/spending-data-root.conf
  install -d -m 0755 "$(dirname "$dropin")"
  printf '[Unit]\n# Docker must never start on / instead of its capped filesystem.\nRequiresMountsFor=%s\n' \
    "$DOCKER_ROOT" >"$dropin"
  if ! grep -q "^$DOCKER_XFS " /etc/fstab; then
    echo "$DOCKER_XFS $DOCKER_ROOT xfs loop,pquota 0 0" >>/etc/fstab
  fi
  systemctl daemon-reload
  if docker_root_is_ours; then
    return
  fi
  if mountpoint -q "$DOCKER_ROOT"; then
    die "$DOCKER_ROOT is already a mount, but not an xfs one with project quotas"
  fi
  if [[ ! -f "$DOCKER_XFS" ]]; then
    local free_gb
    free_gb="$(df --output=avail -BG "$(dirname "$DOCKER_XFS")" | tail -n 1 | tr -dc 0-9)"
    ((free_gb >= DOCKER_XFS_GB + 20)) ||
      die "only ${free_gb}G free for a ${DOCKER_XFS_GB}G docker filesystem"
    truncate -s "${DOCKER_XFS_GB}G" "$DOCKER_XFS"
    mkfs.xfs -q "$DOCKER_XFS"
  fi
  [[ "$(blkid -o value -s TYPE "$DOCKER_XFS")" == xfs ]] || die "$DOCKER_XFS isn't xfs"
  systemctl stop docker.socket docker.service
  if [[ -d "$DOCKER_ROOT" && -n "$(ls -A "$DOCKER_ROOT")" ]]; then
    local aside
    aside="$DOCKER_ROOT.pre-xfs-$(date +%Y%m%d%H%M%S)"
    mv "$DOCKER_ROOT" "$aside"
    echo "moved the old $DOCKER_ROOT to $aside; delete it once the runners work"
  fi
  mkdir -p "$DOCKER_ROOT"
  mount "$DOCKER_ROOT"
  docker_root_is_ours || die "$DOCKER_ROOT didn't mount as xfs with project quotas"
  systemctl start docker.service
}

install_files() {
  install -d -m 0755 "$OPT" /var/lib/spending-runner
  install -m 0755 "$HERE/supervisor.py" "$HERE/firewall.sh" "$HERE/registry-cache.sh" \
    "$HERE/stop-sandboxes.sh" "$OPT/"
  install -m 0644 "$HERE/registry-cache.yml" "$OPT/"
  install -m 0644 "$HERE/spending-runner.service" "$HERE/spending-registry-cache.service" "$UNITS/"
}

# daemon.json gets our runtimes only, capped logs and the overlay2 driver that
# --storage-opt size needs, with docker's other settings kept (supervisor.py's
# merge_daemon_config). Docker restarts only if it changed, because a restart stops
# every container on the host.
configure_docker() {
  local merged
  mkdir -p /etc/docker
  merged="$(python3 -I "$OPT/supervisor.py" daemon-config "$DAEMON_JSON" kata runsc)"
  if [[ -f "$DAEMON_JSON" ]] && python3 -I -c '
import json, sys
sys.exit(json.load(open(sys.argv[1])) != json.loads(sys.argv[2]))' "$DAEMON_JSON" "$merged"; then
    return
  fi
  printf '%s\n' "$merged" >"$DAEMON_JSON.tmp"
  mv "$DAEMON_JSON.tmp" "$DAEMON_JSON"
  echo "daemon.json changed; restarting docker"
  systemctl restart docker
  docker info --format '{{.Driver}}' | grep -qx overlay2 || die "docker isn't using overlay2"
}

configure_supervisor() {
  local env="$ETC/supervisor.env"
  if [[ ! -f "$env" ]]; then
    cat >"$env" <<'ENV'
# Settings for spending-runner.service. After editing: systemctl restart spending-runner
SANDBOX_RUNTIME=kata
# Three pools, each runner in exactly one. The defaults are below; uncomment to change.
# CPUS are guest vCPUs. Kata commits each guest's memory, so keep the total near 21g.
#CONTROL_SLOTS=3
#CONTROL_MEMORY=2g
#CONTROL_CPUS=1
#GENERAL_SLOTS=3
#GENERAL_MEMORY=3g
#GENERAL_CPUS=3
#CI_SLOTS=2
#CI_MEMORY=3g
#CI_CPUS=3
#MINTS_PER_MINUTE=6
ENV
    chmod 0600 "$env"
  fi
  if [[ -n "$RUNTIME" ]]; then
    if grep -q '^SANDBOX_RUNTIME=' "$env"; then
      sed -i "s/^SANDBOX_RUNTIME=.*/SANDBOX_RUNTIME=$RUNTIME/" "$env"
    else
      echo "SANDBOX_RUNTIME=$RUNTIME" >>"$env"
    fi
  fi
  if grep -q '^SANDBOX_RUNTIME=kata' "$env" && [[ ! -x "$KATA_SHIM" ]]; then
    die "SANDBOX_RUNTIME is kata but Kata isn't installed"
  fi
}

install_packages
install_docker
install_kata
install_runsc
install_files
remove_spike_leftovers
setup_docker_root
configure_docker
configure_supervisor

docker pull -q "$CACHE_IMAGE"
docker build -q -t "$RUNNER_IMAGE" "$IMAGE_DIR"

"$OPT/firewall.sh"
systemctl daemon-reload
systemctl enable spending-registry-cache.service spending-runner.service
systemctl restart spending-registry-cache.service spending-runner.service

echo
grep '^SANDBOX_RUNTIME=' "$ETC/supervisor.env"
systemctl --no-pager --lines=5 status spending-runner.service || true
