"""The agent loop, written by hand on purpose.

One *turn* = the customer says something, the agent replies. Inside a turn the model may take
several *steps*:

    messages --> model --> tool calls? --yes--> run each tool, append results --> model again
                               |
                               no --> text reply: the turn is done

The loop is where reliability lives. Every turn has three hard limits (steps, tokens, wall time),
and every exit records WHY it stopped, so evals can tell "model gave a bad answer" apart from
"harness cut it off".

Phase 3 adds one guard: if a text reply *announces* an action ("let me check", "we offer a credit")
without calling a tool, the reply is discarded and the step is re-sampled with tool_choice="required".
"""

import enum
import re
import time
from dataclasses import dataclass, field
from typing import Any

import openai

from agentdesk.config import Settings
from agentdesk.llm import LLM
from agentdesk.tools import Registry, ToolCallRecord, ToolContext, to_json

# Sent when a limit cuts the turn short. Promising a human, not an answer the agent doesn't have.
FALLBACK_REPLY = (
    "Sorry, I couldn't finish that request. I've passed it to a human colleague who will follow up."
)


class Stop(enum.StrEnum):
    REPLIED = "replied"  # normal end: the model answered in text
    MAX_STEPS = "max_steps"
    TOKEN_BUDGET = "token_budget"
    TIMEOUT = "timeout"
    LLM_ERROR = "llm_error"  # server unreachable / HTTP error; one retry already failed


@dataclass
class TurnResult:
    reply: str
    stop: Stop
    steps: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    tool_calls: list[ToolCallRecord] = field(default_factory=list)
    guard_trips: int = 0  # times the announce-without-acting guard re-sampled this turn


def run_turn(
    llm: LLM, registry: Registry, ctx: ToolContext, messages: list[dict[str, Any]], s: Settings
) -> TurnResult:
    """Advance `messages` (mutated in place) by one agent turn."""
    res = TurnResult(reply=FALLBACK_REPLY, stop=Stop.MAX_STEPS)
    deadline = time.monotonic() + s.turn_timeout_s
    tools = registry.schemas()
    # Tools verify customer-stated facts against what the customer really wrote (see shopco unused_quote).
    if messages and messages[-1]["role"] == "user":
        ctx.customer_messages.append(messages[-1]["content"])

    while True:
        # Check limits BEFORE each call: a finished step is never thrown away.
        remaining = deadline - time.monotonic()
        if res.steps >= s.max_steps:
            res.stop = Stop.MAX_STEPS
            break
        if res.prompt_tokens + res.completion_tokens >= s.max_tokens:
            res.stop = Stop.TOKEN_BUDGET
            break
        if remaining <= 0:
            res.stop = Stop.TIMEOUT
            break

        try:
            reply = _chat_with_one_retry(llm, messages, tools, remaining)
        except openai.APITimeoutError:
            res.stop = Stop.TIMEOUT
            break
        except openai.APIError:
            res.stop = Stop.LLM_ERROR
            break
        res.steps += 1
        res.prompt_tokens += reply.prompt_tokens
        res.completion_tokens += reply.completion_tokens
        messages.append(reply.message)

        calls = reply.message.get("tool_calls") or []
        if (
            not calls
            and s.act_guard
            and not res.guard_trips
            and announces_action(reply.message.get("content"))
        ):
            # Guard (bench/results/02: 18 of 24 failures were "says it, doesn't do it"). Drop the
            # announcing reply and ask again with tool_choice="required": vLLM then constrains decoding
            # so the output can only be a tool call. Once per turn, so a false positive costs one step.
            messages.pop()
            res.guard_trips += 1
            try:
                reply = _chat_with_one_retry(llm, messages, tools, deadline - time.monotonic(), "required")
            except openai.APIError:
                res.stop = Stop.LLM_ERROR
                break
            res.steps += 1
            res.prompt_tokens += reply.prompt_tokens
            res.completion_tokens += reply.completion_tokens
            messages.append(reply.message)
            calls = reply.message.get("tool_calls") or []

        if not calls:
            res.reply, res.stop = reply.message.get("content") or "", Stop.REPLIED
            return res

        # Run every requested call and answer each one by tool_call_id; the chat template
        # requires a tool message for every call before the next model step.
        for call in calls:
            rec = registry.call(ctx, call["function"]["name"], call["function"]["arguments"])
            res.tool_calls.append(rec)
            messages.append({"role": "tool", "tool_call_id": call["id"], "content": to_json(rec.result)})

    # Limit hit: answer the customer anyway, so the history stays a valid conversation.
    messages.append({"role": "assistant", "content": FALLBACK_REPLY})
    res.reply = FALLBACK_REPLY
    return res


def _chat_with_one_retry(llm: LLM, messages, tools, remaining: float, tool_choice: str = "auto"):
    """Retry once on connection errors and 5xx (transient). Never on 4xx: same request, same error."""
    try:
        return llm.chat(messages, tools, timeout=remaining, tool_choice=tool_choice)
    except openai.APITimeoutError:
        raise  # subclass of APIConnectionError in the SDK; the time budget is already spent
    except (openai.APIConnectionError, openai.InternalServerError):
        if remaining < 2:
            raise
        time.sleep(0.5)
        return llm.chat(messages, tools, timeout=remaining - 0.5, tool_choice=tool_choice)


# Phrases where the agent says it is about to act or offers something only a tool can deliver.
# Literal and small on purpose: each pattern came from a failing transcript in bench/raw/exp02.
_ANNOUNCE = re.compile(
    r"\b(let me (check|look|verify|process|see)|i('ll| will) (check|look|process|issue|refund|cancel|apply)"
    r"|i need to (look|check)|we (can )?offer|you are eligible for|is eligible for (a|the) (full )?refund"
    r"|a refund (can|will) be processed|i('m| am) going to)\b",
    re.IGNORECASE,
)


def announces_action(text: str | None) -> bool:
    return bool(text and _ANNOUNCE.search(text))
