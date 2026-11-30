"""Render first-time PostgreSQL schema initialization from the maintained migrations.

Writes SQL only. Refuses an already initialized engine or the wrong database;
existing deployments continue using Store.initialize's incremental migrations.
"""
import argparse
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def render(environment):
    if environment not in ('DEV', 'TST'):
        raise ValueError('Choose DEV or TST')
    database = 'kumo_engine_' + environment.lower()
    engine = ROOT / 'backend/task_engine'
    files = [engine / 'schema.sql', *sorted((engine / 'migrations').glob('*.sql'))]
    return """BEGIN;
SELECT pg_advisory_xact_lock(671928341);
DO $bootstrap_check$
BEGIN
  IF current_database() <> 'DATABASE_NAME' THEN
    RAISE EXCEPTION 'Wrong PostgreSQL database for engine initialization';
  END IF;
  IF to_regnamespace('kumo_task_engine') IS NOT NULL THEN
    RAISE EXCEPTION 'Engine already initialized; use the maintained incremental migrations';
  END IF;
END $bootstrap_check$;
""".replace('DATABASE_NAME', database) + '\n'.join(path.read_text() for path in files) + """
COMMIT;
SELECT jsonb_build_object('database', current_database(),
  'schemaVersion', (SELECT max(version) FROM kumo_task_engine.schema_version),
  'catalogs', (SELECT count(*) FROM kumo_task_engine.dependency_graphs),
  'runs', (SELECT count(*) FROM kumo_task_engine.runs),
  'schedules', (SELECT count(*) FROM kumo_task_engine.schedules)) AS preparation;
"""


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--env', required=True, choices=['DEV', 'TST'])
    parser.add_argument('--output', required=True, type=Path)
    args = parser.parse_args()
    args.output.write_text(render(args.env))
