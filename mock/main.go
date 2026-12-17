// Command llmmock is a deterministic mock LLM backend for gateway benchmarking.
//
// Configured timing is a schedule, not proof of attribution. Direct controls are required:
// the client, network and backend scheduler also affect observed timing.
//
// Serves OpenAI chat completions and Anthropic messages, streaming or not, with injectable faults.
//
// Everything is deterministic. Faults fire on a counter, never a random draw, so a run is
// reproducible: a fixed-point fractional schedule controls faulting attempts.
package main

import (
	"context"
	"encoding/json"
	"fmt"
	"log"
	"math"
	"net"
	"net/http"
	"os"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"time"
)

// Config is resolved per request: process defaults, overridden by X-Mock-* headers so a single
// instance can serve many scenarios without a restart. Restarting between scenarios would make
// config-churn and failure-mode benchmarks impossible to run against a live gateway.
type Config struct {
	TTFT      time.Duration // time to first token
	Cadence   time.Duration // inter-token interval
	Tokens    int           // output tokens to emit
	BodyBytes int           // non-streaming response padding target, 0 = natural size
	Fault     string        // none|latency|truncate|reset|reset-before-headers|status|slowloris
	FaultRate float64       // 0..1, deterministic fractional schedule
	FaultMs   int           // extra latency for fault=latency
	Status    int           // status code for fault=status
	Model     string        // echoed model identifier
	FixedText string        // optional guard response
}

func defaults() Config {
	return Config{
		TTFT:      envDur("MOCK_TTFT_MS", 250),
		Cadence:   envDur("MOCK_CADENCE_MS", 25),
		Tokens:    envInt("MOCK_TOKENS", 512),
		BodyBytes: envInt("MOCK_BODY_BYTES", 0),
		Fault:     envStr("MOCK_FAULT", "none"),
		FaultRate: envFloat("MOCK_FAULT_RATE", 0),
		FaultMs:   envInt("MOCK_FAULT_MS", 5000),
		Status:    envInt("MOCK_STATUS", 503),
		Model:     envStr("MOCK_MODEL", "benchmark-model"),
		FixedText: envStr("MOCK_TEXT", ""),
	}
}

func (c Config) withHeaders(h http.Header) Config {
	if v := h.Get("X-Mock-TTFT-Ms"); v != "" {
		c.TTFT = msDur(v, c.TTFT)
	}
	if v := h.Get("X-Mock-Cadence-Ms"); v != "" {
		c.Cadence = msDur(v, c.Cadence)
	}
	if v := h.Get("X-Mock-Tokens"); v != "" {
		c.Tokens = atoiOr(v, c.Tokens)
	}
	if v := h.Get("X-Mock-Body-Bytes"); v != "" {
		c.BodyBytes = atoiOr(v, c.BodyBytes)
	}
	if v := h.Get("X-Mock-Fault"); v != "" {
		c.Fault = v
	}
	if v := h.Get("X-Mock-Fault-Rate"); v != "" {
		if f, err := strconv.ParseFloat(v, 64); err == nil {
			c.FaultRate = f
		}
	}
	if v := h.Get("X-Mock-Fault-Ms"); v != "" {
		c.FaultMs = atoiOr(v, c.FaultMs)
	}
	if v := h.Get("X-Mock-Status"); v != "" {
		c.Status = atoiOr(v, c.Status)
	}
	return c
}

var reqCount atomic.Uint64
var faultCount atomic.Uint64
var completedCount atomic.Uint64
var cancelledCount atomic.Uint64
var partialCount atomic.Uint64
var activeCount atomic.Int64
var controlMu sync.RWMutex
var controlled *Config
var requestMu sync.Mutex
var requestIDs = map[string]uint64{}
var trackedAttempts uint64
var trackingOverflow bool

func valid(c Config) bool {
	return c.TTFT >= 0 && c.TTFT <= time.Hour && c.Cadence >= 0 && c.Cadence <= time.Minute && c.Tokens > 0 && c.Tokens <= 1000000 && c.BodyBytes >= 0 && c.BodyBytes <= 32<<20 && !math.IsNaN(c.FaultRate) && !math.IsInf(c.FaultRate, 0) && c.FaultRate >= 0 && c.FaultRate <= 1 && c.FaultMs >= 0 && c.FaultMs <= 3600000 && c.Status >= 400 && c.Status <= 599 && strings.Contains("|none|latency|truncate|reset|reset-before-headers|status|sloloris|slowloris|", "|"+c.Fault+"|")
}
func pause(ctx context.Context, d time.Duration) bool {
	if d <= 0 {
		return ctx.Err() == nil
	}
	t := time.NewTimer(d)
	defer t.Stop()
	select {
	case <-t.C:
		return true
	case <-ctx.Done():
		return false
	}
}

