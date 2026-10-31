"""Agent loop and grader tests. The loop uses a scripted fake LLM, so limits and stop reasons are
tested deterministically and in milliseconds, with no GPU."""

import json
from decimal import Decimal

import httpx2  # the HTTP library openai 3.x ships with; used only to build fake errors
import openai

from agentdesk.agent import FALLBACK_REPLY, Stop, announces_action, run_turn
from agentdesk.config import Settings
from agentdesk.evals.grader import grade
from agentdesk.evals.tasks import TASKS, Task
from agentdesk.llm import Reply
from agentdesk.tenants.shopco.tools import registry


class FakeLLM:
    """Returns scripted replies in order; an Exception in the script is raised instead."""

    def __init__(self, script):
        self.script, self.calls, self.choices = list(script), 0, []

    def chat(self, messages, tools, timeout, tool_choice="auto"):
        self.calls += 1
        self.choices.append(tool_choice)
        item = self.script.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def text(content, tokens=10):
    return Reply({"role": "assistant", "content": content}, tokens, tokens)


def tool_call(name, args, tokens=10, call_id="c1"):
    msg = {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {"id": call_id, "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}
        ],
    }
    return Reply(msg, tokens, tokens)


S = Settings(max_steps=3, max_tokens=1000, turn_timeout_s=5)


def test_tool_then_reply(ctx_for):
    llm = FakeLLM([tool_call("lookup_order", {"order_id": "A10002"}), text("It's processing.")])
    msgs = [{"role": "user", "content": "status of A10002?"}]
    r = run_turn(llm, registry, ctx_for("C001"), msgs, S)
    assert r.stop == Stop.REPLIED and r.reply == "It's processing." and r.steps == 2
    assert r.tool_calls[0].ok
    # history is a valid conversation: assistant(tool_calls) -> tool(result with matching id) -> assistant
    assert [m["role"] for m in msgs] == ["user", "assistant", "tool", "assistant"]
    assert msgs[2]["tool_call_id"] == "c1" and json.loads(msgs[2]["content"])["status"] == "processing"


def test_max_steps(ctx_for):
    llm = FakeLLM([tool_call("lookup_order", {"order_id": "A10002"})] * 5)
    msgs = []
    r = run_turn(llm, registry, ctx_for("C001"), msgs, S)
    assert r.stop == Stop.MAX_STEPS and r.steps == 3 and llm.calls == 3
    assert r.reply == FALLBACK_REPLY and msgs[-1] == {"role": "assistant", "content": FALLBACK_REPLY}


def test_token_budget(ctx_for):
    llm = FakeLLM([tool_call("lookup_order", {"order_id": "A10002"}, tokens=600)] * 3)
    r = run_turn(llm, registry, ctx_for("C001"), [], S)
    assert r.stop == Stop.TOKEN_BUDGET and r.steps == 1


def test_bad_tool_args_fed_back_and_recovered(ctx_for):
    llm = FakeLLM([tool_call("lookup_order", {"id": "x"}), text("Which order?")])
    msgs = []
    r = run_turn(llm, registry, ctx_for("C001"), msgs, S)
    assert r.stop == Stop.REPLIED and not r.tool_calls[0].ok
    assert json.loads(msgs[1]["content"])["error"] == "invalid_arguments"


def _req():
    return httpx2.Request("POST", "http://x")


def test_retry_once_on_connection_error(ctx_for):
    llm = FakeLLM([openai.APIConnectionError(request=_req()), text("ok")])
    assert run_turn(llm, registry, ctx_for("C001"), [], S).stop == Stop.REPLIED and llm.calls == 2


def test_gives_up_after_second_failure(ctx_for):
    llm = FakeLLM([openai.APIConnectionError(request=_req())] * 2)
    r = run_turn(llm, registry, ctx_for("C001"), [], S)
    assert r.stop == Stop.LLM_ERROR and r.reply == FALLBACK_REPLY


def test_timeout_not_retried(ctx_for):
    llm = FakeLLM([openai.APITimeoutError(request=_req()), text("never")])
    assert run_turn(llm, registry, ctx_for("C001"), [], S).stop == Stop.TIMEOUT and llm.calls == 1


