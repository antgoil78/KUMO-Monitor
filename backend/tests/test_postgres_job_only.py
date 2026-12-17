"""Independent job execution boundaries on isolated PostgreSQL; no Snowflake."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import os
import unittest
import uuid
from unittest.mock import patch

from flask import Flask
from task_engine.catalog import CatalogConfiguration
from task_engine.integration import register
from task_engine.job_recovery import preview,recover
from task_engine.store import Conflict, WorkflowBusy
from task_engine.schedules import Scheduler
from task_engine.decision_monitor import DecisionMonitor
import test_postgres_dependency_scenarios as scenarios


@unittest.skipUnless(os.getenv('KUMO_TASK_ENGINE_TEST_DSN'), 'Requires isolated PostgreSQL')
class JobOnlyTests(unittest.TestCase):
    setUp = scenarios.DependencyScenarioTests.setUp
    start = scenarios.DependencyScenarioTests.start
    node = scenarios.DependencyScenarioTests.node
    drain = scenarios.DependencyScenarioTests.drain
    outcome = scenarios.DependencyScenarioTests.outcome
    rows_by_name = scenarios.DependencyScenarioTests.rows_by_name
    due = scenarios.DependencyScenarioTests.due
    decisions = scenarios.DependencyScenarioTests.decisions

    def job(self, name):
        return next(r['JOB_ID'] for r in self.raw['raw_records'] if r['WORKFLOW_ID']==self.ids[name] and r.get('JOB_ID'))

    def single(self, name='WF2', job=None, request=None):
        return self.graphs.start(self.graph['id'], dict(requestId=request or str(uuid.uuid4()),
            workflowId=self.ids[name], jobId=job or self.job(name), includeChildren=False), 'JOB OPERATOR')['cascadeId']

    def test_selects_one_job_and_preserves_catalog_and_schedule_records(self):
        self.due('WF2')
        with self.store.connect() as conn:
            before=conn.execute('SELECT * FROM kumo_task_engine.schedules').fetchall()
        config=CatalogConfiguration(self.store).read()
        # A second assignment proves this is not a one-job workflow shortcut.
        created=CatalogConfiguration(self.store).create_job(dict(revision=config['revision'],jobName='Second',
            jobType='SQL',sqlCommand='SELECT 2',enabled=True,workflowId=self.ids['WF2']), 'EDITOR')
        config=CatalogConfiguration(self.store).read()
        group=self.single(job=created['jobId']);self.drain()
        snapshot=self.graphs.read(group)['cascade']['snapshot']
        self.assertEqual(snapshot['executionKind'],'JOB_ONLY')
        self.assertEqual([j['key'] for j in snapshot['nodes'][0]['plan']['jobs']],[created['jobId']])
        run=self.store.read(self.node(group,'WF2')['run_id'])
        self.assertEqual(len(run['jobs']),1);self.assertEqual(run['jobs'][0]['depends_on'],[])
        self.assertTrue(run['run']['workflow_key'].startswith('job-'))
        self.outcome(group,'WF2');self.drain()
        self.assertEqual(CatalogConfiguration(self.store).read(),config)
        with self.store.connect() as conn:
            self.assertEqual(conn.execute('SELECT * FROM kumo_task_engine.schedules').fetchall(),before)
            self.assertFalse(conn.execute('SELECT * FROM kumo_task_engine.schedule_occurrences').fetchall())
        self.assertEqual(len(self.graphs.read(group)['nodes']),1)

    def test_job_result_history_and_plan_are_visible_without_a_workflow_result(self):
        group=self.single();self.drain()
        live=self.rows_by_name()['WF2']
        self.assertEqual(live['lastResult']['status'],'NO RESULT')
        self.assertEqual(live['run']['status'],'NOT RUN')
        self.assertEqual(live['requests'][0]['mode'],'JOB_ONLY')
        self.assertEqual(live['jobs'][0]['run']['status'],'QUEUED')
        self.assertFalse(live['jobs'][0]['canRun'])
        self.outcome(group,'WF2');self.drain()
        row=self.rows_by_name()['WF2']
        self.assertEqual(row['lastResult']['status'],'NO RESULT')
        self.assertEqual(row['requests'],[])
        self.assertEqual(row['jobs'][0]['lastResult']['status'],'SUCCESS')
        self.assertEqual(row['jobs'][0]['lastResult']['mode'],'JOB_ONLY')
        self.assertEqual(row['jobs'][0]['run']['cascadeId'],group)
        self.assertEqual(row['jobs'][0]['run']['planNumber'],row['jobs'][0]['lastResult']['planNumber'])
        self.assertIsInstance(row['jobs'][0]['run']['planNumber'],int)
        history=self.monitor.history(dict(jobId=self.job('WF2')))['runs']
        self.assertEqual(len(history),1);self.assertEqual(history[0]['mode'],'JOB_ONLY')
        plan=DecisionMonitor(self.store).plan(group)['plan']
        self.assertEqual(plan['executionKind'],'JOB_ONLY')
        self.assertEqual(len(plan['nodes'][0]['jobs']),1)
        self.assertTrue(self.monitor.log(self.ids['WF2'],history[0]['runId'],self.job('WF2'))['ok'])

    def test_preserves_failed_workflow_result_and_does_not_revive_blocked_children(self):
        two=self.start('WF2');three=self.start('WF3',children=True);self.drain()
        self.outcome(two,'WF2','FAILED');self.outcome(three,'WF3');self.drain()
        original=deepcopy(self.graphs.read(three))
        failed=self.rows_by_name()['WF2']['lastResult']
        single=self.single();self.drain();self.outcome(single,'WF2');self.drain()
        row=self.rows_by_name()['WF2']
        self.assertEqual(row['lastResult'],failed)
        self.assertIsNotNone(row['run']['recoveryPlan'])
        self.assertEqual(self.graphs.read(three),original)
        self.assertEqual(self.node(three,'WF4')['state'],'BLOCKED')
        self.assertEqual(len(self.graphs.read(single)['nodes']),1)

    def test_new_plans_do_not_bind_to_independent_parent_results(self):
        single=self.single();self.drain();self.outcome(single,'WF2');self.drain()
        three=self.start('WF3',children=True);self.drain();self.outcome(three,'WF3');self.drain()
        self.assertEqual(self.node(three,'WF4')['state'],'BLOCKED')
        snapshot=self.graphs.read(three)['cascade']['snapshot']
        self.assertIsNone(snapshot['externalBindings'][self.graph['definition']['workflowKeys'][self.ids['WF2']]])

    def test_job_only_start_does_not_advance_the_workflow_freshness_cutoff(self):
        two=self.start('WF2');three=self.start('WF3');self.drain()
        self.outcome(two,'WF2');self.outcome(three,'WF3');self.drain()
        single=self.single('WF4');self.drain();self.outcome(single,'WF4');self.drain()
        # WF2's completed result predates the job-only start, but is still valid.
        group=self.start('WF3',children=True);self.drain();self.outcome(group,'WF3');self.drain()
        self.assertIsNotNone(self.node(group,'WF4')['run_id'])

    def test_single_job_does_not_supersede_the_failed_workflow_for_existing_recovery(self):
        group=self.start('WF2');self.drain();self.outcome(group,'WF2','FAILED');self.drain()
        independent=self.single();self.drain();self.outcome(independent,'WF2');self.drain()
        node=self.node(group,'WF2')['id'];plan=preview(self.store,group,node)
        receipt=recover(self.store,group,node,'RECOVERY',dict(previewToken=plan['previewToken']))
        self.assertFalse(receipt['reused'])

    def test_job_only_failure_cannot_be_used_to_recover_workflows(self):
        group=self.single();self.drain();self.outcome(group,'WF2','FAILED');self.drain()
        self.assertIsNone(self.monitor.history({})['runs'][0]['recoveryPlan'])
        with self.assertRaises(Conflict):preview(self.store,group,self.node(group,'WF2')['id'])

    def test_direct_neighbors_block_job_only_but_distant_workflows_can_start(self):
        group=self.single('WF4')
        for name in ['WF2','WF3','WF4','WF5','WF6']:
            with self.subTest(name=name),self.assertRaises(WorkflowBusy):self.start(name)
        self.start('WF1');self.start('WF10')
        self.drain();self.assertIsNotNone(self.node(group,'WF4')['run_id'])

    def test_active_workflow_blocks_job_only_in_same_workflow_and_direct_neighbors(self):
        self.start('WF4')
        for name in ['WF2','WF3','WF4','WF5','WF6']:
            with self.subTest(name=name),self.assertRaises(WorkflowBusy):self.single(name)
        self.single('WF1')

    def test_scheduled_work_queues_behind_job_only_and_is_not_coalesced_into_it(self):
        group=self.single('WF1');self.drain();self.due('WF1')
        Scheduler(self.store).step();self.drain()
        with self.store.connect() as conn:
            occurrence=conn.execute('SELECT * FROM kumo_task_engine.schedule_occurrences').fetchone()
        self.assertNotEqual(str(occurrence['cascade_id']),group)
        scheduled=str(occurrence['cascade_id'])
        self.assertIsNone(self.node(scheduled,'WF1')['run_id'])
        self.outcome(group,'WF1');self.drain()
        self.assertIsNotNone(self.node(scheduled,'WF1')['run_id'])
        self.assertNotEqual(self.graphs.read(scheduled)['cascade']['snapshot'].get('executionKind'),'JOB_ONLY')

    def test_shared_job_cannot_overlap_in_either_direction(self):
        config=CatalogConfiguration(self.store).read()
        CatalogConfiguration(self.store).orders(dict(revision=config['revision'],orders=[dict(workflowId=self.ids['WF10'],jobIds=[self.job('WF10'),self.job('WF2')])]),'EDITOR')
        group=self.single('WF2')
        with self.assertRaises(WorkflowBusy):self.start('WF10')
        row=self.rows_by_name()['WF10']
        self.assertFalse(row['canRun']);self.assertFalse(row['jobs'][0]['canRun'])
        self.graphs.cancel(group);self.drain()
        self.start('WF10')
        with self.assertRaises(WorkflowBusy):self.single('WF2')

    def test_disabled_unassigned_and_foreign_jobs_are_rejected(self):
        with self.assertRaises(LookupError):self.single(job=str(uuid.uuid4()))
        with self.assertRaises(LookupError):self.single(job=self.job('WF3'))
        config=CatalogConfiguration(self.store).read()
        CatalogConfiguration(self.store).job(self.job('WF2'),dict(revision=config['revision'],enabled=False),'EDITOR')
        with self.assertRaises(ValueError):self.single()

    def test_thirty_same_request_submissions_execute_once(self):
        with ThreadPoolExecutor(max_workers=30) as pool:
            groups=list(pool.map(lambda _:self.single(request='same-job-request'),range(30)))
        self.assertEqual(len(set(groups)),1)
        self.drain()
        self.assertEqual(len(self.store.status()['runs']),1)
        self.assertEqual(len([d for d in self.decisions(groups[0]) if d['decision']=='REQUEST_ACCEPTED']),1)

    def test_thirty_distinct_requests_cannot_overlap_the_same_job(self):
        def attempt(_):
            try:return self.single()
            except WorkflowBusy:return None
        with ThreadPoolExecutor(max_workers=30) as pool:
            accepted=[result for result in pool.map(attempt,range(30)) if result]
        self.assertEqual(len(accepted),1)
        self.drain();self.assertEqual(len(self.store.status()['runs']),1)

    def test_command_is_frozen_before_later_configuration_edits(self):
        group=self.single()
        config=CatalogConfiguration(self.store).read()
        CatalogConfiguration(self.store).job(self.job('WF2'),dict(revision=config['revision'],sqlCommand='SELECT 999'),'EDITOR')
        self.drain()
        job=self.store.read(self.node(group,'WF2')['run_id'])['jobs'][0]
        self.assertEqual(job['snapshot']['sql'],next(j['SQL_COMMAND'] for j in self.raw['jobs'] if j['JOB_ID']==self.job('WF2')))

    def test_new_workflow_job_log_is_not_replaced_by_an_older_job_only_result(self):
        independent=self.single();self.drain();self.outcome(independent,'WF2');self.drain()
        workflow=self.start('WF2');self.drain()
        run=self.node(workflow,'WF2')['run_id']
        with self.store.transaction() as conn:
            conn.execute("UPDATE kumo_task_engine.attempts SET state='RUNNING',native_started_at=clock_timestamp() WHERE run_id=%s",(run,))
            self.store.refresh(conn,run)
        self.drain()
        job=self.rows_by_name()['WF2']['jobs'][0]
        self.assertEqual(job['run']['status'],'RUNNING')
        self.assertEqual(job['run']['runId'],str(self.node(workflow,'WF2')['id']))
        self.assertEqual(job['lastResult']['mode'],'JOB_ONLY')

    def test_idempotency_cannot_change_job_or_reuse_a_workflow_request(self):
        self.single(request='frozen')
        with self.assertRaises(Conflict):self.start('WF2',request='frozen')
        with self.assertRaises(Conflict):self.single('WF3',request='frozen')

    def test_job_only_runs_do_not_enqueue_workflow_notifications(self):
        group=self.single();self.drain()
        with patch.dict(os.environ,KUMO_PG_NOTIFICATIONS_ENABLED='true'):
            self.outcome(group,'WF2');self.drain()
        with self.store.connect() as conn:
            self.assertFalse(conn.execute('SELECT * FROM kumo_task_engine.notifications').fetchall())

    def test_cancellation_releases_the_job_without_starting_dependencies(self):
        group=self.single();self.graphs.cancel(group);self.drain()
        self.assertEqual(self.graphs.read(group)['cascade']['state'],'CANCELLED')
        self.assertFalse(self.store.status()['runs'])
        self.assertTrue(self.rows_by_name()['WF2']['jobs'][0]['canRun'])

    @patch.dict(os.environ,KUMO_PG_BUSINESS_JOBS_ENABLED='true')
    def test_dbt_job_uses_the_same_frozen_native_command_path(self):
        group=self.single('DBT workflow');self.drain()
        run=self.store.read(self.node(group,'DBT workflow')['run_id'])
        self.assertEqual(run['jobs'][0]['snapshot']['command']['workflowType'],'DBT')
        self.assertEqual(run['jobs'][0]['snapshot']['command']['dbtCommand'],'dbt build')

    def test_api_uses_authenticated_actor_and_rejects_arbitrary_commands(self):
        app=Flask(__name__);register(app,lambda:dict(userName='AUTHENTICATED USER'))
        client=app.test_client();url='/api/orchestration/task-engine/graphs/'+str(self.graph['id'])+'/runs'
        body=dict(requestId='api-job',workflowId=self.ids['WF2'],jobId=self.job('WF2'),includeChildren=False)
        with patch('task_engine.integration.store',return_value=self.store),patch.dict(os.environ,KUMO_ORCHESTRATION_RUNS_ENABLED='true'):
            response=client.post(url,json=body);self.assertEqual(response.status_code,202)
            self.assertEqual(self.graphs.read(response.json['cascadeId'])['cascade']['requested_by'],'AUTHENTICATED USER')
            self.assertEqual(client.post(url,json=dict(body,sql='SELECT 999')).status_code,400)
            self.assertEqual(client.post(url,json=dict(body,includeChildren=True)).status_code,400)