// shouldFault is deliberately counter-based rather than random: a benchmark that injects
// "10% errors" must inject the same 10% on every run, or the result is not reproducible.
func shouldFault(c Config, n uint64) bool {
	if c.Fault == "" || c.Fault == "none" || c.FaultRate <= 0 {
		return false
	}
	if c.FaultRate >= 1 {
		return true
	}
	// Fixed-point accumulator; 30% gives 30 faults in 100 attempts, not 1 in 3.
	rate := uint64(math.Round(c.FaultRate * 1e6))
	return (n%1000000*rate)%1000000 < rate

}

// Fixed vocabulary; token i is always the same string. No randomness anywhere in the body path.
var vocab = strings.Fields(`the quick brown fox jumps over a lazy dog while gateways proxy tokens
between clients and models with predictable latency and bounded jitter under sustained concurrent
load which is exactly what this backend exists to make measurable`)

func token(i int) string { return vocab[i%len(vocab)] + " " }

func main() {
	port := envStr("PORT", "8081")
	cfg := defaults()
	if !valid(cfg) {
		log.Fatal("invalid mock configuration")
	}

	mux := http.NewServeMux()
	mux.HandleFunc("/healthz", func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(http.StatusOK)
		fmt.Fprintln(w, "ok")
	})
	// Backend-side request counter. Retry amplification is invisible from the client alone: a
	// gateway that retries hides upstream errors while multiplying upstream load, and the only way
	// to see it is to compare what the client sent with what the backend received.
	// Control is bound separately to loopback and never routed through the gateway.
	admin := http.NewServeMux()
	admin.HandleFunc("/config", func(w http.ResponseWriter, r *http.Request) {
		if r.Method == "POST" {
			var c Config
			dec := json.NewDecoder(http.MaxBytesReader(w, r.Body, 65536))
			dec.DisallowUnknownFields()
			if dec.Decode(&c) != nil || !valid(c) {
				http.Error(w, "invalid config", 400)
				return
			}
			controlMu.Lock()
			controlled = &c
			controlMu.Unlock()
		} else if r.Method != "GET" {
			http.Error(w, "method", 405)
			return
		}
		controlMu.RLock()
		c := cfg
		if controlled != nil {
			c = *controlled
		}
		controlMu.RUnlock()
		w.Header().Set("Content-Type", "application/json")
		json.NewEncoder(w).Encode(c)
	})
	admin.HandleFunc("/stats", func(w http.ResponseWriter, r *http.Request) {
		requestMu.Lock()
		defer requestMu.Unlock()
		w.Header().Set("Content-Type", "application/json")
		json.NewEncoder(w).Encode(map[string]any{"requests": reqCount.Load(), "faults": faultCount.Load(), "completed": completedCount.Load(), "partial": partialCount.Load(), "cancelled": cancelledCount.Load(), "active": activeCount.Load(), "unique_request_ids": len(requestIDs), "tracked_attempts": trackedAttempts, "tracking_overflow": trackingOverflow})
	})
	admin.HandleFunc("/stats/reset", func(w http.ResponseWriter, r *http.Request) {
		if r.Method != "POST" {
			http.Error(w, "POST required", 405)
			return
		}
		if activeCount.Load() != 0 {
			http.Error(w, "active requests", 409)
			return
		}
		requestMu.Lock()
		defer requestMu.Unlock()
		reqCount.Store(0)
		faultCount.Store(0)
		completedCount.Store(0)
		partialCount.Store(0)
		cancelledCount.Store(0)
		requestIDs = map[string]uint64{}
		trackedAttempts = 0
		trackingOverflow = false
		fmt.Fprintln(w, "reset")
	})
	go func() {
		log.Fatal((&http.Server{Addr: envStr("MOCK_ADMIN_ADDR", "127.0.0.1:8083"), Handler: admin, ReadHeaderTimeout: 5 * time.Second}).ListenAndServe())
	}()
	mux.HandleFunc("/v1/chat/completions", handler(cfg, apiOpenAI))
	mux.HandleFunc("/v1/messages", handler(cfg, apiAnthropic))
	// Unknown paths are rejected so routing mistakes cannot masquerade as success.

	srv := &http.Server{
		Addr:    envStr("MOCK_LISTEN_ADDR", "127.0.0.1:"+port),
		Handler: mux,
		// No write timeout: streaming responses are deliberately long-lived.
		ReadHeaderTimeout: 10 * time.Second,
	}
	log.Printf("llmmock listening on :%s  ttft=%v cadence=%v tokens=%d fault=%s rate=%.3f",
		port, cfg.TTFT, cfg.Cadence, cfg.Tokens, cfg.Fault, cfg.FaultRate)
	log.Fatal(srv.ListenAndServe())
}

type api int

