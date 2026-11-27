"""Scripted customer: a deterministic replacement for the LLM customer in evals.

Why (bench/results/03): with the same 1.7B model playing the customer, ~20 of 21 remaining failures
came from the customer, not the agent. It ended chats after one reply, and it claimed an item was
unused when its goal said the opposite. A scripted customer can't do either, so a failed eval now
points at the agent.

Rules, checked in order on every agent reply:
  1. The agent asks whether the item is used/unused  -> answer from the task's `unused` fact.
  2. Follow-up lines are left                         -> say the next one (e.g. "Yes, please go ahead.").
  3. Otherwise                                        -> end the chat (STOP_TOKEN).

Questions about use don't consume a follow-up, so an agent that asks first and acts second gets the
same chance as one that acts at once. It implements the `LLM` protocol, so `simulate()` is unchanged.
"""

import re

from agentdesk.evals.tasks import Task
from agentdesk.llm import Reply
from agentdesk.simuser import STOP_TOKEN

# "is it unused?", "has the mouse been opened?", "what condition is it in?", "confirm it is unused"
_ASKS_USE = re.compile(r"\b(unused|used|opened|unopened|sealed|condition)\b", re.IGNORECASE)
# Requests phrased as statements count too: "Please let us know if the item is unused" (bench/raw/exp04).
_IS_QUESTION = re.compile(
    r"\?|\b(confirm\w*|let (me|us) know|tell (me|us)|please provide|clarify|whether)\b", re.IGNORECASE
)


def asks_about_use(text: str) -> bool:
    return bool(_ASKS_USE.search(text) and _IS_QUESTION.search(text))


class ScriptedCustomer:
    """One instance per conversation: it remembers which follow-ups it has used."""

    def __init__(self, task: Task):
        self.task = task
        self.followups = list(task.followups)
        self.answered_use = False

    def chat(self, messages, tools, timeout, tool_choice="auto") -> Reply:
        agent_said = messages[-1]["content"] or ""
        return Reply({"role": "assistant", "content": self.reply(agent_said)}, 0, 0)

    def reply(self, agent_said: str) -> str:
        # Answer the use question once; asking again repeats the answer but costs a follow-up,
        # so an agent stuck asking can't loop forever.
        if asks_about_use(agent_said) and not self.answered_use:
            self.answered_use = True
            if self.task.unused is True:
                return "Yes, it's unused and still sealed."
            if self.task.unused is False:
                return "No, I've used it every day."
            return "I don't know."
        if self.followups:
            return self.followups.pop(0)
        return STOP_TOKEN
