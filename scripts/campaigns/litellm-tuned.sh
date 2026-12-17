#!/usr/bin/env bash
# Fairness run: LiteLLM configured per its own documented production guidance, against the
# identical load points used for the default config. Every earlier LiteLLM number is a DEFAULT
# deployment; this answers whether that understated it.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "${ROOT}"
export PATH=$HOME/.local/bin:$PATH
set -a; . ./bench.env; set +a
export COMPOSE_FILE=$PWD/docker-compose.host.yml
unset MOCK_SERVER_ENV_FILE
export TARGETS="direct litellm"
. "${ROOT}/scripts/benchmark-common.sh"
acquire_benchmark_lock
OUT="${RESULTS_DIR:-${ROOT}/results}/litellm-tuned-$(date -u +%Y%m%d-%H%M%S)"
mkdir -p "$(dirname "${OUT}")"
mkdir "${OUT}"

for variant in default tuned; do
  if [ "$variant" = "default" ]; then
    export LITELLM_CONFIG=./configs/litellm-config.host.parity.yaml
  else
    export LITELLM_CONFIG=./configs/litellm-config.host.tuned.yaml
  fi
  echo "######## litellm $variant ########"
  for q in 500 0; do
    label="q${q}"; [ "$q" = "0" ] && label="qmax"
    RESULTS_DIR="$OUT/$variant-$label" ./scripts/run-repeated.sh -n 5 -- -a openai -d 60 -q "$q" -c 32
  done
done
echo "LITELLM_TUNED_COMPLETE"
