# AgentDesk: Project Context

> Working name. Rename freely.
> Last updated: 2026-10-31 (phase 3 done, scripted customer, test UI)

This file is the single source of truth for what this project is, why it exists, and how it is built. Read it before starting any work session, and update it when a decision changes.

---

## 1. One-line summary

A multi-tenant AI customer-support agent platform that runs small open models (1.7B–4B) on a self-hosted vLLM / llm-d inference stack, built to learn agentic AI, harness engineering, distributed LLM serving, and running agents at scale.

## 2. Why this project exists

The goal is learning, shown through real engineering: measured numbers, failure testing, written postmortems. It is not a feature list or a framework demo.

Topics to learn, in the owner's words:

1. Agentic AI
2. Harness engineering
3. Distributed compute and serving architecture (vLLM, llm-d)
4. Building agents at scale

The owner is a backend engineer. Prior experience (from an earlier project): Kubernetes on kind, Argo CD, Kafka, Postgres, timeout layering, game days, postmortems. This project is standalone and does not depend on or relate to any earlier project.

## 3. What the product does

Simulated customers chat with support agents for three fictional companies (tenants):

| Tenant | Domain | Example tools |
|---|---|---|
| ShopCo | E-commerce | `lookup_order`, `track_shipment`, `issue_refund`, `cancel_order` |
| FlyCo | Airline | `find_booking`, `change_flight`, `add_baggage`, `cancel_booking` |
| SaasCo | SaaS billing | `get_subscription`, `change_plan`, `apply_credit`, `reset_password` |

Each tenant has:

- Its own **tool set**, backed by real tables in Postgres (orders, bookings, subscriptions).
- Its own **policy documents** (refund rules, fare rules, plan rules), retrieved with RAG.
- Its own **LoRA adapter**, fine-tuned on Qwen3-1.7B from that tenant's tool-use traces.
- **Risky actions** (for example refunds above a threshold, cancellations) that pause for human approval.

A conversation succeeds when the final database state matches the expected state: the right refund was issued, the right flight was changed, nothing else was touched.

## 4. Why small models and why customer support

Research findings that drove this choice (checked 2026-10-23):

