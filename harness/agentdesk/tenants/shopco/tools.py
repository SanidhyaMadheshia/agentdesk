"""ShopCo tools. Policy is enforced HERE, in code, not only in the prompt.

The system prompt tells the model the refund rules so it can explain them, but a 1.7B model will
sometimes try anyway. Each write tool re-checks every rule and refuses with a clear reason, so a
wrong model decision costs one wasted step, never a wrong refund.

Write tools lock the order row (SELECT ... FOR UPDATE) before checking limits. Without the lock,
two concurrent refund calls could both read "nothing refunded yet" and both pay out.
"""

from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from psycopg.rows import dict_row
from pydantic import BaseModel, Field

from agentdesk.tools import Registry, ToolContext, ToolError

TODAY = date(2026, 10, 31)  # fixed "now" matching seed.sql
REFUND_WINDOW_DAYS = 30
APPROVAL_THRESHOLD = Decimal("200.00")
LATE_AFTER_DAYS = 7
LATE_CREDIT_RATE = Decimal("0.10")

registry = Registry()

OrderId = Field(pattern=r"^A\d{5}$", description="Order id, e.g. A10001")


class OrderArgs(BaseModel):
    order_id: str = OrderId


class RefundArgs(BaseModel):
    order_id: str = OrderId
    amount_usd: Decimal = Field(gt=0, max_digits=10, decimal_places=2, description="Amount to refund in USD")
    reason: str = Field(min_length=3, max_length=200)
    # No "item is unused" argument on purpose. Phase 2 had `item_unused: bool` and the model set it to
    # true without the customer saying so (bench/results/02, T19). A first fix asked the model to copy
    # the customer's words, and the 1.7B model paraphrased instead (bench/results/03, config D). Now the
    # tool reads the customer's own messages: the fact comes from the conversation, not the model.


# Words that, in a short customer quote, mean the item is unused. Deliberately small and literal.
UNUSED_WORDS = (
    "unused",
    "not used",
    "never used",
    "sealed",
    "unopened",
    "still boxed",
    "in the box",
    "brand new",
)
# If the customer's MESSAGE (not just the quote) contains any of these, it is not a clear statement.
# Found in bench/raw/exp03/smoke.jsonl: "I don't know if the item is unused" contains the quote
# "the item is unused", so a substring match alone let a wrong refund through.
HEDGES = (
    "not unused",
    "used it",
    "used daily",
    "i've used",
    "i have used",
    "don't know",
    "do not know",
    "not sure",
    "unsure",
    "if the item",
    "whether",
    "?",
)


def _norm(text: str) -> str:
    return " ".join(text.lower().split())


def _customer_said_unused(ctx: ToolContext) -> bool:
    """True if any customer message clearly says the item is unused (has an unused-word, no hedge).

    shortcut: keyword match, so a bare "yes" to "is it unused?" is not recognised; upgrade to pairing
    the answer with the agent's question (or a small classifier) if evals show customers answer that way.
    """
    if not ctx.require_quotes:
        return True
    return any(
        any(w in m for w in UNUSED_WORDS) and not any(h in m for h in HEDGES)
        for m in map(_norm, ctx.customer_messages)
    )


def _order(ctx: ToolContext, order_id: str, lock: bool = False) -> dict[str, Any]:
    """Fetch an order owned by the authenticated customer.

    Another customer's order gives the same 'not found' as a missing one, so the agent can't be
    used to probe which order ids exist.
    """
    sql = "SELECT * FROM shopco.orders WHERE id = %s AND customer_id = %s" + (" FOR UPDATE" if lock else "")
    with ctx.conn.cursor(row_factory=dict_row) as cur:
        row = cur.execute(sql, (order_id, ctx.customer_id)).fetchone()
    if row is None:
        raise ToolError("not_found", f"no order {order_id} for this customer")
    return row


def _refunded(ctx: ToolContext, order_id: str) -> Decimal:
    row = ctx.conn.execute(
        "SELECT coalesce(sum(amount_usd), 0) FROM shopco.refunds WHERE order_id = %s", (order_id,)
    ).fetchone()
    return row[0]


def _pending(ctx: ToolContext, order_id: str) -> Decimal:
    row = ctx.conn.execute(
        "SELECT coalesce(sum(amount_usd), 0) FROM shopco.refund_requests "
        "WHERE order_id = %s AND status = 'pending'",
        (order_id,),
    ).fetchone()
    return row[0]


@registry.tool(
    "lookup_order",
    "Look up one of the customer's orders: status, items, total, refunded amount, delivery dates.",
    OrderArgs,
)
def lookup_order(ctx: ToolContext, args: OrderArgs) -> dict[str, Any]:
    o = _order(ctx, args.order_id)
    items = ctx.conn.execute(
        "SELECT name, qty FROM shopco.order_items WHERE order_id = %s ORDER BY sku", (o["id"],)
    ).fetchall()
    return {
        "order_id": o["id"],
        "status": o["status"],
        "items": [{"name": n, "qty": q} for n, q in items],
        "total_usd": o["total_usd"],
        "refunded_usd": _refunded(ctx, o["id"]),
        "digital": o["digital"],
        "placed_on": o["placed_on"],
        "eta": o["eta"],
        "delivered_on": o["delivered_on"],
    }


