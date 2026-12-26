-- Shared by both approaches
CREATE TABLE IF NOT EXISTS projects (
    id       text PRIMARY KEY,
    last_seq bigint NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS memberships (
    project_id text NOT NULL REFERENCES projects(id),
    user_id    text NOT NULL,
    role       text NOT NULL CHECK (role IN ('viewer', 'member')),
    PRIMARY KEY (project_id, user_id)
);
CREATE TABLE IF NOT EXISTS idempotency_keys (
    project_id  text NOT NULL REFERENCES projects(id),
    user_id     text NOT NULL,
    key         text NOT NULL,
    fingerprint text NOT NULL,
    response    jsonb,
    created_at  timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (project_id, user_id, key)
);
CREATE INDEX IF NOT EXISTS idempotency_keys_age ON idempotency_keys (created_at);

-- Approach A: one mutable row per issue
CREATE TABLE IF NOT EXISTS issues (
    id          uuid PRIMARY KEY,
    project_id  text NOT NULL REFERENCES projects(id),
    seq         bigint NOT NULL,
    title       text NOT NULL,
    description text NOT NULL,
    status      text NOT NULL,
    version     integer NOT NULL,
    created_by  text NOT NULL,
    created_at  timestamptz NOT NULL,
    updated_at  timestamptz NOT NULL,
    UNIQUE (project_id, seq)
);

-- Approach B: append-only history, plus a read model built from it
CREATE TABLE IF NOT EXISTS issue_events (
    issue_id    uuid NOT NULL,
    version     integer NOT NULL,   -- the key below is the compare-and-swap
    project_id  text NOT NULL REFERENCES projects(id),
    type        text NOT NULL,
    data        jsonb NOT NULL,
    actor       text NOT NULL,
    occurred_at timestamptz NOT NULL,
    PRIMARY KEY (issue_id, version)
);
CREATE TABLE IF NOT EXISTS issue_views (
    LIKE issues INCLUDING ALL
);
