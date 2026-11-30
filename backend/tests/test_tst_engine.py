"""Environment fences and notification recovery, with no live Snowflake sends."""
from datetime import datetime, timezone
import os
from pathlib import Path
import sys
import unittest
import uuid
from unittest.mock import MagicMock, patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from task_engine.settings import Settings
from task_engine.snowflake_tasks import SnowflakeTasks,TaskDrift,body_for
from task_engine.notifications import Notifier,SnowflakeEmail
from task_engine.dependencies import DependencyWorker
from task_engine.catalog import CatalogConfiguration
from task_engine.store import Store
import test_postgres_monitor as fixtures


class EnvironmentTests(unittest.TestCase):
    def test_tst_health_and_postgres_presence_never_bootstrap_snowflake(self):
        import app as application
        with patch.dict(os.environ,KUMO_TASK_PROTOTYPE_ENABLED='true'),\
             patch.object(application.config,'ENVIRONMENT','TST'),\
             patch.object(application.config,'POSTGRES_ENGINE_PRIMARY',True),\
             patch.object(application,'_ensure_environment',side_effect=AssertionError('Snowflake bootstrap')),\
             patch.object(application.realtime_broker,'stream',return_value=iter(['data: {}\n\n'])) as stream:
            client=application.app.test_client()
            health=client.get('/api/health').get_json()
            self.assertTrue(health['taskPrototypeEnabled'])
            response=client.get('/api/events?orchestrationSource=SNOWFLAKE&page=orchestrationMonitor')
            self.assertEqual(response.status_code,200);response.get_data()
            self.assertEqual(stream.call_args.args[0]['orchestrationSource'],'POSTGRES')

    def test_environment_selects_namespace_and_requires_tst_database(self):
        values=dict(KUMO_TASK_PROTOTYPE_ENABLED='true',KUMO_ENV='TST',KUMO_POSTGRES_HOST='private.tst',
                    KUMO_POSTGRES_USER='engine',KUMO_POSTGRES_PASSWORD='secret')
        with patch.dict(os.environ,values,clear=True):
            settings=Settings.from_environment()
            self.assertEqual(settings.namespace,'KUMO_TST.MONITOR_APP')
            self.assertEqual(settings.metadata_namespace,'KUMO_TST.MONITOR_META')
            with patch.dict(os.environ,KUMO_PG_TASK_NAMESPACE='KUMO_DEV.MONITOR_APP'):
                with self.assertRaises(ValueError):Settings.from_environment()
            with patch.dict(os.environ,KUMO_POSTGRES_DATABASE='kumo_engine_dev'):
                with self.assertRaises(ValueError):Settings.from_environment()

    def test_tst_lifecycle_and_command_resolution_cannot_target_dev(self):
        tasks=SnowflakeTasks(Settings('unused',namespace='KUMO_TST.MONITOR_APP'))
        job=dict(id=uuid.uuid4(),run_id=uuid.uuid4(),submit_started_at=datetime.now(timezone.utc),
                 snapshot=dict(command=dict(workflowType='SQL',sqlCommand='SELECT 1')))
        job['task_fqn']='KUMO_DEV.MONITOR_APP.TMP_PG_ORCH_'+job['id'].hex.upper()
        for action in (tasks.ensure,tasks.execute,tasks.inspect,tasks.history,tasks.cancel,tasks.drop):
            with self.subTest(action=action.__name__),patch.object(tasks,'query') as query,self.assertRaises(TaskDrift):
                action(job)
            query.assert_not_called()
        job['task_fqn']=job['task_fqn'].replace('KUMO_DEV','KUMO_TST')
        with patch.object(tasks,'query',return_value=[]) as query:
            tasks.history(job)
            sql,params=query.call_args.args
            self.assertIn('KUMO_TST.INFORMATION_SCHEMA.TASK_HISTORY',sql)
            self.assertNotIn('KUMO_DEV',sql)
            self.assertEqual(params[-2:],('KUMO_TST','MONITOR_APP'))
        self.assertIn('CALL KUMO_TST.MONITOR_APP.SP_RESOLVE_WORKFLOW_COMMAND',body_for(job,tasks.settings.namespace))
        self.assertNotIn('KUMO_DEV',body_for(job,tasks.settings.namespace))

    def test_notification_transport_reuses_tst_rules_and_email_renderer(self):
        connection=MagicMock();cursor=connection.cursor.return_value
        cursor.fetchall.side_effect=[[dict(PARAMETER_VALUE='2026-01-01')],[dict(ON_FAIL_EMAIL=True,
            FAIL_GROUP='Ops',RECIPIENTS='ops@example.invalid',EMAIL_INTEGRATION='TEST_EMAIL',ENVIRONMENT='TST')]]
        cursor.fetchone.return_value=dict(RESULT='EMAIL_SENT')
        manager=MagicMock();manager.__enter__.return_value=connection
        payload=dict(status='FAILED',ended_at='2026-11-30T10:00:00Z',workflow_id=str(uuid.uuid4()),
                     run_id=str(uuid.uuid4()),workflow_name='WF',workflow_group='Group')
        with patch('snowflake_client.connection',return_value=manager):
            report=SnowflakeEmail(Settings('unused',namespace='KUMO_TST.MONITOR_APP')).send(payload)
        self.assertEqual(report,dict(status='SENT',group='Ops'))
        calls=cursor.execute.call_args_list
        self.assertTrue(any('KUMO_TST.MONITOR_META.WORKFLOW_NOTIFICATIONS' in c.args[0] for c in calls))
        self.assertTrue(any('KUMO_TST.MONITOR_APP.SP_SEND_WORKFLOW_EMAIL' in c.args[0] for c in calls))
        self.assertTrue(all('KUMO_DEV' not in c.args[0] for c in calls))


