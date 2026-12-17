// streamload measures client-observed latency and validates deterministic mock responses.
// Timing includes the client, network and backend. Compare matched direct/proxied trials.
package main

import (
	"bufio"
	"bytes"
	"context"
	"crypto/tls"
	"crypto/x509"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"io"
	"math"
	"net/http"
	"os"
	"strings"
	"sync"
	"sync/atomic"
	"time"
)

type headers []string

func (h *headers) String() string { return strings.Join(*h, ",") }
func (h *headers) Set(s string) error {
	if !strings.Contains(s, ":") {
		return fmt.Errorf("header requires Name: value")
	}
	*h = append(*h, s)
	return nil
}

type opts struct {
	url, api, model, jsonOut, ca, label       string
	streams, tokens, ttftMs, cadenceM, rampMs int
	duration, timeout, interval               time.Duration
	insecure, stream                          bool
	qps                                       float64
	headers                                   headers
}

// Fixed logarithmic bins bound memory independently of the run length and token count.
// Values are milliseconds, with <= 1% bucket width above 1 microsecond.
const bins = 2400

type histogram struct {
	Counts    [bins]uint64
	N         uint64
	Sum, Sum2 float64
}

func (h *histogram) add(x float64) {
	if x < 0 {
		x = 0
	}
	i := 0
	if x > 0.001 {
		i = int(math.Ceil(math.Log(x/0.001) / math.Log(1.01)))
	}
	if i >= bins {
		i = bins - 1
	}
	h.Counts[i]++
	h.N++
	h.Sum += x
	h.Sum2 += x * x
}
func (h *histogram) quantile(p float64) float64 {
	rank := uint64(math.Ceil(p * float64(h.N)))
	var n uint64
	for i, c := range h.Counts {
		n += c
		if n >= rank {
			return 0.001 * math.Pow(1.01, float64(i))
		}
	}
	return 0
}

type distribution struct {
	Count uint64   `json:"count"`
	P50   *float64 `json:"p50"`
	P90   *float64 `json:"p90"`
	P99   *float64 `json:"p99"`
	P999  *float64 `json:"p99_9"`
	Mean  *float64 `json:"mean"`
	Stdev *float64 `json:"stdev"`
}

func ptr(x float64) *float64 { return &x }
func (h *histogram) summary() distribution {
	d := distribution{Count: h.N}
	if h.N == 0 {
		return d
	}
	mean := h.Sum / float64(h.N)
	variance := math.Max(0, h.Sum2/float64(h.N)-mean*mean)
	d.P50 = ptr(h.quantile(.5))
	d.P90 = ptr(h.quantile(.9))
	d.P99 = ptr(h.quantile(.99))
	// At least ten expected observations in the upper 0.1% tail; still descriptive, not a CI.
	if h.N >= 10000 {
		d.P999 = ptr(h.quantile(.999))
	}
	d.Mean = &mean
	d.Stdev = ptr(math.Sqrt(variance))
	return d
}

type measurements struct {
	mu                                                            sync.Mutex
	Started, OK, Failed, Cancelled, Dropped, Tokens, Active, Peak int64
	TTFT, Duration, Gaps, Jitter                                  histogram
	Errors                                                        map[string]int64
}
type result struct {
	Label          string           `json:"label"`
	URL            string           `json:"url"`
	Model          string           `json:"model"`
	API            string           `json:"api"`
	Stream         bool             `json:"stream"`
	LoadModel      string           `json:"load_model"`
	QPS            float64          `json:"requested_qps"`
	Streams        int              `json:"streams"`
	DurationSec    float64          `json:"duration_sec"`
	DrainSec       float64          `json:"drain_sec"`
	AdmissionStart float64          `json:"admission_start_unix"`
	AdmissionEnd   float64          `json:"admission_end_unix"`
	Started        int64            `json:"streams_started"`
	OK             int64            `json:"streams_ok"`
	Failed         int64            `json:"streams_failed"`
	Cancelled      int64            `json:"streams_cancelled"`
	Dropped        int64            `json:"scheduled_dropped"`
	Active         int64            `json:"active"`
	Peak           int64            `json:"peak_active"`
	Tokens         int64            `json:"tokens_total"`
	TTFT           distribution     `json:"observed_ttft_ms"`
	Latency        distribution     `json:"latency_ms"`
	Gaps           distribution     `json:"inter_token_ms"`
	Jitter         distribution     `json:"jitter_abs_ms"`
	Errors         map[string]int64 `json:"errors"`
	ConfTTFT       int              `json:"configured_ttft_ms"`
	ConfCadence    int              `json:"configured_cadence_ms"`
	Attribution    string           `json:"attribution"`
	Protocol       string           `json:"protocol"`
}

