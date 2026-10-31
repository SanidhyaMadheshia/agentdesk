"""Test fixtures. Tool tests hit the real Postgres (docker compose -f harness/compose.yaml up), each
inside a transaction that is rolled back, so tests never see each other's writes."""

import pytest

from agentdesk import db
from agentdesk.config import Settings
from agentdesk.tenants.shopco.tools import TODAY
from agentdesk.tools import ToolContext


@pytest.fixture(scope="session")
def settings():
    s = Settings.from_env()
    try:
        db.reset(s.database_url)
    except Exception as e:  # noqa: BLE001
        pytest.skip(f"Postgres not reachable ({e}); run: make db-up")
    with db.connect(s.database_url) as c:
        seed = db.state(c)
    yield s
    # Regression guard: after every test, the database must still equal the seed. A leaked COMMIT
    # here once made eval tasks see pre-refunded and pre-cancelled orders.
    with db.connect(s.database_url) as c:
        assert db.state(c) == seed, "a test committed writes to the database"


@pytest.fixture
def conn(settings):
    # force_rollback outer transaction: tool savepoints nest inside it and nothing ever commits.
    # (A plain rollback() at the end is NOT enough: see agentdesk/evals/runner.py.)
    with db.connect(settings.database_url) as c, c.transaction(force_rollback=True):
        yield c


@pytest.fixture
def ctx_for(conn):
    # Default conversation in which the customer has stated the item is unused (for refund tests).
    def make(customer, said=("It's unused, still sealed.",), conversation="test"):
        return ToolContext(conn, customer, TODAY, conversation, list(said))

    return make
