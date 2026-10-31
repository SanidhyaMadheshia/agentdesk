// stream.go: talking to vLLM and timing each request.
//
// How a streaming chat completion works:
//  1. We POST the whole conversation (system prompt + history) with "stream": true.
//  2. vLLM runs PREFILL: it processes every prompt token once to fill the KV cache.
//     Prefill time is most of the time-to-first-token (TTFT). Prefix caching skips
//     prefill for tokens it has already seen, which is what experiment 01 measured.
//  3. vLLM then runs DECODE: one new token per step. Each token arrives as a
//     server-sent event (SSE) line: `data: {json}`. The gap between tokens is the
//     inter-token latency (ITL).
//  4. A final event carries token counts (`usage`), then `data: [DONE]`.
package main

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"strings"
	"time"
)

// record is one model call, written as one JSON line.
type record struct {
	Session      int     `json:"session"`
	Turn         int     `json:"turn"`
	StartUnixMs  int64   `json:"start_unix_ms"`
	PromptTokens int     `json:"prompt_tokens"`
	OutputTokens int     `json:"output_tokens"`
	TTFTMs       float64 `json:"ttft_ms"`
	ITLMs        float64 `json:"itl_ms"` // mean inter-token latency: (last token - first token) / (tokens - 1)
	LatencyMs    float64 `json:"latency_ms"`
	Err          string  `json:"error,omitempty"`
}

type usage struct {
	PromptTokens     int `json:"prompt_tokens"`
	CompletionTokens int `json:"completion_tokens"`
}

type streamChunk struct {
	Choices []struct {
		Delta struct {
			Content string `json:"content"`
		} `json:"delta"`
	} `json:"choices"`
	Usage *usage `json:"usage"`
	Error *struct {
		Message string `json:"message"`
	} `json:"error"`
}

// readStream parses an OpenAI-style server-sent-event stream. It calls onToken for each non-empty
// content delta and returns the usage block that arrives last when stream_options.include_usage is set.
func readStream(r io.Reader, onToken func(string)) (usage, error) {
	var u usage
	// Scanner reads line by line as bytes arrive, so tokens are timed when they land, not at the end.
	// Its default 64 KB line limit is fine: each SSE line holds one token's delta.
	sc := bufio.NewScanner(r)
	for sc.Scan() {
		data, ok := strings.CutPrefix(sc.Text(), "data:")
		if !ok {
			continue // blank event separators and ": comment" lines
		}
		data = strings.TrimSpace(data)
		if data == "[DONE]" {
			return u, nil
		}
		var c streamChunk
		if err := json.Unmarshal([]byte(data), &c); err != nil {
			return u, fmt.Errorf("bad stream chunk %q: %w", data, err)
		}
		if c.Error != nil {
			return u, fmt.Errorf("server error mid-stream: %s", c.Error.Message)
		}
		if c.Usage != nil {
			u = *c.Usage
		}
		for _, ch := range c.Choices {
			if ch.Delta.Content != "" {
				onToken(ch.Delta.Content)
			}
		}
	}
	if err := sc.Err(); err != nil {
		return u, err
	}
	return u, errors.New("stream ended without [DONE]")
}

type client struct {
	http      *http.Client
	url       string
	model     string
	maxTokens int
	timeout   time.Duration
}

// chat sends one streaming chat completion and returns its timings plus the reply text.
func (c *client) chat(ctx context.Context, msgs []message) (record, string) {
	var rec record
	// Per-request deadline layered on the parent ctx: Ctrl-C (parent) or a hung server (timeout)
	// both abort the HTTP call and close the connection.
	ctx, cancel := context.WithTimeout(ctx, c.timeout)
	defer cancel()

	body, err := json.Marshal(map[string]any{
		"model":                c.model,
		"messages":             msgs,
		"tools":                tools,
		"tool_choice":          "none",
		"max_tokens":           c.maxTokens,
		"min_tokens":           c.maxTokens, // fixed output length keeps runs comparable
		"temperature":          0,
		"stream":               true,
		"stream_options":       map[string]bool{"include_usage": true},
		"chat_template_kwargs": map[string]bool{"enable_thinking": false},
	})
	if err != nil {
		rec.Err = err.Error()
		return rec, ""
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, c.url+"/v1/chat/completions", bytes.NewReader(body))
	if err != nil {
		rec.Err = err.Error()
		return rec, ""
	}
	req.Header.Set("Content-Type", "application/json")

	start := time.Now()
	rec.StartUnixMs = start.UnixMilli()
	resp, err := c.http.Do(req)
	if err != nil {
		rec.Err = err.Error()
		return rec, ""
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		b, _ := io.ReadAll(io.LimitReader(resp.Body, 2048))
		rec.Err = fmt.Sprintf("HTTP %d: %s", resp.StatusCode, bytes.TrimSpace(b))
		return rec, ""
	}

	// TTFT = start -> first content token (queueing + prefill + one decode step).
	// ITL  = (last token - first token) / (tokens - 1): average decode step as the client sees it.
	var reply strings.Builder
	var first, last time.Time
	u, err := readStream(resp.Body, func(tok string) {
		now := time.Now()
		if first.IsZero() {
			first = now
		}
		last = now
		reply.WriteString(tok)
	})
	rec.LatencyMs = ms(time.Since(start))
	rec.PromptTokens, rec.OutputTokens = u.PromptTokens, u.CompletionTokens
	if err != nil {
		rec.Err = err.Error()
	}
	if !first.IsZero() {
		rec.TTFTMs = ms(first.Sub(start))
		if rec.OutputTokens > 1 {
			rec.ITLMs = ms(last.Sub(first)) / float64(rec.OutputTokens-1)
		}
	}
	return rec, reply.String()
}

// runSession plays one conversation turn by turn, feeding each reply back into the history.
func runSession(ctx context.Context, c *client, s *session, out chan<- record) {
	// The history only grows: turn N's prompt = turn N-1's prompt + reply + new message.
	// So everything before the new message is a prefix vLLM has already cached.
	history := []message{{"system", systemPrompt}}
	for turn := range s.turns {
		history = append(history, s.userTurn(turn))
		rec, reply := c.chat(ctx, history)
		if ctx.Err() != nil {
			return // interrupted: don't count cancelled requests as failures
		}
		rec.Session, rec.Turn = s.id, turn
		out <- rec
		if rec.Err != "" {
			return // history no longer matches what the model saw; end this session
		}
		history = append(history, message{"assistant", reply})
	}
}

func ms(d time.Duration) float64 { return float64(d) / float64(time.Millisecond) }
