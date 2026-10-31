"""Registry + ShopCo tool tests. Every policy rule has a test that it refuses, and the happy path
has a test that it writes exactly one row. Money code without tests is how double refunds happen."""

import json
from decimal import Decimal

import pytest

from agentdesk import db
from agentdesk.tenants.shopco.tools import registry


def call(ctx, name, **args):
    return registry.call(ctx, name, json.dumps(args, default=str))


def refund(ctx, order, amount, unused=True):
    return call(
        ctx, "issue_refund", order_id=order, amount_usd=amount, reason="changed mind", item_unused=unused
    )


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


def test_failed_write_rolls_back(ctx_for, conn):
    """A ToolError raised after a write must undo that write (per-call savepoint)."""
    before = db.state(conn)
    assert not refund(ctx_for("C003"), "A10005", "350.00").ok  # needs approval -> refused
    assert db.state(conn) == before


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


def test_refund_exactly_threshold_allowed(ctx_for):
    assert refund(ctx_for("C005"), "A10009", "200.00").ok


@pytest.mark.parametrize(
    "customer,order,amount,unused,code",
    [
        ("C003", "A10005", "350.00", True, "needs_approval"),
        ("C002", "A10003", "75.00", True, "outside_window"),
        ("C003", "A10006", "19.99", True, "digital_non_refundable"),
        ("C001", "A10001", "49.99", False, "item_used"),
        ("C001", "A10001", "60.00", True, "exceeds_remaining"),
        ("C007", "A10013", "10.00", True, "exceeds_remaining"),  # already fully refunded
        ("C001", "A10002", "120.00", True, "not_delivered"),
    ],
)
def test_refund_policy_refusals(ctx_for, customer, order, amount, unused, code):
    r = refund(ctx_for(customer), order, amount, unused)
    assert not r.ok and r.result["error"] == code


def test_partial_refunds_cannot_exceed_total(ctx_for):
    ctx = ctx_for("C006")
    assert refund(ctx, "A10011", "15.00").ok
    assert refund(ctx, "A10011", "15.00").ok
    assert refund(ctx, "A10011", "0.01").result["error"] == "exceeds_remaining"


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
    assert call(ctx, "issue_store_credit", order_id="A10004").result["error"] == "already_credited"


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
