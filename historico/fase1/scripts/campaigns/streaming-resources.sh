#!/usr/bin/env bash
# Benchmark 1 secondary metrics: RSS and CPU per 1,000 concurrent streams.
#
# The spec asks for these alongside latency; the first streaming run collected latency only.
# Normalising by stream count is what makes the figure survive a hardware dispute.
set -uo pipefail
cd ~/litellm-agw-perf
export PATH=$HOME/.local/bin:$PATH
set -a; . ./bench.env; set +a

REPS=${REPS:-2}; DUR=${DUR:-60}; STREAMS=${STREAMS:-"100 1000 5000"}
OUT=$PWD/results/streaming-resources; GOV=/tmp/gov
rm -rf "$OUT"; mkdir -p "$OUT"

docker rm -f perf-llmmock perf-gov >/dev/null 2>&1
docker run -d --name perf-llmmock --network host --cpuset-cpus "$MOCK_CPUSET" --ulimit nofile=1048576:1048576 llmmock:dev >/dev/null
sleep 2
# This runner originally had no readiness check, and a stale process holding :4002 meant the
# gateway exited with "address already in use" while the run continued and produced twelve rows of
# zeros. Every other runner aborts on that; this one now does too.
start_gw() {
  docker rm -f perf-gov >/dev/null 2>&1
  for i in $(seq 1 30); do
    ss -ltn 2>/dev/null | grep -q ':4002 ' || break
    sleep 1
  done
  docker run -d --name perf-gov --network host --cpuset-cpus "$GATEWAY_CPUSET" --ulimit nofile=1048576:1048576 \
    -v $PWD/configs/governance/static.yaml:/etc/traefik/traefik.yaml:ro \
    -v $PWD/configs/streaming/$1:/etc/traefik/dynamic.yaml:ro \
    -v $GOV/cert.pem:/etc/traefik/cert.pem:ro -v $GOV/key.pem:/etc/traefik/key.pem:ro \
    -v $HOME/.traefik-hub-token:/etc/traefik/hub-token:ro \
    ghcr.io/traefik/traefik-hub:v3.20.10 --configFile=/etc/traefik/traefik.yaml >/dev/null 2>&1
  local FAST=(-H "X-Mock-Tokens: 1" -H "X-Mock-TTFT-Ms: 0" -H "X-Mock-Cadence-Ms: 0")
  for i in $(seq 1 60); do
    c=$(curl -s -o /dev/null -m 3 -w "%{http_code}" "${FAST[@]}" -d '{}' http://127.0.0.1:4002/v1/chat/completions 2>/dev/null)
    [ "$c" = "200" ] && return 0
    sleep 1
  done
  echo "ABORT: gateway not serving for $1 (last=$c)"
  docker logs perf-gov 2>&1 | grep -iE "error" | tail -2
  return 1
}

echo "TARGET,STREAMS,REP,STREAMS_OK,AVG_CPU_PCT,PEAK_CPU_PCT,PEAK_MEM_MIB,CPU_PER_1K,MIB_PER_1K" > "$OUT/resources.csv"

measure() {
  target=$1; cfg=$2
  start_gw "$cfg" || return 1
  echo "######## $target ########"
  for s in $STREAMS; do
    for rep in $(seq 1 "$REPS"); do
      ./scripts/collect-metrics.sh $((DUR+3)) "$OUT/$target-$s-rep$rep.metrics.csv" 1 "perf-gov" & mp=$!
      docker run --rm --network host --cpuset-cpus "$FORTIO_CPUSET" --ulimit nofile=1048576:1048576 \
        --user "$(id -u):$(id -g)" -v "$OUT":/out streamload:dev \
        -url http://127.0.0.1:4002/v1/chat/completions -streams "$s" -duration "${DUR}s" \
        -tokens 512 -ttft-ms 250 -cadence-ms 25 -ramp-ms 5000 \
        -json "/out/$target-$s-rep$rep.json" >/dev/null 2>&1
      wait $mp 2>/dev/null
      st=$(./scripts/summarize-metrics.sh "$OUT/$target-$s-rep$rep.metrics.csv" | tail -1)
      acpu=$(echo "$st" | cut -d, -f3 | tr -d '%'); pcpu=$(echo "$st" | cut -d, -f4 | tr -d '%')
      pmem=$(echo "$st" | cut -d, -f6 | awk '{if ($0 ~ /GiB/) {gsub(/GiB/,""); print $0*1024} else {gsub(/MiB/,""); print $0+0}}')
      ok=$(jq -r '.streams_ok' "$OUT/$target-$s-rep$rep.json" 2>/dev/null || echo 0)
      per=$(python3 -c "print(f'{$acpu/($s/1000):.2f},{$pmem/($s/1000):.1f}')")
      echo "$target,$s,$rep,$ok,$acpu,$pcpu,$pmem,$per" >> "$OUT/resources.csv"
    done
  done
}
measure plain-http plain.yaml
measure aigw-http  aigw.yaml
docker rm -f perf-gov perf-llmmock >/dev/null 2>&1
echo "STREAMRES_COMPLETE"
