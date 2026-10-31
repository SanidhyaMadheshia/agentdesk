"""Chat with the ShopCo agent yourself: `uv run agentdesk-chat C001`.

Changes are rolled back on exit unless --commit is given, so experimenting never dirties the seed data.
"""

import argparse
import uuid

from agentdesk import db
from agentdesk.agent import run_turn
from agentdesk.config import Settings
from agentdesk.llm import OpenAICompatLLM
from agentdesk.tenants.shopco.prompt import system_prompt
from agentdesk.tenants.shopco.tools import TODAY, registry
from agentdesk.tools import ToolContext


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("customer_id", help="authenticated customer, e.g. C001")
    ap.add_argument("--commit", action="store_true", help="keep database changes")
    a = ap.parse_args()

    s = Settings.from_env()
    llm = OpenAICompatLLM(s)
    # One outer transaction for the whole chat; tool calls become savepoints inside it.
    with db.connect(s.database_url) as conn, conn.transaction(force_rollback=not a.commit):
        row = conn.execute("SELECT name FROM shopco.customers WHERE id = %s", (a.customer_id,)).fetchone()
        if row is None:
            raise SystemExit(f"unknown customer {a.customer_id}")
        ctx = ToolContext(conn, a.customer_id, TODAY, f"cli-{uuid.uuid4()}", require_quotes=s.require_quotes)
        prompt = system_prompt(a.customer_id, row[0], TODAY.isoformat(), s.prompt_version)
        msgs = [{"role": "system", "content": prompt}]
        print(f"Chatting as {row[0]} ({a.customer_id}). Ctrl-D to quit.")
        try:
            while True:
                msgs.append({"role": "user", "content": input("you> ")})
                t = run_turn(llm, registry, ctx, msgs, s)
                for c in t.tool_calls:
                    print(f"  [tool] {c.name}({c.arguments}) -> {c.result}")
                print(
                    f"agent> {t.reply}\n  ({t.stop}, {t.steps} steps, {t.prompt_tokens + t.completion_tokens} tokens)"
                )
        except (EOFError, KeyboardInterrupt):
            print()


if __name__ == "__main__":
    main()
