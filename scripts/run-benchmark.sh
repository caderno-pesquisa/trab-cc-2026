#!/usr/bin/env bash
# Adaptado para distribuição acadêmica em dezembro de 2026; ver PROVENANCE.md.
# Run one isolated trial for each requested target. Use run-repeated.sh for a campaign.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
. "${ROOT}/scripts/benchmark-common.sh"
cd "${ROOT}"
acquire_benchmark_lock
RESULTS_DIR="${RESULTS_DIR:-${ROOT}/results}"
PAYLOAD_SIZES="${PAYLOAD_SIZES:-1024}"
CONNECTIONS="${CONNECTIONS:-32}"
QPS="${QPS:-0}"
DURATION="${DURATION:-60}"
TOOL="${TOOL:-fortio}"
LITELLM_WORKERS="${LITELLM_WORKERS:-}"
API_FORMAT="${API_FORMAT:-openai}"
COMPOSE_FILE="${COMPOSE_FILE:-${ROOT}/docker-compose.yml}"
FORTIO_TASKSET="${FORTIO_TASKSET:-}"
TARGET_WARMUP_SECONDS="${TARGET_WARMUP_SECONDS:-10}"
TARGET_COOLDOWN_SECONDS="${TARGET_COOLDOWN_SECONDS:-0}"
MIN_METRIC_SAMPLES="${MIN_METRIC_SAMPLES:-5}"
MAX_LOG_BYTES_PER_REQUEST="${MAX_LOG_BYTES_PER_REQUEST:-1}"
SKIP_UP=false
SKIP_DOWN=false

usage() {
  cat <<EOF
Usage: $(basename "$0") [options]

Runs one isolated trial per target against the fixed-response mock backend. Only the target under
test is running during its warmup and measured window.

Options:
  -s, --payload-sizes   One content size in characters (default: 1024)
  -c, --connections     Concurrent connections (default: 32)
  -q, --qps             Target QPS; 0 is unpaced throughput at this concurrency (default: 0)
  -d, --duration        Measured duration in seconds (default: 60)
  -t, --tool            Must be fortio for the publishable Phase 1 lane
  -w, --workers         LiteLLM worker count
  -a, --api             openai or anthropic
  --skip-up             Reuse an already-running mock server
  --skip-down           Leave the mock server running for the next repetition
  -h, --help            Show this help

Environment:
  TARGETS               Ordered targets (default: litellm agentgateway)
  TARGET_WARMUP_SECONDS Per-target discarded warmup (default: 10)
  TARGET_COOLDOWN_SECONDS Idle time after stopping the prior target (default: 0)
  MOCK_SERVER_ENV_FILE  Stable env file reused across repetitions
EOF
}

while (( $# )); do
  case "$1" in
    -s|--payload-sizes) PAYLOAD_SIZES="$2"; shift 2 ;;
    -c|--connections) CONNECTIONS="$2"; shift 2 ;;
    -q|--qps) QPS="$2"; shift 2 ;;
    -d|--duration) DURATION="$2"; shift 2 ;;
    -t|--tool) TOOL="$2"; shift 2 ;;
    -w|--workers) LITELLM_WORKERS="$2"; shift 2 ;;
    -a|--api) API_FORMAT="$2"; shift 2 ;;
    --skip-up) SKIP_UP=true; shift ;;
    --skip-down) SKIP_DOWN=true; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown option: $1" >&2; usage; exit 2 ;;
  esac
done

case "${API_FORMAT}" in
  openai|anthropic) ;;
  *) echo "Invalid --api: ${API_FORMAT} (expected openai|anthropic)" >&2; exit 2 ;;
esac
[[ "${PAYLOAD_SIZES}" =~ ^[1-9][0-9]*$ ]] || {
  echo "Phase 1 accepts one positive payload size per invocation" >&2
  exit 2
}
[[ "${CONNECTIONS}" =~ ^[1-9][0-9]*$ ]] || { echo "connections must be positive" >&2; exit 2; }
[[ "${QPS}" =~ ^[0-9]+$ ]] || { echo "qps must be a non-negative integer" >&2; exit 2; }
[[ "${DURATION}" =~ ^[1-9][0-9]*$ ]] || { echo "duration must be positive" >&2; exit 2; }
[[ "${TARGET_WARMUP_SECONDS}" =~ ^[0-9]+$ ]] || { echo "warmup must be non-negative" >&2; exit 2; }
[[ "${TARGET_COOLDOWN_SECONDS}" =~ ^[0-9]+$ ]] || { echo "cooldown must be non-negative" >&2; exit 2; }
[[ "${MAX_LOG_BYTES_PER_REQUEST}" =~ ^[0-9]+([.][0-9]+)?$ ]] || {
  echo "MAX_LOG_BYTES_PER_REQUEST must be a non-negative number" >&2
  exit 2
}
[[ "${TOOL}" == "fortio" ]] || {
  echo "The publishable Phase 1 lane is pinned to fortio; got ${TOOL}" >&2
  exit 2
}

