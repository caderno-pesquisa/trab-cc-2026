#!/usr/bin/env bash
set -uo pipefail
cd ~/litellm-agw-perf
export PATH=$HOME/.local/bin:$PATH
set -a; . ./bench.env; set +a
export COMPOSE_FILE=$PWD/docker-compose.host.yml
export TRAEFIK_DYNAMIC=./configs/traefik-hub-dynamic.openai.yaml
# run-benchmark.sh's `compose up` must include the profiled traefik service
export COMPOSE_PROFILES=traefik
export GATEWAYS="litellm agentgateway traefik"

docker compose -f "$COMPOSE_FILE" --profile traefik down --remove-orphans >/dev/null 2>&1
rm -rf ~/campaign-3way

for q in 500 1000 0; do
  label="q${q}"; [ "$q" = "0" ] && label="qmax"
  echo "############ 3-WAY ${label} ############"
  RESULTS_DIR=$HOME/campaign-3way/${label} \
    ./scripts/run-repeated.sh -n 5 -- -a openai -d 60 -q "$q" -c 32
  echo "############ DONE ${label} ############"
done
echo "CAMPAIGN_COMPLETE"
