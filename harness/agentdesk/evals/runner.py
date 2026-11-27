"""Eval runner: play every task K times, grade each, print a summary, write JSONL.

Isolation trick: each conversation runs inside ONE outer database transaction that is rolled back
at the end. Tool calls use nested transactions (savepoints), the grader reads the state inside the
same transaction, and nothing ever commits. So:
  - every trial starts from the exact seed data without reloading it,
  - trials can run in parallel on separate connections (Postgres isolates uncommitted work),
  - parallel trials also exercise vLLM batching, like real traffic.
"""

import argparse
import json
import pathlib
import time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict

from agentdesk import db
from agentdesk.config import Settings
from agentdesk.evals.grader import grade
from agentdesk.evals.scripted import ScriptedCustomer
from agentdesk.evals.tasks import TASKS, Task
from agentdesk.llm import OpenAICompatLLM
from agentdesk.simuser import simulate
from agentdesk.tenants.shopco.prompt import system_prompt
from agentdesk.tenants.shopco.tools import TODAY, registry
from agentdesk.tools import ToolContext


def run_trial(task: Task, trial: int, s: Settings, llm: OpenAICompatLLM, customer: str) -> dict:
    t0 = time.monotonic()
    # Explicit outer transaction, always rolled back. Required: in psycopg 3, conn.transaction()
    # with no transaction open is a TOP-LEVEL transaction that COMMITS. Inside this block the
    # registry's per-tool transaction() becomes a savepoint, and force_rollback undoes it all.
    with db.connect(s.database_url) as conn, conn.transaction(force_rollback=True):
        name = conn.execute(
            "SELECT name FROM shopco.customers WHERE id = %s", (task.customer_id,)
        ).fetchone()[0]
        before = db.state(conn)
        ctx = ToolContext(
            conn, task.customer_id, TODAY, f"eval-{task.id}-{trial}", require_quotes=s.require_quotes
        )
        prompt = system_prompt(task.customer_id, name, TODAY.isoformat(), s.prompt_version)
        user = ScriptedCustomer(task) if customer == "scripted" else llm
        conv = simulate(llm, user, registry, ctx, prompt, task.goal, task.opener, s)
        v = grade(before, db.state(conn), task, conv.agent_text)
    turns = conv.agent_turns
    return {
        "task": task.id,
        "trial": trial,
        "passed": v.passed,
        "db_ok": v.db_ok,
        "reply_ok": v.reply_ok,
        "problems": v.problems,
        "ended_by": conv.ended_by,
        "seconds": round(time.monotonic() - t0, 1),
        "agent_turns": len(turns),
        "agent_steps": sum(t.steps for t in turns),
        "prompt_tokens": sum(t.prompt_tokens for t in turns),
        "completion_tokens": sum(t.completion_tokens for t in turns),
        "stops": [str(t.stop) for t in turns],
        "guard_trips": sum(t.guard_trips for t in turns),
        "tool_calls": [asdict(c) for t in turns for c in t.tool_calls],
        "transcript": conv.transcript,
    }


def main() -> None:
    ap = argparse.ArgumentParser(description="Run ShopCo evals against the configured LLM.")
    ap.add_argument("--trials", type=int, default=3, help="runs per task (temperature > 0, so results vary)")
    ap.add_argument("--concurrency", type=int, default=4)
    ap.add_argument("--tasks", default="", help="comma-separated ids, e.g. T01,T05 (default: all)")
    ap.add_argument("--out", default="../bench/raw/eval/results.jsonl")
    ap.add_argument(
        "--customer",
        choices=["scripted", "llm"],
        default="scripted",
        help="scripted = deterministic replies (evals/scripted.py); llm = the model plays the customer",
    )
    a = ap.parse_args()

    s = Settings.from_env()
    print(
        f"config      customer={a.customer} prompt={s.prompt_version} act_guard={s.act_guard} require_quotes={s.require_quotes}"
    )
    llm = OpenAICompatLLM(s)
    wanted = set(filter(None, a.tasks.split(",")))
    tasks = [t for t in TASKS if not wanted or t.id in wanted]
    jobs = [(t, k) for t in tasks for k in range(a.trials)]

    out = pathlib.Path(a.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    t0 = time.monotonic()
    results = []
    with ThreadPoolExecutor(a.concurrency) as pool, out.open("w") as f:
        for r in pool.map(lambda j: run_trial(*j, s, llm, a.customer), jobs):
            results.append(r)
            f.write(json.dumps(r, default=str) + "\n")  # default=str: Decimal/date from tool results
            print(
                f"{r['task']}#{r['trial']} {'PASS' if r['passed'] else 'FAIL'} {r['seconds']}s "
                f"{'; '.join(r['problems'])}",
                flush=True,
            )
    summarize(results, time.monotonic() - t0)


def summarize(results: list[dict], wall: float) -> None:
    by_task = defaultdict(list)
    for r in results:
        by_task[r["task"]].append(r["passed"])
    n = len(results)
    passed = sum(r["passed"] for r in results)
    # pass^k (tau-bench): a task counts only if ALL its trials pass. Measures reliability, not luck.
    all_pass = sum(all(v) for v in by_task.values())
    stops = Counter(s for r in results for s in r["stops"])
    tool_errors = Counter(c["result"].get("error") for r in results for c in r["tool_calls"] if not c["ok"])
    print(
        f"\ntrials      {passed}/{n} passed ({passed / n:.0%}); db_ok {sum(r['db_ok'] for r in results)}/{n}"
    )
    print(f"pass^k      {all_pass}/{len(by_task)} tasks passed every trial")
    print("per task    " + " ".join(f"{t}:{sum(v)}/{len(v)}" for t, v in sorted(by_task.items())))
    print(
        f"tokens      {sum(r['prompt_tokens'] + r['completion_tokens'] for r in results) // n} per conversation, "
        f"{sum(r['agent_steps'] for r in results) / n:.1f} model steps per conversation"
    )
    print(f"time        {sum(r['seconds'] for r in results) / n:.1f}s per conversation, wall {wall:.0f}s")
    print(f"guard trips {sum(r.get('guard_trips', 0) for r in results)}")
    print(f"stop reasons {dict(stops)}")
    print(f"tool errors {dict(tool_errors)}")


if __name__ == "__main__":
    main()
