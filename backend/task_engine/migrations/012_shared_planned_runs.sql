-- Keep plan occurrences separate while allowing them to own one execution.
ALTER TABLE kumo_task_engine.cascade_nodes
    ADD COLUMN IF NOT EXISTS execution_group_id uuid NOT NULL DEFAULT gen_random_uuid();
ALTER TABLE kumo_task_engine.cascade_nodes DROP CONSTRAINT IF EXISTS cascade_nodes_run_id_key;
CREATE INDEX IF NOT EXISTS cascade_nodes_run ON kumo_task_engine.cascade_nodes(run_id) WHERE run_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS cascade_nodes_execution_group ON kumo_task_engine.cascade_nodes(execution_group_id);
INSERT INTO kumo_task_engine.schema_version VALUES(12) ON CONFLICT DO NOTHING;
