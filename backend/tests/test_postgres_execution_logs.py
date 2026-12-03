"""Snowflake log reads remain explicit and use PostgreSQL-validated run identities."""
from contextlib import nullcontext
from copy import deepcopy
import os
import unittest
from unittest.mock import Mock, patch

from flask import Flask
from task_engine.execution_logs import enrich
from task_engine.integration import register
from task_engine.monitor import Monitor
import test_postgres_job_recovery as recovery_fixtures


def payload(contexts=None):
    return dict(ok=True, source='POSTGRES', history=dict(STATUS='FAILED'), jobExecutions=[],
        runLog=[dict(TYPE='TASK_FAILED', MESSAGE='native error')], modelProgress=[], testProgress=[], warnings={},
        snowflakeLogContexts=contexts if contexts is not None else [dict(runId='native-run',jobId='job-a',name='DBT A',type='DBT',shared=False)])


class SnowflakeLogTests(unittest.TestCase):
    def setUp(self):
        self.setup=Mock()
        self.configured=patch('task_engine.execution_logs.sf.is_configured',return_value=True)
        self.configured.start();self.addCleanup(self.configured.stop)
        patcher=patch('task_engine.execution_logs.sf.connection_scope',return_value=nullcontext())
        self.connection=patcher.start();self.addCleanup(patcher.stop)
        patcher=patch('task_engine.execution_logs._load_execution_source',return_value=([dict(MESSAGE='Snowflake dbt output')],None))
        self.load=patcher.start();self.addCleanup(patcher.stop)

    def test_reads_dbt_sources_with_native_id_and_keeps_worker_events_separate(self):
        data=enrich(payload(),self.setup)
        self.assertEqual(self.load.call_count,3)
        self.assertTrue(all(call.args[1]=='native-run' for call in self.load.call_args_list))
        self.assertEqual(data['workerEvents'][0]['TYPE'],'TASK_FAILED')
        self.assertEqual(data['runLog'][0]['MESSAGE'],'Snowflake dbt output')
        self.assertEqual(data['runLog'][0]['RUN_ID'],'native-run')
        self.assertEqual(data['modelProgress'][0]['JOB_NAME'],'DBT A')
        self.assertEqual(data['snowflakeLogs']['status'],'LOADED')
        self.setup.assert_called_once()
        self.connection.assert_called_once_with(use_warehouse=True,include_context=True,force_service=True)

    def test_queued_work_without_native_attempt_does_not_open_snowflake(self):
        data=enrich(payload([]),self.setup)
        self.assertEqual(data['snowflakeLogs']['status'],'NOT_STARTED')
        self.setup.assert_not_called();self.connection.assert_not_called();self.load.assert_not_called()

    def test_status_only_refresh_does_not_open_snowflake(self):
        data=enrich(payload(),self.setup,include_snowflake=False)
        self.assertEqual(data['snowflakeLogs']['status'],'NOT_REQUESTED')
        self.assertTrue(data['workerEvents'])
        self.setup.assert_not_called();self.connection.assert_not_called();self.load.assert_not_called()

    def test_sql_jobs_read_run_log_without_querying_dbt_progress(self):
        value=payload();value['snowflakeLogContexts'][0]['type']='SQL'
        self.assertEqual(enrich(value)['snowflakeLogs']['status'],'LOADED')
        self.load.assert_called_once()
        self.assertEqual(value['modelProgress'],[])

    def test_shared_workflow_run_is_deduplicated_and_never_mislabeled_as_one_job(self):
        value=payload();value['snowflakeLogContexts'][0]['shared']=True
        value['snowflakeLogContexts'].append(dict(value['snowflakeLogContexts'][0],jobId='job-b',name='DBT B'))
        data=enrich(value)
        self.assertEqual(self.load.call_count,3)
        self.assertTrue(data['snowflakeLogs']['shared'])
        self.assertEqual(data['runLog'][0]['JOB_NAME'],'Shared workflow execution')

    def test_retained_and_current_jobs_read_their_distinct_original_native_runs(self):
        value=payload();value['snowflakeLogContexts'].append(dict(runId='recovered-run',jobId='job-b',name='DBT B',type='DBT',shared=False))
        data=enrich(value)
        self.assertEqual(set(data['snowflakeLogs']['runIds']),{'native-run','recovered-run'})
        self.assertEqual({call.args[1] for call in self.load.call_args_list},{'native-run','recovered-run'})
        self.assertEqual(len(data['runLog']),2)

    def test_connection_failure_preserves_execution_and_worker_events(self):
        self.connection.side_effect=ConnectionError('offline')
        data=enrich(payload())
        self.assertEqual(data['history']['STATUS'],'FAILED')
        self.assertTrue(data['workerEvents'])
        self.assertEqual(data['runLog'],[])
        self.assertEqual(data['snowflakeLogs']['status'],'UNAVAILABLE')
        self.assertEqual(set(data['warnings']),{'runLog','modelProgress','testProgress'})

    def test_setup_failure_does_not_try_wrong_environment_defaults(self):
        self.setup.side_effect=RuntimeError('parameters unavailable')
        self.assertEqual(enrich(payload(),self.setup)['snowflakeLogs']['status'],'UNAVAILABLE')
        self.connection.assert_not_called();self.load.assert_not_called()

    def test_optional_source_failure_keeps_available_snowflake_logs(self):
        self.load.side_effect=[([dict(MESSAGE='output')],None),([],'Models unavailable'),([],None)]
        data=enrich(payload())
        self.assertEqual(data['snowflakeLogs']['status'],'PARTIAL')
        self.assertEqual(data['warnings'],{'modelProgress':'Models unavailable'})
        self.assertEqual(data['runLog'][0]['MESSAGE'],'output')

    def test_log_rows_are_bounded_across_original_and_recovery_runs(self):
        value=payload();value['snowflakeLogContexts'][0]['type']='SQL'
        value['snowflakeLogContexts'].append(dict(runId='new-run',jobId='b',name='SQL B',type='SQL',shared=False))
        self.load.return_value=([dict(MESSAGE='line')]*5000,None)
        data=enrich(value)
        self.assertEqual(len(data['runLog']),5000)
        self.load.assert_called_once()
        self.assertIn('5000',data['warnings']['runLog'])

    def test_route_validates_postgres_execution_before_touching_snowflake(self):
        app=Flask(__name__);register(app,lambda:dict(userName='USER'),self.setup)
        with patch('task_engine.integration.store'),patch('task_engine.monitor.Monitor') as monitor:
            monitor.return_value.log.side_effect=LookupError('Execution does not belong to this workflow')
            response=app.test_client().get('/api/orchestration/task-engine/workflows/wrong/runs/run/log')
        self.assertEqual(response.status_code,404)
        self.setup.assert_not_called();self.connection.assert_not_called()

    def test_route_status_refresh_skips_snowflake_and_rejects_invalid_flags(self):
        app=Flask(__name__);register(app,lambda:dict(userName='USER'),self.setup)
        with patch('task_engine.integration.store'),patch('task_engine.monitor.Monitor') as monitor:
            monitor.return_value.log.return_value=payload()
            response=app.test_client().get('/api/orchestration/task-engine/workflows/wf/runs/run/log?snowflake=false')
            self.assertEqual(response.status_code,200)
            self.assertEqual(response.json['snowflakeLogs']['status'],'NOT_REQUESTED')
            self.assertEqual(app.test_client().get('/api/orchestration/task-engine/workflows/wf/runs/run/log?snowflake=invalid').status_code,400)
        self.setup.assert_not_called();self.connection.assert_not_called()


