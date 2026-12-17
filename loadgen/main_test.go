package main

import (
	"context"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"
)

func fixture(text, ending string) string {
	return fmt.Sprintf("data: {\"choices\":[{\"delta\":{\"content\":%q},\"finish_reason\":null}]}\n\n", text) + ending
}

const ending = "data: {\"choices\":[{\"delta\":{},\"finish_reason\":\"stop\"}]}\n\ndata: [DONE]\n\n"

func TestIntegrity(t *testing.T) {
	tests := []struct {
		name, body string
		tokens     int
		ok         bool
	}{
		{"complete", fixture("the ", ending), 1, true},
		{"truncated", fixture("the ", ""), 1, false},
		{"missing token", fixture("the ", ending), 2, false},
		{"wrong order", fixture("quick ", ending), 1, false},
		{"duplicate", fixture("the the ", ending), 2, false},
		{"coalesced", fixture("the quick ", ending), 2, true},
		{"split", fixture("th", fixture("e ", ending)), 1, true},
		{"bad JSON", "data: {bad}\n\n", 1, false},
		{"unterminated data after end", fixture("the ", ending) + "data: {bad}", 1, false},
		{"final chunk includes content", "data: {\"choices\":[{\"delta\":{\"content\":\"the \"},\"finish_reason\":\"stop\"}]}\n\ndata: [DONE]\n\n", 1, true},
		{"missing finish", fixture("the ", "data: [DONE]\n\n"), 1, false},
		{"error event", fixture("the ", "data: {\"error\":{}}\n\n"), 1, false},
		{"multiline", "data: {\"choices\":\ndata: [{\"delta\":{\"content\":\"the \"},\"finish_reason\":null}]}\n\n" + ending, 1, true},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			err := readSSE(strings.NewReader(tt.body), opts{api: "openai", tokens: tt.tokens}, &measurements{}, time.Now())
			if (err == nil) != tt.ok {
				t.Fatalf("error=%v want success=%v", err, tt.ok)
			}
		})
	}
}
func TestUnaryTrailingData(t *testing.T) {
	body := `{"choices":[{"message":{"content":"the "},"finish_reason":"stop"}]}`
	for _, suffix := range []string{"", " {}", " garbage"} {
		err := unary(strings.NewReader(body+suffix), opts{api: "openai", tokens: 1}, &measurements{}, time.Now())
		if (err == nil) != (suffix == "") {
			t.Fatalf("suffix %q: %v", suffix, err)
		}
	}
}
func TestWindowAccounting(t *testing.T) {
	m := &measurements{Started: 1, OK: 1}
	m.Duration.add(10)
	previous := histogramWindow{}
	first := m.window(opts{duration: time.Second}, time.Now(), &previous)
	cumulative := first["cumulative"].(result)
	interval := first["interval"].(map[string]distribution)
	if cumulative.Latency.Count != interval["latency_ms"].Count {
		t.Fatal("mismatched snapshot")
	}
	next := m.window(opts{duration: time.Second}, time.Now(), &previous)
	if next["interval"].(map[string]distribution)["latency_ms"].Count != 0 {
		t.Fatal("interval repeated")
	}
}
func TestAnthropic(t *testing.T) {
	body := "data: {\"type\":\"content_block_delta\",\"delta\":{\"type\":\"text_delta\",\"text\":\"the \"}}\n\n"
	end := "data: {\"type\":\"message_delta\",\"delta\":{\"stop_reason\":\"end_turn\"}}\n\ndata: {\"type\":\"message_stop\"}\n\n"
	for _, ok := range []bool{false, true} {
		s := body
		if ok {
			s += end
		}
		err := readSSE(strings.NewReader(s), opts{api: "anthropic", tokens: 1}, &measurements{}, time.Now())
		if (err == nil) != ok {
			t.Fatal(err)
		}
	}
}
func TestSampleRule(t *testing.T) {
	h := &histogram{}
	if h.summary().P50 != nil {
		t.Fatal("empty became zero")
	}
	for i := 0; i < 9999; i++ {
		h.add(10)
	}
	if h.summary().P999 != nil {
		t.Fatal("too few observations")
	}
	h.add(10)
	d := h.summary()
	if d.P999 == nil || *d.P999 < 10 || *d.P999 > 10.1 {
		t.Fatal(d)
	}
}
func TestDeadline(t *testing.T) {
	s := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "text/event-stream")
		fmt.Fprint(w, fixture("the ", ""))
		w.(http.Flusher).Flush()
		<-r.Context().Done()
	}))
	defer s.Close()
	ctx, cancel := context.WithTimeout(context.Background(), 30*time.Millisecond)
	defer cancel()
	if runRequest(ctx, s.Client(), opts{url: s.URL, api: "openai", stream: true, tokens: 2}, "test", &measurements{}) == nil {
		t.Fatal("hanging stream accepted")
	}
}
