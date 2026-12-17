#!/usr/bin/env bash
# Shared target mapping and probes for measured runs and semantic preflight.

acquire_benchmark_lock() {
  # Inherit the same open description across nested campaign/run scripts.
  command -v flock >/dev/null || { echo 'flock is required' >&2; return 1; }
  if [[ "$(readlink /proc/self/fd/9 2>/dev/null || true)" != "${ROOT}/.benchmark.lock" ]]; then
    exec 9>>"${ROOT}/.benchmark.lock"
  fi
  flock -n 9 || { echo 'Another benchmark is running in this checkout' >&2; return 1; }
}

remove_benchmark_containers() {
  local name owner expected="${COMPOSE_PROJECT_NAME:-litellm-agw-perf}"
  for name in "$@"; do
    if ! owner="$(docker inspect -f '{{index .Config.Labels "com.docker.compose.project"}}' "${name}" 2>/dev/null)"; then
      continue
    fi
    [[ "${owner}" == "${expected}" ]] || {
      echo "Refusing to remove ${name}: not owned by Compose project ${expected}" >&2
      return 1
    }
    docker rm -f "${name}" >/dev/null || return 1
  done
}

stop_gateways() {
  local running
  remove_benchmark_containers perf-litellm perf-agentgateway perf-traefik perf-envoy-ai-gateway || return 1
  active_container=""
  running="$(docker ps --format '{{.Names}}')" || return 1
  if grep -Eq '^perf-(litellm|agentgateway|traefik|envoy-ai-gateway)$' <<< "${running}"; then
    echo 'A gateway is still running after cleanup; isolation cannot be guaranteed' >&2
    return 1
  fi
}

target_details() {
  local target="$1" port
  service="${target}"
  active_container="perf-${target}"
  case "${target}" in
    direct) service=""; active_container="perf-mock-server"; port=8081 ;;
    litellm) port=4000 ;;
    agentgateway) port=4001 ;;
    traefik) port=4002 ;;
    envoy-ai-gateway)
      [[ "${API_FORMAT}" == anthropic ]] || { echo 'Envoy requires the Anthropic profile' >&2; return 2; }
      target_url="http://127.0.0.1:1975/anthropic/v1/messages"
      return ;;
    *) echo "Unknown target: ${target}" >&2; return 2 ;;
  esac
  target_url="http://127.0.0.1:${port}${request_path}"
}

probe_response() {
  local body="$1" headers="$2"
  local curl_headers=(-H 'Content-Type: application/json')
  [[ "${API_FORMAT}" != anthropic ]] || curl_headers+=(-H 'Anthropic-Version: 2023-06-01')
  curl -4 -fsS --connect-timeout 3 --max-time 15 -D "${headers}" -o "${body}" -X POST \
    "${curl_headers[@]}" --data-binary "@${request_file}" "${target_url}"
  if [[ "${API_FORMAT}" == anthropic ]]; then
    jq -e --slurpfile request "${request_file}" --slurpfile expected "${response_file}" '
      .type == "message" and .role == "assistant" and .model == $request[0].model and
      .content == $expected[0].content and .stop_reason == $expected[0].stop_reason and
      .usage == $expected[0].usage
    ' "${body}" >/dev/null || { echo "${target}: unexpected Anthropic response" >&2; return 1; }
  else
    jq -e --slurpfile expected "${response_file}" '
      .choices[0].message == $expected[0].choices[0].message
    ' "${body}" >/dev/null || { echo "${target}: unexpected OpenAI response" >&2; return 1; }
  fi
  if [[ "${target}" == litellm ]]; then
    grep -qi '^x-litellm-rust:[[:space:]]*true[[:space:]]*$' "${headers}" || {
      echo 'LiteLLM did not report its Rust path' >&2; return 1;
    }
  fi
}
