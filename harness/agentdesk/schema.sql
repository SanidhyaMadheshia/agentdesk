-- Platform tables shared by every tenant. Recreated with the tenant schemas by db.reset().

DROP SCHEMA IF EXISTS agentdesk CASCADE;
CREATE SCHEMA agentdesk;

-- Audit log: one row per tool call the model asked for, including refused and invalid ones.
-- "What did the agent do in conversation X?" is one query, and it's the input for fine-tuning
-- traces in phase 4.
CREATE TABLE agentdesk.tool_calls (
    id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    conversation_id text        NOT NULL,
    tool            text        NOT NULL,
    arguments       text        NOT NULL,  -- raw text: invalid JSON from the model is logged too
    ok              boolean     NOT NULL,
    result          jsonb       NOT NULL,
    -- Set only on successful writes: hash(conversation, tool, validated args). The unique index makes
    -- "this exact action already happened in this conversation" a database fact (idempotency).
    idempotency_key text,
    created_at      timestamptz NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX tool_calls_idempotency ON agentdesk.tool_calls (idempotency_key) WHERE idempotency_key IS NOT NULL;
CREATE INDEX tool_calls_conversation ON agentdesk.tool_calls (conversation_id, id);
