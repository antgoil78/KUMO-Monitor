-- Named conditions live in versioned graph JSON; WARNING is a terminal outcome.
ALTER TABLE kumo_task_engine.runs DROP CONSTRAINT runs_state_check;
ALTER TABLE kumo_task_engine.runs ADD CONSTRAINT runs_state_check
    CHECK (state IN ('QUEUED','RUNNING','SUCCESS','WARNING','FAILED','CANCELLED','SKIPPED','UNKNOWN'));
ALTER TABLE kumo_task_engine.attempts DROP CONSTRAINT attempts_state_check;
ALTER TABLE kumo_task_engine.attempts ADD CONSTRAINT attempts_state_check
    CHECK (state IN ('QUEUED','CREATING','SUBMITTING','SUBMITTED','SCHEDULED','RUNNING','UNKNOWN','SUCCESS','WARNING','FAILED','CANCELLED','SKIPPED'));
ALTER TABLE kumo_task_engine.cascades DROP CONSTRAINT cascades_state_check;
ALTER TABLE kumo_task_engine.cascades ADD CONSTRAINT cascades_state_check
    CHECK (state IN ('QUEUED','RUNNING','SUCCESS','WARNING','FAILED','CANCELLED','SKIPPED','UNKNOWN'));
ALTER TABLE kumo_task_engine.cascade_nodes DROP CONSTRAINT cascade_nodes_state_check;
ALTER TABLE kumo_task_engine.cascade_nodes ADD CONSTRAINT cascade_nodes_state_check
    CHECK (state IN ('WAITING','ADMITTED','SUCCESS','WARNING','FAILED','CANCELLED','SKIPPED','BLOCKED','UNKNOWN'));
ALTER TABLE kumo_task_engine.schema_version DROP CONSTRAINT schema_version_version_check;
ALTER TABLE kumo_task_engine.schema_version ADD CONSTRAINT schema_version_version_check CHECK (version >= 1);
INSERT INTO kumo_task_engine.schema_version VALUES(10) ON CONFLICT DO NOTHING;
