#!/usr/bin/env bash
set -euo pipefail

control=/var/lib/release-gate-recovery
# The gate invokes Docker with four fixed configuration arguments before Compose.
if [[ -f "$control/arm" && "${5:-}" == compose && "${14:-}" == up ]]; then
  /usr/bin/docker "$@"
  printf '%s\n' "$PPID" > "$control/controller-pid.new"
  mv "$control/controller-pid.new" "$control/controller-pid"
  for (( probe=0; probe<300; probe++ )); do
    [[ -f "$control/resume" ]] && exit 0
    sleep 0.1
  done
  exit 1
fi
exec /usr/bin/docker "$@"
