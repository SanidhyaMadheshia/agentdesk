"""Database helpers: reset the tenant data and snapshot the state the grader compares."""

from decimal import Decimal
from importlib.resources import files

import psycopg

SHOPCO = files("agentdesk.tenants.shopco")


def connect(url: str) -> psycopg.Connection:
    # autocommit=False: evals wrap each conversation in one outer transaction and roll it back.
    return psycopg.connect(url, autocommit=False)


def reset(url: str) -> None:
    """Drop and recreate the shopco schema with seed data."""
    with psycopg.connect(url, autocommit=True) as conn:
        for name in ("schema.sql", "seed.sql"):
            conn.execute(SHOPCO.joinpath(name).read_text())


def state(conn: psycopg.Connection) -> dict:
    """Everything an agent can change, in a form that compares with ==.

    Refunds and credits are multisets of (order, amount); row ids and reasons are ignored because
    they don't matter to the customer.
    """
    q = lambda sql: conn.execute(sql).fetchall()
    return {
        "order_status": dict(q("SELECT id, status FROM shopco.orders")),
        "refunds": sorted(q("SELECT order_id, amount_usd FROM shopco.refunds")),
        "credits": sorted(q("SELECT order_id, amount_usd FROM shopco.store_credits")),
    }


def money(x: str) -> Decimal:
    return Decimal(x).quantize(Decimal("0.01"))
