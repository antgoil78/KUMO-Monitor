import json
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import config
import kumo_repository as repo
from workflow_commands import validate_definition

SOURCE = Path(__file__).resolve().parents[1] / "migrations/workflow_command_resolver.js"
sys.path.insert(0, str(SOURCE.parent))
RUN_ID = "12345678-1234-1234-1234-123456789abc"
NODE = r"""
const fs = require('fs');
const input = JSON.parse(fs.readFileSync(0, 'utf8'));
const resolve = new Function('snowflake', 'P_DEFINITION', 'P_RUN_ID', input.source);
function rows(values) { let i = -1; return {next() {return ++i < values.length}, getColumnValue(n) {return values[i][n-1]}}; }
const queries = [];
const snowflake = {execute({sqlText}) {
  queries.push(sqlText);
  if (sqlText.includes('SP_GET_ENVIRONMENT()')) return rows([[new Function('snowflake', input.environmentSource)(snowflake)]]);
  if (sqlText.includes('FROM IDENTIFIER(?)')) return rows(Object.entries(input.parameters).map(([key, value]) =>
    [key, value.value, value.active ?? true, value.secret ?? false, value.type ?? 'STRING', value.role ?? null]));
  if (sqlText === 'SELECT CURRENT_DATABASE()' || sqlText === 'SELECT CURRENT_DATABASE(), CURRENT_SCHEMA()') return rows([[input.database, 'MONITOR_META']]);
  throw new Error('Unexpected SQL execution: ' + sqlText);
}};
process.stdout.write(JSON.stringify({result: input.helper ? new Function('snowflake', input.environmentSource)(snowflake) : resolve(snowflake, input.definition, input.runId ?? null), queries}));
"""


