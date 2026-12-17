#!/usr/bin/env bash
# Benchmark 2, guard layers: the serial-versus-parallel sub-experiment.
#
# The claim under test: guards run serially cost the SUM of their latencies, run in parallel they
# cost the MAX. The guard backend has a known fixed think time, so guard inference is separated
# from gateway plumbing by construction rather than by estimation.
set -uo pipefail
cd ~/litellm-agw-perf
export PATH=$HOME/.local/bin:$PATH
set -a; . ./bench.env; set +a

REPS=${REPS:-5}; DUR=${DUR:-60}; QPS=${QPS:-200}; CONNS=${CONNS:-64}
GUARD_MS=${GUARD_MS:-50}
OUT=$PWD/results/guards; GOV=/tmp/gov; TOK=$(cat $GOV/token.txt)
rm -rf "$OUT"; mkdir -p "$OUT"

docker rm -f perf-llmmock perf-guard >/dev/null 2>&1
docker run -d --name perf-llmmock --network host --cpuset-cpus "$MOCK_CPUSET" \
  -e MOCK_TTFT_MS=0 -e MOCK_CADENCE_MS=0 -e MOCK_TOKENS=64 llmmock:dev >/dev/null
# Guard service: fixed, known think time. Everything above this is gateway.
docker run -d --name perf-guard --network host --cpuset-cpus "$MOCK_CPUSET" \
  -e PORT=8082 -e MOCK_TTFT_MS=$GUARD_MS -e MOCK_CADENCE_MS=0 -e MOCK_TOKENS=1 llmmock:dev >/dev/null
sleep 3

echo "CONFIG,REP,QPS,P50_MS,P90_MS,P99_MS,P999_MS,AVG_CPU,PEAK_CPU,GUARD_MS" > "$OUT/guards.csv"

run() {
  name=$1; cfg=$2
  echo "######## $name ########"
  docker rm -f perf-gov >/dev/null 2>&1
  docker run -d --name perf-gov --network host --cpuset-cpus "$GATEWAY_CPUSET" \
    -v $PWD/configs/governance/static.yaml:/etc/traefik/traefik.yaml:ro \
    -v $PWD/configs/governance/$cfg:/etc/traefik/dynamic.yaml:ro \
    -v $GOV/cert.pem:/etc/traefik/cert.pem:ro -v $GOV/key.pem:/etc/traefik/key.pem:ro \
    -v $HOME/.traefik-hub-token:/etc/traefik/hub-token:ro \
    ghcr.io/traefik/traefik-hub:v3.20.10 --configFile=/etc/traefik/traefik.yaml >/dev/null 2>&1
  for i in $(seq 1 60); do
    c=$(curl -sk -o /dev/null -m 20 -w "%{http_code}" -H "Authorization: Bearer $TOK" -d '{}' https://127.0.0.1:4443/v1/chat/completions 2>/dev/null)
    [ "$c" = "200" ] && break; sleep 1
  done
  [ "$c" = "200" ] || { echo "ABORT: $name never served 200 (last=$c)"; return 1; }
  for rep in $(seq 0 "$REPS"); do
    ./scripts/collect-metrics.sh $((DUR+3)) "$OUT/$name-rep$rep.metrics.csv" 1 "perf-gov" & mp=$!
    fortio load -quiet -json "$OUT/$name-rep$rep.json" -qps "$QPS" -t "${DUR}s" -c "$CONNS" \
      -X POST -https-insecure -H "Content-Type: application/json" -H "Authorization: Bearer $TOK" \
      -payload '{"model":"gpt-3.5-turbo","messages":[{"role":"user","content":"benchmark"}]}' \
      "https://127.0.0.1:4443/v1/chat/completions" >/dev/null 2>&1
    wait $mp 2>/dev/null
    [ "$rep" = "0" ] && continue
    read -r p50 p90 p99 p999 <<<"$(jq -r '[.DurationHistogram.Percentiles[]|select(.Percentile==50 or .Percentile==90 or .Percentile==99 or .Percentile==99.9).Value]|map(.*1000)|@tsv' "$OUT/$name-rep$rep.json")"
    s=$(./scripts/summarize-metrics.sh "$OUT/$name-rep$rep.metrics.csv" | tail -1)
    echo "$name,$rep,$QPS,$p50,$p90,$p99,$p999,$(echo "$s"|cut -d, -f3),$(echo "$s"|cut -d, -f4),$GUARD_MS" >> "$OUT/guards.csv"
  done
}

run G0-noguard        G0-noguard.yaml
run G1-serial         G1-guards-serial.yaml
run G2-parallel       G2-guards-parallel.yaml

docker rm -f perf-gov perf-llmmock perf-guard >/dev/null 2>&1
echo "GUARDS_COMPLETE"
