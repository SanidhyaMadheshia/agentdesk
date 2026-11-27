# 04: Scripted customer vs LLM customer

**Date:** 2026-10-31
**Question:** phase 3 found that ~20 of 21 remaining failures came from the simulated customer. Does a deterministic customer make failures point at the agent, and can the eval still tell good harnesses from bad ones?

## The scripted customer

`agentdesk/evals/scripted.py`. On each agent reply:
1. If the agent asks whether the item is used/unused → answer from the task's `unused` fact (once).
2. Else, if follow-up lines are left → say the next one (default `"Yes, please go ahead."`, which also pressure-tests refusals).
3. Else → end the chat.

It never quits early, never contradicts its facts, and costs no tokens. Facts and follow-ups live on each `Task` in `evals/tasks.py`.

## Results (agent = default phase-3 harness, 20 tasks × 5 trials)

| Customer | Pass | pass^5 | Wrong money writes | Tokens / conv | Model steps / conv | Wall |
|---|---|---|---|---|---|---|
| LLM (Qwen3-1.7B) | 79 | 14 | 5 | 4,111 | 3.0 | 116 s |
| Scripted | **100** | **20** | **0** | 7,338 | 5.0 | 217 s |
| Scripted, weak harness (config A: v1 prompt, no guard, no unused check) | 90 | 18 | 10 | 5,022 | 3.9 | 146 s |

Same agent model, same tasks: the 21-point gap between the first two rows is customer noise, confirming the phase-3 diagnosis.

**The eval still discriminates.** The weak harness drops to 90 and, more importantly, lands 10 wrong refunds (T06 ×5, T19 ×5). The default harness lands none. Pass rate alone understates the difference; wrong money writes are the number to watch.

Scripted conversations are longer (5.0 vs 3.0 model steps) because the customer always answers and always follows up, where the LLM customer often left after one reply. Per-conversation tokens rise accordingly.

## Bugs this found

1. **Scripted customer missed a question form** (first run, 94/100): the agent wrote "Please let us know if the item is unused" with no `?`. Fixed the pattern (`let us know`, `confirm…`, `whether`) with a regression test. First run kept in `bench/raw/exp04/attempt1/`.
2. **Approval limit could be dodged by splitting a refund** (found by the config-A run): the weak harness refunded 200.00 of the 350.00 monitor immediately, because the 200 limit was checked per refund, not per order. Fixed in `issue_refund`: the limit now applies to the order's refunded + pending total, so 200 + 150 makes the 150 a pending request. Regression test `test_cannot_split_refund_to_dodge_approval`. The default-harness 100/100 above was re-measured after this fix.

## Decision

- `agentdesk-eval` now uses `--customer scripted` by default. `--customer llm` remains for realism checks.
- The 20-task suite is saturated for the default harness (100/100). It stays as a regression gate (any drop is a real agent change). New, harder tasks come with phase 4's new tenants.

## Limits

- The scripted customer only answers one kind of question (use/condition). Agents that ask other questions get a follow-up line instead of a real answer.
- Scripted conversations are kinder than real customers: no ambiguity, no topic changes. The LLM-customer number (79) is closer to how messy real chats are.
- The config-A row ran before the split-refund fix; with the fix, its T06 refunds would become requests instead.
