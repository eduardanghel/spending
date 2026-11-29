# The sandbox image: the official runner, its own dockerd, and the ubuntu-latest tools our
# workflows call without a setup step. Built on the runner host by install.sh.
#
# There is deliberately no VOLUME for /var/lib/docker: that would be a host-backed mount.
# The entrypoint puts it on a tmpfs (gVisor) or the sandbox's own loop disk (Kata).
FROM ghcr.io/actions/actions-runner:2.338.2

USER root
ARG DEBIAN_FRONTEND=noninteractive

RUN apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates curl gnupg \
 && install -m 0755 -d /etc/apt/keyrings \
 && curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc \
 && curl -fsSL https://cli.github.com/packages/githubcli-archive-keyring.gpg \
      -o /etc/apt/keyrings/githubcli.gpg \
 && . /etc/os-release \
 && echo "deb [arch=amd64 signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/ubuntu ${VERSION_CODENAME} stable" \
      > /etc/apt/sources.list.d/docker.list \
 && echo "deb [arch=amd64 signed-by=/etc/apt/keyrings/githubcli.gpg] https://cli.github.com/packages stable main" \
      > /etc/apt/sources.list.d/github-cli.list \
 && apt-get update \
 && apt-get install -y --no-install-recommends \
      docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin \
      gh git jq make python3 python3-venv python3-pip \
      iptables iproute2 e2fsprogs util-linux \
      unzip zip xz-utils zstd shellcheck openssh-client rsync wget sudo bubblewrap \
 && usermod -aG docker runner \
 && rm -rf /var/lib/apt/lists/*

COPY --chmod=0755 entrypoint.sh /usr/local/bin/sandbox-entrypoint

# run.sh is PID 1. Without this it ignores docker stop's SIGTERM until the SIGKILL, and
# GitHub sees the runner vanish instead of shutting down (spike, section 1).
ENV RUNNER_MANUALLY_TRAP_SIG=1

# The `runner` user and /home/runner come from the base image unchanged; the workflows'
# terraform plugin cache path assumes that home.
ENTRYPOINT ["/usr/local/bin/sandbox-entrypoint"]
