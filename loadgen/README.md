# streamload

Go client for the deterministic mock: fixed-concurrency SSE or fixed-rate unary
requests. It validates exact content order and completion markers, including clean
EOF truncation. Token fragments and multiple tokens in one event are accepted.
Transport errors, protocol errors, request timeouts and missed scheduled requests
remain failures even when a response started with HTTP 200.

Use the campaign entrypoints in `scripts/campaigns/`; see
[the runbook](../docs/phase2-runbook.md). For a local mock configured to 64 tokens:

```bash
cd loadgen
go run . -url http://127.0.0.1:8081/v1/chat/completions \
  -tokens 64 -streams 4 -duration 10s -json /tmp/streamload.json
```

`-help` lists all flags. Important controls:

- `-stream=false -qps 100`: open-loop unary load with no backlog/catch-up; missed
  admissions are recorded. `-qps 0` is closed-loop fixed concurrency.
- `-duration`: admission interval. Existing requests drain up to `-timeout`, which
  must exceed the configured healthy stream lifetime.
- `-ca`: trust the generated TLS certificate; campaigns do not skip verification.
- `-api openai|anthropic`, `-model`, repeated `-header`: request identity/headers.
- `-report-interval`: cumulative counts and interval histograms, without restarting
  streams. This bounds memory independently of soak duration.

`observed_ttft_ms` includes client, network and backend effects. The old
`added_ttft_ms` subtraction is removed. `-ttft-ms` and `-cadence-ms` record the
mock configuration; they do not set it through the gateway. Inter-token jitter is
absolute deviation from configured cadence, not an isolated gateway measurement.

Histograms use fixed logarithmic bins (about 1% width above 1 microsecond). Empty
metrics are null; p99.9 requires 10,000 observations per distribution. Periodic
window distributions subtract bucket counts, never percentile values. Content
observations from subsequently failed streams are retained; `streams_ok` requires
complete delivery. JSON-write errors and failed requests produce nonzero exits.
HTTP/1.1 and connection reuse are explicit; this is not an HTTP/2 multiplexing test.
