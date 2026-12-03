import json
from pathlib import Path
import sys
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'migrations'))
import apply_generic_command_parameters as migration
from apply_environment_routing import render_procedure
from apply_workflow_command_templates import logical_body

FIXTURES = Path(__file__).parent / 'fixtures'
ENV = dict(DATABASE='KUMO_TST', MONITOR_APP_SCHEMA='MONITOR_APP', META_SCHEMA='MONITOR_META',
           APP_SCHEMA='META', RAW_SCHEMA='RAW_LIM', DBT_SCHEMA='DBT', DBT_PROJECT='KUMO_TST', DBT_TARGET='kumo_TST')
TABLE = 'CONTROL.CONFIG.TST_PARAMETERS'


class GenericCommandMigrationTests(unittest.TestCase):
    def cursor(self, installed=False, drift=False):
        cursor = MagicMock()
        roles = [dict(PARAMETER_KEY=key, PARAMETER_ROLE=key if installed else None) for key in migration.KEYS]
        state = {}
        for item, filename in [(migration.HELPER, 'environment_before_parameter_roles.sql'),
                               (migration.RESOLVER, 'workflow_resolver_before_generic.sql')]:
            signature, desired = render_procedure(item, ENV, TABLE)
            old = (FIXTURES / filename).read_text().replace('KUMO_DEV.', 'KUMO_TST.')
            old = old.replace('KUMO_TST.MONITOR_META.APPLICATION_PARAMETERS', TABLE)
            if drift: old = old.replace('return environment;', "throw new Error('drift');")
            state[signature] = desired if installed else old
        def execute(sql, params=()):
            if sql.startswith('SELECT PARAMETER_KEY'):
                cursor.fetchall.return_value = roles
            elif sql.startswith('DESC'):
                cursor.fetchall.return_value = [dict(name='PARAMETER_ROLE', type='VARCHAR(256)')] if installed else []
            elif 'GET_DDL' in sql:
                cursor.fetchone.return_value = dict(DDL=state[params[0]])
            elif sql.startswith('UPDATE'):
                next(row for row in roles if row['PARAMETER_KEY'] == params[0])['PARAMETER_ROLE'] = params[0]
                cursor.rowcount = 1
            elif sql.startswith('CREATE OR REPLACE'):
                signature = next(key for key in state if key.split('(')[0] in sql)
                state[signature] = sql
            elif sql.startswith('CALL'):
                cursor.fetchone.return_value = dict(ENV=json.dumps(ENV))
            return cursor
        cursor.execute.side_effect = execute
        return cursor

    def run_migration(self, cursor, apply=False):
        with patch.object(migration, 'connect') as connect, patch.object(migration, 'load_environment', return_value=(ENV, False)):
            connect.return_value.__enter__.return_value.cursor.return_value.__enter__.return_value = cursor
            return migration.run(TABLE, apply)

    def test_preflight_is_read_only_and_scoped_to_two_procedures_and_one_column(self):
        cursor = self.cursor(); result = self.run_migration(cursor)
        self.assertTrue(result['add_role_column'])
        self.assertEqual(len(result['procedures_to_update']), 2)
        self.assertEqual(result['routing_roles_to_backfill'], list(migration.KEYS))
        self.assertTrue(all(call.args[0].startswith(('SELECT', 'DESC', 'ALTER SESSION')) for call in cursor.execute.call_args_list))

    def test_apply_preserves_grants_and_bootstrap_pointer_and_is_idempotent(self):
        cursor = self.cursor(); result = self.run_migration(cursor, True)
        self.assertTrue(result['routing_verified']); self.assertFalse(result['workflows_executed'])
        statements = [call.args[0] for call in cursor.execute.call_args_list]
        ddl = [sql for sql in statements if sql.startswith('CREATE OR REPLACE')]
        self.assertEqual(len(ddl), 2)
        self.assertTrue(all('COPY GRANTS' in sql and TABLE in sql for sql in ddl))
        self.assertTrue(all('KUMO_DEV' not in sql for sql in statements))
        self.assertEqual(sum(sql.startswith('UPDATE') for sql in statements), 8)
        self.assertEqual(sum(sql.startswith('ALTER TABLE') for sql in statements), 1)
        cursor = self.cursor(installed=True)
        self.assertEqual(self.run_migration(cursor, True)['procedures_to_update'], [])
        self.assertFalse(any(c.args[0].startswith(('CREATE', 'UPDATE', 'ALTER TABLE')) for c in cursor.execute.call_args_list))

    def test_live_drift_stops_before_any_schema_or_parameter_mutation(self):
        cursor = self.cursor(drift=True)
        with self.assertRaisesRegex(ValueError, 'drift'):
            self.run_migration(cursor, True)
        self.assertFalse(any(c.args[0].startswith(('CREATE', 'UPDATE', 'ALTER TABLE')) for c in cursor.execute.call_args_list))

    def test_backfill_never_rebinds_roles_after_rename_and_rejects_missing_or_duplicate_roles(self):
        rows = [dict(PARAMETER_KEY='MY_' + key, PARAMETER_ROLE=key) for key in migration.KEYS]
        self.assertEqual(migration.plan_roles(rows), [])
        self.assertEqual(migration.plan_roles([*rows, dict(PARAMETER_KEY='DATABASE', PARAMETER_ROLE=None)]), [])
        for invalid in [rows[:-1], [*rows, dict(PARAMETER_KEY='OTHER', PARAMETER_ROLE='DATABASE')]]:
            with self.assertRaises(ValueError): migration.plan_roles(invalid)

    def test_saved_helper_matches_executable_source(self):
        source = (Path(__file__).parents[1] / 'migrations/environment_context.js').read_text()
        from migration_support import ROOT
        ddl = (ROOT / 'snowflake' / migration.HELPER['file']).read_text()
        self.assertEqual(logical_body(ddl).strip(), source.replace('[ENVIRONMENT_TABLE]', 'KUMO_DEV.MONITOR_META.APPLICATION_PARAMETERS').strip())