func (m *measurements) snapshot(o opts, elapsed, drain time.Duration) result {
	m.mu.Lock()
	defer m.mu.Unlock()
	return m.snapshotLocked(o, elapsed, drain)
}
func (m *measurements) snapshotLocked(o opts, elapsed, drain time.Duration) result {
	errs := map[string]int64{}
	for k, v := range m.Errors {
		errs[k] = v
	}
	mode := "closed_loop_fixed_concurrency"
	if o.qps > 0 {
		mode = "open_loop_fixed_rate_no_queue"
	}
	return result{Label: o.label, URL: o.url, Model: o.model, API: o.api, Stream: o.stream, LoadModel: mode, QPS: o.qps,
		Streams: o.streams, DurationSec: elapsed.Seconds(), DrainSec: drain.Seconds(), Started: m.Started, OK: m.OK, Failed: m.Failed,
		Cancelled: m.Cancelled, Dropped: m.Dropped, Active: m.Active, Peak: m.Peak, Tokens: m.Tokens, TTFT: m.TTFT.summary(), Latency: m.Duration.summary(),
		Gaps: m.Gaps.summary(), Jitter: m.Jitter.summary(), Errors: errs, ConfTTFT: o.ttftMs, ConfCadence: o.cadenceM,
		Attribution: "client-observed; includes client, network, gateway (if present), backend scheduling; compare direct control",
		Protocol:    "HTTP/1.1; connection reuse enabled; compression disabled"}
}

// Window histograms are differences of cumulative bucket counts, not differences of percentiles.
// Streams can cross windows; completion metrics belong to their completion window.
type histogramWindow struct{ TTFT, Duration, Gaps, Jitter histogram }

