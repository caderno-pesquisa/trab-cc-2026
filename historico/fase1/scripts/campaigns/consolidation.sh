#!/usr/bin/env bash
# Benchmark 3: stack consolidation.
#
# Composed three-hop stack against one consolidated binary at published feature parity
# (docs/consolidation-parity.md), both given the SAME total core budget. CPU and RSS are summed
# across every component, because a three-process stack that is individually cheap can still cost
# more in total, and the total is what a customer pays for.
set -uo pipefail
cd ~/litellm-agw-perf
export PATH=$HOME/.local/bin:$PATH
set -a; . ./bench.env; set +a

REPS=${REPS:-5}; DUR=${DUR:-60}; QPS=${QPS:-2000}; CONNS=${CONNS:-32}
OUT=$PWD/results/consolidation; GOV=/tmp/gov; TOK=$(cat $GOV/token.txt)
rm -rf "$OUT"; mkdir -p "$OUT"
HUB=ghcr.io/traefik/traefik-hub:v3.20.10

cleanup() { docker rm -f perf-nginx perf-apigw perf-aiproxy perf-consol perf-llmmock >/dev/null 2>&1; }
cleanup
docker run -d --name perf-llmmock --network host --cpuset-cpus "$MOCK_CPUSET" \
  -e MOCK_TTFT_MS=0 -e MOCK_CADENCE_MS=0 -e MOCK_TOKENS=64 llmmock:dev >/dev/null
sleep 2

wait200() {
  for i in $(seq 1 60); do
    c=$(curl -sk -o /dev/null -m 3 -w "%{http_code}" -H "Authorization: Bearer $TOK" \
        -H "Content-Type: application/json" -d '{"model":"gpt-3.5-turbo","messages":[{"role":"user","content":"x"}]}' \
        "$1" 2>/dev/null)
    [ "$c" = "200" ] && return 0; sleep 1
  done
  echo "  never served 200 (last=$c)"; return 1
}

start_A() {
  cleanup_gw() { docker rm -f perf-nginx perf-apigw perf-aiproxy perf-consol >/dev/null 2>&1; }
  cleanup_gw
  docker run -d --name perf-aiproxy --network host --cpuset-cpus "$GATEWAY_CPUSET" \
    -v $PWD/configs/consolidation/A-aiproxy.yaml:/app/config.yaml:ro \
    "$AGW_IMAGE" -f /app/config.yaml >/dev/null 2>&1
  docker run -d --name perf-apigw --network host --cpuset-cpus "$GATEWAY_CPUSET" \
    -v $PWD/configs/consolidation/A-static.yaml:/etc/traefik/traefik.yaml:ro \
    -v $PWD/configs/consolidation/A-apigw.yaml:/etc/traefik/dynamic.yaml:ro \
    -v $HOME/.traefik-hub-token:/etc/traefik/hub-token:ro \
    "$HUB" --configFile=/etc/traefik/traefik.yaml >/dev/null 2>&1
  docker run -d --name perf-nginx --network host --cpuset-cpus "$GATEWAY_CPUSET" \
    -v $PWD/configs/consolidation/A-nginx.conf:/etc/nginx/nginx.conf:ro \
    -v $GOV/cert.pem:/etc/nginx/cert.pem:ro -v $GOV/key.pem:/etc/nginx/key.pem:ro \
    nginx:1.27-alpine >/dev/null 2>&1
  sleep 14
}

start_B() {
  docker rm -f perf-nginx perf-apigw perf-aiproxy perf-consol >/dev/null 2>&1
  docker run -d --name perf-consol --network host --cpuset-cpus "$GATEWAY_CPUSET" \
    -v $PWD/configs/governance/static.yaml:/etc/traefik/traefik.yaml:ro \
    -v $PWD/configs/consolidation/B-consolidated.yaml:/etc/traefik/dynamic.yaml:ro \
    -v $GOV/cert.pem:/etc/traefik/cert.pem:ro -v $GOV/key.pem:/etc/traefik/key.pem:ro \
    -v $HOME/.traefik-hub-token:/etc/traefik/hub-token:ro \
    "$HUB" --configFile=/etc/traefik/traefik.yaml >/dev/null 2>&1
  sleep 14
}

echo "TOPOLOGY,REP,HOPS,PROCS,P50_MS,P90_MS,P99_MS,P999_MS,TOTAL_AVG_CPU,TOTAL_PEAK_CPU,TOTAL_PEAK_MEM_MIB" > "$OUT/consolidation.csv"

measure() {
  topo=$1; url=$2; hops=$3; conts=$4
  echo "######## $topo ($hops hops) ########"
  wait200 "$url" || return 1
  for rep in $(seq 0 "$REPS"); do
    ./scripts/collect-metrics.sh $((DUR+3)) "$OUT/$topo-rep$rep.metrics.csv" 1 "$conts" & mp=$!
    fortio load -quiet -allow-initial-errors -json "$OUT/$topo-rep$rep.json" \
      -qps "$QPS" -t "${DUR}s" -c "$CONNS" -X POST -https-insecure \
      -H "Content-Type: application/json" -H "Authorization: Bearer $TOK" \
      -payload '{"model":"gpt-3.5-turbo","messages":[{"role":"user","content":"benchmark"}]}' \
      "$url" >/dev/null 2>&1
    wait $mp 2>/dev/null
    [ "$rep" = "0" ] && continue
    read -r p50 p90 p99 p999 <<<"$(jq -r '[.DurationHistogram.Percentiles[]|select(.Percentile==50 or .Percentile==90 or .Percentile==99 or .Percentile==99.9).Value]|map(.*1000)|@tsv' "$OUT/$topo-rep$rep.json")"
    # Sum across every component of the topology -- the number a customer provisions for.
    read -r acpu pcpu pmem <<<"$(./scripts/summarize-metrics.sh "$OUT/$topo-rep$rep.metrics.csv" \
      | tail -n +2 | awk -F, '{a+=$3+0; p+=$4+0; m+=($6 ~ /GiB/ ? $6*1024 : $6)+0} END{print a, p, m}')"
    procs=$(echo "$conts" | tr ',' '\n' | wc -l | tr -d ' ')
    echo "$topo,$rep,$hops,$procs,$p50,$p90,$p99,$p999,$acpu,$pcpu,$pmem" >> "$OUT/consolidation.csv"
  done
}

start_A; measure A-composed     "https://127.0.0.1:4443/v1/chat/completions" 3 "perf-nginx,perf-apigw,perf-aiproxy"
start_B; measure B-consolidated "https://127.0.0.1:4443/v1/chat/completions" 1 "perf-consol"

cleanup
echo "CONSOLIDATION_COMPLETE"
