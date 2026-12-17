#!/usr/bin/env bash
# Diagnostic only: compare worker counts using the actual Anthropic Rust workload.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "${ROOT}"
export PATH="${HOME}/.local/bin:${PATH}"
set -a
. ./bench.env
. ./anthropic-4way.env
set +a
export COMPOSE_FILE="${ROOT}/docker-compose.host.yml"
export TARGETS='direct litellm'
export ENFORCE_VARIANCE_GATE=false
unset MOCK_SERVER_ENV_FILE
parent="${RESULTS_DIR:-${ROOT}/results}/worker-sweep-$(date -u +%Y%m%d-%H%M%S)"
mkdir -p "${parent}"
"${ROOT}/scripts/generate-payloads.sh" 1024 anthropic
export REUSE_PAYLOADS=true
for workers in ${WORKER_COUNTS:-4 8}; do
  for qps in ${SWEEP_QPS:-900 0}; do
    echo "==> Diagnostic: workers=${workers}, qps=${qps}, connections=${CONNECTIONS:-32}"
    LITELLM_WORKERS="${workers}" RESULTS_DIR="${parent}/w${workers}-q${qps}" \
      "${ROOT}/scripts/run-repeated.sh" -n "${REPS:-5}" -- \
      -a anthropic -s 1024 -d "${DURATION:-60}" -q "${qps}" -c "${CONNECTIONS:-32}"
  done
done
echo "Worker diagnostics: ${parent}"