- NVIDIA's position paper *Small Language Models are the Future of Agentic AI* ([arXiv 2506.02153](https://arxiv.org/abs/2506.02153)) argues SLMs are "sufficiently powerful, inherently more suitable, and necessarily more economical for many invocations in agentic systems."
- Reported BFCL single-turn tool-calling scores: Qwen3-0.6B base 67.4%, Qwen3-1.7B 78.4%, Qwen3-4B 79.9%. A fine-tuned 0.6B reached 75.9% ([arXiv 2607.29250](https://arxiv.org/abs/2607.29250v1)).
- Local-agent guidance recommends ~4B models (Phi-4-mini, Qwen3-4B, Gemma 4 E4B), "always paired with grammar-constrained decoding" ([d-central](https://d-central.tech/local-llm-agent-capability/)).
- A study of edge SLMs found 1–3B models clearly beat sub-1B ones, but multi-turn accuracy topped out around 56% ([arXiv 2511.22138](https://arxiv.org/html/2511.22138v1)).

Conclusion: small models make single tool calls reliably and struggle with long reasoning chains. Support conversations are mostly 2–6 short tool calls, so they fit. A coding agent was considered and rejected because it needs long multi-step reasoning that a 1.7B model on 6 GB can't do well.

Evaluation follows the τ-bench approach (retail and airline support agents graded on final database state). Check whether its tasks can be reused.

## 5. Architecture

```
 Simulated users (agent)          Human approver (CLI / web)
         │                                  ▲
         ▼                                  │ approve / reject
   API (chat sessions) ──► queue ──► Agent workers (N in parallel)
                                     │  loop: read context → call model → run tool → repeat
                                     │  per-tenant tool registry + permissions
                                     │  RAG over tenant policies (pgvector)
                                     │  guardrails, budgets, loop detection
                                     │  durable state + audit log (Postgres)
                                     ▼
                             Model selection: WHICH MODEL?
                                     │  phase 5: hand-written cascade in Go gateway (1.7B → 4B → hosted)
                                     │  phase 5b+: vLLM Semantic Router (vllm-sr), model ID `vllm-sr/auto`
                                     │  per-tenant token budgets, cost per tenant / per conversation
                                     ▼
                             Replica routing: WHICH REPLICA?
                                     │  phase 5: hand-written Go router (LoRA-, prefix-, load-aware)
                                     │  phase 7+: llm-d scheduler on Kubernetes
                                     │  per-tenant fairness
                                     ▼
                             vLLM replicas (Qwen3-1.7B + tenant LoRAs)
                                     │  batching, KV cache, prefix cache, multi-LoRA
                                     ▼
              OpenTelemetry traces → Prometheus / Grafana dashboards
```

### Three routing layers

Each layer answers a different question. For each one, the project first builds a simple version by hand, then swaps in the real open-source project and compares the two on the same evals.

| Question | Hand-written version | Real project |
|---|---|---|
| Which model answers this request (1.7B, 4B or hosted)? | Cascade in the Go gateway | **vLLM Semantic Router (vllm-sr)** |
| Which replica of that model serves it? | Prefix/LoRA/load-aware Go router | **llm-d** inference scheduler |
| How does one replica execute it? | (not rebuilt) | **vLLM** |

Final stack: harness → vllm-sr → llm-d → vLLM. The harness keeps the agent loop, tools and conversation state; the routers only choose where each model call goes.

### Components

| Component | Language | Responsibility |
|---|---|---|
| `serving/` | YAML / shell | vLLM configs, Docker Compose, vllm-sr routing policy, later k8s and llm-d manifests |
| `gateway/` | Go | OpenAI-compatible proxy, routing policies, budgets, cascade, metrics scrape |
| `loadgen/` | Go | Agent-shaped traffic generator, records TTFT / ITL / throughput as JSONL |
| `harness/` | Python | Agent runtime, tool registry, guardrails, state, approval flow |
| `tenants/` | Python + SQL | Per-tenant tools, schemas, seed data, policy documents |
| `harness/agentdesk/simuser.py`, `evals/scripted.py` | Python | Simulated customers: LLM-played and scripted (default) |
| `harness/agentdesk/web/` | Python + HTML | Test chat UI (stdlib HTTP server, single HTML file) |
| `evals/` | Python | Task suite, DB-state grading, metrics, CI gate |
| `finetune/` | Python | Trace collection and LoRA training per tenant |
| `bench/results/` | Markdown + JSON | Every experiment: config, raw numbers, short write-up |
| `docs/postmortems/` | Markdown | Game-day and incident write-ups |

### Language choices

- **Go** for the gateway and load generator: backend work, matches the owner's strengths, good for concurrency and streaming proxies.
- **Python** for the harness, evals and fine-tuning: Pydantic, vLLM clients, training libraries all live there.
- **No agent frameworks** (LangChain, CrewAI, etc.) in the core loop. Write the loop by hand to understand it. A framework may appear only for an upstream contribution.

## 6. How the four topics map to the system

| Topic | Where it is built |
|---|---|
| Agentic AI | Multi-turn conversations, tool selection, policy following, escalation decisions, optional critic agent that reviews risky actions |
| Harness engineering | Tool registry and permissions, constrained decoding vs validate-and-retry, guardrails, context trimming, budgets, loop detection, approval pause/resume, audit log, simulated-user evals |
| Serving (vLLM) | Multi-LoRA serving, prefix caching on long tenant prompts, structured outputs, tool-call parsing, KV-cache limits, TTFT / ITL measurement |
| Model routing (vllm-sr) | Choosing a model per request by quality, latency and cost; hand-written cascade vs vllm-sr on the same evals; escalation rate and cost per conversation |
| Distributed serving (llm-d) | LoRA- and prefix-aware routing (llm-d added cache-aware LoRA routing in v0.5), multi-tenant flow control, autoscaling on queue depth and KV usage, comparing a hand-written router with llm-d |
| Agents at scale | Queue + worker pool, thousands of concurrent simulated conversations, idempotent actions (never refund twice), crash recovery, backpressure, cost per tenant, model cascade |

## 7. Hardware and environment

Verified 2026-10-31 on the owner's laptop (Dell G15 5530):

| Item | Value |
|---|---|
| GPU | NVIDIA GeForce RTX 3050 6 GB Laptop GPU, compute capability 8.6 (Ampere) |
| Driver / CUDA | 595.99.02 / CUDA 13.2 |
| CPU / RAM | 16 cores / 15 GB (about 6 GB typically available) |
| Disk | ~309 GB free |
| OS / kernel | Ubuntu 24.04, kernel 7.0.0-38-generic |
| Docker | Native Docker Engine 29.9.2 with `nvidia` runtime (context `default`). Docker Desktop also installed (context `desktop-linux`) but cannot pass the GPU through on Linux |
| Tools | kind, kubectl, helm, Go, Python 3, uv, NVIDIA Container Toolkit 1.20.1 |

Setup notes:

- After kernel updates, use `sudo apt full-upgrade` so `linux-modules-nvidia-595-open-*` keeps up with the kernel. A mismatch leaves the GPU unusable (`nvidia-smi` fails).
- Quit Docker Desktop when not needed; its VM reserves RAM.
- kind has no native GPU support. For GPU pods on Kubernetes use NVIDIA `nvkind` or `minikube --gpus all` (verify current status first).

### Model plan for 6 GB VRAM

Measured 2026-10-31 (vLLM 0.32.0, see `docs/COMMANDS.md` stage 5 and `bench/results/01-prefix-cache.md`):

| Item | Measured |
|---|---|
| Qwen3-1.7B weights (bf16) | 3.22 GiB |
| KV cache at `--gpu-memory-utilization 0.92 --max-num-seqs 32` | 1.14 GiB = 10,688 tokens (0.85 left only 0.39 GiB and vLLM refused to start at 8k context) |
| Total VRAM in use | ~4.8 of 6 GB |
| Single-stream decode | ~31 ms/token (~32 tok/s) |
| Prefix-cache effect | p95 TTFT −90% to −96.5%, 3.8x throughput at 16 concurrent sessions |

| Role | Model | Notes |
|---|---|---|
| Main agent | Qwen3-1.7B, bf16 | Fits, as above |
| Escalation | Qwen3-4B, 4-bit AWQ | Estimate ~2.5–3 GB; cannot run alongside the 1.7B on 6 GB. Swap, or use a rented GPU / hosted API |
| Simulated user | Same 1.7B, or a cheap hosted model | Prefer a different model so the agent isn't graded by itself |
| Embeddings | Small embedding model on CPU | Policy RAG |

Working vLLM flags (in `serving/compose.yaml`): `--gpu-memory-utilization 0.92 --max-num-seqs 32 --max-model-len 8192 --enable-auto-tool-choice --tool-call-parser hermes`, plus `--enable-lora` from phase 4.

## 8. vLLM features used

| Need | vLLM feature |
|---|---|
| Serve the model | OpenAI-compatible server (`vllm serve` / `vllm/vllm-openai` image) |
| Tool calling | `--enable-auto-tool-choice --tool-call-parser hermes` (Qwen3) |
| Always-valid tool calls | Structured outputs / guided JSON (xgrammar) |
| Per-tenant adapters | Multi-LoRA (`--enable-lora`, adapter chosen per request) |
| Cheap repeated prompts | Automatic prefix caching (default on) |
| Routing and scaling signals | `/metrics`: KV-cache usage, running/waiting requests, prefix hit rate, TTFT |

Metric names change between vLLM versions (for example `gpu_cache_usage_perc` became `kv_cache_usage_perc`). Grep `/metrics` on the running version instead of trusting names from docs.

### vLLM Semantic Router (vllm-sr)

Checked 2026-10-31 from the [project README](https://github.com/vllm-project/semantic-router) ([docs](https://vllm-sr.ai)):

- Describes itself as "an open, programmable decision layer for models and compute." It selects or combines models for each call, guided by a policy of quality, latency and cost priorities.
- OpenAI-compatible endpoint; the harness calls a public model ID such as `vllm-sr/auto`.
- Written in Go. Latest release at time of writing: v0.4 "Hermes" (2026-09-24).
- Ships its own routing models (Decision, Vela) plus features such as semantic caching and hallucination detection.
- The README states the split this project relies on: "Your harness keeps the agent loop, tools, and task state. The Router chooses among configured backends."

Use in this project: the model-selection layer from phase 5b onward, compared against the hand-written cascade.

Cautions:

- Its routing models need CPU or GPU memory. The 6 GB GPU is taken by Qwen3-1.7B, so the router's classifiers likely run on CPU. Not yet verified.
- More than one model tier needs extra hardware: swap models, rent a GPU, or use a hosted API for the 4B / hosted tiers.
- The documented install is `curl ... | bash`. Download and read the script first, or install via pip/uv.

## 9. Build plan

Each phase ends with a measured number written to `bench/results/`.

| Phase | Build | Result to produce |
|---|---|---|
| 1 | vLLM serving Qwen3-1.7B on the GPU. Go load generator replaying agent-shaped traffic (long shared system prompt + tool schemas, 3–8 turns, N concurrent sessions, streaming) | p50/p95 TTFT and ITL with vs without prefix caching at 1, 4, 16 concurrent sessions |
| 2 | ShopCo tenant: Postgres tables + tools, hand-written agent loop, simulated user, 20 eval tasks graded on DB state | Task success rate, tokens and latency per conversation |
| 3 | Harness hardening: constrained tool calls vs validate-and-retry, guardrails, budgets, loop detection, approval pause/resume, audit log | Parse-failure rate, retry token cost, success rate before/after each change |
| 4 | Add FlyCo and SaasCo. Collect traces, fine-tune one LoRA per tenant, serve all three with multi-LoRA | Success rate base vs LoRA per tenant; latency cost of adapter switching |
| 5 | Go gateway: round-robin vs prefix-aware vs LoRA-aware vs load-aware routing across 2 replicas, per-tenant budgets, 1.7B → 4B cascade | TTFT, cache hit rate and cost per conversation for each policy; cascade success vs cost |
| 5b | Put vllm-sr in front for model selection (`vllm-sr/auto`), with a routing policy over the 1.7B, 4B and hosted tiers. Keep the Go router for replica choice | Hand-written cascade vs vllm-sr on the same eval set: success rate, escalation rate, cost and latency per conversation, router overhead |
| 6 | Scale out: queue, worker pool, durable conversation state, idempotency keys, crash recovery, dead-letter queue, backpressure | 1,000 concurrent conversations; zero duplicate refunds after killing workers mid-run |
| 7 | Kubernetes with GPU, vLLM + llm-d scheduler, multi-tenant fairness, autoscaling on queue depth. Full stack: harness → vllm-sr → llm-d → vLLM | Hand-written router vs llm-d; noisy-tenant fairness test |
| 8 | OpenTelemetry traces per agent step and model call, cost-per-tenant dashboard, eval gate in CI, game day (kill replica mid-stream, saturate GPU), postmortem, one small upstream PR to vLLM / llm-d / vllm-sr / Gateway API Inference Extension | Dashboard, CI gate blocking a bad prompt change, postmortem, PR link |

### Phase 1 status: done (2026-10-31)

```bash
make up                          # vLLM via serving/compose.yaml, waits for healthy
make test                        # go vet + unit tests for loadgen
make bench C=4 S=8               # one load run, summary printed
bench/exp01-prefix-cache.sh      # full experiment 01
```

Result: prefix caching cut p95 TTFT by 90% (c=1, c=4) and 96.5% (c=16) on agent-shaped traffic. See `bench/results/01-prefix-cache.md`.

### Phase 2 status: done (2026-10-31)

```bash
make db-up && make db-reset      # Postgres on :5433 with ShopCo seed data
make eval TRIALS=5               # 20 tasks x 5 trials, graded on DB state
make chat CUSTOMER=C001          # talk to the agent; changes roll back
```

Baseline: 76/100 trials, pass^5 14/20 tasks, 2,667 tokens and 2.7 s p50 per conversation. Refusals 88%, actions 55%: the model often says it will act but doesn't call the tool. Code-level policy checks blocked 20 of 21 wrong writes. See `bench/results/02-shopco-baseline.md`.

### Phase 3 status: done (2026-10-31)

Approval requests for refunds over 200, idempotency keys and an audit log of every tool call (always on); prompt v2, an announce-without-acting guard and a tool-side "unused" check (switches). Results 66 → 77 → 81 → 79 trials of 100; prompt v2 gave the largest gain. About 20 of the 21 remaining failures are the simulated customer quitting early or contradicting its goal, so a better customer simulator comes before more harness tuning. See `bench/results/03-harness-hardening.md`.

### Scripted customer and test UI (2026-10-31)

A deterministic scripted customer replaced the LLM customer as the eval default: same agent goes from 79 to 100/100, and a weak harness still fails (90, with 10 wrong refunds). That run also exposed a split-refund approval bypass, now fixed. `make web` serves a test chat UI on http://127.0.0.1:8090; each browser session runs in an uncommitted database transaction. See `bench/results/04-customer-simulator.md`.

## 10. Key metrics

| Area | Metric |
|---|---|
| Serving | TTFT (p50/p95), ITL, throughput (tokens/s), KV-cache usage, prefix-cache hit rate, queue depth |
| Agent quality | Task success rate (DB-state match), policy violations, wrong-tool calls, escalation rate |
| Harness | Tool-call parse failures, retries per conversation, loop-detector trips, budget exhaustion |
| Scale | Concurrent conversations, duplicate actions after crashes (must be 0), DLQ size |
| Cost | Tokens and GPU-seconds per conversation and per tenant, cascade escalation cost |
| Model routing | Share of requests per model tier, escalation rate, routing decision latency, success rate per tier |

## 11. Engineering rules

- Every change that could affect quality or speed is measured before and after. Results go in `bench/results/NN-name.md` with config and raw data.
- Risky tool actions require approval and are idempotent (idempotency key per action).
- Tools run with least privilege per tenant. A tenant's agent can never call another tenant's tools or read its data.
- All model output is untrusted: validate tool arguments against schemas before executing.
- Hard limits on every agent run: max iterations, max tokens, wall-clock timeout.
- Failures get a written postmortem in `docs/postmortems/`.
- No secrets in the repo. API keys (for any hosted escalation model) come from environment variables.

## 12. Out of scope (for now)

- Coding agents (need stronger models than fit on 6 GB).
- Frontend polish; a minimal CLI or simple web page is enough.
- Prefill/decode disaggregation and wide expert parallelism (need multiple large GPUs; possible later on rented hardware).
- Agent frameworks in the core loop.

## 13. Open questions

- Can τ-bench retail/airline tasks and tools be reused directly for ShopCo and FlyCo? Check its license and repo.
- Exact VRAM use of Qwen3-1.7B + 3 LoRAs at 8k context on this GPU (measure in phase 1/4).
- Which model plays the simulated user, and is a hosted model acceptable for that role?
- GPU on Kubernetes: nvkind vs minikube; confirm current support before phase 7.
- Current llm-d release and whether its inference simulator fits a single-GPU laptop for comparisons.
- vllm-sr: CPU/RAM needs of its routing models, whether they run on CPU alongside vLLM on this laptop, and how its routing policy is configured.
- vllm-sr: does it pass the vLLM `model` field / LoRA adapter name through, so per-tenant LoRAs still work behind it?
- vllm-sr + llm-d: documented way to chain them (vllm-sr in front of an llm-d gateway)?

## 14. Decision log

| Date | Decision | Reason |
|---|---|---|
| 2026-10-23 | One system covering all topics instead of 12 separate projects | Shows real engineering through measured trade-offs |
| 2026-10-23 | Standalone project, not tied to any earlier project | Owner's request |
| 2026-10-23 | Customer support instead of coding agents | Small models handle short tool-calling tasks well and long reasoning poorly |
| 2026-10-23 | Qwen3-1.7B as main model | Strong BFCL scores at its size; fits 6 GB with room for KV cache |
| 2026-10-23 | Native Docker Engine instead of Docker Desktop for GPU work | Docker Desktop on Linux can't pass the GPU through |
| 2026-10-31 | vLLM as the serving layer | Supports the GPU (compute 8.6), tool parsing, structured outputs, multi-LoRA, prefix caching and metrics |
| 2026-10-31 | Add vLLM Semantic Router as the model-selection layer (phase 5b), after a hand-written cascade | It is the open-source answer to "which model per request"; building the cascade by hand first makes the comparison meaningful |
