package main

import (
	"context"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"
)

func TestFractionalFaults(t *testing.T) {
	for _, rate := range []float64{0, .1, .3, .7, 1} {
		c := Config{Fault: "status", FaultRate: rate}
		n := 0
		for i := uint64(1); i <= 100; i++ {
			if shouldFault(c, i) {
				n++
			}
		}
		if n != int(rate*100) {
			t.Fatalf("%v: %d", rate, n)
		}
	}
}
func TestValidation(t *testing.T) {
	c := defaults()
	if !valid(c) {
		t.Fatal("defaults")
	}
	c.Tokens = 0
	if valid(c) {
		t.Fatal("zero tokens")
	}
	c = defaults()
	c.Fault = "typo"
	if valid(c) {
		t.Fatal("unknown fault")
	}
}
func TestPreHeaderReset(t *testing.T) {
	c := defaults()
	c.Fault = "reset-before-headers"
	c.FaultRate = 1
	s := httptest.NewServer(handler(c, apiOpenAI))
	defer s.Close()
	response, err := http.Post(s.URL, "application/json", strings.NewReader(`{"stream":true}`))
	if response != nil {
		response.Body.Close()
	}
	if err == nil {
		t.Fatal("pre-header reset produced an HTTP response")
	}
}
func TestCancellation(t *testing.T) {
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	if pause(ctx, time.Hour) {
		t.Fatal("cancelled wait")
	}
}
func TestProtocols(t *testing.T) {
	for _, a := range []api{apiOpenAI, apiAnthropic} {
		c := defaults()
		c.TTFT = 0
		c.Cadence = 0
		c.Tokens = 2
		w := httptest.NewRecorder()
		handler(c, a)(w, httptest.NewRequest("POST", "/", strings.NewReader(`{"model":"test-model","stream":true}`)))
		if w.Code != 200 {
			t.Fatal(w.Code)
		}
		for _, line := range strings.Split(w.Body.String(), "\n") {
			if strings.HasPrefix(line, "data: ") && line != "data: [DONE]" && !json.Valid([]byte(strings.TrimPrefix(line, "data: "))) {
				t.Fatal(line)
			}
		}
	}
}
func TestTruncation(t *testing.T) {
	c := defaults()
	c.TTFT = 0
	c.Cadence = 0
	c.Tokens = 4
	c.Fault = "truncate"
	c.FaultRate = 1
	s := httptest.NewServer(handler(c, apiOpenAI))
	defer s.Close()
	r, e := http.Post(s.URL, "application/json", strings.NewReader(`{"stream":true}`))
	if e != nil {
		t.Fatal(e)
	}
	defer r.Body.Close()
	b, e := io.ReadAll(r.Body)
	if e != nil {
		t.Fatal(e)
	}
	if strings.Contains(string(b), "[DONE]") || !strings.HasSuffix(string(b), `data: {"partial":`) {
		t.Fatal(string(b))
	}
}
