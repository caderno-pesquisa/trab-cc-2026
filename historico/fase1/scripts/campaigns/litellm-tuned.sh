#!/usr/bin/env bash
# Fairness run: LiteLLM configured per its own documented production guidance, against the
# identical load points used for the default config. Every earlier LiteLLM number is a DEFAULT
# deployment; this answers whether that understated it.
set -uo pipefail
cd ~/litellm-agw-perf
export PATH=$HOME/.local/bin:$PATH
set -a; . ./bench.env; set +a
export COMPOSE_FILE=$PWD/docker-compose.host.yml
export MOCK_SERVER_ENV_FILE=/tmp/mock-openai.env
export GATEWAYS="litellm"
OUT=$PWD/results/litellm-tuned
rm -rf "$OUT"; mkdir -p "$OUT"

for variant in default tuned; do
  if [ "$variant" = "default" ]; then
    export LITELLM_CONFIG=./configs/litellm-config.host.parity.yaml
  else
    export LITELLM_CONFIG=./configs/litellm-config.host.tuned.yaml
  fi
  echo "######## litellm $variant ########"
  docker compose -f "$COMPOSE_FILE" down --remove-orphans >/dev/null 2>&1
  for q in 500 0; do
    label="q${q}"; [ "$q" = "0" ] && label="qmax"
    RESULTS_DIR="$OUT/$variant-$label" ./scripts/run-repeated.sh -n 5 -- -a openai -d 60 -q "$q" -c 32
  done
done
docker compose -f "$COMPOSE_FILE" down --remove-orphans >/dev/null 2>&1
echo "LITELLM_TUNED_COMPLETE"
