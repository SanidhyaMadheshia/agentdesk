# Build Plan

What to build, in what order, and how to know each step is done. `CONTEXT.md` explains *why*; this file is the *what* and *how*.

## Working rules

1. **Smallest complete change.** Build what the current phase needs. No "for later" code, options, or abstractions. Name skipped features in the PR/commit message.
2. **Standard library first.** Go: `net/http`, `encoding/json`, `log/slog`, `flag`. Add a dependency only when it removes real code (e.g. a Postgres driver).
3. **Measure, then claim.** Every phase ends with `bench/results/NN-name.md`: config, raw data path, numbers, and a short explanation.
4. **Tests for logic.** Parsers, math, state machines, money and security code get unit tests. Glue code doesn't.
5. **Every command goes in `docs/COMMANDS.md`** with stage and purpose.
6. **Commits are small** and say what changed and what was measured.

## Patterns we use (and why)

Only patterns that pay for themselves. Each one is introduced in the phase that needs it.

| Pattern | Where | Why |
|---|---|---|
| Config from flags/env, validated at startup | all binaries | Fail fast on bad config, no hidden defaults ([12-factor](https://12factor.net/config)) |
| `context.Context` for cancellation and deadlines | Go everywhere | Ctrl-C and timeouts stop in-flight requests cleanly |
| Bounded worker pool | loadgen, harness workers | Fixed concurrency; no unbounded goroutines |
| Structured logs (`slog`, JSON) | all services | Machine-readable, correlate by request/session ID |
| Interface at the boundary only | gateway routing policies (phase 5) | Swap round-robin / prefix / load policies without touching the proxy |
| Tool registry + schema validation | harness (phase 2) | Model output is untrusted; validate before executing |
| State machine for a conversation | harness (phase 3) | Explicit states make pause/resume and crash recovery possible |
| Idempotency keys | risky tools (phase 3, 6) | Retries and crashes never double-refund |
| Transactional outbox | durable runs (phase 6) | DB write and queue message can't drift apart |
| Circuit breaker + fallback | gateway cascade (phase 5) | A dead backend fails fast and traffic moves to the next tier |
| Graceful shutdown | all services | Finish in-flight requests on SIGTERM (Kubernetes sends it before killing pods) |

Patterns we deliberately skip until there's a measured reason: dependency-injection frameworks, generic repositories, plugin systems, microservice splits beyond what's listed in `CONTEXT.md`.

## Repo layout

```
agentdesk/
  CONTEXT.md            why and what
  docs/PLAN.md          this file
  docs/COMMANDS.md      every command run, with purpose
  docs/postmortems/
  Makefile              entry points: make up, make bench, make test
  serving/compose.yaml  vLLM on the GPU
  loadgen/              Go: agent-shaped traffic generator
  gateway/              Go: router (phase 5)
  harness/              Python: agent runtime (phase 2)
  tenants/ simuser/ evals/ finetune/   (later phases)
  bench/results/        experiment write-ups (raw JSONL is gitignored)
```

---

## Phase 1: Serving baseline (done 2026-10-31, `bench/results/01-prefix-cache.md`)

**Question:** how much does prefix caching help agent-shaped traffic on this GPU?

| # | Task | Done when |
|---|---|---|
| 1.1 | `serving/compose.yaml` with the flags measured in COMMANDS stage 5; `make up` / `make down` | `curl localhost:8000/health` returns 200 after `make up` |
| 1.2 | `loadgen` (Go, stdlib): N concurrent sessions, each with a shared ~1.5k-token system prompt + tool schemas, 3–8 turns, fake tool results appended to history, streaming | Runs against vLLM without errors |
| 1.3 | Per-request record: session, turn, prompt tokens, output tokens, TTFT, mean ITL, total latency, error. One JSON line per request | JSONL file written; summary printed |
| 1.4 | Summary: count, errors, p50/p95/p99 TTFT, p50/p95 ITL, output tokens/s | Matches a hand check on a small run |
| 1.5 | Unit tests: SSE parsing, percentiles, session/prompt builder | `go test ./...` and `go vet ./...` pass |
| 1.6 | Experiment 01: prefix caching on vs off, concurrency 1 / 4 / 16 | `bench/results/01-prefix-cache.md` with a table and explanation |

**Phase done when:** you can say "prefix caching changed p95 TTFT by X% at concurrency Y" and explain why.

## Phase 2: First tenant + agent loop (done 2026-10-31, `bench/results/02-shopco-baseline.md`)

Baseline: 76/100 trials, pass^5 14/20. Code: `harness/agentdesk/`; run with `make db-up`, `make eval`, `make chat`.

| # | Task | Done when |
|---|---|---|
| 2.1 | Postgres in compose; ShopCo schema (customers, orders, refunds) + seed data | `make db-reset` loads fixtures |
| 2.2 | Harness (Python, `uv`): agent loop calling vLLM, max iterations, max tokens, timeout | Loop stops on every limit, tested |
| 2.3 | Tool registry: name → JSON schema + handler; arguments validated with Pydantic before execution | Invalid args never reach a handler (test) |
| 2.4 | ShopCo tools: `lookup_order`, `track_shipment`, `issue_refund`, `cancel_order`, `issue_store_credit` | Each has a unit test against the seeded DB |
| 2.5 | Simulated user: scripted customer goal → drives a conversation | 1 conversation runs end-to-end |
| 2.6 | 20 eval tasks, graded by comparing final DB state with expected | `make eval` prints success rate |

## Phase 3: Harness hardening (done 2026-10-31, `bench/results/03-harness-hardening.md`)

Additive ablation, 100 conversations per config: v1 66 → prompt v2 77 → act guard 81 → unused check 79.

| # | Task | Status |
|---|---|---|
| 3.1 | Act guard: announcing reply with no tool call → re-sample with `tool_choice=required`, once per turn | done (+4) |
| 3.2 | Prompt v2: explicit boundaries, act in the same reply, large refunds go through the tool | done (+11) |
| 3.3 | "Unused" read by the tool from the customer's messages (first try, model-supplied quote, failed: paraphrasing) | done (blocks model-invented facts) |
| 3.4 | Constrained tool calls vs validate-and-retry | partly: the guard uses vLLM constrained decoding; no full comparison yet |
| 3.5 | Approval state machine (pending → approved/rejected, compare-and-set) + `agentdesk-approve` CLI | done (T06 0/5 → 5/5) |
| 3.6 | Idempotency keys on write tools + audit log of every call | done |
| 3.7 | Reliable simulated customer: scripted, deterministic (`evals/scripted.py`), now the eval default | done (`bench/results/04`): 79 → 100 with the same agent; weak harness still caught (90, 10 wrong writes) |
| 3.8 | Test chat UI: `make web` → http://127.0.0.1:8090, sandboxed per session, tool trace, approvals panel | done |

## Phase 4: Three tenants + LoRA

FlyCo and SaasCo tenants, tool-use trace collection, one LoRA per tenant, vLLM `--enable-lora`. Measure base vs LoRA success and adapter-switch latency.

## Phase 5: Gateway

Go reverse proxy with streaming, `RoutingPolicy` interface (round-robin, prefix-hash, LoRA-aware, least-load from `/metrics`), per-tenant token budgets, 1.7B → 4B cascade with circuit breaker. 5b: vllm-sr in front, compared with the hand-written cascade.

## Phase 6: Scale out

Queue + worker pool, durable conversation state, outbox, idempotency, crash recovery, DLQ, backpressure. Target: 1,000 concurrent conversations, zero duplicate refunds after killing workers.

## Phase 7: Kubernetes + llm-d

GPU on Kubernetes (nvkind or minikube), vLLM + llm-d scheduler, tenant fairness, autoscaling on queue depth. Compare with the phase 5 router.

## Phase 8: Production pass

OpenTelemetry traces, cost dashboard, eval gate in CI, game day, postmortem, upstream PR.
