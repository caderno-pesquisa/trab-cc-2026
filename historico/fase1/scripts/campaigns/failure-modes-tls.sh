#!/usr/bin/env bash
# Benchmark 5: failure modes.
#
# What the gateway does when the upstream is slow, erroring, resetting or trickling -- and whether
# it contains the damage or amplifies it. Retry amplification is the failure to look for: a gateway
# that retries aggressively hides upstream errors from the client while multiplying upstream load,
# converting a partial outage into a full one.
#
# Measurable here only because the backend counts what it actually received, so client-observed
# requests can be compared against backend-observed requests.
set -uo pipefail
cd ~/litellm-agw-perf
export PATH=$HOME/.local/bin:$PATH
set -a; . ./bench.env; set +a

REPS=${REPS:-3}; DUR=${DUR:-30}; QPS=${QPS:-500}; CONNS=${CONNS:-32}
OUT=$PWD/results/failure-modes-tls; GOV=/tmp/gov
rm -rf "$OUT"; mkdir -p "$OUT"

docker rm -f perf-llmmock perf-gov >/dev/null 2>&1
docker run -d --name perf-llmmock --network host --cpuset-cpus "$MOCK_CPUSET" \
  -e MOCK_TTFT_MS=0 -e MOCK_CADENCE_MS=0 -e MOCK_TOKENS=64 llmmock:dev >/dev/null
docker run -d --name perf-gov --network host --cpuset-cpus "$GATEWAY_CPUSET" \
  -v $PWD/configs/governance/static.yaml:/etc/traefik/traefik.yaml:ro \
  -v $PWD/configs/streaming/aigw.yaml:/etc/traefik/dynamic.yaml:ro \
  -v $GOV/cert.pem:/etc/traefik/cert.pem:ro -v $GOV/key.pem:/etc/traefik/key.pem:ro \
  -v $HOME/.traefik-hub-token:/etc/traefik/hub-token:ro \
  ghcr.io/traefik/traefik-hub:v3.20.10 --configFile=/etc/traefik/traefik.yaml >/dev/null
for i in $(seq 1 60); do
  c=$(curl -sk -o /dev/null -m 3 -w "%{http_code}" -d '{}' https://127.0.0.1:4443/v1/chat/completions)
  [ "$c" = "200" ] && break; sleep 1
done
[ "$c" = "200" ] || { echo "ABORT: gateway not serving"; exit 1; }

echo "FAULT,RATE,REP,CLIENT_OK,CLIENT_ERR,CLIENT_ERR_PCT,BACKEND_REQS,AMPLIFICATION,P50_MS,P99_MS,P999_MS" > "$OUT/faults.csv"

run_fault() {
  fault=$1; rate=$2
  echo "######## fault=$fault rate=$rate ########"
  for rep in $(seq 1 "$REPS"); do
    curl -s http://127.0.0.1:8081/stats/reset >/dev/null
    hdr=()
    [ "$fault" != "none" ] && hdr=(-H "X-Mock-Fault: $fault" -H "X-Mock-Fault-Rate: $rate")
    fortio load -quiet -allow-initial-errors -json "$OUT/$fault-$rate-rep$rep.json" \
      -qps "$QPS" -t "${DUR}s" -c "$CONNS" -X POST -https-insecure \
      -H "Content-Type: application/json" "${hdr[@]}" \
      -payload '{"model":"gpt-3.5-turbo","messages":[{"role":"user","content":"x"}]}' \
      https://127.0.0.1:4443/v1/chat/completions >/dev/null 2>&1
    backend=$(curl -s http://127.0.0.1:8081/stats | jq -r .requests)
    j="$OUT/$fault-$rate-rep$rep.json"
    ok=$(jq -r '.RetCodes."200" // 0' "$j")
    tot=$(jq -r '[.RetCodes[]]|add // 0' "$j")
    err=$((tot - ok))
    pct=$(python3 -c "print(f'{$err/max($tot,1)*100:.2f}')")
    amp=$(python3 -c "print(f'{$backend/max($tot,1):.3f}')")
    read -r p50 p99 p999 <<<"$(jq -r '[.DurationHistogram.Percentiles[]|select(.Percentile==50 or .Percentile==99 or .Percentile==99.9).Value]|map(.*1000)|@tsv' "$j")"
    echo "$fault,$rate,$rep,$ok,$err,$pct,$backend,$amp,$p50,$p99,$p999" >> "$OUT/faults.csv"
  done
}

run_fault none    0
run_fault status  0.1
run_fault status  0.5
run_fault latency 0.1
run_fault reset   0.1

# Recovery: fault for one window, then clear it and measure how quickly healthy service returns.
echo "######## recovery ########"
curl -s http://127.0.0.1:8081/stats/reset >/dev/null
fortio load -quiet -allow-initial-errors -json "$OUT/recovery-during.json" -qps "$QPS" -t 20s -c "$CONNS" -X POST -https-insecure \
  -H "Content-Type: application/json" -H "X-Mock-Fault: status" -H "X-Mock-Fault-Rate: 1" \
  -payload '{}' https://127.0.0.1:4443/v1/chat/completions >/dev/null 2>&1
fortio load -quiet -allow-initial-errors -json "$OUT/recovery-after.json" -qps "$QPS" -t 20s -c "$CONNS" -X POST -https-insecure \
  -H "Content-Type: application/json" \
  -payload '{}' https://127.0.0.1:4443/v1/chat/completions >/dev/null 2>&1
echo "recovery_during_ok=$(jq -r '.RetCodes."200" // 0' "$OUT/recovery-during.json")" >> "$OUT/recovery.txt"
echo "recovery_after_ok=$(jq -r '.RetCodes."200" // 0' "$OUT/recovery-after.json")" >> "$OUT/recovery.txt"
echo "recovery_after_p99_ms=$(jq -r '[.DurationHistogram.Percentiles[]|select(.Percentile==99).Value]|.[0]*1000' "$OUT/recovery-after.json")" >> "$OUT/recovery.txt"

docker rm -f perf-gov perf-llmmock >/dev/null 2>&1
echo "FAILUREMODES_TLS_COMPLETE"
