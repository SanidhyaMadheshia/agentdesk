package main

import (
	"context"
	"fmt"
	"io"
	"math"
	"net/http"
	"slices"
	"strconv"
	"strings"
	"time"
)

// percentile returns the nearest-rank p-th percentile (0 < p <= 100) of sorted values, or NaN if empty.
// Nearest-rank always returns a value that was actually observed (no interpolation), which is what
// you want for latency: "p95 = 535 ms" means a real request took 535 ms.
func percentile(sorted []float64, p float64) float64 {
	if len(sorted) == 0 {
		return math.NaN()
	}
	i := int(math.Ceil(p/100*float64(len(sorted)))) - 1
	return sorted[max(i, 0)]
}

func printSummary(w io.Writer, recs []record, wall time.Duration, hitRate float64) {
	var ttft, itl, lat []float64
	var outTokens, promptTokens, failed int
	for _, r := range recs {
		if r.Err != "" {
			failed++
			continue
		}
		ttft, itl, lat = append(ttft, r.TTFTMs), append(itl, r.ITLMs), append(lat, r.LatencyMs)
		outTokens += r.OutputTokens
		promptTokens += r.PromptTokens
	}
	slices.Sort(ttft)
	slices.Sort(itl)
	slices.Sort(lat)
	ok := len(recs) - failed

	fmt.Fprintf(w, "requests      %d ok, %d failed, wall %.1fs\n", ok, failed, wall.Seconds())
	if ok > 0 {
		fmt.Fprintf(w, "tokens        prompt avg %d, output %d total -> %.1f output tok/s\n",
			promptTokens/ok, outTokens, float64(outTokens)/wall.Seconds())
	}
	fmt.Fprintf(w, "TTFT ms       p50 %.0f  p95 %.0f  p99 %.0f\n", percentile(ttft, 50), percentile(ttft, 95), percentile(ttft, 99))
	fmt.Fprintf(w, "ITL ms        p50 %.1f  p95 %.1f\n", percentile(itl, 50), percentile(itl, 95))
	fmt.Fprintf(w, "latency ms    p50 %.0f  p95 %.0f\n", percentile(lat, 50), percentile(lat, 95))
	if math.IsNaN(hitRate) {
		fmt.Fprintln(w, "prefix cache  n/a (disabled or metrics unavailable)")
	} else {
		fmt.Fprintf(w, "prefix cache  %.1f%% of prompt tokens hit during this run\n", hitRate*100)
	}
}

// sumMetric adds up every series of a Prometheus counter in a text-format metrics body.
func sumMetric(body, name string) float64 {
	var total float64
	for line := range strings.Lines(body) {
		if !strings.HasPrefix(line, name+"{") && !strings.HasPrefix(line, name+" ") {
			continue
		}
		f := strings.Fields(line)
		if v, err := strconv.ParseFloat(f[len(f)-1], 64); err == nil {
			total += v
		}
	}
	return total
}

// prefixCounters reads vLLM's prefix-cache counters (token counts) from /metrics.
func prefixCounters(ctx context.Context, hc *http.Client, base string) (hits, queries float64, err error) {
	ctx, cancel := context.WithTimeout(ctx, 5*time.Second)
	defer cancel()
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, base+"/metrics", nil)
	if err != nil {
		return 0, 0, err
	}
	resp, err := hc.Do(req)
	if err != nil {
		return 0, 0, err
	}
	defer resp.Body.Close()
	b, err := io.ReadAll(resp.Body)
	if err != nil {
		return 0, 0, err
	}
	body := string(b)
	return sumMetric(body, "vllm:prefix_cache_hits_total"), sumMetric(body, "vllm:prefix_cache_queries_total"), nil
}