need_cmd() {
  command -v "$1" >/dev/null 2>&1 || { echo "Missing required command: $1" >&2; exit 1; }
}
for cmd in docker fortio jq curl column awk python3 sha256sum; do need_cmd "${cmd}"; done

if [[ -z "${LITELLM_WORKERS}" ]]; then
  LITELLM_WORKERS="$(nproc)"
fi
[[ "${LITELLM_WORKERS}" =~ ^[1-9][0-9]*$ ]] || { echo "workers must be positive" >&2; exit 2; }
export LITELLM_WORKERS API_FORMAT PAYLOAD_SIZES CONNECTIONS QPS DURATION TOOL COMPOSE_FILE
export MAX_LOG_BYTES_PER_REQUEST

RUN_ID="$(date -u +%Y%m%d-%H%M%S)"
RUN_DIR="${RESULTS_DIR}/${RUN_ID}"
mkdir -p "${RESULTS_DIR}"
mkdir "${RUN_DIR}"

size="${PAYLOAD_SIZES}"
if [[ "${API_FORMAT}" == "anthropic" ]]; then
  request_path="/v1/messages"
  request_file="${ROOT}/payloads/req-anthropic-${size}.json"
  response_file="${ROOT}/payloads/resp-anthropic-${size}.json"
else
  request_path="/v1/chat/completions"
  request_file="${ROOT}/payloads/req-${size}.json"
  response_file="${ROOT}/payloads/resp-${size}.json"
fi

active_container=""
metrics_pid=""
cleanup() {
  if [[ -n "${metrics_pid}" ]]; then
    kill "${metrics_pid}" >/dev/null 2>&1 || true
    wait "${metrics_pid}" >/dev/null 2>&1 || true
  fi
  stop_gateways || true
  if [[ "${SKIP_DOWN}" != "true" ]]; then
    remove_benchmark_containers perf-mock-server || true
  fi
}
finish() {
  local status=$?
  trap - EXIT
  cleanup
  printf 'exit_status=%s\n' "${status}" > "${RUN_DIR}/run-status.txt"
  exit "${status}"
}
trap finish EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

if [[ "${SKIP_UP}" != "true" ]]; then
  cleanup
  if [[ "${REUSE_PAYLOADS:-false}" != true ]]; then
    "${ROOT}/scripts/generate-payloads.sh" "${size}" "${API_FORMAT}"
  fi
  mock_env="${MOCK_SERVER_ENV_FILE:-${RUN_DIR}/mock-server-${size}.env}"
  "${ROOT}/scripts/write-mock-server-env.sh" "${response_file}" "${mock_env}"
  export MOCK_SERVER_ENV_FILE="${mock_env}"
  docker compose -f "${COMPOSE_FILE}" up -d --no-deps mock-server
else
  [[ -f "${request_file}" && -f "${response_file}" ]] || {
    echo "Missing payloads while --skip-up is set" >&2
    exit 1
  }
  [[ "$(docker inspect -f '{{.State.Running}}' perf-mock-server 2>/dev/null || true)" == "true" ]] || {
    echo "--skip-up was set but perf-mock-server is not running" >&2
    exit 1
  }
fi

"${ROOT}/scripts/wait-for-urls.sh" 60 "http://127.0.0.1:8081/"
target=direct
target_details direct
probe_response "${RUN_DIR}/mock-response.json" "${RUN_DIR}/mock-response.headers"
cp "${request_file}" "${RUN_DIR}/request.json"
cp "${response_file}" "${RUN_DIR}/response.json"
"${ROOT}/scripts/capture-provenance.sh" "${RUN_DIR}/provenance.txt"

latency_summary="${RUN_DIR}/latency.csv"
echo "DEST,CLIENT,QPS,CONS,DUR,PAYLOAD,SUCCESS,THROUGHPUT,P50,P90,P99" > "${latency_summary}"
resource_summary="${RUN_DIR}/resources.csv"
echo "PAYLOAD,PHASE,CONTAINER,SAMPLES,AVG_CPU%,PEAK_CPU%,AVG_MEM,PEAK_MEM" > "${resource_summary}"
log_summary="${RUN_DIR}/request-log-growth.csv"
echo "TARGET,REQUESTS,LOG_BYTES_BEFORE,LOG_BYTES_AFTER,LOG_BYTES_ADDED,BYTES_PER_REQUEST" > "${log_summary}"

read -r -a load_prefix <<< "${FORTIO_TASKSET}"

