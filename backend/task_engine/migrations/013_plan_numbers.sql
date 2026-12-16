-- Stable public plan numbers survive refreshes, completion and configuration edits.
CREATE SEQUENCE IF NOT EXISTS kumo_task_engine.plan_numbers;
ALTER TABLE kumo_task_engine.cascades ADD COLUMN IF NOT EXISTS plan_number bigint;
WITH numbered AS (
    SELECT id, row_number() OVER (ORDER BY created_at,id) +
        (SELECT COALESCE(max(plan_number),0) FROM kumo_task_engine.cascades) AS number
    FROM kumo_task_engine.cascades WHERE plan_number IS NULL
)
UPDATE kumo_task_engine.cascades c SET plan_number=n.number FROM numbered n WHERE c.id=n.id;
ALTER TABLE kumo_task_engine.cascades ALTER COLUMN plan_number SET DEFAULT nextval('kumo_task_engine.plan_numbers');
ALTER TABLE kumo_task_engine.cascades ALTER COLUMN plan_number SET NOT NULL;
ALTER SEQUENCE kumo_task_engine.plan_numbers OWNED BY kumo_task_engine.cascades.plan_number;
SELECT setval('kumo_task_engine.plan_numbers',
    GREATEST(COALESCE((SELECT max(plan_number) FROM kumo_task_engine.cascades),1),last_value),
    is_called OR EXISTS(SELECT 1 FROM kumo_task_engine.cascades)) FROM kumo_task_engine.plan_numbers;
CREATE UNIQUE INDEX IF NOT EXISTS cascades_plan_number ON kumo_task_engine.cascades(plan_number);
INSERT INTO kumo_task_engine.schema_version VALUES(13) ON CONFLICT DO NOTHING;