const (
	apiOpenAI api = iota
	apiAnthropic
)

func handler(base Config, a api) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		c := base
		controlMu.RLock()
		if controlled != nil {
			c = *controlled
		}
		controlMu.RUnlock()
		// Headers remain opt-in for older diagnostic callers; campaigns use the admin endpoint.
		if envStr("MOCK_ALLOW_HEADERS", "false") == "true" {
			c = c.withHeaders(r.Header)
		}
		if !valid(c) {
			http.Error(w, "invalid mock configuration", 400)
			return
		}
		if r.Method != "POST" {
			http.Error(w, "POST required", 405)
			return
		}
		activeCount.Add(1)
		defer activeCount.Add(-1)
		defer func() {
			if r.Context().Err() != nil {
				cancelledCount.Add(1)
			}
		}()
		if id := r.Header.Get("X-Benchmark-Request-ID"); id != "" {
			requestMu.Lock()
			trackedAttempts++
			if _, ok := requestIDs[id]; ok || len(requestIDs) < 1000000 {
				requestIDs[id]++
			} else {
				trackingOverflow = true
			}
			requestMu.Unlock()
		}
		n := reqCount.Add(1)

		var body struct {
			Stream bool   `json:"stream"`
			Model  string `json:"model"`
		}
		if json.NewDecoder(http.MaxBytesReader(w, r.Body, 1<<20)).Decode(&body) != nil {
			http.Error(w, "invalid JSON", 400)
			return
		}
		stream := body.Stream
		if body.Model != "" {
			c.Model = body.Model
		}

		if shouldFault(c, n) {
			faultCount.Add(1)
			switch c.Fault {
			case "status":
				http.Error(w, `{"error":{"message":"injected fault","type":"mock_fault"}}`, c.Status)
				return
			case "reset-before-headers":
				resetConn(w)
				return
			case "reset":
				if !stream {
					resetConn(w)
					return
				}
			case "latency":
				if !pause(r.Context(), time.Duration(c.FaultMs)*time.Millisecond) {
					return
				}
				// falls through and answers normally, just late
			case "truncate", "sloloris", "slowloris":
				// handled inside the streaming path
			}
		}

		if stream {
			streamResponse(w, r, c, a, n)
			return
		}
		unaryResponse(w, r, c, a, n)
	}
}

func unaryResponse(w http.ResponseWriter, r *http.Request, c Config, a api, n uint64) {
	// A non-streaming answer still honours TTFT: it is the time the model took to produce it.
	if !pause(r.Context(), c.TTFT+time.Duration(c.Tokens-1)*c.Cadence) {
		return
	}

	var sb strings.Builder
	for i := 0; i < c.Tokens; i++ {
		sb.WriteString(token(i))
	}
	text := sb.String()
	if c.FixedText != "" {
		text = c.FixedText
	}
	if c.BodyBytes > 0 {
		text = fit(text, c.BodyBytes)
	}

	w.Header().Set("Content-Type", "application/json")
	var body any
	if a == apiAnthropic {
		body = map[string]any{
			"id": "msg_mock", "type": "message", "role": "assistant",
			"model":       c.Model,
			"content":     []any{map[string]any{"type": "text", "text": text}},
			"stop_reason": "end_turn", "stop_sequence": nil,
			"usage": map[string]any{"input_tokens": 9, "output_tokens": c.Tokens},
		}
	} else {
		body = map[string]any{
			"id": "chatcmpl-mock", "object": "chat.completion", "created": 1700000000,
			"model": c.Model,
			"choices": []any{map[string]any{
				"index":         0,
				"message":       map[string]any{"role": "assistant", "content": text},
				"finish_reason": "stop",
			}},
			"usage": map[string]any{"prompt_tokens": 9, "completion_tokens": c.Tokens, "total_tokens": 9 + c.Tokens},
		}
	}
	if json.NewEncoder(w).Encode(body) == nil {
		completedCount.Add(1)
	}
}

