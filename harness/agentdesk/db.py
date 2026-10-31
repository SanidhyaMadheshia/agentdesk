"""Database helpers: reset the data and snapshot the state the grader compares."""

from decimal import Decimal
from importlib.resources import files

import psycopg

SCHEMAS = [
    (files("agentdesk"), "schema.sql"),  # platform: audit log
    (files("agentdesk.tenants.shopco"), "schema.sql"),
    (files("agentdesk.tenants.shopco"), "seed.sql"),
]


def connect(url: str) -> psycopg.Connection:
    # autocommit=False, but callers must still open conn.transaction() themselves: see tools.Registry.call.
    return psycopg.connect(url, autocommit=False)


def reset(url: str) -> None:
    """Drop and recreate all schemas with seed data."""
    with psycopg.connect(url, autocommit=True) as conn:
        for pkg, name in SCHEMAS:
            conn.execute(pkg.joinpath(name).read_text())


def state(conn: psycopg.Connection) -> dict:
    """Everything an agent can change, in a form that compares with ==.

    Money rows are multisets of (order, amount[, status]); ids and free-text reasons are ignored
    because they don't matter to the customer.
    """

    def q(sql):
        return conn.execute(sql).fetchall()

    return {
        "order_status": dict(q("SELECT id, status FROM shopco.orders")),
        "refunds": sorted(q("SELECT order_id, amount_usd FROM shopco.refunds")),
        "credits": sorted(q("SELECT order_id, amount_usd FROM shopco.store_credits")),
        "requests": sorted(q("SELECT order_id, amount_usd, status FROM shopco.refund_requests")),
    }


def money(x: str) -> Decimal:
    return Decimal(x).quantize(Decimal("0.01"))