class WorkflowCommandResolverTests(unittest.TestCase):
    def test_full_refresh_is_per_execution_and_preserves_selection_vars_and_target(self):
        import shlex
        definition = dict(jobType='DBT', dbtCommand='dbt build --select tag:daily --vars \'{"keep":42}\'')
        for environment in ('DEV', 'TST'):
            for existing_flag in ('', ' --full-refresh', ' -f'):
                result = self.resolve(dict(definition, dbtCommand=definition['dbtCommand'] + existing_flag, fullRefresh=True), environment)
                self.assertTrue(result['ok'], result)
                tokens = shlex.split(result['dbtCommand'])
                self.assertEqual(sum(token in ('--full-refresh', '-f') for token in tokens), 1)
                self.assertEqual(tokens[tokens.index('--select') + 1], 'tag:daily')
                self.assertEqual(result['dbtVars'], dict(keep=42, runId=RUN_ID))
                self.assertEqual(result['dbtTarget'], 'kumo_' + environment)
        self.assertNotIn('--full-refresh', self.resolve(definition)['dbtCommand'])

    def test_full_refresh_rejects_unsupported_dbt_commands(self):
        for command in ('test', 'parse', 'compile', 'snapshot', 'run-operation anything'):
            result = self.resolve(dict(jobType='DBT', dbtCommand=command, fullRefresh=True))
            self.assertFalse(result['ok'], result)
            self.assertIn('Full refresh', result['error'])
        for command in ('run', 'seed'):
            self.assertTrue(self.resolve(dict(jobType='DBT', dbtCommand=command, fullRefresh=True))['ok'])

    def resolve(self, definition, environment="DEV", changes=None, run_id=RUN_ID, helper=False):
        values = {"DATABASE": "KUMO_" + environment, "MONITOR_APP_SCHEMA": "MONITOR_APP",
                  "META_SCHEMA": "MONITOR_META", "APP_SCHEMA": "META", "RAW_SCHEMA": "RAW_LIM", "DBT_SCHEMA": "DBT" if environment == "TST" else "DBT_APP",
                  "DBT_PROJECT": "KUMO_" + environment, "DBT_TARGET": "kumo_" + environment}
        parameters = {key: {"value": value} for key, value in values.items()}
        for key, value in (changes or {}).items():
            if value is None:
                parameters.pop(key, None)
            else:
                parameters[key] = value
        result = subprocess.run(["node", "-e", NODE], input=json.dumps({
            "source": SOURCE.read_text(), "environmentSource": SOURCE.with_name("environment_context.js").read_text(), "database": "KUMO_" + environment,
            "parameters": parameters, "definition": definition, "runId": run_id, "helper": helper,
        }), text=True, capture_output=True, check=True)
        result = json.loads(result.stdout)
        self.assertTrue(all((query.strip().startswith("SELECT") or "SP_GET_ENVIRONMENT()" in query) for query in result["queries"]))
        return result["result"]

    def test_custom_strings_object_paths_and_renames_need_no_code_change(self):
        value = "daily O'Reilly / export"
        result = self.resolve(dict(jobType='SQL', sqlCommand="CALL [DESTINATION]('[EXPORT_LABEL]')"),
                              changes={'DESTINATION': {'value': 'OTHER_DB.UTIL.EXPORT'}, 'EXPORT_LABEL': {'value': value}})
        self.assertTrue(result['ok'], result)
        self.assertEqual(result['execSql'], "CALL OTHER_DB.UTIL.EXPORT('daily O''Reilly / export')")
        renamed = dict(EXPORT_LABEL=None, NEW_LABEL={'value': value})
        result = self.resolve(dict(jobType='SQL', sqlCommand="SELECT '[NEW_LABEL]'"), changes=renamed)
        self.assertTrue(result['ok'], result)
        old = self.resolve(dict(jobType='SQL', sqlCommand="SELECT '[EXPORT_LABEL]'"), changes=renamed)
        self.assertFalse(old['ok'])
        self.assertIn('EXPORT_LABEL', old['error'])

    def test_every_builtin_can_be_renamed_while_internal_routing_and_dbt_defaults_keep_working(self):
        values = dict(DATABASE='KUMO_DEV', MONITOR_APP_SCHEMA='MONITOR_APP', META_SCHEMA='MONITOR_META',
                      APP_SCHEMA='META', RAW_SCHEMA='RAW_LIM', DBT_SCHEMA='DBT_APP',
                      DBT_PROJECT='KUMO_DEV', DBT_TARGET='kumo_DEV')
        changes = {key: None for key in values}
        changes.update({'MY_' + key: dict(value=value, role=key) for key, value in values.items()})
        result = self.resolve(dict(jobType='SQL', sqlCommand="SELECT * FROM [MY_DATABASE].[MY_RAW_SCHEMA].X"), changes=changes)
        self.assertEqual(result['execSql'], 'SELECT * FROM KUMO_DEV.RAW_LIM.X')
        old = self.resolve(dict(jobType='SQL', sqlCommand="SELECT '[DATABASE]'"), changes=changes)
        self.assertFalse(old['ok'])
        dbt = self.resolve(dict(jobType='DBT', dbtCommand='build'), changes=changes)
        self.assertTrue(dbt['ok'], dbt)
        self.assertEqual((dbt['dbtProjectFqn'], dbt['dbtTarget']), ('KUMO_DEV.DBT_APP.KUMO_DEV', 'kumo_DEV'))
        environment = self.resolve({}, changes=changes, helper=True)
        self.assertTrue(all(environment[key] == value for key, value in values.items()))
        self.assertIn('MY_DATABASE', environment['_parameters'])
        self.assertNotIn('DATABASE', environment['_parameters'])
        changes['DATABASE'] = dict(value='An ordinary string')
        environment = self.resolve({}, changes=changes, helper=True)
        self.assertEqual(environment['DATABASE'], 'KUMO_DEV')
        result = self.resolve(dict(jobType='SQL', sqlCommand="SELECT '[DATABASE]'"), changes=changes)
        self.assertEqual(result['execSql'], "SELECT 'An ordinary string'")
        dbt = self.resolve(dict(jobType='DBT', dbtCommand='build'), changes=changes)
        self.assertTrue(dbt['ok'], dbt)
        self.assertEqual(dbt['dbtProjectFqn'], 'KUMO_DEV.DBT_APP.KUMO_DEV')

    def test_unused_routing_rows_are_not_required_for_sql_and_runtime_database_is_not_hardcoded(self):
        result = self.resolve(dict(jobType='SQL', sqlCommand="SELECT '[MY_VALUE]'"), changes={
            'DATABASE': None, 'META_SCHEMA': None, 'DBT_TARGET': None, 'MY_VALUE': dict(value='anything')})
        self.assertEqual(result['execSql'], "SELECT 'anything'")
        self.assertNotIn('KUMO_DEV', SOURCE.read_text())
        self.assertNotIn('SP_GET_ENVIRONMENT', SOURCE.read_text())

    def test_same_sql_definition_routes_to_each_environment(self):
        definition = {"workflowType": "SQL", "sqlCommand": "CALL [DATABASE].[MONITOR_APP_SCHEMA].SP_LOAD_RAW_LIM_INCREMENTAL_PERSIST('[DATABASE]'); SELECT '[run_id]'"}
        for env in ("DEV", "TST"):
            result = self.resolve(definition, env)
            self.assertTrue(result["ok"], result)
            self.assertIn(f"CALL KUMO_{env}.MONITOR_APP.SP_LOAD_RAW_LIM_INCREMENTAL_PERSIST('KUMO_{env}')", result["execSql"])
            self.assertIn(RUN_ID, result["execSql"])
        self.assertIn("[DATABASE]", definition["sqlCommand"])

    def test_only_referenced_parameters_are_required(self):
        result = self.resolve({"workflowType": "SQL", "sqlCommand": "SELECT * FROM [DATABASE].[RAW_SCHEMA].RAW_LIM_PYMT"},
                              changes={"RAW_SCHEMA": {"value": "LANDING"}})
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["execSql"], "SELECT * FROM KUMO_DEV.LANDING.RAW_LIM_PYMT")
        result = self.resolve({"workflowType": "SQL", "sqlCommand": "SELECT 1"},
                              changes={"RAW_SCHEMA": {"value": "RAW_LIM", "active": False}})
        self.assertTrue(result["ok"], result)

    def test_named_stage_parameters_resolve_for_copy_and_preview_in_each_environment(self):
        definition = {"workflowType": "SQL", "sqlCommand": (
            "COPY INTO [DATABASE].RAW.RAW_AUTH FROM (SELECT $1 FROM [LIM_STAGE]) "
            "FILE_FORMAT = (FORMAT_NAME = [DATABASE].[APP_SCHEMA].KUMO_LIM)"
        )}
        for environment in ("DEV", "TST"):
            for stage in ("@AZURE_LIM_STAGE", "@META.AZURE_LIM_STAGE",
                          f"@KUMO_{environment}.META.AZURE_LIM_STAGE"):
                for run_id in (None, RUN_ID):
                    with self.subTest(environment=environment, stage=stage, run_id=run_id):
                        result = self.resolve(definition, environment,
                                              changes={"LIM_STAGE": {"value": stage}}, run_id=run_id)
                        self.assertTrue(result["ok"], result)
                        self.assertIn(f"FROM (SELECT $1 FROM {stage})", result["execSql"])
                        self.assertEqual(result["parametersUsed"]["LIM_STAGE"], stage)
                        self.assertEqual(result["runIdIsExample"], run_id is None)

    def test_stage_parameters_keep_literal_escaping_and_parameter_restrictions(self):
        definition = {"workflowType": "SQL", "sqlCommand": "SELECT $1 FROM [LIM_STAGE]"}
        for value in ("@", "@DB..STAGE", "@A.B.C.D", "@STAGE; DROP TABLE X", "@STAGE -- comment",
                      "@STAGE/*comment*/", "@STAGE/path", "@STAGE'", "s3://bucket/path"):
            with self.subTest(value=value):
                result = self.resolve(definition, changes={"LIM_STAGE": {"value": value}})
                self.assertFalse(result["ok"], result)
                self.assertIn("single quotes", result["error"])
        for flags in ({"active": False}, {"secret": True}):
            result = self.resolve(definition, changes={"LIM_STAGE": {"value": "@DB.META.STAGE", **flags}})
            self.assertFalse(result["ok"], result)
            self.assertIn("LIM_STAGE", result["error"])
        result = self.resolve({"workflowType": "SQL", "sqlCommand": "SELECT '[LIM_STAGE]'"},
                              changes={"LIM_STAGE": {"value": "@STAGE'quoted"}})
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["execSql"], "SELECT '@STAGE''quoted'")

    def test_sql_literals_are_escaped_and_arrays_and_comments_are_preserved(self):
        result = self.resolve({"workflowType": "SQL", "sqlCommand": "SELECT '[LABEL]', payload[0], '[run_id]' -- [UNDEFINED]\n/* [UNDEFINED] */"},
                              changes={"LABEL": {"value": "O'Reilly"}})
        self.assertTrue(result["ok"], result)
        self.assertIn("'O''Reilly'", result["execSql"])
        self.assertIn("payload[0]", result["execSql"])
        self.assertIn("-- [UNDEFINED]", result["execSql"])
        result = self.resolve({"workflowType": "SQL", "sqlCommand": "SELECT [run_id]"})
        self.assertFalse(result["ok"])
        self.assertIn("single quotes", result["error"])

    def test_bad_parameters_and_legacy_syntax_fail_without_execution(self):
        for changes in ({"APP_SCHEMA": {"value": "META", "active": False}},
                        {"APP_SCHEMA": {"value": "SECRET", "secret": True}},
                        {"APP_SCHEMA": {"value": None}}, {"APP_SCHEMA": {"value": "META; DROP DATABASE X"}}):
            result = self.resolve({"workflowType": "SQL", "sqlCommand": "SELECT * FROM [DATABASE].[APP_SCHEMA].TEST"}, changes=changes)
            self.assertFalse(result["ok"], result)
            self.assertIn("APP_SCHEMA", result["error"])
        for sql in ("SELECT '[UNKNOWN]'", "SELECT '#[run_id]#'"):
            self.assertFalse(self.resolve({"workflowType": "SQL", "sqlCommand": sql})["ok"])

    def test_dbt_target_and_run_id_are_independent_and_existing_vars_are_preserved(self):
        for target in ("", " --target [DBT_TARGET]", " --target=[DBT_TARGET]", " -t [DBT_TARGET]"):
            result = self.resolve({"workflowType": "DBT", "dbtCommand": "dbt build --select tag:daily --vars '{\"keep\":42,\"runId\":\"old\"}'" + target})
            self.assertTrue(result["ok"], result)
            self.assertEqual(result["dbtVars"], {"keep": 42, "runId": RUN_ID})
            self.assertEqual(result["dbtProjectFqn"], "KUMO_DEV.DBT_APP.KUMO_DEV")
            self.assertEqual(result["dbtCommand"].count("--target"), 1)
            self.assertNotIn("[DBT_", result["execSql"])
        result = self.resolve({"workflowType": "DBT", "dbtCommand": "build --target kumo_TST"})
        self.assertFalse(result["ok"])
        self.assertIn("conflicts", result["error"])

    def test_preview_uses_an_explicit_example_id_and_the_destination_parameters(self):
        result = self.resolve({"workflowType": "DBT", "dbtCommand": "build --select tag:daily"}, "TST", run_id=None)
        self.assertTrue(result["ok"], result)
        self.assertTrue(result["runIdIsExample"])
        self.assertEqual(result["dbtVars"]["runId"], "00000000-0000-0000-0000-000000000000")
        self.assertEqual(result["dbtTarget"], "kumo_TST")
        self.assertIn("KUMO_TST.DBT.KUMO_TST", result["execSql"])

    def test_all_dbt_commands_disable_writeback_for_preview_and_execution(self):
        for environment in ("DEV", "TST"):
            for run_id in (None, RUN_ID):
                for command in ("build", "run", "test", "list", "compile", "parse", "seed",
                                "snapshot", "run-operation example", "retry", "debug", "deps", "clean"):
                    with self.subTest(environment=environment, run_id=run_id, command=command):
                        result = self.resolve({"jobType": "DBT", "dbtCommand": command}, environment, run_id=run_id)
                        self.assertTrue(result["ok"], result)
                        self.assertTrue(result["execSql"].endswith("' WRITEBACK = FALSE"), result)
                        self.assertNotIn("WRITEBACK", result["dbtCommand"])

    def test_saved_resolver_definition_matches_the_executable_source(self):
        from apply_workflow_command_templates import logical_body
        ddl = next((SOURCE.parents[2] / "snowflake/ddl/KUMO_DEV/MONITOR_APP/procedures").glob("SP_RESOLVE_WORKFLOW_COMMAND__*.sql"))
        source = SOURCE.read_text().replace("[ENVIRONMENT_TABLE]", "KUMO_DEV.MONITOR_META.APPLICATION_PARAMETERS")
        self.assertEqual(logical_body(ddl.read_text()).strip(), source.strip())

    def test_conflicting_database_invalid_json_and_unfinished_commands_are_rejected(self):
        result = self.resolve({"workflowType": "SQL", "sqlCommand": "SELECT 1"}, changes={"DATABASE": {"value": "KUMO_TST"}})
        self.assertTrue(result["ok"], result)
        result = self.resolve({"workflowType": "DBT", "dbtCommand": "build"}, changes={"DATABASE": {"value": "KUMO_TST"}})
        self.assertFalse(result["ok"])
        for command in ("build --vars invalid", "build --vars '[]'", "build --select 'unfinished", "build --target [DBT_TARGET] --target [DBT_TARGET]"):
            self.assertFalse(self.resolve({"workflowType": "DBT", "dbtCommand": command})["ok"])