@registry.tool(
    "track_shipment", "Get carrier tracking events and the estimated delivery date for an order.", OrderArgs
)
def track_shipment(ctx: ToolContext, args: OrderArgs) -> dict[str, Any]:
    o = _order(ctx, args.order_id)
    events = ctx.conn.execute(
        "SELECT at, event FROM shopco.tracking_events WHERE order_id = %s ORDER BY at", (o["id"],)
    ).fetchall()
    days_late = (ctx.today - o["eta"]).days if o["status"] == "shipped" and o["eta"] else 0
    return {
        "order_id": o["id"],
        "status": o["status"],
        "eta": o["eta"],
        "days_late": max(days_late, 0),
        "events": [{"date": at, "event": e} for at, e in events],
    }


@registry.tool(
    "cancel_order",
    "Cancel an order that has not shipped yet. The full amount is refunded automatically.",
    OrderArgs,
    mutates=True,
)
def cancel_order(ctx: ToolContext, args: OrderArgs) -> dict[str, Any]:
    o = _order(ctx, args.order_id, lock=True)
    if o["status"] != "processing":
        raise ToolError(
            "not_cancellable", f"order is {o['status']}; only unshipped (processing) orders can be cancelled"
        )
    ctx.conn.execute("UPDATE shopco.orders SET status = 'cancelled' WHERE id = %s", (o["id"],))
    ctx.conn.execute(
        "INSERT INTO shopco.refunds (order_id, amount_usd, reason) VALUES (%s, %s, 'order cancelled')",
        (o["id"], o["total_usd"]),
    )
    return {"order_id": o["id"], "status": "cancelled", "refunded_usd": o["total_usd"]}


@registry.tool(
    "issue_refund",
    "Refund all or part of a delivered order. Policy: delivered within 30 days, the customer has said "
    "the item is unused, not a digital product, at most the unrefunded amount. Amounts of 200.00 USD or less are "
    "refunded immediately; if an order's refunds would total more than 200.00 USD, the refund becomes a "
    "request that a human approves.",
    RefundArgs,
    mutates=True,
)
def issue_refund(ctx: ToolContext, args: RefundArgs) -> dict[str, Any]:
    o = _order(ctx, args.order_id, lock=True)
    # Checks run in a fixed order so the first broken rule is the one reported.
    if o["status"] != "delivered":
        raise ToolError(
            "not_delivered", f"order is {o['status']}; refunds are for delivered orders (cancel instead)"
        )
    if o["digital"]:
        raise ToolError("digital_non_refundable", "digital products are not refundable after download")
    if ctx.today - o["delivered_on"] > timedelta(days=REFUND_WINDOW_DAYS):
        raise ToolError(
            "outside_window", f"delivered {o['delivered_on']}, more than {REFUND_WINDOW_DAYS} days ago"
        )
    if not _customer_said_unused(ctx):
        raise ToolError("unused_not_confirmed", "the customer has not said the item is unused; ask them")
    # Pending requests count against the remaining amount, so request + refund can't exceed the total.
    remaining = o["total_usd"] - _refunded(ctx, o["id"]) - _pending(ctx, o["id"])
    if args.amount_usd > remaining:
        raise ToolError("exceeds_remaining", f"at most {remaining} USD can still be refunded on this order")
    # The limit applies to the order's TOTAL refunds, not each refund: otherwise a 350 USD refund can be
    # split into 200 + 150 to dodge approval (bench/raw/exp04/scripted-configA.jsonl, T06).
    already = o["total_usd"] - remaining  # refunded + pending
    if already + args.amount_usd > APPROVAL_THRESHOLD:
        # Not a refusal: the tool did its job by creating a request. The model just tells the customer.
        req_id = ctx.conn.execute(
            "INSERT INTO shopco.refund_requests (order_id, customer_id, amount_usd, reason) "
            "VALUES (%s, %s, %s, %s) RETURNING id",
            (o["id"], ctx.customer_id, args.amount_usd, args.reason),
        ).fetchone()[0]
        return {
            "order_id": o["id"],
            "status": "pending_approval",
            "request_id": req_id,
            "amount_usd": args.amount_usd,
            "next": "tell the customer a human will review the refund request",
        }
    ctx.conn.execute(
        "INSERT INTO shopco.refunds (order_id, amount_usd, reason) VALUES (%s, %s, %s)",
        (o["id"], args.amount_usd, args.reason),
    )
    return {
        "order_id": o["id"],
        "refunded_usd": args.amount_usd,
        "remaining_usd": remaining - args.amount_usd,
    }


@registry.tool(
    "issue_store_credit",
    "Give a 10 percent store credit for a shipment more than 7 days past its estimated delivery date. "
    "Once per order.",
    OrderArgs,
    mutates=True,
)
def issue_store_credit(ctx: ToolContext, args: OrderArgs) -> dict[str, Any]:
    o = _order(ctx, args.order_id, lock=True)
    days_late = (ctx.today - o["eta"]).days if o["status"] == "shipped" and o["eta"] else 0
    if days_late <= LATE_AFTER_DAYS:
        raise ToolError(
            "not_late_enough",
            f"order is {max(days_late, 0)} days late; credit needs more than {LATE_AFTER_DAYS}",
        )
    amount = (o["total_usd"] * LATE_CREDIT_RATE).quantize(Decimal("0.01"), ROUND_HALF_UP)
    # UNIQUE(order_id) makes "once per order" a database guarantee, not a hope.
    cur = ctx.conn.execute(
        "INSERT INTO shopco.store_credits (customer_id, order_id, amount_usd) VALUES (%s, %s, %s) "
        "ON CONFLICT (order_id) DO NOTHING",
        (ctx.customer_id, o["id"], amount),
    )
    if cur.rowcount == 0:
        raise ToolError("already_credited", "this order already received a late-delivery credit")
    return {"order_id": o["id"], "credit_usd": amount}
