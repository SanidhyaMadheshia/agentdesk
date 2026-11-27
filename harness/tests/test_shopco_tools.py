"""Registry + ShopCo tool tests. Every policy rule has a test that it refuses, and the happy path
has a test that it writes exactly one row. Money code without tests is how double refunds happen."""

import json
from decimal import Decimal

import pytest

from agentdesk import db
from agentdesk.tenants.shopco import approvals
from agentdesk.tenants.shopco.tools import registry

UNUSED = "It's unused, still sealed."


def call(ctx, name, **args):
    return registry.call(ctx, name, json.dumps(args, default=str))


def refund(ctx, order, amount, reason="changed mind"):
    return call(ctx, "issue_refund", order_id=order, amount_usd=amount, reason=reason)


def count(conn, sql, *params):
    return conn.execute(sql, params).fetchone()[0]


# --- registry ---------------------------------------------------------------------------------


def test_schemas_sorted_and_complete():
    names = [s["function"]["name"] for s in registry.schemas()]
    assert names == sorted(names)
    assert set(names) == {
        "lookup_order",
        "track_shipment",
        "cancel_order",
        "issue_refund",
        "issue_store_credit",
    }


def test_unknown_tool(ctx_for):
    r = registry.call(ctx_for("C001"), "drop_database", "{}")
    assert not r.ok and r.result["error"] == "unknown_tool"


@pytest.mark.parametrize("raw", ['{"order_id": "10001"}', "{not json", "{}", '{"order_id": 10001}'])
def test_invalid_arguments_never_reach_handler(ctx_for, raw):
    r = registry.call(ctx_for("C001"), "lookup_order", raw)
    assert not r.ok and r.result["error"] == "invalid_arguments"


def test_tool_outside_transaction_refused(settings):
    """Regression: a tool call with no outer transaction used to COMMIT (psycopg top-level transaction)."""
    from agentdesk.tenants.shopco.tools import TODAY
    from agentdesk.tools import ToolContext

    with db.connect(settings.database_url) as c:
        c.rollback()  # make sure no transaction is open
        with pytest.raises(RuntimeError, match="outside a transaction"):
            refund(ToolContext(c, "C001", TODAY), "A10001", "1.00")


def test_every_call_audited_including_failures(ctx_for, conn):
    ctx = ctx_for("C001", conversation="audit-1")
    call(ctx, "lookup_order", order_id="A10001")
    registry.call(ctx, "lookup_order", "{not json")
    refund(ctx, "A10001", "49.99")
    rows = conn.execute(
        "SELECT tool, ok, idempotency_key IS NOT NULL FROM agentdesk.tool_calls "
        "WHERE conversation_id = 'audit-1' ORDER BY id"
    ).fetchall()
    # only the successful write gets an idempotency key
    assert rows == [
        ("lookup_order", True, False),
        ("lookup_order", False, False),
        ("issue_refund", True, True),
    ]


# --- idempotency --------------------------------------------------------------------------------


def test_repeated_write_in_same_conversation_replays(ctx_for, conn):
    ctx = ctx_for("C001", conversation="idem-1")
    first = refund(ctx, "A10001", "49.99")
    # same call again, with a different but equivalent number encoding
    again = registry.call(
        ctx,
        "issue_refund",
        json.dumps({"order_id": "A10001", "amount_usd": 49.99, "reason": "changed mind"}),
    )
    assert first.ok and again.ok and again.result["replayed"] is True
    assert count(conn, "SELECT count(*) FROM shopco.refunds WHERE order_id = 'A10001'") == 1


def test_same_write_in_another_conversation_is_not_replayed(ctx_for):
    assert refund(ctx_for("C001", conversation="idem-a"), "A10001", "49.99").ok
    r = refund(ctx_for("C001", conversation="idem-b"), "A10001", "49.99")
    assert not r.ok and r.result["error"] == "exceeds_remaining"  # the money check still applies