run_load() {
  local target="$1" duration="$2" outdir="$3" csv_file="$4"
  local header_args=()
  if [[ "${API_FORMAT}" == "anthropic" ]]; then
    header_args+=(--header 'Anthropic-Version: 2023-06-01')
  fi
  mkdir -p "${outdir}"
  RESULTS_DIR="${outdir}" "${load_prefix[@]}" "${ROOT}/scripts/bt" \
    -d "${duration}" -c "${CONNECTIONS}" -q "${QPS}" -t fortio --csv --payload-content \
    "${header_args[@]}" \
    "${target_url}#${target}" < "${request_file}" | tee "${csv_file}"
}

validate_fortio() {
  local target="$1" json_file="$2" total success actual
  [[ -s "${json_file}" ]] || { echo "Missing Fortio JSON for ${target}" >&2; exit 1; }
  total="$(jq -r '.DurationHistogram.Count // 0' "${json_file}")"
  success="$(jq -r '.RetCodes["200"] // 0' "${json_file}")"
  actual="$(jq -r '.ActualQPS // 0' "${json_file}")"
  if [[ "${total}" -le 0 || "${success}" -ne "${total}" ]]; then
    echo "${target}: expected all requests to return 200; total=${total}, success=${success}" >&2
    jq '.RetCodes' "${json_file}" >&2
    exit 1
  fi
  if [[ "${QPS}" -gt 0 ]] && ! awk -v actual="${actual}" -v target="${QPS}" \
      'BEGIN { exit !(actual >= target * 0.98 && actual <= target * 1.02) }'; then
    echo "${target}: actual QPS ${actual} is outside +/-2% of requested ${QPS}" >&2
    exit 1
  fi
}

# Pin the load generator from the same cpuset validated by the campaign.
if [[ -n "${FORTIO_CPUSET:-}" ]]; then
  load_prefix=(taskset -c "${FORTIO_CPUSET}")
fi

targets="${TARGET_ORDER:-${TARGETS:-${GATEWAYS:-litellm agentgateway}}}"
echo "==> Run ${RUN_ID}; target order: ${targets}"

