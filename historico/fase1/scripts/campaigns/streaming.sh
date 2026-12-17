#!/usr/bin/env bash
# Benchmark 1: streaming overhead.
#
# Added time-to-first-token and inter-token jitter against a backend whose TTFT and cadence are
# fixed and known, so every deviation is gateway-attributable. Calibrated against the backend
# directly first: that is the instrument's noise floor and every gateway figure is read against it.
set -uo pipefail
cd ~/litellm-agw-perf
export PATH=$HOME/.local/bin:$PATH
set -a; . ./bench.env; set +a

REPS=${REPS:-3}; DUR=${DUR:-60}; TOKENS=${TOKENS:-512}
TTFT=${TTFT:-250}; CADENCE=${CADENCE:-25}
STREAMS=${STREAMS:-"100 1000 5000"}
OUT=$PWD/results/streaming; GOV=/tmp/gov
rm -rf "$OUT"; mkdir -p "$OUT"

docker rm -f perf-llmmock perf-gov >/dev/null 2>&1
docker run -d --name perf-llmmock --network host --cpuset-cpus "$MOCK_CPUSET" --ulimit nofile=1048576:1048576 llmmock:dev >/dev/null
sleep 2

start_gw() {
  docker rm -f perf-gov >/dev/null 2>&1
  docker run -d --name perf-gov --network host --cpuset-cpus "$GATEWAY_CPUSET" --ulimit nofile=1048576:1048576 \
    -v $PWD/configs/governance/static.yaml:/etc/traefik/traefik.yaml:ro \
    -v $PWD/configs/streaming/$1:/etc/traefik/dynamic.yaml:ro \
    -v $GOV/cert.pem:/etc/traefik/cert.pem:ro -v $GOV/key.pem:/etc/traefik/key.pem:ro \
    -v $HOME/.traefik-hub-token:/etc/traefik/hub-token:ro \
    ghcr.io/traefik/traefik-hub:v3.20.10 --configFile=/etc/traefik/traefik.yaml >/dev/null 2>&1
  sleep 12
}

echo "TARGET,STREAMS,REP,STREAMS_OK,STREAMS_FAILED,ADDED_TTFT_P50,ADDED_TTFT_P99,ADDED_TTFT_P999,INTERTOK_P50,JITTER_P50,JITTER_P99,JITTER_P999" > "$OUT/streaming.csv"

measure() {
  target=$1; url=$2; extra=${3:-}
  for s in $STREAMS; do
    for rep in $(seq 1 "$REPS"); do
      f="$OUT/$target-$s-rep$rep.json"
      docker run --rm --network host --cpuset-cpus "$FORTIO_CPUSET" --ulimit nofile=1048576:1048576 \
        --user "$(id -u):$(id -g)" \
        -v "$OUT":/out streamload:dev -url "$url" -streams "$s" -duration "${DUR}s" \
        -tokens "$TOKENS" -ttft-ms "$TTFT" -cadence-ms "$CADENCE" -ramp-ms 5000 \
        $extra -label "$target-$s" -json "/out/$(basename $f)" >/dev/null 2>&1
      [ -f "$f" ] || { echo "$target,$s,$rep,ERR,ERR,,,,,,," >> "$OUT/streaming.csv"; continue; }
      jq -r --arg t "$target" --arg s "$s" --arg r "$rep" \
        '[$t,$s,$r,.streams_ok,.streams_failed,.added_ttft_ms.p50,.added_ttft_ms.p99,.added_ttft_ms.p99_9,
          .inter_token_ms.p50,.jitter_abs_ms.p50,.jitter_abs_ms.p99,.jitter_abs_ms.p99_9]|@csv' "$f" \
        | tr -d '"' >> "$OUT/streaming.csv"
    done
  done
}

echo "######## calibration: direct to backend ########"
measure direct   "http://127.0.0.1:8081/v1/chat/completions"
echo "######## plain proxy, plaintext ########"
start_gw plain.yaml
measure plain-http "http://127.0.0.1:4002/v1/chat/completions"
echo "######## plain proxy, TLS ########"
measure plain-tls  "https://127.0.0.1:4443/v1/chat/completions" "-insecure"
echo "######## AI middleware, plaintext ########"
start_gw aigw.yaml
measure aigw-http  "http://127.0.0.1:4002/v1/chat/completions"

docker rm -f perf-gov perf-llmmock >/dev/null 2>&1
echo "STREAMING_COMPLETE"
