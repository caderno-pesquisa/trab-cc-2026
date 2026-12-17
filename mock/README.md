# Deterministic LLM mock

OpenAI `/v1/chat/completions` and Anthropic `/v1/messages`, SSE or unary. Unknown
paths return 404; malformed request JSON returns 400. Timing is a requested schedule,
not proof that deviations are caused by the gateway. Use matched direct controls.

For campaigns use `../scripts/campaigns/*.sh`; see
[the runbook](../docs/phase2-runbook.md). To run a local diagnostic:

```bash
cd mock
MOCK_TOKENS=64 go run .
```

The data listener defaults to `:8081`; `/healthz` returns readiness. The separate
control listener defaults to `127.0.0.1:8083` (`MOCK_ADMIN_ADDR`). Do not expose it
through a gateway. Controls apply to new requests; existing streams keep their
configuration, including after a fault clears.

- `GET /config`: resolved configuration.
- `POST /config`: replace the entire configuration; Go duration fields use integer
  nanoseconds. The runner uses `mock_config()` to construct validated values.
- `GET /stats`: attempts, faults, active/completed/partial/cancelled requests and
  bounded request-ID tracking. IDs come from `X-Benchmark-Request-ID`. Tracking
  stops accepting new unique IDs after one million and sets `tracking_overflow`.
- `POST /stats/reset`: reset counters only while idle; otherwise HTTP 409.

Defaults can be set through `MOCK_TTFT_MS`, `MOCK_CADENCE_MS`, `MOCK_TOKENS`,
`MOCK_BODY_BYTES`, `MOCK_FAULT`, `MOCK_FAULT_RATE`, `MOCK_FAULT_MS`, `MOCK_STATUS`,
`MOCK_MODEL`, `MOCK_TEXT`, and `PORT`. `MOCK_TEXT` supplies fixed unary content for
guard tests. Requests echo their model if provided.

Legacy `X-Mock-*` overrides require `MOCK_ALLOW_HEADERS=true`. Campaigns use the
admin listener instead, so header forwarding cannot silently disable fault injection.
Fault modes are `none`, `latency`, `status`, `truncate`, `reset`, and `slowloris`
(`sloloris` is a legacy alias). Fractional scheduling has one-millionth resolution;
30% injects 30 faults in every complete block of 100 attempts with fixed settings.
Schedules are deterministic by backend attempt order, not client thread order.

Truncation ends an unfinished SSE event with a clean transport EOF. Reset uses
TCP RST mid-stream (before the response for unary requests). Slowloris trickles
individual bytes inside a frame. Latency, status and reset also support unary;
truncation and slowloris are streaming experiments. Cancellation interrupts sleeps.
