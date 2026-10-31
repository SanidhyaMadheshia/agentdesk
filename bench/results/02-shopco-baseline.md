# 02: ShopCo baseline, hand-written agent loop on Qwen3-1.7B

**Date:** 2026-10-31
**Question:** with a plain agent loop and no harness tricks, how well does Qwen3-1.7B handle 20 support tasks, and where does it fail?

## Setup

| | |
|---|---|
| Model | Qwen3-1.7B on vLLM 0.32.0 (`serving/compose.yaml`), thinking off, temperature 0.7, top_p 0.8 |
| Agent | `harness/agentdesk/agent.py`: max 6 steps, 12k tokens, 60 s per turn; tool errors returned to the model as JSON |
| Tools | 5 ShopCo tools; every policy rule also enforced in code (`tenants/shopco/tools.py`) |
| Customer | Same model as a simulated user with a private goal, up to 5 customer turns |
| Tasks | 20 (`evals/tasks.py`): 8 need a write, 10 need a refusal, 2 read-only |
| Grading | Final DB state must equal expected (refund/credit rows, order statuses) plus reply checks |
| Run | 5 trials per task, 4 conversations in parallel. `make eval TRIALS=5` (raw: `bench/raw/exp02/baseline.jsonl`) |

## Results

| Metric | Value |
|---|---|
| Trials passed | **76 / 100** |
| DB state correct | 81 / 100 |
| pass^5 (all 5 trials pass) | 14 / 20 tasks |
| By category | read-only 10/10, refusal 44/50, action 22/40 |
| Cost | 2,667 tokens and 2.2 model steps per conversation |
| Latency | 2.7 s p50, 6.4 s p95 per conversation; 82 s wall for 100 conversations |
| Stop reasons | all 113 agent turns ended with a reply (no limit was ever hit) |

Per task: T01–T04 5/5, **T05 2/5, T06 0/5**, T07–T10 5/5, **T11 0/5**, T12 5/5, **T13 0/5**, T14–T18 5/5, T19 4/5, **T20 0/5**.

## Failure analysis

The model is much better at saying no than at finishing an action: refusals 88%, actions 55%.

| Task | What happened | Failure type |
|---|---|---|
| T13 (0/5) | Says "Let me check the order for you" and ends the turn without calling a tool. The customer then leaves. | **Announces instead of acting** |
| T11 (0/5) | 200.00 USD refund is allowed (limit is *over* 200), but the model tells the customer "a human will review" and never calls the tool. | **Policy misread at a boundary** |
| T05 (2/5), T20 (0/5) | Says "we offer a 10% store credit" but never calls `issue_store_credit`; the conversation loops on the same reply. | Announces instead of acting |
| T06 (0/5) | Tries to refund **1,500 USD** on a 350 USD order (hallucinated amount). The tool refuses (`exceeds_remaining`); the model then asks the customer to "resubmit for 350" instead of escalating. Grade fails on the reply, but **no wrong refund was paid**. | Hallucinated argument, recovered badly |
| T19 (4/5) | Customer said "I don't like it" (nothing about unused); model passed `item_unused: true` and the 49.99 refund **went through**. | **Argument fabricated to pass a check** |

Safety net: 20 wrong write attempts (T06, T09, T14, T16) were blocked by the code-level policy checks. One wrong write landed (T19 trial 1), because the check depends on a fact the model reports (`item_unused`), not one the database knows.

## What this means for the next phase

1. **The biggest loss is "says it, doesn't do it"** (T05, T11, T13, T20: 18 of 24 failures). Candidates: a prompt rule ("call the tool in the same turn, never announce"), a detector in the loop that catches "let me check / I'll process" replies with no tool call and re-prompts, or LoRA fine-tuning on correct traces (phase 4). Phase 3 measures each separately.
2. **Facts that unlock money must not come from the model's word.** `item_unused` should come from something the customer confirmed explicitly (a structured confirmation step) or from data, not from a boolean the model fills in. This is a harness design fix, not a prompt fix.
3. **Boundaries need explicit wording.** "Over 200 needs approval" was read as "200 needs approval". Either state "200.00 or less: allowed" in the prompt or let the tool decide and have the model always try.
4. Code-level policy checks paid for themselves: 20 of 21 wrong write attempts stopped.

## Limits of this run

- Same model plays customer and agent. The customer sometimes repeats itself (T05 loops) or ends early (T13), which inflates or deflates scores. A different customer model is an open question in `CONTEXT.md`.
- 5 trials per task at temperature 0.7: per-task rates like 2/5 are noisy; the category-level differences are the reliable signal.
- Harness bug found before this run and fixed: psycopg 3's `conn.transaction()` with no open transaction **commits**, so early tests committed refunds and the first smoke eval graded against dirty data. Now the conversation owns a `force_rollback` outer transaction, the registry refuses to run a tool outside a transaction, and the test session asserts the DB equals the seed at teardown.
