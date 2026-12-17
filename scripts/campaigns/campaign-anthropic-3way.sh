#!/usr/bin/env bash
# Run the Anthropic Messages three-way campaign on the current benchmark host.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "${ROOT}"
export PATH="${HOME}/.local/bin:${PATH}"

set -a
. ./bench.env
. ./anthropic-3way.env
set +a

export COMPOSE_FILE="${ROOT}/docker-compose.host.yml"
export COMPOSE_PROFILES=traefik
export TARGETS="direct litellm agentgateway traefik"

campaign_id="$(date -u +%Y%m%d-%H%M%S)"
results_root="${ROOT}/results/platform-azure-3way/anthropic-${campaign_id}"

for qps in 500 1000 0; do
  label="q${qps}"
  if [[ "${qps}" == "0" ]]; then
    label="qmax"
  fi

  echo "############ ANTHROPIC 3-WAY ${label} ############"
  RESULTS_DIR="${results_root}/${label}" \
    "${ROOT}/scripts/run-repeated.sh" -n 5 -- -a anthropic -d 60 -q "${qps}" -c 32
done

echo "Campaign complete: ${results_root}"
