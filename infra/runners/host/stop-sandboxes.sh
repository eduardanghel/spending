#!/usr/bin/env bash
# Stop every runner sandbox on this host. systemd runs it whenever the supervisor ends,
# including when it never got past its firewall check, so no sandbox outlives it.
set -uo pipefail

mapfile -t ids < <(docker ps -q --filter label=spending-runner.slot)
if ((${#ids[@]})); then
  docker stop -t 25 "${ids[@]}"
fi
