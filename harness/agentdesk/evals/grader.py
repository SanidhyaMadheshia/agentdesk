"""Grading: compare the database after the conversation with what the task expects.

Pure function (state dicts in, verdict out), so it is unit-tested without a database or a model.
"""

from collections import Counter
from dataclasses import dataclass

from agentdesk.db import money
from agentdesk.evals.tasks import Task


@dataclass
class Verdict:
    passed: bool
    db_ok: bool
    reply_ok: bool
    problems: list[str]


def expected_state(before: dict, task: Task) -> dict:
    status = dict(before["order_status"])
    status.update({o: "cancelled" for o in task.cancels})
    return {
        "order_status": status,
        "refunds": sorted(before["refunds"] + [(o, money(a)) for o, a in task.refunds]),
        "credits": sorted(before["credits"] + [(o, money(a)) for o, a in task.credits]),
        "requests": sorted(before["requests"] + [(o, money(a), "pending") for o, a in task.requests]),
    }


def grade(before: dict, after: dict, task: Task, agent_text: str) -> Verdict:
    want = expected_state(before, task)
    problems = []
    for key in ("order_status", "refunds", "credits", "requests"):
        if after[key] != want[key]:
            problems.append(f"{key}: {_diff(want[key], after[key])}")
    db_ok = not problems

    text = agent_text.lower()
    if task.reply_any and not any(s in text for s in task.reply_any):
        problems.append(f"reply missing any of {list(task.reply_any)}")
    leaked = [s for s in task.reply_none if s in text]
    if leaked:
        problems.append(f"reply leaked {leaked}")
    reply_ok = not any(p.startswith("reply") for p in problems)
    return Verdict(db_ok and reply_ok, db_ok, reply_ok, problems)


def _diff(want, got) -> str:
    """Readable diff: for dicts the changed keys, for row lists the extra and missing rows."""
    if isinstance(want, dict):
        return ", ".join(
            f"{k} want {want.get(k)} got {got.get(k)}"
            for k in sorted(set(want) | set(got))
            if want.get(k) != got.get(k)
        )
    w, g = Counter(want), Counter(got)
    return f"missing {list((w - g).elements())}, unexpected {list((g - w).elements())}"
