CREATE TABLE IF NOT EXISTS dialogs (
    dialog_id uuid PRIMARY KEY,
    tenant_id text NOT NULL,
    user_id text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS dialog_requests (
    request_id uuid PRIMARY KEY,
    dialog_id uuid NOT NULL REFERENCES dialogs(dialog_id),
    question text NOT NULL,
    answer text,
    status text NOT NULL CHECK (status IN ('running', 'completed', 'error', 'cancelled')),
    started_at timestamptz NOT NULL DEFAULT now(),
    finished_at timestamptz,
    CHECK ((status = 'completed') = (answer IS NOT NULL))
);

CREATE TABLE IF NOT EXISTS memory_facts (
    fact_id uuid PRIMARY KEY,
    tenant_id text NOT NULL,
    user_id text NOT NULL,
    text text NOT NULL,
    version integer NOT NULL DEFAULT 1,
    deleted_at timestamptz
);

CREATE INDEX IF NOT EXISTS memory_facts_owner_idx ON memory_facts (tenant_id, user_id)
    WHERE deleted_at IS NULL;

CREATE INDEX IF NOT EXISTS dialogs_owner_idx ON dialogs (tenant_id, user_id, created_at);

CREATE INDEX IF NOT EXISTS dialog_requests_history_idx ON dialog_requests (dialog_id, started_at);

CREATE TABLE IF NOT EXISTS chat_idempotency (
    tenant_id text NOT NULL,
    user_id text NOT NULL,
    key text NOT NULL,
    fingerprint text NOT NULL,
    request_id uuid NOT NULL REFERENCES dialog_requests(request_id),
    PRIMARY KEY (tenant_id, user_id, key)
);

ALTER TABLE dialog_requests ADD COLUMN IF NOT EXISTS proposals jsonb NOT NULL DEFAULT '[]'::jsonb;

ALTER TABLE dialog_requests ADD COLUMN IF NOT EXISTS config text NOT NULL DEFAULT 'legacy';
