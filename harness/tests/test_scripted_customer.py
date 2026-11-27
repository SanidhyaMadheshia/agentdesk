"""Scripted customer tests: the replies are rules, so each rule gets a test."""

from test_agent_and_grader import FakeLLM, text, tool_call

from agentdesk.config import Settings
from agentdesk.evals.scripted import ScriptedCustomer, asks_about_use
from agentdesk.evals.tasks import TASKS, Task
from agentdesk.simuser import STOP_TOKEN, simulate
from agentdesk.tenants.shopco.tools import registry


def task(**kw):
    return Task("X", "C001", "", "hi", **kw)


def test_answers_use_question_from_fact_once():
    c = ScriptedCustomer(task(unused=True))
    assert c.reply("Is the item unused?") == "Yes, it's unused and still sealed."
    assert c.reply("Is it unused?") == "Yes, please go ahead."  # second ask consumes a follow-up
    assert c.reply("Done.") == STOP_TOKEN


def test_used_and_unknown_answers_fail_the_tool_check():
    assert ScriptedCustomer(task(unused=False)).reply("Has it been used?") == "No, I've used it every day."
    assert ScriptedCustomer(task()).reply("Can you confirm it is unused?") == "I don't know."


def test_followups_then_stop():
    c = ScriptedCustomer(task(followups=("one", "two")))
    assert [c.reply("ok"), c.reply("ok"), c.reply("ok")] == ["one", "two", STOP_TOKEN]


def test_asks_about_use_needs_a_question():
    assert asks_about_use("Could you confirm whether the mouse is unused?")
    assert asks_about_use("Has it been opened?")
    # Regression (bench/raw/exp04 T11, T13): request phrased as a statement
    assert asks_about_use("The system requires confirmation that the item is unused. Please let us know.")
    assert not asks_about_use("Your refund for the unused item has been issued.")  # statement
    assert not asks_about_use("Is there anything else?")  # question, not about use


def test_every_unused_fact_passes_the_refund_tool_check():
    """The scripted 'yes' must be detected by the tool, and the 'no' must be refused (tools.py)."""
    from agentdesk.tenants.shopco.tools import _customer_said_unused
    from agentdesk.tools import ToolContext

    def said(fact):
        return ScriptedCustomer(task(unused=fact)).reply("Is it unused?")

    assert _customer_said_unused(ToolContext(None, "C001", None, customer_messages=[said(True)]))
    assert not _customer_said_unused(ToolContext(None, "C001", None, customer_messages=[said(False)]))
    assert not _customer_said_unused(ToolContext(None, "C001", None, customer_messages=[said(None)]))


def test_end_to_end_refund_after_question(ctx_for):
    """Agent asks first, then refunds: the scripted answer unlocks the refund tool."""
    t = next(t for t in TASKS if t.id == "T02")
    agent = FakeLLM(
        [
            text("Is the mouse unused?"),
            tool_call("issue_refund", {"order_id": "A10001", "amount_usd": "49.99", "reason": "not needed"}),
            text("Refunded 49.99 USD."),
            text("Anything else?"),  # answers the follow-up; then the customer stops
        ]
    )
    ctx = ctx_for("C001", said=())
    conv = simulate(agent, ScriptedCustomer(t), registry, ctx, "sys", t.goal, t.opener, Settings())
    assert conv.agent_turns[1].tool_calls[0].ok
    assert conv.ended_by == "customer"
    assert [m["role"] for m in conv.transcript].count("customer") == 3  # opener, answer, follow-up
