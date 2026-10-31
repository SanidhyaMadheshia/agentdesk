# 01: Prefix caching on agent-shaped traffic

**Date:** 2026-10-31
**Question:** how much does vLLM's automatic prefix caching help multi-turn agent traffic on an RTX 3050 6 GB?

## Setup

| | |
|---|---|
| Server | vLLM 0.32.0, `serving/compose.yaml`: Qwen3-1.7B (bf16), `--gpu-memory-utilization 0.92 --max-num-seqs 32 --max-model-len 8192` |
| KV cache | 10,688 tokens (same in both modes) |
| Traffic | `loadgen`, seed 1. Each session: shared ~1.7k-token system prompt + 4 tool schemas, 3–8 turns, a fake tool result appended per turn, history grows each turn |
| Per call | 64 output tokens fixed (`min_tokens = max_tokens`), temperature 0, thinking off, streaming |
| Prompt size | ~1,950 tokens average |
| Sessions | 8 / 16 / 32 at concurrency 1 / 4 / 16 (49 / 95 / 185 requests) |
| Modes | `--no-enable-prefix-caching` vs `--enable-prefix-caching`, server restarted between modes, one warm-up session before measuring |
| Reproduce | `bench/exp01-prefix-cache.sh` (raw JSONL in `bench/raw/exp01/`, not committed) |

All 1,156 requests succeeded in both modes.

## Results

| Concurrency | Cache | TTFT p50 | TTFT p95 | ITL p50 | Output tok/s | Hit rate |
|---|---|---|---|---|---|---|
| 1 | off | 638 ms | 737 ms | 30.7 ms | 25.0 | — |
| 1 | on | 69 ms | 75 ms | 30.8 ms | 32.0 | 96.2% |
| 4 | off | 1,167 ms | 1,951 ms | 57.7 ms | 49.9 | — |
| 4 | on | 135 ms | 197 ms | 38.2 ms | 90.6 | 97.2% |
| 16 | off | 12,399 ms | 15,464 ms | 69.6 ms | 56.3 | — |
| 16 | on | 283 ms | 535 ms | 53.9 ms | 216.6 | 96.9% |

**Headline:** prefix caching cut p95 TTFT by 90% at concurrency 1 and 4, and by 96.5% at concurrency 16. Output throughput at concurrency 16 went from 56 to 217 tokens/s (3.8x).

## Why

1. **TTFT at concurrency 1 (−90%).** With the cache off, every turn re-runs prefill on all ~1,950 prompt tokens (~640 ms). With it on, ~96% of those tokens are already in the KV cache (the system prompt and tools from other sessions, plus this session's earlier turns), so only the new tool-result message needs prefill.
2. **ITL is unchanged at concurrency 1** (30.7 vs 30.8 ms). Decoding one token costs the same either way; caching only removes prefill work. That's a useful sanity check that the comparison is fair.
3. **ITL improves under load** (57.7 → 38.2 ms at c=4). vLLM's chunked prefill runs prefill chunks in the same steps as other requests' decodes. Less prefill means lighter steps, so decoding gets faster for everyone.
4. **The c=16 TTFT collapse with the cache off (12–15 s)** is most likely queueing on KV-cache memory. 10,688 tokens hold only ~5 private copies of a ~2k-token prompt, so most of the 16 sessions wait. With the cache on, the shared prefix is stored once and each sequence only needs memory for its own tokens, so many more run at once. *Not yet verified:* check `vllm:num_requests_waiting` / `vllm:num_requests_running` during a c=16 run to confirm.

## What this means for the project

- Agent traffic is extremely cache-friendly (~97% hit rate) **as long as the prompt prefix stays byte-identical**. Anything that changes early tokens per request (timestamps, per-user data, or reordered tools in the system prompt) would throw most of this away. That's a harness rule: put shared content first, per-request content last.
- On this GPU, KV-cache memory decides capacity, not compute. Prefix sharing is the main thing that lets more conversations run at once.
- With several replicas, a session's turns only hit the cache on the replica that already holds its prefix. That's why phase 5 builds prefix-aware routing and compares it with round-robin.

## Limits of this run

- One seed, one run per cell. Differences this large are well outside run-to-run noise, but the small differences (e.g. ITL at c=1) are not.
- Tool results are sent as user messages (`tool_choice: none`), not real tool-call messages. Prompt shapes are realistic; the content isn't.
- Fixed 64-token outputs. Real replies vary in length, which affects the decode share of latency.