@unittest.skipUnless(os.getenv('KUMO_TASK_ENGINE_TEST_DSN'),'Requires isolated PostgreSQL')
class PostgresLogIdentityTests(unittest.TestCase):
    setUp=recovery_fixtures.JobRecoveryTests.setUp
    start=recovery_fixtures.JobRecoveryTests.start
    node=recovery_fixtures.JobRecoveryTests.node
    drain=recovery_fixtures.JobRecoveryTests.drain
    outcome=recovery_fixtures.JobRecoveryTests.outcome
    states=recovery_fixtures.JobRecoveryTests.states
    failed=recovery_fixtures.JobRecoveryTests.failed
    plan=recovery_fixtures.JobRecoveryTests.plan
    recover=recovery_fixtures.JobRecoveryTests.recover

    def test_log_uses_physical_run_id_instead_of_plan_or_node_id(self):
        group,_=self.failed(sibling=False);node=self.node(group,'WF2')
        data=Monitor(self.store).log(self.ids['WF2'],node['id'])
        self.assertEqual({c['runId'] for c in data['snowflakeLogContexts']},{str(node['run_id'])})
        self.assertNotEqual(str(node['run_id']),str(node['id']))
        self.assertNotEqual(str(node['run_id']),group)

    def test_queued_jobs_have_no_snowflake_log_context(self):
        group=self.start('WF2');self.drain()
        data=Monitor(self.store).log(self.ids['WF2'],self.node(group,'WF2')['id'])
        self.assertEqual(data['snowflakeLogContexts'],[])

    def test_recovery_keeps_original_log_identity_for_retained_success(self):
        group,_=self.failed(sibling=False);old=self.node(group,'WF2')
        new=self.recover(group)['cascadeId'];self.drain();self.states(new,['RUNNING','QUEUED'])
        node=self.node(new,'WF2')
        data=Monitor(self.store).log(self.ids['WF2'],node['id'])
        self.assertEqual({c['runId'] for c in data['snowflakeLogContexts']},{str(old['run_id']),str(node['run_id'])})
        retained=Monitor(self.store).log(self.ids['WF2'],node['id'],self.jobs[0])
        self.assertEqual([c['runId'] for c in retained['snowflakeLogContexts']],[str(old['run_id'])])
        self.assertEqual(retained['history']['STATUS'],'SUCCESS')
        self.assertEqual(len(retained['jobExecutions']),1)

    def test_job_and_workflow_validation_remains_local_to_postgres(self):
        group,_=self.failed(sibling=False);node=self.node(group,'WF2')
        with patch('snowflake_client.connection',side_effect=AssertionError('No Snowflake reads in projections')):
            with self.assertRaises(LookupError):Monitor(self.store).log(self.ids['WF3'],node['id'])
            with self.assertRaises(LookupError):Monitor(self.store).log(self.ids['WF2'],node['id'],'unknown-job')
