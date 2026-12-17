#!/usr/bin/env bash
# Benchmark 4, soak phase: 24 hours at fixed streaming load.
#
# Looking for what only appears past the twelve-hour mark: RSS slope, descriptor and goroutine
# growth, p99 drift. Worth knowing whether or not the result is ever published.
#
# Run in windows rather than one 24h client process: a single process accumulating per-token
# samples for a day would itself exhaust memory and we would be measuring the instrument.
set -uo pipefail
cd ~/litellm-agw-perf
export PATH=$HOME/.local/bin:$PATH
set -a; . ./bench.env; set +a

HOURS=${HOURS:-24}; WINDOW=${WINDOW:-600}; STREAMS=${STREAMS:-2000}
OUT=$PWD/results/soak; DYN=/tmp/soak-dyn
rm -rf "$OUT" "$DYN"; mkdir -p "$OUT" "$DYN"

cat > "$DYN/dyn.yaml" <<EOF
http:
  routers:
    r: {rule: "PathPrefix(\`/\`)", entryPoints: [llm], service: backend}
  services:
    backend: {loadBalancer: {servers: [{url: "http://127.0.0.1:8081"}]}}
EOF

docker rm -f perf-soak perf-llmmock >/dev/null 2>&1
docker run -d --name perf-llmmock --network host --cpuset-cpus "$MOCK_CPUSET" --ulimit nofile=1048576:1048576 llmmock:dev >/dev/null
docker run -d --name perf-soak --network host --cpuset-cpus "$GATEWAY_CPUSET" --ulimit nofile=1048576:1048576 \
  -v $PWD/configs/churn/static.yaml:/etc/traefik/traefik.yaml:ro \
  -v $DYN:/etc/traefik/dyn:ro \
  -v $HOME/.traefik-hub-token:/etc/traefik/hub-token:ro \
  ghcr.io/traefik/traefik-hub:v3.20.10 --configFile=/etc/traefik/traefik.yaml >/dev/null 2>&1
FAST=(-H "X-Mock-Tokens: 1" -H "X-Mock-TTFT-Ms: 0" -H "X-Mock-Cadence-Ms: 0")
for i in $(seq 1 60); do
  c=$(curl -s -o /dev/null -m 3 -w "%{http_code}" "${FAST[@]}" -d '{}' http://127.0.0.1:4002/v1/chat/completions)
  [ "$c" = "200" ] && break; sleep 1
done
[ "$c" = "200" ] || { echo "ABORT: gateway not serving"; exit 1; }

# Continuous resource sampling for the whole soak, independent of the load windows.
./scripts/collect-metrics.sh $((HOURS*3600+120)) "$OUT/resources.csv" 60 "perf-soak,perf-llmmock" &

echo "WINDOW,ELAPSED_H,STREAMS_OK,STREAMS_FAILED,ADDED_TTFT_P50,ADDED_TTFT_P99,ADDED_TTFT_P999,JITTER_P99,RSS_MIB,GOROUTINES_PROXY" > "$OUT/soak.csv"
windows=$(( HOURS*3600 / WINDOW ))
start=$SECONDS
for w in $(seq 1 "$windows"); do
  docker run --rm --network host --cpuset-cpus "$FORTIO_CPUSET" --ulimit nofile=1048576:1048576 \
    --user "$(id -u):$(id -g)" -v "$OUT":/out streamload:dev \
    -url http://127.0.0.1:4002/v1/chat/completions -streams "$STREAMS" -duration "${WINDOW}s" \
    -tokens 512 -ttft-ms 250 -cadence-ms 25 -ramp-ms 5000 \
    -label "soak-w$w" -json "/out/w$w.json" >/dev/null 2>&1
  rss=$(docker stats --no-stream --format '{{.MemUsage}}' perf-soak 2>/dev/null | awk '{print $1}')
  el=$(python3 -c "print(f'{($SECONDS-$start)/3600:.2f}')")
  [ -f "$OUT/w$w.json" ] && jq -r --arg w "$w" --arg e "$el" --arg r "${rss:-?}" \
    '[$w,$e,.streams_ok,.streams_failed,.added_ttft_ms.p50,.added_ttft_ms.p99,.added_ttft_ms.p99_9,.jitter_abs_ms.p99,$r,""]|@csv' \
    "$OUT/w$w.json" | tr -d '"' >> "$OUT/soak.csv"
  rm -f "$OUT/w$w.json"
done
docker rm -f perf-soak perf-llmmock >/dev/null 2>&1
echo "SOAK_COMPLETE"
