#!/usr/bin/env bash
# Adaptado para distribuição acadêmica em dezembro de 2026; ver PROVENANCE.md.
# Record everything needed to interpret or reproduce a benchmark run.
#
# The committed results in results/ are unusable as a baseline precisely because none of this was
# captured: LiteLLM shows 3198 qps in one run and 983 qps in another at identical settings, and
# there is no way to tell which litellm:main-latest build produced either number.
#
# Usage: capture-provenance.sh <output-file>
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "${ROOT}"
OUT="${1:?output file path required}"
mkdir -p "$(dirname "${OUT}")"

exec > "${OUT}"

echo "# Benchmark provenance"
echo "captured_at: $(date -u +%Y-%m-%dT%H:%M:%SZ)"
echo

echo "## Host"
if command -v lscpu >/dev/null 2>&1; then
  lscpu | grep -E 'Model name|^CPU\(s\)|Thread\(s\) per core|Core\(s\) per socket|^Socket|MHz|NUMA node\(s\)' || true
  echo
  echo "### CPU topology (CPU -> physical core)"
  lscpu -e=CPU,CORE,SOCKET 2>/dev/null || true
else
  sysctl -n machdep.cpu.brand_string 2>/dev/null || true
  echo "logical_cpus: $(sysctl -n hw.ncpu 2>/dev/null || nproc)"
fi
echo
echo "kernel: $(uname -srm)"
[ -r /etc/os-release ] && (. /etc/os-release; echo "os: ${PRETTY_NAME}")
echo "memory_total: $(grep -m1 MemTotal /proc/meminfo 2>/dev/null || sysctl -n hw.memsize 2>/dev/null || echo unknown)"
echo

# Azure Instance Metadata Service: SKU and placement are essential for interpreting the numbers,
# and are exactly what the repo asks contributors to report but provides no way to collect.
echo "## Cloud instance"
if curl -sf -m 2 -H 'Metadata: true' \
    'http://169.254.169.254/metadata/instance/compute?api-version=2021-02-01' 2>/dev/null \
  | jq -r '"vm_size: \(.vmSize)\nlocation: \(.location)\nzone: \(.zone // "none")\noffer: \(.offer) \(.sku)\nimage_version: \(.version)"' 2>/dev/null; then
  :
else
  echo "not an Azure VM, or IMDS unreachable"
fi
echo

echo "## Toolchain"
echo "docker: $(docker --version 2>/dev/null || echo missing)"
echo "compose: $(docker compose version --short 2>/dev/null || echo missing)"
echo "fortio: $(fortio version 2>/dev/null || echo missing)"
echo "jq: $(jq --version 2>/dev/null || echo missing)"
echo

echo "## Benchmark configuration"
for v in COMPOSE_FILE FORTIO_CPUSET GATEWAY_CPUSET MOCK_CPUSET FORTIO_TASKSET LITELLM_WORKERS \
         API_FORMAT PAYLOAD_SIZES CONNECTIONS QPS DURATION TOOL TARGETS TARGET_ORDER \
         TARGET_WARMUP_SECONDS TARGET_COOLDOWN_SECONDS REUSE_PAYLOADS MAX_CV_PERCENT MIN_DIRECT_HEADROOM MAX_LOG_BYTES_PER_REQUEST \
         EXPECTED_FORTIO_VERSION; do
  echo "${v}: ${!v:-<unset>}"
done
echo

# Resolve the configured image references rather than only running containers: the fair runner
# deliberately starts one target at a time, so most SUT containers do not exist at capture time.
echo "## Image digests"
for variable in MOCK_IMAGE LITELLM_IMAGE AGW_IMAGE TRAEFIK_IMAGE ENVOY_AIGW_IMAGE; do
  ref="${!variable:-}"
  if [ -z "${ref}" ]; then
    echo "${variable}: <unset>"
    continue
  fi
  image_id="$(docker image inspect "${ref}" --format '{{.Id}}' 2>/dev/null || echo '<not pulled>')"
  echo "${variable}: ${ref}"
  echo "${variable}_image_id: ${image_id}"
done
echo

echo "## Relevant sysctls"
for s in net.core.somaxconn net.ipv4.tcp_tw_reuse net.ipv4.ip_local_port_range \
         net.netfilter.nf_conntrack_max; do
  echo "${s} = $(sysctl -n "${s}" 2>/dev/null || echo '<unavailable>')"
done
echo "ulimit_nofile: $(ulimit -n)"
echo

echo "## Repo state"
echo "commit: $(git rev-parse HEAD 2>/dev/null || echo unknown)"
echo "branch: $(git rev-parse --abbrev-ref HEAD 2>/dev/null || echo unknown)"
echo "dirty: $(test -n "$(git status --porcelain 2>/dev/null)" && echo yes || echo no)"

# Hash the inputs actually used, including local edits and generated payloads. A commit alone
# cannot identify ignored payload files or an externally supplied gateway configuration.
echo
echo "## Input SHA-256"
for file in "${COMPOSE_FILE}" "${LITELLM_CONFIG:-}" "${AGW_CONFIG:-}" "${TRAEFIK_DYNAMIC:-}" \
            "${ROOT}/configs/traefik-hub-static.yaml" "${ROOT}/configs/litellm-log-config.json" \
            "$(dirname "${OUT}")/request.json" "$(dirname "${OUT}")/response.json" \
            "${ROOT}"/scripts/*.sh "${ROOT}"/scripts/*.py "${ROOT}/scripts/bt"; do
  [[ ! -f "${file}" ]] || sha256sum "${file}"
done
