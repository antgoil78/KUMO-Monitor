import json
from pathlib import Path
import sys
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'migrations'))
import apply_stage_command_parameters as migration
from apply_workflow_command_templates import definition_only
from migration_support import ROOT


class StageCommandMigrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.desired = (Path(__file__).parent / 'fixtures/workflow_resolver_before_generic.sql').read_text()
        cls.previous = cls.desired.replace(migration.STAGE_FUNCTION.replace('\\', '\\\\'), '', 1).replace(
            '!identifier(value) && !stageReference(value) &&', '!identifier(value) &&', 1)

    def test_only_the_previous_resolver_is_accepted_and_reapplying_is_a_noop(self):
        self.assertTrue(migration.needs_update(self.previous, self.desired))
        self.assertFalse(migration.needs_update(self.desired, self.desired))
        with self.assertRaisesRegex(ValueError, 'drift'):
            migration.needs_update(self.previous.replace('vars.runId = runId', "vars.runId = 'changed'"), self.desired)

    def test_approved_pre_full_refresh_resolver_can_be_aligned_without_accepting_other_drift(self):
        older = self.previous.replace(migration.FULL_REFRESH_BLOCK.replace('\\', '\\\\').replace("'", "''"), '', 1)
        self.assertNotEqual(older, self.previous)
        self.assertTrue(migration.needs_update(older, self.desired))
        with self.assertRaisesRegex(ValueError, 'drift'):
            migration.needs_update(older.replace('vars.runId = runId', "vars.runId = 'changed'"), self.desired)

    def cursor(self, stage='@KUMO_TST.CUSTOM.INGEST_STAGE', live=None):
        cursor = MagicMock()
        current = [self.previous if live is None else live]

        def execute(sql, params=()):
            if 'GET_DDL' in sql:
                cursor.fetchone.return_value = {'DDL': current[0]}
            elif sql.startswith('SELECT PARAMETER_VALUE'):
                cursor.fetchall.return_value = [{'PARAMETER_VALUE': stage}]
            elif sql.startswith('CREATE OR REPLACE'):
                current[0] = self.desired
            elif sql.startswith('CALL'):
                definition = json.loads(params[0])
                command = definition.get('sqlCommand')
                resolved = ('SELECT $1 FROM ' + stage if command and '[LIM_STAGE]' in command
                            else command or "EXECUTE DBT PROJECT EXAMPLE ARGS = 'build' WRITEBACK = FALSE")
                result = {'ok': True, 'execSql': resolved}
                if definition.get('fullRefresh'):
                    result.update(fullRefresh=True, dbtCommand='build --select tag:daily --full-refresh')
                cursor.fetchone.return_value = {'RESULT': json.dumps(result)}
            return cursor

        cursor.execute.side_effect = execute
        return cursor

    def run_migration(self, cursor, apply=False):
        with patch.object(migration, 'connect') as connect, \
                patch.object(migration, 'load_environment', return_value=({'DATABASE': 'KUMO_TST'}, False)), \
                patch.object(migration, 'render_procedure', return_value=(
                    'KUMO_TST.MONITOR_APP.SP_RESOLVE_WORKFLOW_COMMAND(VARIANT,VARCHAR)', definition_only(self.desired))):
            connect.return_value.__enter__.return_value.cursor.return_value.__enter__.return_value = cursor
            return migration.run('KUMO_TST.MONITOR_META.APPLICATION_PARAMETERS', apply)

    def test_preflight_is_read_only_and_targets_only_the_selected_resolver(self):
        cursor = self.cursor()
        result = self.run_migration(cursor)
        self.assertFalse(result['applied'])
        self.assertEqual(result['procedures_to_update'], [
            'KUMO_TST.MONITOR_APP.SP_RESOLVE_WORKFLOW_COMMAND(VARIANT,VARCHAR)'])
        statements = [call.args[0] for call in cursor.execute.call_args_list]
        self.assertTrue(all(sql.startswith(('SELECT', 'ALTER SESSION')) for sql in statements))
        self.assertIn('FROM KUMO_TST.MONITOR_META.APPLICATION_PARAMETERS', statements[-1])

    def test_apply_preserves_grants_and_only_resolves_commands_using_the_configured_stage(self):
        cursor = self.cursor()
        result = self.run_migration(cursor, apply=True)
        self.assertTrue(result['resolution_verified'])
        self.assertFalse(result['workflows_executed'])
        statements = [call.args[0] for call in cursor.execute.call_args_list]
        ddl = [sql for sql in statements if sql.startswith('CREATE OR REPLACE')]
        self.assertEqual(len(ddl), 1)
        self.assertIn('COPY GRANTS', ddl[0])
        calls = [sql for sql in statements if sql.startswith('CALL')]
        self.assertEqual(len(calls), 4)
        self.assertTrue(all(sql.startswith('CALL KUMO_TST.MONITOR_APP.SP_RESOLVE_WORKFLOW_COMMAND(') for sql in calls))
        self.assertFalse(any(sql.startswith(('EXECUTE', 'COPY', 'INSERT', 'UPDATE', 'DELETE', 'ALTER TASK')) for sql in statements))
        cursor = self.cursor(live=self.desired)
        self.assertEqual(self.run_migration(cursor, apply=True)['updated_procedures'], [])
        self.assertFalse(any(call.args[0].startswith('CREATE') for call in cursor.execute.call_args_list))

    def test_invalid_stage_configuration_stops_before_changing_the_procedure(self):
        cursor = self.cursor(stage='@STAGE; DROP TABLE X')
        with self.assertRaisesRegex(ValueError, 'LIM_STAGE'):
            self.run_migration(cursor, apply=True)
        self.assertFalse(any(call.args[0].startswith('CREATE') for call in cursor.execute.call_args_list))


if __name__ == '__main__':
    unittest.main()
