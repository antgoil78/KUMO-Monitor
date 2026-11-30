"""DEV and TST share one renderer; preparation cannot overwrite existing state."""
import importlib.util
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

DIRECTORY = Path(__file__).resolve().parents[2] / 'snowflake/spcs'
IMAGE = '/kumo_shared/monitor_app/monitor_repository/kumo-monitor-postgres:pg17-test'


def load(name):
    with patch.object(sys, 'path', [str(DIRECTORY), *sys.path]):
        spec = importlib.util.spec_from_file_location(name, DIRECTORY / (name + '.py'))
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    return module


class PostgresEnvironmentPreparationTests(unittest.TestCase):
    def test_app_engine_spec_preserves_endpoint_and_separates_tst_credentials(self):
        renderer = load('configure_engine')
        original = dict(spec=dict(containers=[dict(name='monitor',env=dict(KUMO_ENV='TST',
            KUMO_ENVIRONMENT_TABLE='KUMO_TST.MONITOR_META.APPLICATION_PARAMETERS'),
            resources=dict(limits=dict(cpu='1',memory='6Gi'),requests=dict(cpu='0.5',memory='0.5Gi')))],
            endpoints=[dict(name='kumo-monitor-tst-ui',port=5000,public=True)]),
            capabilities=dict(securityContext=dict(executeAsCaller=True)))
        result=renderer.configure(original,environment='TST',
            image='example.registry.snowflakecomputing.com/kumo_shared/monitor_app/monitor_repository/kumo-monitor:build-1-1-abc',
            digest='sha256:'+'a'*64,postgres_host='kumo-monitor-postgres-service.tst1.svc.spcs.internal')
        app=result['spec']['containers'][0]
        self.assertEqual(result['spec']['endpoints'],original['spec']['endpoints'])
        self.assertEqual(result['capabilities'],original['capabilities'])
        self.assertEqual(app['env']['KUMO_POSTGRES_DATABASE'],'kumo_engine_tst')
        self.assertEqual(app['env']['KUMO_ORCHESTRATION_RUNS_ENABLED'],'false')
        self.assertEqual(app['resources']['requests']['cpu'],'0.25')
        self.assertEqual(original['spec']['containers'][0]['resources']['requests']['cpu'],'0.5')
        self.assertEqual(len(app['secrets']),2)
        self.assertTrue(all(s['snowflakeSecret']['objectName']=='KUMO_TST.MONITOR_APP.KUMO_MONITOR_POSTGRES_CREDENTIALS' for s in app['secrets']))
        self.assertNotIn('KUMO_POSTGRES_PASSWORD',app['env'])

    def test_default_preserves_dev_and_tst_is_completely_isolated(self):
        renderer = load('render_postgres_service')
        for environment in ('DEV', 'TST'):
            sql = renderer.render(IMAGE, environment=environment, digest='sha256:' + 'a' * 64)
            other = 'TST' if environment == 'DEV' else 'DEV'
            self.assertIn('CREATE SERVICE KUMO_' + environment + '.MONITOR_APP.KUMO_MONITOR_POSTGRES_SERVICE', sql)
            self.assertIn('POSTGRES_DB: kumo_engine_' + environment.lower(), sql)
            self.assertIn('KUMO_' + environment + '.MONITOR_APP.KUMO_MONITOR_POSTGRES_CREDENTIALS', sql)
            self.assertNotIn('KUMO_' + other + '.', sql)
            self.assertIn('source: block', sql); self.assertIn('size: 10Gi', sql)
            self.assertIn('public: false', sql); self.assertIn('@sha256:' + 'a' * 64, sql)
            self.assertNotIn('CREATE OR REPLACE', sql); self.assertNotIn('POSTGRES_PASSWORD:', sql)
        self.assertEqual(renderer.render(IMAGE), renderer.render(IMAGE, environment='DEV'))

    def test_unknown_environment_and_unsafe_digest_are_rejected(self):
        renderer = load('render_postgres_service')
        for arguments in [dict(environment='PROD'), dict(environment='TST; DROP DATABASE X'),
                          dict(digest='sha256:a'), dict(digest='sha256:' + 'a' * 64 + '\nDROP SERVICE X')]:
            with self.subTest(arguments=arguments), self.assertRaises(ValueError):
                renderer.render(IMAGE, **arguments)

    def test_bootstrap_uses_current_migrations_and_guards_database_and_existing_schema(self):
        sql = load('prepare_postgres_schema').render('TST')
        self.assertIn("current_database() <> 'kumo_engine_tst'", sql)
        self.assertIn("to_regnamespace('kumo_task_engine') IS NOT NULL", sql)
        self.assertLess(sql.index('Engine already initialized'), sql.index('CREATE SCHEMA'))
        self.assertTrue(sql.startswith('BEGIN;'))
        engine = DIRECTORY.parents[1] / 'backend/task_engine'
        for migration in sorted((engine / 'migrations').glob('*.sql')):
            self.assertIn(migration.read_text(), sql)
        self.assertNotIn('KUMO_DEV', sql)
        self.assertNotIn('INSERT INTO kumo_task_engine.runs', sql)
