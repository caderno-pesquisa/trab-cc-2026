#!/usr/bin/env bash
# Run the fair Anthropic Messages four-way campaign on the pinned Azure host.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "${ROOT}"
. "${ROOT}/scripts/benchmark-common.sh"
acquire_benchmark_lock
export PATH="${HOME}/.local/bin:${PATH}"

set -a
. ./bench.env
. ./anthropic-4way.env
set +a

export FORTIO_TASKSET="taskset -c ${FORTIO_CPUSET}"
export COMPOSE_FILE="${ROOT}/docker-compose.host.yml"
export COMPOSE_PROFILES="traefik,envoy"
export MAX_LOG_BYTES_PER_REQUEST="${MAX_LOG_BYTES_PER_REQUEST:-1}"

need_cmd() {
  command -v "$1" >/dev/null 2>&1 || { echo "Missing required command: $1" >&2; exit 1; }
}
for cmd in docker fortio jq curl python3 lscpu taskset column uv; do need_cmd "${cmd}"; done

fortio_version="$(fortio version 2>&1)"
[[ "${fortio_version}" == *"${EXPECTED_FORTIO_VERSION}"* ]] || {
  echo "Wrong Fortio version: expected ${EXPECTED_FORTIO_VERSION}; got ${fortio_version}" >&2
  exit 1
}

for variable in MOCK_IMAGE LITELLM_IMAGE AGW_IMAGE TRAEFIK_IMAGE ENVOY_AIGW_IMAGE; do
  value="${!variable:-}"
  [[ "${value}" == *@sha256:* ]] || {
    echo "${variable} must be an immutable digest reference; got ${value:-<unset>}" >&2
    exit 1
  }
done

token_file="${TRAEFIK_TOKEN_FILE:-${HOME}/.traefik-hub-token}"
[[ -r "${token_file}" ]] || {
  echo "Traefik Hub token file is not readable: ${token_file}" >&2
  exit 1
}
export TRAEFIK_TOKEN_FILE="${token_file}"

imds="$(curl -4 -fsS -m 3 -H 'Metadata: true' \
  'http://169.254.169.254/metadata/instance/compute?api-version=2021-02-01')" || {
  echo "Azure IMDS is unavailable; the publishable campaign must run on the named Azure VM" >&2
  exit 1
}
actual_size="$(jq -r .vmSize <<<"${imds}")"
actual_location="$(jq -r .location <<<"${imds}")"
[[ "${actual_size}" == "${EXPECTED_AZURE_SIZE}" ]] || {
  echo "Wrong Azure size: expected ${EXPECTED_AZURE_SIZE}, got ${actual_size}" >&2
  exit 1
}
[[ "${actual_location}" == "${EXPECTED_AZURE_LOCATION}" ]] || {
  echo "Wrong Azure location: expected ${EXPECTED_AZURE_LOCATION}, got ${actual_location}" >&2
  exit 1
}

# Reject overlapping cpusets and partial SMT cores. A partial physical core silently lets the load
# generator and gateway compete for the same execution units even when CPU numbers look disjoint.
python3 - "${FORTIO_CPUSET}" "${GATEWAY_CPUSET}" "${MOCK_CPUSET}" <<'PY'
import sys
import subprocess
from collections import defaultdict


def expand(spec):
    cpus = set()
    for part in spec.split(","):
        bounds = [int(value) for value in part.split("-", 1)]
        cpus.update(range(bounds[0], bounds[-1] + 1))
    return cpus


groups = defaultdict(set)
topology = subprocess.check_output(["lscpu", "-p=CPU,CORE,SOCKET"], text=True)
for line in topology.splitlines():
    if line.startswith("#") or not line.strip():
        continue
    cpu, core, socket = (int(value) for value in line.strip().split(","))
    groups[(socket, core)].add(cpu)

if any(len(siblings) != 2 for siblings in groups.values()):
    raise SystemExit("expected SMT2 topology (two logical CPUs per physical core)")

