"""Approver CLI for large refunds.

    uv run agentdesk-approve list
    uv run agentdesk-approve approve 3 --as alice
    uv run agentdesk-approve reject 3 --as alice

Commits: unlike chat and evals, a human decision is meant to be permanent.
"""

import argparse

from agentdesk import db
from agentdesk.config import Settings
from agentdesk.tenants.shopco import approvals


def main() -> None:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list")
    for name in ("approve", "reject"):
        p = sub.add_parser(name)
        p.add_argument("request_id", type=int)
        p.add_argument("--as", dest="approver", required=True, help="who is deciding (audit trail)")
    a = ap.parse_args()

    with db.connect(Settings.from_env().database_url) as conn, conn.transaction():
        if a.cmd == "list":
            reqs = approvals.pending(conn)
            for r in reqs:
                print(f"#{r.id}  {r.order_id}  {r.customer_id}  {r.amount_usd} USD  {r.reason}")
            print(f"{len(reqs)} pending")
            return
        try:
            r = approvals.decide(conn, a.request_id, a.cmd == "approve", a.approver)
        except (approvals.AlreadyDecided, ValueError) as e:
            raise SystemExit(str(e)) from e
        print(f"#{r.id} {r.status} by {a.approver}: {r.order_id} {r.amount_usd} USD")


if __name__ == "__main__":
    main()
