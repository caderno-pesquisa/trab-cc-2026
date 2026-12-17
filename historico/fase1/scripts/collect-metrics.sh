#!/usr/bin/env bash
# Collect docker stats snapshots, recording both ends of each sampling call.
set -euo pipefail
trap 'exit 0' TERM INT

DURATION="${1:?duration seconds required}"
OUTPUT="${2:?output csv path required}"
INTERVAL="${3:-1}"
CONTAINERS="${4:-}"
mkdir -p "$(dirname "${OUTPUT}")"
echo 'timestamp,container,cpu_percent,mem_usage,sample_end' > "${OUTPUT}"
read -r -a container_args <<< "${CONTAINERS//,/ }"

end=$((SECONDS + DURATION))
while (( SECONDS < end )); do
  start="$(date +%s.%N)"
  snapshot="$(docker stats --no-stream --format '{{.Name}},{{.CPUPerc}},{{.MemUsage}}' "${container_args[@]}")" || {
    echo 'docker stats failed' >&2
    exit 1
  }
  finish="$(date +%s.%N)"
  while IFS= read -r line; do
    [[ -z "${line}" ]] || printf '%s,%s,%s\n' "${start}" "${line}" "${finish}" >> "${OUTPUT}"
  done <<< "${snapshot}"
  sleep "${INTERVAL}"
done
