#!/usr/bin/env bash
# Phase 2: governance. All execution and validation lives in the shared runner.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
exec python3 "${ROOT}/scripts/phase2.py" governance "$@"
