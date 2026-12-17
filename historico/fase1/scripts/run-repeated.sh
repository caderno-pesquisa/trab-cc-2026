#!/usr/bin/env bash
# Run N isolated trials, rotate target order, and aggregate medians, SD and CV.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "${ROOT}"
REPS="${REPS:-5}"
PASSTHRU=()

while (( $# )); do
  case "$1" in
    -n|--reps) REPS="$2"; shift 2 ;;
    --no-warmup) TARGET_WARMUP_SECONDS=0; shift ;;
    --) shift; PASSTHRU=("$@"); break ;;
    -h|--help)
      echo "Usage: $(basename "$0") [-n reps] [--no-warmup] [-- run-benchmark options]"
      exit 0
      ;;
    *) echo "Unknown option: $1 (put run-benchmark options after --)" >&2; exit 2 ;;
  esac
done

# Aggregation happens in this parent process, while --api is otherwise consumed only by
# run-benchmark.sh. Resolve it here so summary.csv does not incorrectly label Anthropic as unknown.
effective_api="${API_FORMAT:-openai}"
for ((index=0; index<${#PASSTHRU[@]}; index++)); do
  case "${PASSTHRU[$index]}" in
    -a|--api)
      (( index + 1 < ${#PASSTHRU[@]} )) || {
        echo "${PASSTHRU[$index]} requires a value" >&2
        exit 2
      }
      effective_api="${PASSTHRU[$((index + 1))]}"
      ;;
  esac
done
case "${effective_api}" in
  openai|anthropic) ;;
  *) echo "Invalid API format: ${effective_api} (expected openai or anthropic)" >&2; exit 2 ;;
esac
API_FORMAT="${effective_api}"
export API_FORMAT

[[ "${REPS}" =~ ^[1-9][0-9]*$ ]] || { echo "REPS must be a positive integer" >&2; exit 2; }
command -v python3 >/dev/null 2>&1 || { echo "python3 is required" >&2; exit 1; }

PARENT="${RESULTS_DIR:-${ROOT}/results}/repeated-$(date -u +%Y%m%d-%H%M%S)"
COMPOSE_FILE="${COMPOSE_FILE:-${ROOT}/docker-compose.yml}"
TARGETS="${TARGETS:-${GATEWAYS:-litellm agentgateway}}"
MAX_CV_PERCENT="${MAX_CV_PERCENT:-5}"
MIN_DIRECT_HEADROOM="${MIN_DIRECT_HEADROOM:-1.20}"
ENFORCE_VARIANCE_GATE="${ENFORCE_VARIANCE_GATE:-true}"
TARGET_WARMUP_SECONDS="${TARGET_WARMUP_SECONDS:-10}"
MOCK_SERVER_ENV_FILE="${MOCK_SERVER_ENV_FILE:-${PARENT}/mock-server.env}"
mkdir -p "$(dirname "${PARENT}")"
mkdir "${PARENT}"
export COMPOSE_FILE TARGETS MAX_CV_PERCENT MIN_DIRECT_HEADROOM ENFORCE_VARIANCE_GATE API_FORMAT
export MOCK_SERVER_ENV_FILE TARGET_WARMUP_SECONDS

read -r -a targets <<< "${TARGETS}"
(( ${#targets[@]} > 0 )) || { echo "TARGETS is empty" >&2; exit 2; }
python3 - "${MAX_CV_PERCENT}" "${MIN_DIRECT_HEADROOM}" "${TARGETS}" "${ENFORCE_VARIANCE_GATE}" <<'PY_CHECK'
import math
import sys
cv, headroom = map(float, sys.argv[1:3])
targets = sys.argv[3].split()
if not math.isfinite(cv) or cv < 0 or not math.isfinite(headroom) or headroom < 1:
    raise SystemExit("CV must be finite and non-negative; headroom must be finite and >= 1")
if len(targets) != len(set(targets)) or set(targets) - {"direct", "litellm", "agentgateway", "traefik", "envoy-ai-gateway"}:
    raise SystemExit("TARGETS must contain unique, known targets")
if sys.argv[4] not in {"true", "false"}:
    raise SystemExit("ENFORCE_VARIANCE_GATE must be true or false")
PY_CHECK

# Preserve the executable inputs even for an uncommitted run; image references live in provenance.
tar -czf "${PARENT}/harness-source.tar.gz" --exclude=__pycache__ \
  scripts configs docker-compose.yml docker-compose.host.yml bench.env anthropic-4way.env

cleanup() {
  docker rm -f perf-litellm perf-agentgateway perf-traefik perf-envoy-ai-gateway perf-mock-server >/dev/null 2>&1 || true
  docker compose -f "${COMPOSE_FILE}" down --remove-orphans >/dev/null 2>&1 || true
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

# Start from a known state. The per-repetition --skip-down flag keeps the mock alive only after
# this cleanup, so no container from an interrupted or unrelated run can leak into the campaign.
cleanup

rotated_order() {
  local offset="$1" index order=()
  for ((index=0; index<${#targets[@]}; index++)); do
    order+=("${targets[$(((index + offset) % ${#targets[@]}))]}")
  done
  printf '%s ' "${order[@]}"
}

echo "==> Repeated benchmark"
echo "    reps:       ${REPS}"
echo "    targets:    ${TARGETS}"
echo "    warmup:     ${TARGET_WARMUP_SECONDS:-10}s before every measured target"
echo "    output:     ${PARENT}"

for ((rep=1; rep<=REPS; rep++)); do
  order="$(rotated_order "$(((rep - 1) % ${#targets[@]}))")"
  flags=(--skip-down)
  if (( rep > 1 )); then
    flags+=(--skip-up)
  fi
  echo
  echo "================ rep-${rep}; order=${order} ================"
  TARGET_ORDER="${order}" RESULTS_DIR="${PARENT}/rep-${rep}" \
    "${ROOT}/scripts/run-benchmark.sh" "${flags[@]}" "${PASSTHRU[@]}"
done

echo
echo "==> Aggregating ${REPS} measured trials"

status=0
python3 "${ROOT}/scripts/summarize-runs.py" "${PARENT}" --reps "${REPS}" \
  --api "${API_FORMAT}" --targets "${TARGETS}" --max-cv "${MAX_CV_PERCENT}" \
  --min-headroom "${MIN_DIRECT_HEADROOM}" || status=$?

# Only a repeatability failure may be deferred. Parser/crash/data failures are always fatal.
if (( status != 0 && status != 3 )); then
  exit "${status}"
fi

echo
echo "==> Medians and variation"
column -s, -t "${PARENT}/summary.csv"
echo
echo "Full campaign scenario: ${PARENT}"

if (( status == 3 )) && [[ "${ENFORCE_VARIANCE_GATE}" == "true" ]]; then
  exit "${status}"
fi
