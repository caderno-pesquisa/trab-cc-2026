#!/usr/bin/env bash
# Verify that every Phase 1 target sends the same Anthropic request semantics to the backend.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
. "${ROOT}/scripts/benchmark-common.sh"
cd "${ROOT}"
acquire_benchmark_lock
API_FORMAT=anthropic
request_path=/v1/messages
OUTPUT="${1:?output directory required}"
COMPOSE_FILE="${COMPOSE_FILE:-${ROOT}/docker-compose.host.yml}"
size="${PAYLOAD_SIZES:-1024}"
request_file="${ROOT}/payloads/req-anthropic-${size}.json"
response_file="${ROOT}/payloads/resp-anthropic-${size}.json"
capture_file="${OUTPUT}/backend-requests.jsonl"
backend_pid=""
active_container=""
bootstrap_mock_env="$(mktemp)"

mkdir -p "${OUTPUT}"
printf '%s\n' 'PORT=8081' 'PAYLOAD={}' > "${bootstrap_mock_env}"
export MOCK_SERVER_ENV_FILE="${bootstrap_mock_env}"

cleanup() {
  stop_gateways || true
  remove_benchmark_containers perf-mock-server || true
  if [[ -n "${backend_pid}" ]]; then
    kill "${backend_pid}" >/dev/null 2>&1 || true
    wait "${backend_pid}" >/dev/null 2>&1 || true
  fi
  rm -f "${bootstrap_mock_env}"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

stop_gateways
remove_benchmark_containers perf-mock-server
"${ROOT}/scripts/generate-payloads.sh" "${size}" anthropic
expected_model="$(jq -er '.model | select(type == "string" and length > 0)' "${request_file}")"

taskset -c "${MOCK_CPUSET:?MOCK_CPUSET must be set}" \
  python3 "${ROOT}/scripts/semantic-backend.py" \
    --capture "${capture_file}" --response "${response_file}" &
backend_pid=$!
"${ROOT}/scripts/wait-for-urls.sh" 30 "http://127.0.0.1:8081/healthz"

summary="${OUTPUT}/semantic-parity.csv"
echo "TARGET,BACKEND_PATH,MODEL,AUTH_INJECTED,RESPONSE_OK" > "${summary}"

for target in direct litellm agentgateway traefik envoy-ai-gateway; do
  stop_gateways
  target_details "${target}"

  if [[ -n "${service}" ]]; then
    docker compose -f "${COMPOSE_FILE}" up -d --no-deps "${service}"
    if ! "${ROOT}/scripts/wait-for-urls.sh" 300 "POST:${target_url}|${request_file}"; then
      docker inspect "${active_container}" > "${OUTPUT}/${target}-startup-inspect.json" 2>&1 || true
      docker logs --timestamps "${active_container}" > "${OUTPUT}/${target}-startup.log" 2>&1 || true
      echo "${target} failed semantic-preflight readiness" >&2
      exit 1
    fi
  fi

  # Remove readiness requests; from this point exactly one client probe must produce exactly one
  # backend request. Any retry or fan-out is a parity failure.
  : > "${capture_file}"
  response_body="${OUTPUT}/${target}-response.json"
  response_headers="${OUTPUT}/${target}-response.headers"
  probe_response "${response_body}" "${response_headers}"

  request_count="$(wc -l < "${capture_file}" | tr -d ' ')"
  [[ "${request_count}" == "1" ]] || {
    echo "${target}: one client probe produced ${request_count} backend requests" >&2
    exit 1
  }
  captured="${OUTPUT}/${target}-backend-request.json"
  cp "${capture_file}" "${captured}"
  jq -e --arg model "${expected_model}" --slurpfile expected "${request_file}" '
    .method == "POST" and .path == "/v1/messages" and
    .headers["anthropic-version"] == "2023-06-01" and
    .body.model == $model and
    .body.max_tokens == $expected[0].max_tokens and
    .body.messages == $expected[0].messages and
    (.body.stream // false) == ($expected[0].stream // false)
  ' "${captured}" >/dev/null || {
    echo "${target}: backend path or Anthropic request semantics changed" >&2
    jq . "${captured}" >&2
    exit 1
  }

  auth_injected="n/a"
  if [[ "${target}" != "direct" ]]; then
    auth_injected="$(jq -r '
      if .headers["x-api-key"] == "dummy" or
         (.headers.authorization // "") == "Bearer dummy"
      then "yes" else "no" end
    ' "${captured}")"
    [[ "${auth_injected}" == "yes" ]] || {
      echo "${target}: configured backend credential was not observed" >&2
      exit 1
    }
  fi

  if [[ "${target}" == "envoy-ai-gateway" ]]; then
    docker cp \
      perf-envoy-ai-gateway:/home/nonroot/.local/state/aigw/runs/0/envoy-ai-gateway-resources/config.yaml \
      "${OUTPUT}/envoy-generated-resources.yaml"
    docker cp \
      perf-envoy-ai-gateway:/home/nonroot/.local/state/aigw/runs/0/extproc-config.yaml \
      "${OUTPUT}/envoy-generated-extproc.yaml"
  fi

  printf '%s,%s,%s,%s,%s\n' "${target}" "/v1/messages" "${expected_model}" \
    "${auth_injected}" "yes" >> "${summary}"
done

echo "PASS: all targets produced one equivalent Anthropic backend request"
column -s, -t "${summary}"