func difference(now, before histogram) histogram {
	h := histogram{N: now.N - before.N, Sum: now.Sum - before.Sum, Sum2: now.Sum2 - before.Sum2}
	for i := range h.Counts {
		h.Counts[i] = now.Counts[i] - before.Counts[i]
	}
	return h
}
func (m *measurements) interval(previous *histogramWindow) map[string]distribution {
	m.mu.Lock()
	defer m.mu.Unlock()
	return m.intervalLocked(previous)
}
func (m *measurements) intervalLocked(previous *histogramWindow) map[string]distribution {
	current := histogramWindow{m.TTFT, m.Duration, m.Gaps, m.Jitter}
	ttft := difference(current.TTFT, previous.TTFT)
	latency := difference(current.Duration, previous.Duration)
	gaps := difference(current.Gaps, previous.Gaps)
	jitter := difference(current.Jitter, previous.Jitter)
	*previous = current
	return map[string]distribution{"observed_ttft_ms": ttft.summary(), "latency_ms": latency.summary(), "inter_token_ms": gaps.summary(), "jitter_abs_ms": jitter.summary()}
}
func (m *measurements) window(o opts, begin time.Time, previous *histogramWindow) map[string]any {
	m.mu.Lock()
	defer m.mu.Unlock()
	elapsed := time.Since(begin)
	cumulative := m.snapshotLocked(o, elapsed, 0)
	cumulative.AdmissionStart = float64(begin.UnixNano()) / 1e9
	cumulative.AdmissionEnd = cumulative.AdmissionStart + o.duration.Seconds()
	return map[string]any{"elapsed_sec": elapsed.Seconds(), "cumulative": cumulative, "interval": m.intervalLocked(previous)}
}
func writeJSON(path string, v any) error {
	b, e := json.MarshalIndent(v, "", "  ")
	if e != nil {
		return e
	}
	b = append(b, '\n')
	if e = os.WriteFile(path+".tmp", b, 0644); e != nil {
		return e
	}
	return os.Rename(path+".tmp", path)
}
func main() {
	if err := run(); err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
}
func run() error {
	var o opts
	flag.StringVar(&o.url, "url", "http://127.0.0.1:8081/v1/chat/completions", "target URL")
	flag.StringVar(&o.api, "api", "openai", "openai|anthropic")
	flag.StringVar(&o.model, "model", "benchmark-model", "model declared by target configuration")
	flag.IntVar(&o.streams, "streams", 32, "maximum concurrent requests / streams")
	flag.IntVar(&o.tokens, "tokens", 64, "expected mock token count")
	flag.IntVar(&o.ttftMs, "ttft-ms", 250, "configured backend delay (metadata; never subtracted)")
	flag.IntVar(&o.cadenceM, "cadence-ms", 25, "configured backend cadence")
	flag.IntVar(&o.rampMs, "ramp-ms", 0, "startup stagger, included in duration; use a separate warmup")
	flag.DurationVar(&o.duration, "duration", 60*time.Second, "request admission interval; in-flight requests drain afterward")
	flag.DurationVar(&o.timeout, "timeout", 120*time.Second, "per-request deadline, including body")
	flag.DurationVar(&o.interval, "report-interval", 0, "append cumulative snapshots without reconnecting streams")
	flag.Float64Var(&o.qps, "qps", 0, "open-loop requests/sec; zero uses closed-loop concurrency")
	flag.BoolVar(&o.stream, "stream", true, "request SSE; false validates unary JSON")
	flag.BoolVar(&o.insecure, "insecure", false, "skip TLS verification (diagnostic only)")
	flag.StringVar(&o.ca, "ca", "", "PEM trust anchor for TLS")
	flag.StringVar(&o.jsonOut, "json", "", "result JSON file")
	flag.StringVar(&o.label, "label", "", "trial label")
	flag.Var(&o.headers, "header", "request header; repeatable")
	flag.Parse()
	if o.interval > 0 && o.interval < time.Millisecond {
		return fmt.Errorf("report interval too small")
	}
	if o.streams < 1 || o.tokens < 1 || o.tokens > 1000000 || o.duration <= 0 || o.timeout <= 0 || o.ttftMs < 0 || o.cadenceM < 0 || o.rampMs < 0 || o.interval < 0 || o.qps < 0 || math.IsNaN(o.qps) || math.IsInf(o.qps, 0) || o.qps > 1e6 || (o.api != "openai" && o.api != "anthropic") {
		return fmt.Errorf("invalid load configuration")
	}
	if o.qps > 0 && o.rampMs > 0 {
		return fmt.Errorf("ramp-ms is only supported for closed-loop load")
	}
	tlsConfig := &tls.Config{MinVersion: tls.VersionTLS12, InsecureSkipVerify: o.insecure}
	if o.ca != "" {
		b, e := os.ReadFile(o.ca)
		if e != nil {
			return e
		}
		pool := x509.NewCertPool()
		if !pool.AppendCertsFromPEM(b) {
			return fmt.Errorf("invalid CA")
		}
		tlsConfig.RootCAs = pool
	}
	tr := &http.Transport{MaxIdleConns: o.streams * 2, MaxIdleConnsPerHost: o.streams * 2, DisableCompression: true, TLSClientConfig: tlsConfig, ForceAttemptHTTP2: false}
	defer tr.CloseIdleConnections()
	client := &http.Client{Transport: tr, CheckRedirect: func(_ *http.Request, _ []*http.Request) error { return http.ErrUseLastResponse }}
	begin := time.Now()
	admission, cancel := context.WithDeadline(context.Background(), begin.Add(o.duration))
	defer cancel()
	m := &measurements{Errors: map[string]int64{}}
	var seq atomic.Uint64
	var wg sync.WaitGroup
	reportStop := make(chan struct{})
	reportDone := make(chan error, 1)
	if o.interval > 0 && o.jsonOut != "" {
		go func() {
			f, e := os.OpenFile(o.jsonOut+".windows.jsonl", os.O_CREATE|os.O_EXCL|os.O_WRONLY, 0644)
			if e != nil {
				reportDone <- e
				return
			}
			defer f.Close()
			t := time.NewTicker(o.interval)
			defer t.Stop()
			enc := json.NewEncoder(f)
			previous := histogramWindow{}
			for {
				select {
				case <-reportStop:
					reportDone <- enc.Encode(m.window(o, begin, &previous))
					return
				case <-t.C:
					if e = enc.Encode(m.window(o, begin, &previous)); e != nil {
						reportDone <- e
						return
					}
				}
			}
		}()
	}
	request := func() {
		m.mu.Lock()
		m.Started++
		m.Active++
		if m.Active > m.Peak {
			m.Peak = m.Active
		}
		m.mu.Unlock()
		// Do not cancel active requests when the admission window closes: otherwise long streams
		// are censored and a clean campaign can finish without ever checking their terminator.
		ctx, stop := context.WithTimeout(context.Background(), o.timeout)
		defer stop()
		err := runRequest(ctx, client, o, fmt.Sprintf("%s-%d-%d", o.label, begin.UnixNano(), seq.Add(1)), m)
		m.mu.Lock()
		m.Active--
		if err == nil {
			m.OK++
		} else {
			m.Failed++
			key := err.Error()
			if errors.Is(err, context.DeadlineExceeded) || ctx.Err() != nil {
				key = "request_timeout"
			}
			if len(m.Errors) < 32 || m.Errors[key] > 0 {
				m.Errors[key]++
			} else {
				m.Errors["other"]++
			}
		}
		m.mu.Unlock()
	}
	if o.qps == 0 {
		for i := 0; i < o.streams; i++ {
			wg.Add(1)
			go func(i int) {
				defer wg.Done()
				if o.rampMs > 0 {
					t := time.NewTimer(time.Duration(int64(o.rampMs)*int64(i)/int64(o.streams)) * time.Millisecond)
					defer t.Stop()
					select {
					case <-t.C:
					case <-admission.Done():
						return
					}
				}
				for admission.Err() == nil {
					request()
				}
			}(i)
		}
	} else {
		// A semaphore avoids a startup worker-readiness race. No request queue or catch-up.
		slots := make(chan struct{}, o.streams)
		period := time.Duration(float64(time.Second) / o.qps)
		next := begin
		for admission.Err() == nil {
			wait := time.Until(next)
			if wait > 0 {
				t := time.NewTimer(wait)
				select {
				case <-t.C:
				case <-admission.Done():
				}
				t.Stop()
			}
			if admission.Err() != nil {
				break
			}
			select {
			case slots <- struct{}{}:
				wg.Add(1)
				go func() { defer wg.Done(); defer func() { <-slots }(); request() }()
			default:
				m.mu.Lock()
				m.Dropped++
				m.mu.Unlock()
			}
			next = next.Add(period)
			if lag := time.Since(next); lag >= period {
				missed := int64(lag / period)
				m.mu.Lock()
				m.Dropped += missed
				m.mu.Unlock()
				next = next.Add(time.Duration(missed) * period)
			}
		}
	}
	wg.Wait()
	elapsed := time.Since(begin)
	close(reportStop)
	if o.interval > 0 && o.jsonOut != "" {
		if e := <-reportDone; e != nil {
			return e
		}
	}
	r := m.snapshot(o, o.duration, elapsed-o.duration)
	r.AdmissionStart = float64(begin.UnixNano()) / 1e9
	r.AdmissionEnd = r.AdmissionStart + o.duration.Seconds()
	if o.jsonOut != "" {
		if e := writeJSON(o.jsonOut, r); e != nil {
			return e
		}
	}
	fmt.Printf("started=%d ok=%d failed=%d scheduled_dropped=%d\n", r.Started, r.OK, r.Failed, r.Dropped)
	if r.Started == 0 || r.OK+r.Failed+r.Cancelled != r.Started {
		return fmt.Errorf("invalid request accounting")
	}
	if r.Failed > 0 || r.Dropped > 0 {
		return fmt.Errorf("client failures or missed scheduled requests; raw results retained")
	}
	return nil
}

