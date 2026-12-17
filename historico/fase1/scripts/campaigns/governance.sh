#!/usr/bin/env bash
# Benchmark 2: the cost of governance.
#
# Enables policy layers incrementally and records the marginal latency and CPU each one adds,
# against a genuine pass-through baseline re-run every time rather than quoted from elsewhere.
set -uo pipefail
cd ~/litellm-agw-perf
export PATH=$HOME/.local/bin:$PATH
set -a; . ./bench.env; set +a

REPS=${REPS:-5}
DUR=${DUR:-60}
QPS=${QPS:-2000}
CONNS=${CONNS:-32}
OUT=$PWD/results/governance
GOV=/tmp/gov
TOK=$(cat $GOV/token.txt)

rm -rf "$OUT"; mkdir -p "$OUT"

# Backend: no artificial think time. We are measuring the gateway, so the backend must not dominate.
docker rm -f perf-llmmock >/dev/null 2>&1
docker run -d --name perf-llmmock --network host --cpuset-cpus "$MOCK_CPUSET" \
  -e MOCK_TTFT_MS=0 -e MOCK_CADENCE_MS=0 -e MOCK_TOKENS=64 llmmock:dev >/dev/null
docker rm -f perf-redis >/dev/null 2>&1
docker run -d --name perf-redis --network host --cpuset-cpus "$MOCK_CPUSET" redis:7-alpine >/dev/null
sleep 3

# HDR is a global array so the header list reaches curl and fortio intact. Collapsing it to a
# string splits "Authorization: Bearer x" into separate words and curl reads the remainder as URLs.
HDR=()
start_layer() {
  docker rm -f perf-gov >/dev/null 2>&1
  docker run -d --name perf-gov --network host --cpuset-cpus "$GATEWAY_CPUSET" \
    -v $PWD/configs/governance/static.yaml:/etc/traefik/traefik.yaml:ro \
    -v $PWD/configs/governance/$1:/etc/traefik/dynamic.yaml:ro \
    -v $GOV/cert.pem:/etc/traefik/cert.pem:ro -v $GOV/key.pem:/etc/traefik/key.pem:ro \
    -v $HOME/.traefik-hub-token:/etc/traefik/hub-token:ro \
    ghcr.io/traefik/traefik-hub:v3.20.10 --configFile=/etc/traefik/traefik.yaml >/dev/null 2>&1
  local url=$2 c=""
  for i in $(seq 1 60); do
    c=$(curl -sk -o /dev/null -m 3 -w "%{http_code}" "${HDR[@]}" -d '{}' "$url" 2>/dev/null)
    [ "$c" = "200" ] && return 0
    sleep 1
  done
  echo "ABORT: layer $1 never served 200 (last=$c)"; return 1
}

echo "LAYER,REP,QPS,P50_MS,P90_MS,P99_MS,P999_MS,AVG_CPU,PEAK_CPU" > "$OUT/layers.csv"

run_layer() {
  name=$1; cfg=$2; url=$3; shift 3
  HDR=("$@")
  echo "######## $name ########"
  start_layer "$cfg" "$url" || return 1
  for rep in $(seq 0 "$REPS"); do          # rep 0 is a discarded warmup
    ./scripts/collect-metrics.sh $((DUR+3)) "$OUT/$name-rep$rep.metrics.csv" 1 "perf-gov" &
    mp=$!
    fortio load -quiet -json "$OUT/$name-rep$rep.json" \
      -qps "$QPS" -t "${DUR}s" -c "$CONNS" -X POST -https-insecure \
      -H "Content-Type: application/json" "${HDR[@]}" \
      -payload '{"model":"gpt-3.5-turbo","messages":[{"role":"user","content":"benchmark"}]}' \
      "$url" >/dev/null 2>&1
    wait $mp 2>/dev/null
    [ "$rep" = "0" ] && continue
    read -r p50 p90 p99 p999 <<<"$(jq -r '[.DurationHistogram.Percentiles[]|select(.Percentile==50 or .Percentile==90 or .Percentile==99 or .Percentile==99.9).Value]|map(.*1000)|@tsv' "$OUT/$name-rep$rep.json")"
    stats=$(./scripts/summarize-metrics.sh "$OUT/$name-rep$rep.metrics.csv" | tail -1)
    echo "$name,$rep,$QPS,$p50,$p90,$p99,$p999,$(echo "$stats"|cut -d, -f3),$(echo "$stats"|cut -d, -f4)" >> "$OUT/layers.csv"
  done
}

run_layer L0-passthrough L0-passthrough.yaml "http://127.0.0.1:4002/v1/chat/completions"
run_layer L1-tls         L1-tls.yaml         "https://127.0.0.1:4443/v1/chat/completions"
run_layer L2-jwt         L2-jwt.yaml         "https://127.0.0.1:4443/v1/chat/completions" -H "Authorization: Bearer $TOK"
run_layer L3-ratelimit   L3-ratelimit.yaml   "https://127.0.0.1:4443/v1/chat/completions" -H "Authorization: Bearer $TOK"

docker rm -f perf-gov perf-llmmock perf-redis >/dev/null 2>&1
echo "GOVERNANCE_COMPLETE"