func streamResponse(w http.ResponseWriter, r *http.Request, c Config, a api, n uint64) {
	fl, ok := w.(http.Flusher)
	if !ok {
		http.Error(w, "streaming unsupported", http.StatusInternalServerError)
		return
	}
	h := w.Header()
	h.Set("Content-Type", "text/event-stream")
	h.Set("Cache-Control", "no-cache")
	h.Set("Connection", "keep-alive")
	w.WriteHeader(http.StatusOK)

	faulting := shouldFault(c, n)
	truncateAt := -1
	if faulting && (c.Fault == "truncate" || c.Fault == "reset") {
		truncateAt = c.Tokens / 2
	}
	cadence := c.Cadence
	if faulting && (c.Fault == "sloloris" || c.Fault == "slowloris") {
		cadence = 30 * time.Second // fallback; byte trickle below implements the actual fault
	}

	start := time.Now()
	if a == apiAnthropic {
		sse(w, fl, "message_start", fmt.Sprintf(`{"type":"message_start","message":{"id":"msg_mock","type":"message","role":"assistant","model":%s,"content":[],"usage":{"input_tokens":9,"output_tokens":0}}}`, jsonStr(c.Model)))
		sse(w, fl, "content_block_start", `{"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}`)
	}

	// Absolute token deadlines reduce cumulative drift. Scheduler delays still require direct controls.
	if !pause(r.Context(), time.Until(start.Add(c.TTFT))) {
		return
	}
	if faulting && (c.Fault == "slowloris" || c.Fault == "sloloris") {
		// Trickle bytes within an SSE frame, rather than merely delaying complete tokens.
		for _, ch := range "data: {\"slow\":true}\n\n" {
			if _, err := fmt.Fprintf(w, "%c", ch); err != nil {
				return
			}
			fl.Flush()
			if !pause(r.Context(), time.Duration(max(c.FaultMs, 1))*time.Millisecond) {
				return
			}
		}
		partialCount.Add(1)
		return
	}

	for i := 0; i < c.Tokens; i++ {
		if truncateAt >= 0 && i >= truncateAt {
			partialCount.Add(1)
			if c.Fault == "reset" {
				resetConn(w)
			} else {
				fmt.Fprint(w, "data: {\"partial\":")
				fl.Flush()
			} // clean EOF inside an unfinished event
			return
		}
		if i > 0 {
			if !pause(r.Context(), time.Until(start.Add(c.TTFT+time.Duration(i)*cadence))) {
				return
			}
		}
		tok := token(i)
		if a == apiAnthropic {
			sse(w, fl, "content_block_delta",
				fmt.Sprintf(`{"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":%s}}`, jsonStr(tok)))
		} else {
			sse(w, fl, "",
				fmt.Sprintf(`{"id":"chatcmpl-mock","object":"chat.completion.chunk","created":1700000000,"model":%s,"choices":[{"index":0,"delta":{"content":%s},"finish_reason":null}]}`, jsonStr(c.Model), jsonStr(tok)))
		}
	}

	if a == apiAnthropic {
		sse(w, fl, "content_block_stop", `{"type":"content_block_stop","index":0}`)
		sse(w, fl, "message_delta", fmt.Sprintf(`{"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":%d}}`, c.Tokens))
		sse(w, fl, "message_stop", `{"type":"message_stop"}`)
	} else {
		sse(w, fl, "", fmt.Sprintf(`{"id":"chatcmpl-mock","object":"chat.completion.chunk","created":1700000000,"model":%s,"choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}`, jsonStr(c.Model)))
		sse(w, fl, "", "[DONE]")
	}
	completedCount.Add(1)
}

func sse(w http.ResponseWriter, fl http.Flusher, event, data string) {
	if event != "" {
		fmt.Fprintf(w, "event: %s\n", event)
	}
	fmt.Fprintf(w, "data: %s\n\n", data)
	fl.Flush()
}

// resetConn drops the TCP connection abruptly, which is what a crashed upstream looks like to a
// gateway -- distinct from a clean close, and the two provoke different retry behaviour.
func resetConn(w http.ResponseWriter) {
	hj, ok := w.(http.Hijacker)
	if !ok {
		return
	}
	conn, _, err := hj.Hijack()
	if err != nil {
		return
	}
	if tcp, ok := conn.(*net.TCPConn); ok {
		_ = tcp.SetLinger(0) // send RST rather than FIN
	}
	_ = conn.Close()
}

func sleepUntil(t time.Time) {
	if d := time.Until(t); d > 0 {
		time.Sleep(d)
	}
}

func fit(s string, n int) string {
	if s == "" {
		s = " "
	}
	for len(s) < n {
		s += s
	}
	return s[:n]
}

func jsonStr(s string) string {
	b, _ := json.Marshal(s)
	return string(b)
}

func envStr(k, d string) string {
	if v := os.Getenv(k); v != "" {
		return v
	}
	return d
}
func envInt(k string, d int) int { return atoiOr(os.Getenv(k), d) }
func envFloat(k string, d float64) float64 {
	if f, err := strconv.ParseFloat(os.Getenv(k), 64); err == nil {
		return f
	}
	return d
}
func envDur(k string, dms int) time.Duration {
	return time.Duration(envInt(k, dms)) * time.Millisecond
}
func msDur(v string, d time.Duration) time.Duration {
	if n, err := strconv.Atoi(v); err == nil {
		return time.Duration(n) * time.Millisecond
	}
	return d
}
func atoiOr(v string, d int) int {
	if n, err := strconv.Atoi(v); err == nil {
		return n
	}
	return d
}
