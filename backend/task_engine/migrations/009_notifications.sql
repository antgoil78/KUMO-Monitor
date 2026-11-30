-- Durable completion notifications; independent of native task execution.
CREATE TABLE IF NOT EXISTS kumo_task_engine.notifications (
    run_id uuid PRIMARY KEY REFERENCES kumo_task_engine.runs(id),
    payload jsonb NOT NULL,
    state text NOT NULL DEFAULT 'PENDING' CHECK (state IN ('PENDING','SENDING','SENT','SKIPPED','ERROR')),
    report jsonb,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    attempted_at timestamptz,
    finished_at timestamptz
);
CREATE INDEX IF NOT EXISTS notifications_pending ON kumo_task_engine.notifications(created_at) WHERE state='PENDING';
ALTER TABLE kumo_task_engine.schema_version DROP CONSTRAINT schema_version_version_check;
ALTER TABLE kumo_task_engine.schema_version ADD CONSTRAINT schema_version_version_check CHECK (version BETWEEN 1 AND 9);
INSERT INTO kumo_task_engine.schema_version VALUES(9) ON CONFLICT DO NOTHING;