roles = {
    "fortio": expand(sys.argv[1]),
    "gateway": expand(sys.argv[2]),
    "mock": expand(sys.argv[3]),
}
for left, left_cpus in roles.items():
    for right, right_cpus in roles.items():
        if left < right and left_cpus & right_cpus:
            raise SystemExit(f"cpusets overlap: {left} and {right}: {sorted(left_cpus & right_cpus)}")
    unknown = left_cpus - set().union(*groups.values())
    if unknown:
        raise SystemExit(f"{left} cpuset contains unknown CPUs: {sorted(unknown)}")
    for physical, siblings in groups.items():
        if siblings & left_cpus and not siblings <= left_cpus:
            raise SystemExit(f"{left} contains only part of physical core {physical}: {sorted(siblings)}")

expected_counts = {"fortio": 4, "gateway": 8, "mock": 4}
for role, expected in expected_counts.items():
    if len(roles[role]) != expected:
        raise SystemExit(f"{role} budget must be {expected} logical CPUs, got {len(roles[role])}")
if set().union(*roles.values()) != set().union(*groups.values()):
    raise SystemExit("fortio, gateway, and mock cpusets must partition every online CPU")
print("CPU allocation: disjoint complete physical cores")
PY

# Compose resolves env_file entries even for `config` and `pull`. The real mock env is generated
# inside each repeated scenario, so use a throwaway valid file only for this preflight.
bootstrap_mock_env="$(mktemp)"
trap 'rm -f "${bootstrap_mock_env}"' EXIT
printf '%s\n' 'PORT=8081' 'PAYLOAD={}' > "${bootstrap_mock_env}"
export MOCK_SERVER_ENV_FILE="${bootstrap_mock_env}"
docker compose -f "${COMPOSE_FILE}" config --quiet
docker compose -f "${COMPOSE_FILE}" pull \
  mock-server litellm agentgateway traefik envoy-ai-gateway
unset MOCK_SERVER_ENV_FILE

campaign_id="$(date -u +%Y%m%d-%H%M%S)"
results_root="${ROOT}/results/platform-azure-4way/anthropic-${campaign_id}"
mkdir -p "$(dirname "${results_root}")"
mkdir "${results_root}"
finish() {
  local status=$?
  rm -f "${bootstrap_mock_env}"
  printf 'exit_status=%s\ncompleted_utc=%s\n' "${status}" "$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
    > "${results_root}/campaign.status"
}
trap finish EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
printf '%s\n' "targets=${TARGETS}" "repetitions=5" "duration_seconds=60" \
  "connections=32" "payload_content_characters=1024" \
  "model=claude-haiku-4-5-20251001" \
  "target_cooldown_seconds=${TARGET_COOLDOWN_SECONDS}" \
  "access_logging=disabled" "max_log_bytes_per_request=${MAX_LOG_BYTES_PER_REQUEST}" \
  "azure_size=${actual_size}" "azure_location=${actual_location}" \
  > "${results_root}/campaign.txt"

# This capture backend is used only before measurement. It proves that each client request becomes
# exactly one equivalent /v1/messages backend request and records Envoy's generated standalone
# configuration. The timed campaign continues to use the pinned Solo-compatible fixed-body mock.
"${ROOT}/scripts/verify-anthropic-paths.sh" "${results_root}/semantic-preflight"
# Reuse the exact payload verified above throughout all four scenarios.
export REUSE_PAYLOADS=true

for qps in 500 900 1000 0; do
  label="q${qps}"
  [[ "${qps}" == "0" ]] && label="qmax-c32"
  echo "############ ANTHROPIC 4-WAY + DIRECT CONTROL ${label} ############"
  RESULTS_DIR="${results_root}/${label}" ENFORCE_VARIANCE_GATE=false \
    "${ROOT}/scripts/run-repeated.sh" -n 5 -- -a anthropic -s 1024 -d 60 -q "${qps}" -c 32

done

failed=0
status_files=("${results_root}"/q*/repeated-*/publishability.txt)
[[ ${#status_files[@]} -eq 4 ]] || { echo 'Expected four scenario verdicts' >&2; exit 2; }
for status_file in "${status_files[@]}"; do
  if ! grep -q '^PASS:' "${status_file}"; then
    failed=1
    echo "Publishability failure: ${status_file}" >&2
    sed 's/^/  /' "${status_file}" >&2
  fi
done

echo "Campaign complete: ${results_root}"
if (( failed )); then
  echo "The measurements were preserved, but at least one scenario is not publishable." >&2
  exit 3
fi
