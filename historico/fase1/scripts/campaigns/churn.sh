#!/usr/bin/env bash
# Benchmark 4, churn phase: does a config change drop in-flight streams?
#
# A three-minute agent stream must survive a route update. A gateway needing a restart to pick up a
# model or backend change kills those streams -- a correctness failure, not a performance one, and
# invisible in every throughput benchmark including our own.
#
# The config change is semantic (a rotating response-header value), not cosmetic: Traefik dedupes
# identical configurations, so a changed comment would produce no reload at all and the benchmark
# would silently measure nothing.
set -uo pipefail
cd ~/litellm-agw-perf
export PATH=$HOME/.local/bin:$PATH
set -a; . ./bench.env; set +a

DUR=${DUR:-60}; STREAMS=${STREAMS:-500}; TOKENS=${TOKENS:-512}
RATES=${RATES:-"0 10 100 1000"}
OUT=$PWD/results/churn; DYN=/tmp/churn-dyn
rm -rf "$OUT" "$DYN"; mkdir -p "$OUT" "$DYN"

write_cfg() {  # $1 = revision, produces a semantically different config each time
  cat > "$DYN/.tmp.yaml" <<EOF
http:
  routers:
    r:
      rule: "PathPrefix(\`/\`)"
      entryPoints: [llm]
      service: backend
      middlewares: [rev]
  services:
    backend:
      loadBalancer:
        servers: [{url: "http://127.0.0.1:8081"}]
  middlewares:
    rev:
      headers:
        customResponseHeaders:
          X-Config-Revision: "$1"
EOF
  mv "$DYN/.tmp.yaml" "$DYN/dyn.yaml"   # atomic: never let Traefik read a partial file
}

docker rm -f perf-churn perf-llmmock >/dev/null 2>&1
docker run -d --name perf-llmmock --network host --cpuset-cpus "$MOCK_CPUSET" --ulimit nofile=1048576:1048576 llmmock:dev >/dev/null
write_cfg 0
docker run -d --name perf-churn --network host --cpuset-cpus "$GATEWAY_CPUSET" --ulimit nofile=1048576:1048576 \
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
echo "  reload works? rev before=$(curl -s -D- -o /dev/null -m 5 "${FAST[@]}" -d '{}' http://127.0.0.1:4002/v1/chat/completions | grep -i x-config-revision | tr -d '\r')"
write_cfg 999; sleep 3
echo "  rev after  =$(curl -s -D- -o /dev/null -m 5 "${FAST[@]}" -d '{}' http://127.0.0.1:4002/v1/chat/completions | grep -i x-config-revision | tr -d '\r')"

echo "CHANGES_PER_MIN,STREAMS_OK,STREAMS_FAILED,DROP_RATE_PCT,ADDED_TTFT_P50,ADDED_TTFT_P99,JITTER_P99,RELOADS_APPLIED" > "$OUT/churn.csv"

for rate in $RATES; do
  echo "######## churn ${rate}/min ########"
  rev=1000
  if [ "$rate" != "0" ]; then
    interval=$(python3 -c "print(60/$rate)")
    ( end=$((SECONDS+DUR)); while (( SECONDS < end )); do rev=$((rev+1)); write_cfg "$rev"; sleep "$interval"; done ) &
    churn_pid=$!
  fi
  docker run --rm --network host --cpuset-cpus "$FORTIO_CPUSET" --ulimit nofile=1048576:1048576 \
    --user "$(id -u):$(id -g)" -v "$OUT":/out streamload:dev \
    -url http://127.0.0.1:4002/v1/chat/completions -streams "$STREAMS" -duration "${DUR}s" \
    -tokens "$TOKENS" -ttft-ms 250 -cadence-ms 25 -ramp-ms 3000 \
    -label "churn-$rate" -json "/out/churn-$rate.json" >/dev/null 2>&1
  [ "$rate" != "0" ] && { kill $churn_pid 2>/dev/null; wait $churn_pid 2>/dev/null; }
  applied=$(curl -s -D- -o /dev/null -m 5 "${FAST[@]}" -d '{}' http://127.0.0.1:4002/v1/chat/completions | grep -i x-config-revision | tr -d '\r' | awk '{print $2}')
  jq -r --arg r "$rate" --arg a "${applied:-?}" \
    '[$r,.streams_ok,.streams_failed,(.streams_failed/([.streams_ok+.streams_failed,1]|max)*100),
      .added_ttft_ms.p50,.added_ttft_ms.p99,.jitter_abs_ms.p99,$a]|@csv' "$OUT/churn-$rate.json" \
    | tr -d '"' >> "$OUT/churn.csv"
done

docker rm -f perf-churn perf-llmmock >/dev/null 2>&1
echo "CHURN_COMPLETE"