class WorkflowCommandApiTests(unittest.TestCase):
    def test_dag_preview_disables_writeback_and_preserves_selection_and_vars(self):
        workflow = {"WORKFLOW_TYPE": "DBT", "WORKFLOW_NAME": "Daily", "DBT_COMMAND": "build --select tag:daily"}
        resolved = {"dbtProjectFqn": "KUMO_TST.DBT.KUMO_TST", "dbtTarget": "kumo_TST",
                    "dbtCommand": "build --select tag:daily", "dbtVars": {"runId": RUN_ID, "keep": 42}}
        cursor = MagicMock()
        cursor.fetchall.return_value = [{"SUCCESS": True, "STDOUT": ""}]
        with patch.object(repo, "_query", return_value=[workflow]), \
                patch.object(repo, "resolve_workflow_command", return_value=resolved), \
                patch.object(repo.sf, "connection") as connection:
            connection.return_value.__enter__.return_value.cursor.return_value = cursor
            result = repo.load_dag_preview("workflow-1")
        sql = cursor.execute.call_args.args[0]
        self.assertTrue(sql.startswith("EXECUTE DBT PROJECT KUMO_TST.DBT.KUMO_TST ARGS = 'list "))
        self.assertTrue(sql.endswith("' WRITEBACK = FALSE"))
        self.assertIn("--select tag:daily", sql)
        self.assertIn("--target kumo_TST", sql)
        self.assertIn(RUN_ID, sql)
        self.assertIn('"keep": 42', sql)
        self.assertEqual(result["modelCount"], 0)

    def test_repository_binds_the_template_to_the_read_only_resolver(self):
        definition = {"workflowType": "SQL", "sqlCommand": "SELECT '[DATABASE]'"}
        expected = {"ok": True, "execSql": "SELECT 'KUMO_DEV'"}
        with patch.object(repo, "_query", return_value=[{"RESULT": json.dumps(expected)}]) as query:
            self.assertEqual(repo.resolve_workflow_command(definition), expected)
        sql, binds = query.call_args.args
        self.assertTrue(sql.startswith(f"CALL {config.APP_NAMESPACE}.SP_RESOLVE_WORKFLOW_COMMAND"))
        self.assertEqual(json.loads(binds["definition"])["sqlCommand"], definition["sqlCommand"])
        self.assertIsNone(binds["run_id"])

    def test_preview_returns_resolution_errors_as_bad_requests(self):
        import app as application
        with patch.object(config, "USE_MOCK", False), patch.object(repo.sf, "is_configured", return_value=True), \
                patch.object(repo.sf, "connection_scope"), patch.object(application, "_renew_activity_lease"), \
                patch.object(repo, "resolve_workflow_command", side_effect=ValueError("Missing or inactive environment parameter: [MISSING]")):
            response = application.app.test_client().post('/api/workflow-command-preview', json={"workflowType": "SQL", "sqlCommand": "SELECT '[MISSING]'"})
        self.assertEqual(response.status_code, 400)
        self.assertIn("MISSING", response.get_json()["error"])

    def test_new_definitions_cannot_save_dev_or_test_specific_names(self):
        validate_definition({"sqlCommand": "SELECT * FROM [DATABASE].[APP_SCHEMA].TEST"})
        for field, value in [("sqlCommand", "SELECT * FROM KUMO_DEV.META.TEST"), ("dbtTarget", "kumo_TST"),
                             ("sqlCommand", "SELECT '#[run_id]#'")]:
            with self.subTest(field=field), self.assertRaises(ValueError):
                validate_definition({field: value})


class DbtWritebackMigrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import apply_dbt_writeback_default as migration
        cls.migration = migration
        cls.desired = next((SOURCE.parents[2] / "snowflake/ddl/KUMO_DEV/MONITOR_APP/procedures").glob("SP_RESOLVE_WORKFLOW_COMMAND__*.sql")).read_text()

    def test_only_the_previous_resolver_is_accepted_and_reapplying_is_a_noop(self):
        previous = self.desired.replace(" WRITEBACK = FALSE", "", 1)
        self.assertTrue(self.migration.needs_update(previous, self.desired))
        self.assertFalse(self.migration.needs_update(self.desired, self.desired))
        with self.assertRaisesRegex(ValueError, "drift"):
            self.migration.needs_update(previous.replace("vars.runId = runId", "vars.runId = 'changed'"), self.desired)

    def test_preflight_does_not_replace_the_procedure_or_execute_dbt(self):
        cursor = MagicMock()
        cursor.fetchone.return_value = {"DDL": self.desired.replace(" WRITEBACK = FALSE", "", 1)}
        with patch.object(self.migration, "connect") as connect, \
                patch.object(self.migration, "load_environment", return_value=({}, False)), \
                patch.object(self.migration, "render_procedure", return_value=("DB.APP.RESOLVER(VARIANT,VARCHAR)", self.desired)):
            connect.return_value.__enter__.return_value.cursor.return_value.__enter__.return_value = cursor
            result = self.migration.run("KUMO_TST.MONITOR_META.APPLICATION_PARAMETERS")
        self.assertFalse(result["applied"])
        self.assertEqual(result["procedures_to_update"], ["DB.APP.RESOLVER(VARIANT,VARCHAR)"])
        self.assertEqual(cursor.execute.call_count, 2)
        self.assertTrue(cursor.execute.call_args.args[0].startswith("SELECT GET_DDL"))


if __name__ == "__main__":
    unittest.main()