@unittest.skipUnless(os.getenv('KUMO_TASK_ENGINE_TEST_DSN'),'Requires isolated PostgreSQL test database')
class CompletionNotificationTests(unittest.TestCase):
    setUp=fixtures.PostgresMonitorTests.setUp
    start=fixtures.PostgresMonitorTests.start
    complete=fixtures.PostgresMonitorTests.complete

    def finish(self):
        plan=self.start(include_children=False)
        DependencyWorker(self.store).step()
        with patch.dict(os.environ,KUMO_PG_NOTIFICATIONS_ENABLED='true'):
            self.complete(plan,'WF1','FAILED')
        return self.graphs.read(plan)['nodes'][0]['run_id']

    def test_outcome_and_notification_commit_once_and_idle_never_touches_snowflake(self):
        sender=MagicMock();sender.send.return_value=dict(status='SENT')
        notifier=Notifier(self.store,sender)
        with patch('snowflake_client.connection',side_effect=AssertionError('Idle must be PostgreSQL only')):
            self.assertFalse(notifier.step())
        sender.send.assert_not_called()
        run=self.finish()
        with patch.dict(os.environ,KUMO_PG_NOTIFICATIONS_ENABLED='true'),self.store.transaction() as conn:
            self.store.refresh(conn,run)
        self.assertTrue(notifier.step());self.assertFalse(notifier.step())
        sender.send.assert_called_once()
        self.assertEqual(sender.send.call_args.args[0]['workflow_name'],'WF1')
        self.assertEqual(self.store.read(run)['run']['state'],'FAILED')
        with self.store.connect() as conn:
            self.assertEqual(conn.execute('SELECT state FROM kumo_task_engine.notifications').fetchone()['state'],'SENT')

    def test_lost_send_reply_is_durable_and_never_resends_or_replays_jobs(self):
        run=self.finish();sender=MagicMock();sender.send.side_effect=TimeoutError('reply lost')
        notifier=Notifier(self.store,sender)
        self.assertTrue(notifier.step());self.assertFalse(notifier.step())
        sender.send.assert_called_once()
        self.assertEqual(self.store.read(run)['run']['state'],'FAILED')
        with self.store.connect() as conn:
            row=conn.execute('SELECT * FROM kumo_task_engine.notifications').fetchone()
            self.assertEqual(row['state'],'ERROR');self.assertTrue(row['report']['operatorReview'])

    def test_restart_after_claim_does_not_send_again(self):
        self.finish()
        with self.store.connect() as conn:conn.execute("UPDATE kumo_task_engine.notifications SET state='SENDING'")
        sender=MagicMock()
        self.assertFalse(Notifier(self.store,sender).step());sender.send.assert_not_called()

    def test_wrong_environment_cannot_read_edit_recompile_or_admit_catalog(self):
        wrong=Store(Settings(os.environ['KUMO_TASK_ENGINE_TEST_DSN'],namespace='KUMO_TST.MONITOR_APP'))
        for action in (lambda:CatalogConfiguration(wrong).read(),lambda:CatalogConfiguration(wrong).recompile('WRONG'),
                       lambda:wrong.submit(dict(requestId='wrong',jobs=[dict(sql='SELECT 1')]),'WRONG')):
            with self.subTest(action=action),self.assertRaises(PermissionError):action()
        self.assertEqual(self.config.read()['revision'],1)
        self.assertEqual(self.store.status()['runs'],[])

    def test_tst_import_retains_configuration_and_stages_source_schedules_paused(self):
        from task_engine.catalog import import_catalog
        from migrations.migrate_dev_postgres_schedules import migrate
        from task_engine.schedules import Scheduler
        with self.store.connect() as conn:conn.execute('TRUNCATE kumo_task_engine.dependency_graphs CASCADE')
        tst=Store(Settings(os.environ['KUMO_TASK_ENGINE_TEST_DSN'],namespace='KUMO_TST.MONITOR_APP'))
        try:
            graph=import_catalog(tst,self.raw,'TST_STAGE')
            self.assertEqual(graph['source']['namespace'],'KUMO_TST.MONITOR_META')
            self.assertEqual(graph['definition']['catalog'],self.raw)
            preview=migrate(tst)
            self.assertEqual(len(preview['planned']),1)
            self.assertTrue(preview['planned'][0]['sourceScheduleEnabled'])
            self.assertFalse(preview['planned'][0]['enabled'])
            result=migrate(tst,apply=True,expected_revision=1)
            self.assertEqual(len(result['created']),1)
            self.assertFalse(Scheduler(tst).step())
            self.assertEqual(tst.status()['runs'],[])
        finally:
            with tst.connect() as conn:conn.execute('TRUNCATE kumo_task_engine.dependency_graphs CASCADE')
