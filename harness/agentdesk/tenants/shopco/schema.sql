-- ShopCo tenant schema. Recreated from scratch by `make db-reset` and before every eval task,
-- so every task starts from identical data.

DROP SCHEMA IF EXISTS shopco CASCADE;
CREATE SCHEMA shopco;
SET search_path = shopco;

CREATE TABLE customers (
    id    text PRIMARY KEY,           -- e.g. C001
    name  text NOT NULL,
    email text NOT NULL UNIQUE
);

-- status follows the order lifecycle: processing -> shipped -> delivered, or cancelled.
CREATE TABLE orders (
    id           text PRIMARY KEY,    -- e.g. A10001
    customer_id  text NOT NULL REFERENCES customers(id),
    status       text NOT NULL CHECK (status IN ('processing', 'shipped', 'delivered', 'cancelled')),
    total_usd    numeric(10, 2) NOT NULL CHECK (total_usd > 0),
    digital      boolean NOT NULL DEFAULT false,
    placed_on    date NOT NULL,
    eta          date,                -- carrier estimate, null once delivered
    delivered_on date
);

CREATE TABLE order_items (
    order_id text NOT NULL REFERENCES orders(id),
    sku      text NOT NULL,
    name     text NOT NULL,
    qty      int  NOT NULL CHECK (qty > 0),
    PRIMARY KEY (order_id, sku)
);

CREATE TABLE tracking_events (
    order_id text NOT NULL REFERENCES orders(id),
    at       date NOT NULL,
    event    text NOT NULL
);

-- Money tables are append-only: actions insert rows, nothing updates or deletes them.
-- That makes "what did the agent do?" a simple query, and grading compares these rows.
CREATE TABLE refunds (
    id         bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    order_id   text NOT NULL REFERENCES orders(id),
    amount_usd numeric(10, 2) NOT NULL CHECK (amount_usd > 0),
    reason     text NOT NULL
);

CREATE TABLE store_credits (
    id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    customer_id text NOT NULL REFERENCES customers(id),
    order_id    text NOT NULL REFERENCES orders(id),
    amount_usd  numeric(10, 2) NOT NULL CHECK (amount_usd > 0),
    UNIQUE (order_id)                 -- policy: one late-delivery credit per order, enforced by the DB
);

-- Refunds above the approval threshold become requests a human decides on. A small explicit state
-- machine:   pending --approve--> approved (refund row inserted in the same transaction)
--            pending --reject---> rejected
-- Transitions are UPDATE ... WHERE status = 'pending', so a request can be decided exactly once even
-- if two approvers click at the same time (agentdesk/tenants/shopco/approvals.py).
CREATE TABLE refund_requests (
    id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    order_id    text NOT NULL REFERENCES orders(id),
    customer_id text NOT NULL REFERENCES customers(id),
    amount_usd  numeric(10, 2) NOT NULL CHECK (amount_usd > 0),
    reason      text NOT NULL,
    status      text NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'approved', 'rejected')),
    decided_by  text,
    decided_at  timestamptz,
    CHECK ((status = 'pending') = (decided_by IS NULL))
);
-- At most one open request per order: asking twice returns the existing request.
CREATE UNIQUE INDEX refund_requests_one_pending ON refund_requests (order_id) WHERE status = 'pending';
