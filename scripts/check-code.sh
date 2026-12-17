#!/usr/bin/env bash
# Non-destructive local verification. Does not launch Docker or run benchmarks.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "${ROOT}"
python3 -m unittest discover -s scripts -p 'test_*.py' -v
for script in scripts/*.sh scripts/campaigns/*.sh provision/*.sh scripts/bt; do
  bash -n "${script}"
done
command -v go >/dev/null || { echo 'Go is required for the remaining checks' >&2; exit 1; }
for component in mock loadgen; do
  (
    cd "${component}"
    go test -count=1 ./...
    go vet ./...
    CGO_ENABLED=1 go test -race -count=1 ./...
  )
done
echo 'PASS: Python, shell syntax, Go tests/vet/race. Docker integration still requires the benchmark VM.'
