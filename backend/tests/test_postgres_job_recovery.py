"""Failed-job recovery, retained evidence and dependency joins on isolated PG."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import datetime,timezone
import os
import unittest
from unittest.mock import patch

from flask import Flask
from task_engine.catalog import CatalogConfiguration,master
from task_engine.decision_monitor import DecisionMonitor
from task_engine.integration import register
from task_engine.job_recovery import preview,recover
from task_engine.store import Conflict
from task_engine.worker import Worker
from test_postgres_task_engine import FakeTasks
import test_postgres_dependency_scenarios as scenarios


@unittest.skipUnless(os.getenv('KUMO_TASK_ENGINE_TEST_DSN'),'Requires isolated PostgreSQL')
class JobRecoveryTests(unittest.TestCase):
    start=scenarios.DependencyScenarioTests.start
    node=scenarios.DependencyScenarioTests.node
    drain=scenarios.DependencyScenarioTests.drain
    outcome=scenarios.DependencyScenarioTests.outcome
    rows_by_name=scenarios.DependencyScenarioTests.rows_by_name
    finish_groups=scenarios.DependencyScenarioTests.finish_groups
    decisions=scenarios.DependencyScenarioTests.decisions
    due=scenarios.DependencyScenarioTests.due

    def setUp(self):
        scenarios.DependencyScenarioTests.setUp(self)
        self.config=CatalogConfiguration(self.store)
        self.jobs=[next(r['JOB_ID'] for r in self.raw['raw_records'] if r['WORKFLOW_ID']==self.ids['WF2'] and r.get('JOB_ID'))]
        for name in ['B','C']:
            data=self.config.create_job(dict(revision=self.config.read()['revision'],jobName='WF2 '+name,jobType='SQL',
                sqlCommand='SELECT 2',enabled=True,workflowId=self.ids['WF2']),'CONFIGURER')
            self.jobs.append(data['jobId'])
        self.graph=master(self.store)

    def states(self,group,states):
        run=self.node(group,'WF2')['run_id']
        attempts=self.store.read(run)['jobs']
        self.assertEqual(len(states),len(attempts))
        with self.store.transaction() as conn:
            for attempt,state in zip(attempts,states):
                conn.execute('''UPDATE kumo_task_engine.attempts SET state=%s,
                    native_started_at=CASE WHEN %s IN ('SUCCESS','FAILED','RUNNING') THEN clock_timestamp()-interval '1 second' ELSE NULL END,
                    ended_at=CASE WHEN %s IN ('SUCCESS','FAILED','SKIPPED','CANCELLED') THEN clock_timestamp() ELSE NULL END,
                    query_id=%s,next_check_at=NULL WHERE id=%s''',(state,state,state,'query-'+str(attempt['id']),attempt['id']))
            self.store.refresh(conn,run)
        self.drain()

    def failed(self,sibling=True,sibling_running=False):
        group=self.start('WF2')
        other=self.start('WF3',children=True) if sibling else None
        self.drain();self.states(group,['SUCCESS','FAILED','SKIPPED'])
        if other and not sibling_running:self.outcome(other,'WF3');self.drain()
        return group,other

    def plan(self,group):return preview(self.store,group,self.node(group,'WF2')['id'])

    def recover(self,group,plan=None):
        plan=plan or self.plan(group)
        return recover(self.store,group,self.node(group,'WF2')['id'],'RECOVERY OPERATOR',dict(previewToken=plan['previewToken']))

    def test_preview_is_read_only_and_distinguishes_retained_jobs_commands_and_existing_parents(self):
        group,other=self.failed()
        original=deepcopy(self.graphs.read(group));config=self.config.read()
        plan=self.plan(group)
        root=next(n for n in plan['nodes'] if n['workflowId']==self.ids['WF2'])
        self.assertEqual([j['action'] for j in root['jobs']],['RETAIN','EXECUTE','EXECUTE'])
        self.assertEqual(plan['recovery']['retainedCount'],1);self.assertEqual(plan['recovery']['executeCount'],2)
        four=next(n for n in plan['nodes'] if n['workflowId']==self.ids['WF4'])
        self.assertEqual(next(p for p in four['parents'] if p['name']=='WF3')['status'],'SUCCESS')
        self.assertEqual(self.graphs.read(group),original);self.assertEqual(self.config.read(),config)
        self.assertEqual(self.plan(group)['previewToken'],plan['previewToken'])
        self.assertEqual(len(self.graphs.status()['cascades']),2)

    def test_recovery_executes_only_failed_and_skipped_jobs_then_releases_the_blocked_join(self):
        group,other=self.failed();original=deepcopy(self.graphs.read(group));blocked=deepcopy(self.graphs.read(other))
        original_attempts=self.store.read(self.node(group,'WF2')['run_id'])['jobs']
        new=self.recover(group)['cascadeId']
        self.assertEqual(self.rows_by_name()['WF4']['run']['status'],'WAITING')
        self.drain()
        attempts=self.store.read(self.node(new,'WF2')['run_id'])['jobs']
        self.assertEqual([a['job_key'] for a in attempts],self.jobs[1:])
        self.assertEqual([a['depends_on'] for a in attempts],[[],[self.jobs[1]]])
        row=self.rows_by_name()['WF2']
        self.assertEqual(row['lastResult']['status'],'FAILED')
        retained=row['requests'][0]['jobs'][0]
        self.assertEqual(retained['status'],'SUCCESS')
        self.assertEqual(retained['executionId'],str(original_attempts[0]['id']))
        self.assertEqual(retained['start'],original_attempts[0]['native_started_at'])
        self.assertIsNone(self.node(new,'WF4')['run_id'])
        self.states(new,['SUCCESS','QUEUED'])
        self.assertIsNone(self.node(new,'WF4')['run_id'])
        self.states(new,['SUCCESS','SUCCESS'])
        self.assertIsNotNone(self.node(new,'WF4')['run_id'])
        self.assertEqual(self.rows_by_name()['WF2']['lastResult']['status'],'SUCCESS')
        self.assertEqual(self.graphs.read(group),original);self.assertEqual(self.graphs.read(other),blocked)
        self.assertEqual(self.store.read(self.node(group,'WF2')['run_id'])['jobs'],original_attempts)
        audit=self.decisions(new)
        self.assertEqual(sum(r['decision']=='JOB_RESULT_RETAINED' for r in audit),1)
        self.assertEqual(sum(r['decision']=='WORKFLOW_JOB_RECOVERY_REQUESTED' for r in audit),1)

    def test_join_still_waits_for_the_original_running_sibling(self):
        group,other=self.failed(sibling_running=True)
        new=self.recover(group)['cascadeId'];self.drain();self.states(new,['SUCCESS','SUCCESS'])
        self.assertIsNone(self.node(new,'WF4')['run_id'])
        self.assertIn('WF3',self.rows_by_name()['WF4']['run']['message'])
        self.outcome(other,'WF3');self.drain();self.assertIsNotNone(self.node(new,'WF4')['run_id'])

    def test_another_failed_parent_keeps_join_blocked(self):
        group,other=self.failed(sibling_running=True);self.outcome(other,'WF3','FAILED');self.drain()
        new=self.recover(group)['cascadeId'];self.drain();self.states(new,['SUCCESS','SUCCESS'])
        self.assertEqual(self.node(new,'WF4')['state'],'BLOCKED')

    def test_repeated_recovery_retains_successes_from_each_original_attempt(self):
        group,_=self.failed()
        first=self.recover(group)['cascadeId'];self.drain();self.states(first,['SUCCESS','FAILED'])
        second=self.recover(first)['cascadeId'];self.drain()
        run=self.store.read(self.node(second,'WF2')['run_id'])
        self.assertEqual([a['job_key'] for a in run['jobs']],[self.jobs[2]])
        history=next(r for r in self.monitor.history({})['runs'] if r['cascadeId']==second and r['workflowName']=='WF2')
        self.assertEqual([j['status'] for j in history['jobs']],['SUCCESS','SUCCESS','QUEUED'])
        self.assertEqual(history['jobs'][0]['retainedFrom']['planId'],group)
        self.assertEqual(history['jobs'][1]['retainedFrom']['planId'],first)
        self.states(second,['SUCCESS']);self.assertIsNotNone(self.node(second,'WF4')['run_id'])

    def test_repaired_failed_command_is_visible_and_frozen_at_acceptance(self):
        group,_=self.failed()
        self.config.job(self.jobs[1],dict(revision=self.config.read()['revision'],sqlCommand='SELECT 42'),'FIXER')
        plan=self.plan(group)
        self.assertEqual([j['key'] for j in plan['recovery']['changedCommands']],[self.jobs[1]])
        new=self.recover(group,plan)['cascadeId']
        self.config.job(self.jobs[1],dict(revision=self.config.read()['revision'],sqlCommand='SELECT 999'),'LATER EDITOR')
        self.drain();attempts=self.store.read(self.node(new,'WF2')['run_id'])['jobs']
        self.assertEqual(attempts[0]['snapshot']['sql'],'SELECT 42')

    def test_successful_command_changes_require_a_new_execution_plan(self):
        group,_=self.failed()
        self.config.job(self.jobs[0],dict(revision=self.config.read()['revision'],sqlCommand='SELECT 999'),'EDITOR')
        with self.assertRaisesRegex(Conflict,'Previously successful job'):self.plan(group)

    def test_changed_job_order_requires_a_new_execution_plan(self):
        group,_=self.failed()
        self.config.orders(dict(revision=self.config.read()['revision'],orders=[dict(workflowId=self.ids['WF2'],jobIds=list(reversed(self.jobs)))]),'EDITOR')
        with self.assertRaisesRegex(Conflict,'order'):self.plan(group)

    def test_stale_preview_cannot_accept_changed_configuration(self):
        group,_=self.failed();plan=self.plan(group)
        self.config.job(self.jobs[1],dict(revision=self.config.read()['revision'],sqlCommand='SELECT 42'),'EDITOR')
        with self.assertRaisesRegex(Conflict,'refresh the recovery preview'):self.recover(group,plan)
        self.assertEqual(len(self.graphs.status()['cascades']),2)

    def test_stale_preview_cannot_revive_a_superseded_blocked_descendant(self):
        group,_=self.failed();plan=self.plan(group)
        fresh=self.start('WF4');self.drain();self.outcome(fresh,'WF4');self.drain()
        with self.assertRaises(Conflict):self.recover(group,plan)
        updated=self.plan(group)
        self.assertEqual([n['name'] for n in updated['nodes']],['WF2'])

    def test_standalone_success_does_not_replace_failed_job_or_change_recovery_token(self):
        group,_=self.failed();plan=self.plan(group)
        independent=self.graphs.start(self.graph['id'],dict(requestId='job-only',workflowId=self.ids['WF2'],jobId=self.jobs[1],includeChildren=False),'DEBUGGER')['cascadeId']
        self.drain();self.outcome(independent,'WF2');self.drain()
        self.assertEqual(self.plan(group)['previewToken'],plan['previewToken'])
        new=self.recover(group,plan)['cascadeId'];self.drain()
        self.assertEqual([a['job_key'] for a in self.store.read(self.node(new,'WF2')['run_id'])['jobs']],self.jobs[1:])

    def test_cancelled_and_superseded_sources_cannot_be_recovered(self):
        group,_=self.failed(sibling=False);self.graphs.cancel(group)
        # A terminal failed group ignores cancellation, so exercise a still-live group.
        with self.store.transaction() as conn:conn.execute('UPDATE kumo_task_engine.cascades SET cancel_requested=true WHERE id=%s',(group,))
        with self.assertRaises(Conflict):self.plan(group)

    def test_job_only_failure_is_not_a_recoverable_workflow(self):
        group=self.graphs.start(self.graph['id'],dict(requestId='single',workflowId=self.ids['WF2'],jobId=self.jobs[1],includeChildren=False),'DEBUGGER')['cascadeId']
        self.drain();self.outcome(group,'WF2','FAILED');self.drain()
        with self.assertRaisesRegex(Conflict,'Job-only'):self.plan(group)

    def test_thirty_users_accept_one_recovery_and_retry_lost_acknowledgement(self):
        group,_=self.failed();plan=self.plan(group)
        with ThreadPoolExecutor(max_workers=30) as pool:receipts=list(pool.map(lambda _:self.recover(group,plan),range(30)))
        self.assertEqual(len({r['cascadeId'] for r in receipts}),1)
        self.assertEqual(sum(not r['reused'] for r in receipts),1)
        self.assertTrue(self.recover(group,plan)['reused'])

    def test_native_worker_never_creates_or_executes_a_task_for_retained_success(self):
        group,_=self.failed(sibling=False);new=self.recover(group)['cascadeId'];self.drain()
        run=self.node(new,'WF2')['run_id'];tasks=FakeTasks(self.store);worker=Worker(self.store,tasks)
        for _ in range(25):
            with self.store.connect() as conn:conn.execute('UPDATE kumo_task_engine.attempts SET next_check_at=clock_timestamp() WHERE run_id=%s AND next_check_at IS NOT NULL',(run,))
            worker.step()
            for task in tasks.native.values():
                if task['state']=='EXECUTING':task['state']='SUCCEEDED'
            self.drain()
            if self.store.read(run)['run']['state']=='SUCCESS' and not tasks.native:break
        self.assertEqual(self.store.read(run)['run']['state'],'SUCCESS')
        self.assertEqual(len(tasks.executions),2)
        self.assertEqual(len(tasks.drops),2)

    def test_cancellation_keeps_retained_evidence_and_does_not_start_descendants(self):
        group,_=self.failed();new=self.recover(group)['cascadeId'];self.drain()
        self.graphs.cancel(new);self.drain()
        self.assertEqual(self.graphs.read(new)['cascade']['state'],'CANCELLED')
        self.assertIsNone(self.node(new,'WF4')['run_id'])
        root=next(r for r in self.monitor.history({})['runs'] if r['cascadeId']==new and r['workflowName']=='WF2')
        self.assertEqual(root['jobs'][0]['status'],'SUCCESS')

    def test_retained_jobs_are_visible_in_plan_history_filters_and_original_log(self):
        group,_=self.failed();new=self.recover(group)['cascadeId'];self.drain()
        plan=DecisionMonitor(self.store).plan(new)['plan']
        root=next(n for n in plan['nodes'] if n['name']=='WF2')
        self.assertEqual(root['jobs'][0]['action'],'RETAIN')
        result=self.monitor.history(dict(workflowId=self.ids['WF2'],jobId=self.jobs[0],status='SUCCESS'))
        self.assertIn(new,[r['cascadeId'] for r in result['runs']])
        self.assertEqual(self.monitor.log(self.ids['WF2'],str(self.node(group,'WF2')['id']),self.jobs[0])['jobExecutions'][0]['STATUS'],'SUCCESS')

    def test_audit_failure_rolls_back_recovery(self):
        group,_=self.failed();plan=self.plan(group)
        with patch('task_engine.retries.record',side_effect=RuntimeError('audit unavailable')):
            with self.assertRaises(RuntimeError):self.recover(group,plan)
        self.assertEqual(len(self.graphs.status()['cascades']),2)

    def test_api_checks_preview_token_execution_switch_and_actor_and_logs_rejection(self):
        group,_=self.failed();node=str(self.node(group,'WF2')['id'])
        app=Flask(__name__);register(app,lambda:dict(userName='AUTHENTICATED OPERATOR'))
        client=app.test_client();url='/api/orchestration/task-engine/cascades/'+group+'/nodes/'+node
        with patch('task_engine.integration.store',return_value=self.store),patch.dict(os.environ,KUMO_ORCHESTRATION_RUNS_ENABLED='true'):
            plan=client.get(url+'/recovery-plan');self.assertEqual(plan.status_code,200)
            rejected=client.post(url+'/recover-jobs',json=dict(previewToken='0'*64));self.assertEqual(rejected.status_code,409)
            self.assertEqual(self.decisions()[-1]['decision'],'WORKFLOW_JOB_RECOVERY_REJECTED')
            response=client.post(url+'/recover-jobs',json=dict(previewToken=plan.json['previewToken']));self.assertEqual(response.status_code,202)
            self.assertEqual(self.graphs.read(response.json['cascadeId'])['cascade']['requested_by'],'AUTHENTICATED OPERATOR')
        with patch.dict(os.environ,KUMO_ORCHESTRATION_RUNS_ENABLED='false'):
            self.assertNotEqual(client.post(url+'/recover-jobs',json={}).status_code,202)

    def test_parallel_recovery_retains_successful_siblings_and_reruns_only_failure(self):
        self.config.workflow(self.ids['WF2'],dict(revision=self.config.read()['revision'],jobExecutionMode='PARALLEL'),'EDITOR')
        group=self.start('WF2');self.drain();self.states(group,['SUCCESS','FAILED','SUCCESS'])
        plan=self.plan(group);self.assertEqual(plan['recovery']['retainedCount'],2)
        new=self.recover(group,plan)['cascadeId'];self.drain()
        attempts=self.store.read(self.node(new,'WF2')['run_id'])['jobs']
        self.assertEqual([a['job_key'] for a in attempts],[self.jobs[1]])
        self.assertEqual(attempts[0]['depends_on'],[])

    @patch.dict(os.environ,KUMO_PG_BUSINESS_JOBS_ENABLED='true')
    def test_failed_dbt_job_recovers_through_the_existing_native_command_path(self):
        data=self.config.create_job(dict(revision=self.config.read()['revision'],jobName='WF2 DBT',jobType='DBT',
            dbtCommand='dbt build',enabled=True,workflowId=self.ids['WF2']),'EDITOR')
        group=self.start('WF2');self.drain();self.states(group,['SUCCESS','SUCCESS','SUCCESS','FAILED'])
        new=self.recover(group)['cascadeId'];self.drain()
        attempts=self.store.read(self.node(new,'WF2')['run_id'])['jobs']
        self.assertEqual([a['job_key'] for a in attempts],[data['jobId']])
        self.assertEqual(attempts[0]['snapshot']['command']['workflowType'],'DBT')

    def test_due_schedule_configuration_and_occurrences_are_untouched(self):
        group,_=self.failed();self.due('WF2')
        with self.store.connect() as conn:before=conn.execute('SELECT * FROM kumo_task_engine.schedules').fetchall()
        self.recover(group)
        with self.store.connect() as conn:
            self.assertEqual(conn.execute('SELECT * FROM kumo_task_engine.schedules').fetchall(),before)
            self.assertEqual(conn.execute('SELECT * FROM kumo_task_engine.schedule_occurrences').fetchall(),[])

    def test_newer_workflow_generation_rejects_recovery_of_old_failure(self):
        group,_=self.failed(sibling=False)
        newer=self.start('WF2');self.drain();self.states(newer,['SUCCESS','SUCCESS','SUCCESS'])
        with self.assertRaisesRegex(Conflict,'newer execution'):self.plan(group)

    def test_a_disabled_blocked_descendant_is_not_reactivated(self):
        group,_=self.failed()
        self.config.workflow(self.ids['WF4'],dict(revision=self.config.read()['revision'],enabled=False),'EDITOR')
        with self.assertRaisesRegex(Conflict,'disabled'):self.plan(group)

    def test_missing_success_evidence_cannot_be_silently_executed_again(self):
        group,_=self.failed();attempt=self.store.read(self.node(group,'WF2')['run_id'])['jobs'][0]
        with self.store.transaction() as conn:conn.execute('DELETE FROM kumo_task_engine.attempts WHERE id=%s',(attempt['id'],))
        with self.assertRaisesRegex(Conflict,'evidence is incomplete'):self.plan(group)

    def test_job_only_in_progress_prevents_acceptance_even_with_a_valid_preview(self):
        group,_=self.failed();plan=self.plan(group)
        self.graphs.start(self.graph['id'],dict(requestId='active-job-only',workflowId=self.ids['WF2'],jobId=self.jobs[1],includeChildren=False),'DEBUGGER')
        with self.assertRaises(Conflict):self.recover(group,plan)