var vocab = strings.Fields(`the quick brown fox jumps over a lazy dog while gateways proxy tokens
between clients and models with predictable latency and bounded jitter under sustained concurrent
load which is exactly what this backend exists to make measurable`)

func expectedToken(i int) string { return vocab[i%len(vocab)] + " " }

func runRequest(ctx context.Context, c *http.Client, o opts, id string, m *measurements) error {
	body := map[string]any{"stream": o.stream, "model": o.model, "max_tokens": o.tokens, "messages": []any{map[string]any{"role": "user", "content": "benchmark"}}}
	b, _ := json.Marshal(body)
	req, e := http.NewRequestWithContext(ctx, "POST", o.url, bytes.NewReader(b))
	if e != nil {
		return e
	}
	req.Header.Set("Content-Type", "application/json")
	if o.stream {
		req.Header.Set("Accept", "text/event-stream")
	}
	req.Header.Set("X-Benchmark-Request-ID", id)
	if o.api == "anthropic" {
		req.Header.Set("Anthropic-Version", "2023-06-01")
	}
	for _, h := range o.headers {
		parts := strings.SplitN(h, ":", 2)
		req.Header.Set(strings.TrimSpace(parts[0]), strings.TrimSpace(parts[1]))
	}
	start := time.Now()
	resp, e := c.Do(req)
	if e != nil {
		return fmt.Errorf("transport_error: %w", e)
	}
	defer resp.Body.Close()
	if resp.StatusCode != 200 {
		io.Copy(io.Discard, io.LimitReader(resp.Body, 65536))
		return fmt.Errorf("http_%d", resp.StatusCode)
	}
	if !o.stream {
		return unary(resp.Body, o, m, start)
	}
	if !strings.HasPrefix(resp.Header.Get("Content-Type"), "text/event-stream") {
		return fmt.Errorf("expected_sse_content_type")
	}
	return readSSE(resp.Body, o, m, start)
}
func unary(r io.Reader, o opts, m *measurements, start time.Time) error {
	var msg struct {
		Choices []struct {
			Message struct {
				Content string `json:"content"`
			} `json:"message"`
			Finish string `json:"finish_reason"`
		} `json:"choices"`
		Content []struct {
			Text string `json:"text"`
		} `json:"content"`
		Stop string `json:"stop_reason"`
	}
	limited := &io.LimitedReader{R: r, N: (32 << 20) + 1}
	dec := json.NewDecoder(limited)
	if e := dec.Decode(&msg); e != nil {
		return fmt.Errorf("invalid_json")
	}
	var extra any
	if e := dec.Decode(&extra); e != io.EOF {
		return fmt.Errorf("trailing_json_data")
	}
	if limited.N == 0 {
		return fmt.Errorf("response_too_large")
	}
	text := ""
	if o.api == "anthropic" {
		for _, x := range msg.Content {
			text += x.Text
		}
		if msg.Stop != "end_turn" {
			return fmt.Errorf("missing_finish")
		}
	} else {
		if len(msg.Choices) != 1 || msg.Choices[0].Finish != "stop" {
			return fmt.Errorf("missing_finish")
		}
		text = msg.Choices[0].Message.Content
	}
	var expected strings.Builder
	for i := 0; i < o.tokens; i++ {
		expected.WriteString(expectedToken(i))
	}
	if text != expected.String() {
		return fmt.Errorf("content_mismatch")
	}
	m.mu.Lock()
	m.Duration.add(float64(time.Since(start)) / float64(time.Millisecond))
	m.Tokens += int64(o.tokens)
	m.mu.Unlock()
	return nil
}