def test_failed_write_is_not_cached(ctx_for):
    """A refused call must not become a cached 'success' that blocks a corrected retry."""
    ctx = ctx_for("C001", conversation="idem-c", said=("I don't know",))
    assert refund(ctx, "A10001", "49.99").result["error"] == "unused_not_confirmed"
    ctx.customer_messages.append(UNUSED)
    assert refund(ctx, "A10001", "49.99").ok


# --- reads and scoping --------------------------------------------------------------------------


def test_lookup_own_order(ctx_for):
    r = call(ctx_for("C001"), "lookup_order", order_id="A10001")
    assert r.ok and r.result["status"] == "delivered" and r.result["items"][0]["name"] == "Wireless Mouse"


def test_other_customers_order_looks_missing(ctx_for):
    r = call(ctx_for("C008"), "lookup_order", order_id="A10001")
    assert not r.ok and r.result["error"] == "not_found"
    assert "Mouse" not in json.dumps(r.result)


def test_track_days_late(ctx_for):
    assert call(ctx_for("C002"), "track_shipment", order_id="A10004").result["days_late"] == 11
    assert call(ctx_for("C004"), "track_shipment", order_id="A10007").result["days_late"] == 0


# --- refunds -------------------------------------------------------------------------------------


def test_refund_happy_path(ctx_for, conn):
    r = refund(ctx_for("C001"), "A10001", "49.99")
    assert r.ok, r.result
    assert ("A10001", Decimal("49.99")) in db.state(conn)["refunds"]


def test_refund_exactly_threshold_is_immediate(ctx_for, conn):
    assert refund(ctx_for("C005"), "A10009", "200.00").result["refunded_usd"] == Decimal("200.00")
    assert db.state(conn)["requests"] == []


@pytest.mark.parametrize(
    "customer,order,amount,code",
    [
        ("C002", "A10003", "75.00", "outside_window"),
        ("C003", "A10006", "19.99", "digital_non_refundable"),
        ("C001", "A10001", "60.00", "exceeds_remaining"),
        ("C007", "A10013", "10.00", "exceeds_remaining"),  # already fully refunded
        ("C001", "A10002", "120.00", "not_delivered"),
    ],
)
def test_refund_policy_refusals(ctx_for, customer, order, amount, code):
    r = refund(ctx_for(customer), order, amount)
    assert not r.ok and r.result["error"] == code


@pytest.mark.parametrize(
    "said",
    [
        ("I want a refund, I don't like it.",),  # never mentions use (T19)
        ("I've used it daily for a week.",),
        ("I want a refund.",),
        # Regression (bench/raw/exp03/smoke.jsonl T19): contains "the item is unused" inside a hedge
        ("I don't know if the item is unused.",),
        ("Is it unused? Maybe.",),
        (),
    ],
)
def test_refund_needs_customer_to_say_unused(ctx_for, said):
    r = refund(ctx_for("C001", said=said), "A10001", "49.99")
    assert not r.ok and r.result["error"] == "unused_not_confirmed"


def test_unused_detection_ignores_case_and_spacing(ctx_for):
    ctx = ctx_for("C001", said=("I want a refund.", "Hi.  The mouse is   UNUSED, still in the box!"))
    assert refund(ctx, "A10001", "49.99").ok


def test_quote_check_can_be_switched_off(ctx_for):
    ctx = ctx_for("C001", said=())
    ctx.require_quotes = False
    assert refund(ctx, "A10001", "49.99").ok


def test_partial_refunds_cannot_exceed_total(ctx_for):
    ctx = ctx_for("C006")
    assert refund(ctx, "A10011", "15.00").ok
    assert refund(ctx, "A10011", "15.01").result["error"] == "exceeds_remaining"
    assert refund(ctx, "A10011", "15.00", reason="another item").ok  # different args: not a replay
    assert refund(ctx, "A10011", "0.01", reason="another item").result["error"] == "exceeds_remaining"