for target in ${targets}; do
  stop_gateways
  if [[ "${TARGET_COOLDOWN_SECONDS}" -gt 0 ]]; then
    sleep "${TARGET_COOLDOWN_SECONDS}"
  fi
  target_details "${target}"
  echo "==> Target: ${target}"

  if [[ -n "${service}" ]]; then
    docker compose -f "${COMPOSE_FILE}" up -d --no-deps "${service}"
    if ! "${ROOT}/scripts/wait-for-urls.sh" 300 "POST:${target_url}|${request_file}"; then
      docker inspect --format '{{json .State}}' "${active_container}" > "${RUN_DIR}/startup-${target}-inspect.json" 2>&1 || true
      docker logs --timestamps "${active_container}" > "${RUN_DIR}/startup-${target}.log" 2>&1 || true
      echo "${target} failed readiness; container diagnostics saved in ${RUN_DIR}" >&2
      exit 1
    fi
  fi
  probe_response "${RUN_DIR}/probe-${target}.json" "${RUN_DIR}/probe-${target}.headers"

  if [[ "${TARGET_WARMUP_SECONDS}" -gt 0 ]]; then
    run_load "${target}" "${TARGET_WARMUP_SECONDS}" \
      "${RUN_DIR}/warmup/${target}" "${RUN_DIR}/warmup/${target}.csv" >/dev/null
  fi

  # Capture per-process CPU time outside the load window to diagnose worker imbalance.
  docker top "${active_container}" -eo pid,ppid,comm,time,nlwp > "${RUN_DIR}/processes-${target}-before.txt"
  docker inspect "${active_container}" --format \
    '{{json .State}} {{json .Image}} {{json .HostConfig.CpusetCpus}} {{json .HostConfig.NetworkMode}}' \
    > "${RUN_DIR}/runtime-${target}.txt"
  # Explicit configured limits, not the host ceiling printed by docker stats.
  docker inspect "${active_container}" | jq '.[0] | {
    name: (.Name | ltrimstr("/")), image: .Image,
    cpuset: .HostConfig.CpusetCpus, memory_limit_bytes: .HostConfig.Memory,
    memory_swap_bytes: .HostConfig.MemorySwap, cpu_quota: .HostConfig.CpuQuota,
    cpu_period: .HostConfig.CpuPeriod, nano_cpus: .HostConfig.NanoCpus
  }' > "${RUN_DIR}/runtime-${target}-resources.json"
  if [[ -n "${GATEWAY_CPUSET:-}" && -n "${MOCK_CPUSET:-}" ]]; then
    expected_cpuset="${GATEWAY_CPUSET}"
    [[ "${target}" != direct ]] || expected_cpuset="${MOCK_CPUSET}"
    actual_cpuset="$(docker inspect -f '{{.HostConfig.CpusetCpus}}' "${active_container}")"
    [[ "${actual_cpuset}" == "${expected_cpuset}" ]] || {
      echo "${target}: running cpuset ${actual_cpuset} differs from ${expected_cpuset}" >&2
      exit 1
    }
  fi

  log_bytes_before=0
  if [[ -n "${service}" ]]; then
    log_bytes_before="$(docker logs "${active_container}" 2>&1 | wc -c | tr -d ' ')"
  fi

  metrics_file="${RUN_DIR}/metrics-${size}-${target}.csv"
  metrics_containers="${active_container}"
  expected_resource_rows=1
  if [[ "${active_container}" != "perf-mock-server" ]]; then
    metrics_containers+=",perf-mock-server"
    expected_resource_rows=2
  fi
  # Keep a watchdog margin for Fortio startup and its final in-flight requests.
  # summarize-metrics.sh excludes snapshots outside Fortio's recorded measurement window.
  "${ROOT}/scripts/collect-metrics.sh" "$((DURATION + 30))" "${metrics_file}" 1 "${metrics_containers}" &
  metrics_pid=$!

  latency_file="${RUN_DIR}/latency-${size}-${target}.csv"
  run_load "${target}" "${DURATION}" "${RUN_DIR}" "${latency_file}"

  if ! kill -0 "${metrics_pid}" 2>/dev/null; then
    wait "${metrics_pid}" || true
    metrics_pid=""
    echo "resource collector exited before the Fortio window completed" >&2
    exit 1
  fi
  kill -TERM "${metrics_pid}"
  if ! wait "${metrics_pid}"; then
    metrics_pid=""
    echo "resource collector failed" >&2
    exit 1
  fi
  metrics_pid=""

  docker top "${active_container}" -eo pid,ppid,comm,time,nlwp > "${RUN_DIR}/processes-${target}-after.txt"
  validate_fortio "${target}" "${RUN_DIR}/fortio-${target}.json"
  if [[ -n "${service}" ]]; then
    measured_requests="$(jq -r '.RetCodes["200"] // 0' "${RUN_DIR}/fortio-${target}.json")"
    log_bytes_after="$(docker logs "${active_container}" 2>&1 | wc -c | tr -d ' ')"
    if (( log_bytes_after < log_bytes_before )); then
      echo "${target}: container log size decreased during measurement; log rotation makes logging parity unverifiable" >&2
      exit 1
    fi
    log_bytes_added=$((log_bytes_after - log_bytes_before))
    bytes_per_request="$(awk -v bytes="${log_bytes_added}" -v requests="${measured_requests}" \
      'BEGIN { if (requests == 0) print "inf"; else printf "%.6f", bytes / requests }')"
    printf '%s,%s,%s,%s,%s,%s\n' "${target}" "${measured_requests}" \
      "${log_bytes_before}" "${log_bytes_after}" "${log_bytes_added}" "${bytes_per_request}" \
      >> "${log_summary}"
    if ! awk -v actual="${bytes_per_request}" -v maximum="${MAX_LOG_BYTES_PER_REQUEST}" \
        'BEGIN { exit !(actual <= maximum) }'; then
      docker logs --tail 30 "${active_container}" > "${RUN_DIR}/${target}-request-log-sample.log" 2>&1 || true
      echo "${target}: container logs grew ${bytes_per_request} bytes/request; maximum is ${MAX_LOG_BYTES_PER_REQUEST}" >&2
      exit 1
    fi
  fi
  tail -n +2 "${latency_file}" >> "${latency_summary}"

  metrics_aggregate="${RUN_DIR}/metrics-${size}-${target}-summary.txt"
  "${ROOT}/scripts/summarize-metrics.sh" "${metrics_file}" "${RUN_DIR}/fortio-${target}.json" | tee "${metrics_aggregate}"
  awk -F, -v payload="${size}" -v phase="${target}" -v min="${MIN_METRIC_SAMPLES}" \
      -v expected="${expected_resource_rows}" '
    NR == 1 { next }
    $2 < min { printf "%s has only %s resource samples (minimum %s)\n", $1, $2, min > "/dev/stderr"; bad=1 }
    { print payload "," phase "," $0; seen++ }
    END {
      if (seen != expected) {
        printf "%s has %s resource rows (expected %s)\n", phase, seen + 0, expected > "/dev/stderr"
        bad=1
      }
      exit bad
    }
  ' "${metrics_aggregate}" >> "${resource_summary}"

  if [[ -n "${service}" ]]; then
    remove_benchmark_containers "${active_container}"
    active_container=""
  fi
done

echo
echo "==> Latency / throughput"
column -s, -t "${latency_summary}"
echo
echo "==> CPU / cgroup memory"
column -s, -t "${resource_summary}"
echo
echo "==> Request-log growth"
column -s, -t "${log_summary}"
echo
echo "Full trial: ${RUN_DIR}"