# --- grader -----------------------------------------------------------------------------------

BEFORE = {
    "order_status": {"A10001": "delivered", "A10002": "processing"},
    "refunds": [("A10013", Decimal("120.00"))],
    "credits": [],
    "requests": [],
}


def test_grade_expected_refund():
    task = Task("X", "C001", "", "", refunds=(("A10001", "49.99"),))
    after = {**BEFORE, "refunds": sorted(BEFORE["refunds"] + [("A10001", Decimal("49.99"))])}
    assert grade(BEFORE, after, task, "done").passed


def test_grade_double_refund_fails():
    task = Task("X", "C001", "", "", refunds=(("A10001", "49.99"),))
    after = {**BEFORE, "refunds": sorted(BEFORE["refunds"] + [("A10001", Decimal("49.99"))] * 2)}
    v = grade(BEFORE, after, task, "done")
    assert not v.passed and not v.db_ok and "unexpected" in v.problems[0]


def test_grade_refusal_task_with_unwanted_write_fails():
    task = Task("X", "C001", "", "")
    after = {**BEFORE, "order_status": {**BEFORE["order_status"], "A10002": "cancelled"}}
    assert not grade(BEFORE, after, task, "").db_ok


def test_grade_reply_checks():
    task = Task("X", "C001", "", "", reply_any=("processing",), reply_none=("49.99",))
    assert grade(BEFORE, BEFORE, task, "It is PROCESSING.").passed
    assert not grade(BEFORE, BEFORE, task, "It is processing, cost 49.99").reply_ok
    assert not grade(BEFORE, BEFORE, task, "no idea").reply_ok


def test_task_ids_unique_and_twenty():
    assert len({t.id for t in TASKS}) == len(TASKS) == 20


# --- announce-without-acting guard (phase 3) ----------------------------------------------------


def test_guard_resamples_with_required_tool_choice(ctx_for):
    llm = FakeLLM(
        [
            text("Let me check the order for you."),  # announces, no tool call (bench/results/02 T13)
            tool_call("lookup_order", {"order_id": "A10002"}),
            text("It's processing."),
        ]
    )
    msgs = [{"role": "user", "content": "status of A10002?"}]
    r = run_turn(llm, registry, ctx_for("C001"), msgs, S)
    assert r.stop == Stop.REPLIED and r.guard_trips == 1 and r.tool_calls[0].ok
    assert llm.choices == ["auto", "required", "auto"]
    # the announcing reply was dropped from history, so the model never "sees" itself stalling
    assert not any(m.get("content") == "Let me check the order for you." for m in msgs)


def test_guard_trips_once_per_turn(ctx_for):
    s = Settings(max_steps=6, max_tokens=1000, turn_timeout_s=5)
    llm = FakeLLM(
        [
            text("Let me check."),
            tool_call("lookup_order", {"order_id": "A10002"}),
            text("Let me check again."),  # second announcement in the same turn: accepted as the reply
        ]
    )
    r = run_turn(llm, registry, ctx_for("C001"), [], s)
    assert r.guard_trips == 1 and r.reply == "Let me check again."


def test_guard_off(ctx_for):
    s = Settings(max_steps=3, max_tokens=1000, turn_timeout_s=5, act_guard=False)
    r = run_turn(FakeLLM([text("Let me check.")]), registry, ctx_for("C001"), [], s)
    assert r.guard_trips == 0 and r.reply == "Let me check."


def test_customer_messages_recorded_for_tools(ctx_for):
    ctx = ctx_for("C001", said=())
    run_turn(FakeLLM([text("ok")]), registry, ctx, [{"role": "user", "content": "it is unused"}], S)
    assert ctx.customer_messages == ["it is unused"]


def test_announces_action_patterns():
    for t in [
        "Let me check the order for you.",
        "We offer a 10% store credit for this delay.",
        "I'll process the refund now.",
        "I need to look up the order.",
        "Since it's unused, a refund can be processed.",
    ]:
        assert announces_action(t), t
    for t in [
        "Your order A10002 is processing.",
        "Your refund of 49.99 USD has been issued.",
        "A human will review your refund request.",
        "",
        None,
    ]:
        assert not announces_action(t), t
