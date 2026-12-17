#!/usr/bin/env bash
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "${ROOT}"
export PATH=$HOME/.local/bin:$PATH
set -a; . ./bench.env; set +a
export COMPOSE_FILE=$PWD/docker-compose.host.yml
export TRAEFIK_DYNAMIC=./configs/traefik-hub-dynamic.openai.yaml
# run-benchmark.sh's `compose up` must include the profiled traefik service
export COMPOSE_PROFILES=traefik
export TARGETS="direct litellm agentgateway traefik"

. "${ROOT}/scripts/benchmark-common.sh"
acquire_benchmark_lock
parent="${RESULTS_DIR:-${ROOT}/results}/legacy-3way-$(date -u +%Y%m%d-%H%M%S)"
mkdir -p "$(dirname "${parent}")"
mkdir "${parent}"

for q in 500 1000 0; do
  label="q${q}"; [ "$q" = "0" ] && label="qmax"
  echo "############ 3-WAY ${label} ############"
  RESULTS_DIR="${parent}/${label}" \
    ./scripts/run-repeated.sh -n 5 -- -a openai -d 60 -q "$q" -c 32
  echo "############ DONE ${label} ############"
done
echo "CAMPAIGN_COMPLETE"
