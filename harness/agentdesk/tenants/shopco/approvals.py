"""Human approval of large refunds: the decision side of the refund_requests state machine.

    pending --approve--> approved   (refund row inserted in the same transaction)
    pending --reject---> rejected

Each transition is one conditional UPDATE (`WHERE status = 'pending'`). If two approvers act at the
same time, Postgres lets exactly one UPDATE match; the other sees 0 rows and gets AlreadyDecided.
No application-level lock needed. This is the "compare-and-set" pattern.
"""

from dataclasses import dataclass
from decimal import Decimal

import psycopg


class AlreadyDecided(Exception):
    pass


@dataclass
class Request:
    id: int
    order_id: str
    customer_id: str
    amount_usd: Decimal
    reason: str
    status: str


def pending(conn: psycopg.Connection) -> list[Request]:
    rows = conn.execute(
        "SELECT id, order_id, customer_id, amount_usd, reason, status FROM shopco.refund_requests "
        "WHERE status = 'pending' ORDER BY id"
    ).fetchall()
    return [Request(*r) for r in rows]


def decide(conn: psycopg.Connection, request_id: int, approve: bool, approver: str) -> Request:
    """Approve or reject one pending request. Caller owns the transaction."""
    row = conn.execute(
        "UPDATE shopco.refund_requests SET status = %s, decided_by = %s, decided_at = now() "
        "WHERE id = %s AND status = 'pending' "
        "RETURNING id, order_id, customer_id, amount_usd, reason, status",
        ("approved" if approve else "rejected", approver, request_id),
    ).fetchone()
    if row is None:
        raise AlreadyDecided(f"request {request_id} is not pending (unknown or already decided)")
    req = Request(*row)
    if approve:
        # Re-check the money limit at decision time: other refunds may have landed since the request.
        refunded, total = conn.execute(
            "SELECT coalesce((SELECT sum(amount_usd) FROM shopco.refunds WHERE order_id = o.id), 0), o.total_usd "
            "FROM shopco.orders o WHERE o.id = %s FOR UPDATE",
            (req.order_id,),
        ).fetchone()
        if refunded + req.amount_usd > total:
            raise ValueError(f"approving would refund {refunded + req.amount_usd} of a {total} order")
        conn.execute(
            "INSERT INTO shopco.refunds (order_id, amount_usd, reason) VALUES (%s, %s, %s)",
            (req.order_id, req.amount_usd, f"approved by {approver}: {req.reason}"),
        )
    return req
