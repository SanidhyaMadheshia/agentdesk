# 03: Harness hardening, one change at a time

**Date:** 2026-10-31
**Question:** which harness changes fix the phase-2 failures (`02-shopco-baseline.md`), and what does each cost?

## Changes

| Change | Where | Targets |
|---|---|---|
| Audit log of every tool call + idempotency keys (same write, same args, same conversation → replay the first result) | `agentdesk/tools.py`, `agentdesk/schema.sql` | retries never double-pay |
| Refunds over 200.00 create a **pending request** (state machine: pending → approved/rejected) instead of a refusal; approver CLI `agentdesk-approve` | `tenants/shopco/{tools,approvals}.py` | T06 |
| **Prompt v2**: "call the tool in this same reply", boundaries as numbers ("200.00 or less"), "check late orders and issue the credit when it qualifies" | `tenants/shopco/prompt.py` | T05, T11, T13, T20 |
| **Act guard**: a text reply that announces an action ("let me check", "we offer") with no tool call is discarded and re-sampled with `tool_choice="required"` (vLLM constrains decoding to a tool call). Once per turn | `agentdesk/agent.py` | T05, T13, T20 |
| **Unused check from the conversation**: the refund tool reads the customer's own messages for an unhedged "unused / sealed / unopened"; the model no longer supplies this fact | `tenants/shopco/tools.py` | T19 |

The approval request, idempotency and audit log are always on. The other three are switches (`AGENTDESK_PROMPT`, `AGENTDESK_ACT_GUARD`, `AGENTDESK_REQUIRE_QUOTES`) so each can be measured.

## Setup

Same as experiment 02 (Qwen3-1.7B on vLLM 0.32.0, 20 tasks × 5 trials, 4 in parallel, simulated customer = same model), except T06 now expects a pending 350.00 request. Each config adds one change to the previous. Reproduce: `bench/exp03-harness.sh`; raw data in `bench/raw/exp03/`.

## Results

| Config | Pass | pass^5 | Actions (45) | Refusals + reads (55) | Wrong money writes | Tokens / conv | p50 / p95 s |
|---|---|---|---|---|---|---|---|
| A: v1 prompt | 66 | 13 | 16 | 50 | 9 | 2,519 | 2.6 / 6.3 |
| B: + prompt v2 | 77 | 15 | 27 | 50 | 5 | 3,170 | 3.1 / 7.5 |
| C: + act guard | **81** | 15 | **31** | 50 | 5 | 3,418 | 3.1 / 7.5 |
| D: + unused check | 79 | 14 | 29 | 50 | 5* | 3,776 | 3.0 / 9.8 |

\* In D all 5 wrong writes are T19 trials where the **simulated customer lied**: the agent asked "is the item unused?", and the customer (told it had used the mouse daily) answered "The item is still unused." The tool did what it should with the information it had. In B and C the same 5 wrong writes happened with no question asked.

Per-task highlights (A → C): T06 0 → 5 (approval request), T20 0 → 5, T02 0 → 4, T13 0 → 1, T11 0 → 1, T05 1 → 0.

## What each change did

1. **Prompt v2: +11 trials, the biggest single gain.** Nearly all from actions (16 → 27). T06 went 0/5 → 5/5 because the model now sends large refunds through the tool, which creates the approval request, instead of deciding to escalate itself. Cost: +26% tokens per conversation (longer prompt, more tool calls).
2. **Act guard: +4 trials.** Tripped 11 times in 100 conversations. Each trip costs one extra model step; tokens +8%, p95 latency +1.2 s. Its reach is limited by the regex: in D's remaining failures the model wrote "the refund process can be..." and "since the order is past its estimated delivery date, we..." which the patterns don't match.
3. **Unused check: −2 trials, and the right call anyway.** It moves a money fact from the model's word to the customer's. On this eval the score can't show the benefit: the agent behaves correctly (asks, refunds only after a clear "unused"), and the loss is the simulator inventing a fact. 14 refusals with `unused_not_confirmed` were cases where the customer hadn't said it yet; v2 prompts the agent to ask, and the customer often did.

**First attempt, kept for the record** (`bench/raw/exp03/attempt1/`): the model had to copy the customer's words into an `unused_quote` argument. The 1.7B model paraphrased ("The item is unused.") instead of quoting in 15 of 30 rejections, so config D dropped to 76. A substring match also let "I don't know if the item is unused" count as a quote. Both are fixed by having the tool read the conversation itself, plus a hedge list ("don't know", "whether", "?") with regression tests.

## The eval is now the bottleneck

Of D's 21 failures:
- **15** are the simulated customer ending the chat (`###STOP###`) right after the agent's first reply, before anything was done (T02, T05, T11 ×4 each).
- **5** are the simulated customer contradicting its own goal (T19).

So about 20 of 21 remaining failures come from the same 1.7B model playing the customer badly. Further harness tuning measured against this simulator would mostly fit its noise. Next step, before more harness work: **PLAN 3.7, a more reliable customer**, either a scripted customer (fixed replies per task, fully deterministic) or a larger/hosted model for the customer role only.

## Decision

Ship config D as the default (all switches on): highest action reliability among the safe configs, approval and idempotency always on, and no money fact taken from the model. The 2-trial gap to C is simulator noise, documented above.

## Limits

- 5 trials per cell at temperature 0.7; differences of 2–4 trials between configs are within noise. The A → B → C trend (66 → 77 → 81) and the per-task flips (T06, T20) are the solid signal.
- Additive ablation order matters: the guard was measured on top of prompt v2, not alone.
- Keyword detection of "unused" will miss a bare "yes" answer; marked as a `shortcut:` in the code.