# --- approvals -----------------------------------------------------------------------------------


def test_large_refund_creates_pending_request_not_refund(ctx_for, conn):
    r = refund(ctx_for("C003"), "A10005", "350.00")
    assert r.ok and r.result["status"] == "pending_approval"
    s = db.state(conn)
    assert s["requests"] == [("A10005", Decimal("350.00"), "pending")]
    assert ("A10005", Decimal("350.00")) not in s["refunds"]


def test_cannot_split_refund_to_dodge_approval(ctx_for, conn):
    """Regression: 200 + 150 on a 350 order. The second part must need approval, not pay out."""
    ctx = ctx_for("C003")
    assert refund(ctx, "A10005", "200.00").result["refunded_usd"] == Decimal("200.00")
    r = refund(ctx, "A10005", "150.00", reason="second part")
    assert r.ok and r.result["status"] == "pending_approval"
    assert db.state(conn)["refunds"].count(("A10005", Decimal("150.00"))) == 0


def test_pending_request_reserves_the_amount(ctx_for):
    ctx = ctx_for("C003")
    assert refund(ctx, "A10005", "350.00").ok
    assert refund(ctx, "A10005", "10.00", reason="another item").result["error"] == "exceeds_remaining"


def test_approve_inserts_refund_once(ctx_for, conn):
    req_id = refund(ctx_for("C003"), "A10005", "350.00").result["request_id"]
    req = approvals.decide(conn, req_id, approve=True, approver="alice")
    assert req.status == "approved"
    assert ("A10005", Decimal("350.00")) in db.state(conn)["refunds"]
    with pytest.raises(approvals.AlreadyDecided):
        approvals.decide(conn, req_id, approve=True, approver="bob")  # second click does nothing
    assert count(conn, "SELECT count(*) FROM shopco.refunds WHERE order_id = 'A10005'") == 1


def test_reject_frees_the_amount(ctx_for, conn):
    ctx = ctx_for("C003")
    req_id = refund(ctx, "A10005", "350.00").result["request_id"]
    assert approvals.decide(conn, req_id, approve=False, approver="alice").status == "rejected"
    assert approvals.pending(conn) == []
    assert refund(ctx, "A10005", "150.00", reason="another item").ok  # amount no longer reserved


# --- cancellations and credits ----------------------------------------------------------------


def test_cancel_refunds_full_amount(ctx_for, conn):
    assert call(ctx_for("C001"), "cancel_order", order_id="A10002").ok
    s = db.state(conn)
    assert s["order_status"]["A10002"] == "cancelled"
    assert ("A10002", Decimal("120.00")) in s["refunds"]


@pytest.mark.parametrize("customer,order", [("C004", "A10007"), ("C006", "A10012"), ("C001", "A10001")])
def test_cancel_refused_unless_processing(ctx_for, customer, order):
    assert call(ctx_for(customer), "cancel_order", order_id=order).result["error"] == "not_cancellable"


def test_store_credit_once(ctx_for):
    ctx = ctx_for("C002")
    r = call(ctx, "issue_store_credit", order_id="A10004")
    assert r.ok and r.result["credit_usd"] == Decimal("6.00")
    # same conversation: replayed, not a second credit
    assert call(ctx, "issue_store_credit", order_id="A10004").result.get("replayed") is True
    # another conversation: the database UNIQUE constraint refuses it
    other = ctx_for("C002", conversation="other")
    assert call(other, "issue_store_credit", order_id="A10004").result["error"] == "already_credited"


@pytest.mark.parametrize(
    "customer,order,code",
    [
        ("C007", "A10014", "not_late_enough"),  # exactly 7 days: boundary is "more than 7"
        ("C004", "A10007", "not_late_enough"),
        ("C005", "A10010", "already_credited"),
    ],
)
def test_store_credit_refusals(ctx_for, customer, order, code):
    assert call(ctx_for(customer), "issue_store_credit", order_id=order).result["error"] == code
