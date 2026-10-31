package main

import (
	"math"
	"strings"
	"testing"
)

func TestReadStream(t *testing.T) {
	in := strings.Join([]string{
		`data: {"choices":[{"delta":{"role":"assistant","content":""}}]}`,
		``,
		`: keep-alive comment`,
		`data: {"choices":[{"delta":{"content":"Hel"}}]}`,
		`data:{"choices":[{"delta":{"content":"lo"}}]}`,
		`data: {"choices":[],"usage":{"prompt_tokens":12,"completion_tokens":2}}`,
		`data: [DONE]`,
	}, "\n")
	var toks []string
	u, err := readStream(strings.NewReader(in), func(s string) { toks = append(toks, s) })
	if err != nil {
		t.Fatal(err)
	}
	if got := strings.Join(toks, "|"); got != "Hel|lo" {
		t.Errorf("tokens = %q, want Hel|lo (empty role delta must be skipped)", got)
	}
	if u.PromptTokens != 12 || u.CompletionTokens != 2 {
		t.Errorf("usage = %+v", u)
	}
}

func TestReadStreamErrors(t *testing.T) {
	cases := map[string]string{
		"no DONE":      `data: {"choices":[{"delta":{"content":"x"}}]}`,
		"server error": `data: {"error":{"message":"out of KV cache"}}`,
		"bad json":     `data: {not json`,
	}
	for name, in := range cases {
		if _, err := readStream(strings.NewReader(in), func(string) {}); err == nil {
			t.Errorf("%s: expected error", name)
		}
	}
}

func TestPercentile(t *testing.T) {
	xs := []float64{1, 2, 3, 4, 5, 6, 7, 8, 9, 10}
	for p, want := range map[float64]float64{50: 5, 95: 10, 99: 10, 10: 1, 1: 1} {
		if got := percentile(xs, p); got != want {
			t.Errorf("p%v = %v, want %v", p, got, want)
		}
	}
	if !math.IsNaN(percentile(nil, 50)) {
		t.Error("empty input should give NaN")
	}
}

func TestSumMetric(t *testing.T) {
	body := `# HELP vllm:prefix_cache_hits_total Hits.
# TYPE vllm:prefix_cache_hits_total counter
vllm:prefix_cache_hits_total{engine="0",model_name="m"} 100.0
vllm:prefix_cache_hits_total{engine="1",model_name="m"} 50.0
vllm:prefix_cache_hits_total_created{engine="0"} 1.7e9
vllm:prefix_cache_queries_total{engine="0",model_name="m"} 400.0
`
	if got := sumMetric(body, "vllm:prefix_cache_hits_total"); got != 150 {
		t.Errorf("hits = %v, want 150 (must not include _created)", got)
	}
	if got := sumMetric(body, "vllm:missing"); got != 0 {
		t.Errorf("missing = %v", got)
	}
}

func TestSessionDeterministic(t *testing.T) {
	a, b := newSession(3, 42, 3, 8), newSession(3, 42, 3, 8)
	if a.turns != b.turns || a.order != b.order {
		t.Fatal("same seed and id must give the same session")
	}
	if a.turns < 3 || a.turns > 8 {
		t.Errorf("turns %d outside [3,8]", a.turns)
	}
	for turn := range a.turns {
		if a.userTurn(turn) != b.userTurn(turn) {
			t.Fatalf("turn %d differs", turn)
		}
	}
}

func TestSystemPromptShared(t *testing.T) {
	if len(systemPrompt) < 6000 {
		t.Errorf("system prompt %d chars, want >= 6000 (~1.5k tokens)", len(systemPrompt))
	}
}