// SSE records end at a blank line; comments and multi-line data follow the SSE framing rules.
// Content is validated independently of event boundaries, so legal coalescing does not look like loss.
func readSSE(r io.Reader, o opts, m *measurements, start time.Time) error {
	sc := bufio.NewScanner(r)
	sc.Buffer(make([]byte, 4096), 1<<20)
	var data []string
	var pending string
	count := 0
	ended := false
	finish := false
	prev := time.Time{}
	dispatch := func() error {
		if len(data) == 0 {
			return nil
		}
		payload := strings.Join(data, "\n")
		data = nil
		if ended {
			return fmt.Errorf("data_after_terminator")
		}
		if payload == "[DONE]" {
			if o.api != "openai" || !finish {
				return fmt.Errorf("invalid_terminator")
			}
			ended = true
			return nil
		}
		var msg struct {
			Type  string `json:"type"`
			Delta struct {
				Type string `json:"type"`
				Text string `json:"text"`
				Stop string `json:"stop_reason"`
			} `json:"delta"`
			Choices []struct {
				Delta struct {
					Content string `json:"content"`
				} `json:"delta"`
				Finish *string `json:"finish_reason"`
			} `json:"choices"`
			Error json.RawMessage `json:"error"`
		}
		if json.Unmarshal([]byte(payload), &msg) != nil {
			return fmt.Errorf("malformed_sse_json")
		}
		if len(msg.Error) > 0 || msg.Type == "error" {
			return fmt.Errorf("sse_error")
		}
		text := ""
		wasFinished := finish
		if o.api == "anthropic" {
			switch msg.Type {
			case "content_block_delta":
				if msg.Delta.Type == "text_delta" {
					text = msg.Delta.Text
				}
			case "message_delta":
				finish = msg.Delta.Stop == "end_turn"
			case "message_stop":
				if !finish {
					return fmt.Errorf("missing_finish")
				}
				ended = true
			}
		} else if len(msg.Choices) > 0 {
			text = msg.Choices[0].Delta.Content
			if msg.Choices[0].Finish != nil {
				finish = *msg.Choices[0].Finish == "stop"
			}
		}
		if text == "" {
			return nil
		}
		if wasFinished || ended {
			return fmt.Errorf("content_after_finish")
		}
		pending += text
		now := time.Now()
		for pending != "" {
			if count >= o.tokens {
				return fmt.Errorf("extra_content")
			}
			want := expectedToken(count)
			if len(pending) < len(want) {
				if !strings.HasPrefix(want, pending) {
					return fmt.Errorf("token_order_or_content")
				}
				break
			}
			if !strings.HasPrefix(pending, want) {
				return fmt.Errorf("token_order_or_content")
			}
			pending = pending[len(want):]
			m.mu.Lock()
			if count == 0 {
				m.TTFT.add(float64(now.Sub(start)) / float64(time.Millisecond))
			} else {
				gap := float64(now.Sub(prev)) / float64(time.Millisecond)
				m.Gaps.add(gap)
				m.Jitter.add(math.Abs(gap - float64(o.cadenceM)))
			}
			m.Tokens++
			m.mu.Unlock()
			prev = now
			count++
		}
		return nil
	}
	for sc.Scan() {
		line := sc.Text()
		if line == "" {
			if e := dispatch(); e != nil {
				return e
			}
			continue
		}
		if strings.HasPrefix(line, "data:") {
			v := strings.TrimPrefix(line, "data:")
			v = strings.TrimPrefix(v, " ")
			data = append(data, v)
		}
	}
	if e := sc.Err(); e != nil {
		return fmt.Errorf("stream_read: %w", e)
	}
	if len(data) > 0 || !ended || !finish || count != o.tokens || pending != "" {
		return fmt.Errorf("incomplete_stream")
	}
	m.mu.Lock()
	m.Duration.add(float64(time.Since(start)) / float64(time.Millisecond))
	m.mu.Unlock()
	return nil
}
