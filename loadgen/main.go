// Command loadgen replays agent-shaped chat traffic against an OpenAI-compatible server (vLLM)
// and records time-to-first-token and inter-token latency per request.
package main

import (
	"context"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"log/slog"
	"math"
	"net/http"
	"os"
	"os/signal"
	"path/filepath"
	"sync"
	"syscall"
	"time"
)

type config struct {
	url, model, out       string
	concurrency, sessions int
	minTurns, maxTurns    int
	maxTokens             int
	seed                  uint64
	timeout               time.Duration
}

func parseFlags() (config, error) {
	var c config
	flag.StringVar(&c.url, "url", "http://localhost:8000", "server base URL")
	flag.StringVar(&c.model, "model", "Qwen/Qwen3-1.7B", "model name")
	flag.StringVar(&c.out, "out", "", "JSONL output path (empty: summary only)")
	flag.IntVar(&c.concurrency, "concurrency", 4, "sessions running at the same time")
	flag.IntVar(&c.sessions, "sessions", 8, "total sessions")
	flag.IntVar(&c.minTurns, "min-turns", 3, "min model calls per session")
	flag.IntVar(&c.maxTurns, "max-turns", 8, "max model calls per session")
	flag.IntVar(&c.maxTokens, "max-tokens", 64, "output tokens per call (fixed)")
	flag.Uint64Var(&c.seed, "seed", 1, "random seed; same seed = same traffic")
	flag.DurationVar(&c.timeout, "timeout", 2*time.Minute, "per-request timeout")
	flag.Parse()

	switch {
	case c.concurrency < 1, c.sessions < 1:
		return c, errors.New("-concurrency and -sessions must be >= 1")
	case c.minTurns < 1 || c.maxTurns < c.minTurns:
		return c, errors.New("need 1 <= -min-turns <= -max-turns")
	case c.maxTokens < 1:
		return c, errors.New("-max-tokens must be >= 1")
	}
	return c, nil
}

func main() {
	cfg, err := parseFlags()
	if err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(2)
	}
	slog.SetDefault(slog.New(slog.NewJSONHandler(os.Stderr, nil)))
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()
	if err := run(ctx, cfg); err != nil {
		slog.Error("run failed", "err", err)
		os.Exit(1)
	}
}

func run(ctx context.Context, cfg config) error {
	tr := http.DefaultTransport.(*http.Transport).Clone()
	tr.MaxIdleConnsPerHost = cfg.concurrency // default of 2 would reopen connections under load
	c := &client{http: &http.Client{Transport: tr}, url: cfg.url, model: cfg.model, maxTokens: cfg.maxTokens, timeout: cfg.timeout}

	var enc *json.Encoder
	if cfg.out != "" {
		if err := os.MkdirAll(filepath.Dir(cfg.out), 0o755); err != nil {
			return err
		}
		f, err := os.Create(cfg.out)
		if err != nil {
			return err
		}
		defer f.Close()
		enc = json.NewEncoder(f)
	}

	hits0, queries0, metricsErr := prefixCounters(ctx, c.http, cfg.url)
	if metricsErr != nil {
		slog.Warn("metrics unavailable, prefix hit rate skipped", "err", metricsErr)
	}
	slog.Info("starting", "concurrency", cfg.concurrency, "sessions", cfg.sessions, "seed", cfg.seed)

	// Bounded worker pool:
	//   producer goroutine --jobs(session ids)--> N workers --out(records)--> this goroutine
	// N = concurrency, so at most N sessions talk to vLLM at once. Unbuffered channels give
	// backpressure for free: nobody runs ahead of the slowest stage.
	// Only this goroutine touches recs and the file, so no mutex is needed.
	start := time.Now()
	jobs, out := make(chan int), make(chan record)
	var wg sync.WaitGroup
	for range cfg.concurrency {
		wg.Go(func() {
			for id := range jobs {
				runSession(ctx, c, newSession(id, cfg.seed, cfg.minTurns, cfg.maxTurns), out)
			}
		})
	}
	go func() {
		defer close(jobs)
		for id := range cfg.sessions {
			select {
			case jobs <- id:
			case <-ctx.Done():
				return
			}
		}
	}()
	// Close `out` only after every worker returns; that ends the `range out` loop below.
	go func() { wg.Wait(); close(out) }()

	var recs []record
	var writeErr error
	failed := 0
	for r := range out {
		recs = append(recs, r)
		if r.Err != "" {
			failed++
			slog.Warn("request failed", "session", r.Session, "turn", r.Turn, "err", r.Err)
		}
		if enc != nil && writeErr == nil {
			writeErr = enc.Encode(r) // keep draining on error so workers don't block
		}
	}
	wall := time.Since(start)

	// vLLM counters are cumulative since server start, so the rate for this run is
	// (hits_after - hits_before) / (queries_after - queries_before). Both count prompt tokens.
	hitRate := math.NaN()
	if metricsErr == nil {
		// Background context: still read final counters after Ctrl-C.
		if hits1, queries1, err := prefixCounters(context.Background(), c.http, cfg.url); err == nil && queries1 > queries0 {
			hitRate = (hits1 - hits0) / (queries1 - queries0)
		}
	}
	printSummary(os.Stdout, recs, wall, hitRate)

	if writeErr != nil {
		return fmt.Errorf("writing %s: %w", cfg.out, writeErr)
	}
	if failed > 0 {
		return fmt.Errorf("%d of %d requests failed", failed, len(recs))
	}
	return nil
}
