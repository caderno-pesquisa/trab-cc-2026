#!/usr/bin/env bash
set -uo pipefail
cd ~/litellm-agw-perf
export PATH=$HOME/.local/bin:$PATH
set -a; . ./bench.env; set +a
export COMPOSE_FILE=$PWD/docker-compose.host.yml

# start clean so LITELLM_WORKERS=8 takes effect
docker compose -f "$COMPOSE_FILE" down --remove-orphans >/dev/null 2>&1

for q in 500 1000 0; do
  label="q${q}"
  [ "$q" = "0" ] && label="qmax"
  echo "############ CAMPAIGN ${label} ############"
  RESULTS_DIR=$HOME/campaign/${label} ./scripts/run-repeated.sh -n 5 -- -d 60 -q "$q"
  echo "############ DONE ${label} ############"
done
echo "CAMPAIGN_COMPLETE"
