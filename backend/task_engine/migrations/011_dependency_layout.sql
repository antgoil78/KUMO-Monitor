-- Visual edits are shared without changing executable graph revisions.
CREATE TABLE IF NOT EXISTS kumo_task_engine.dependency_layout (
    key text PRIMARY KEY,
    layout jsonb NOT NULL,
    revision bigint NOT NULL CHECK (revision > 0),
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    updated_by text NOT NULL
);
INSERT INTO kumo_task_engine.schema_version VALUES(11) ON CONFLICT DO NOTHING;
