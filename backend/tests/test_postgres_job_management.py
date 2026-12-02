"""Job creation and assignment changes on isolated PostgreSQL, without Snowflake."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import os
import unittest
import uuid
from unittest.mock import patch

from flask import Flask
import test_postgres_monitor as fixtures
from task_engine.catalog import master
from task_engine.dependencies import DependencyWorker
from task_engine.integration import register
from task_engine.snowflake_tasks import SnowflakeTasks
from task_engine.store import Conflict, normalize


@unittest.skipUnless(os.getenv('KUMO_TASK_ENGINE_TEST_DSN'), 'Requires isolated PostgreSQL test database')
class JobManagementTests(unittest.TestCase):
    def setUp(self):
        business = patch.dict(os.environ, KUMO_PG_BUSINESS_JOBS_ENABLED='true')
        business.start(); self.addCleanup(business.stop)
        fixtures.PostgresMonitorTests.setUp(self)
    start = fixtures.PostgresMonitorTests.start

    def create(self, **values):
        return self.config.create_job(dict(revision=1, jobName='New SQL', jobType='SQL',
            sqlCommand='SELECT 42', enabled=True, **values), 'EDITOR')

    def assigned(self, data, workflow):
        return [r['JOB_ID'] for r in data['assignments'] if r['WORKFLOW_ID'] == workflow]

    def test_create_unassigned_sql_is_durable_and_audited_without_admitting_work(self):
        with patch('snowflake_client.query_service', side_effect=AssertionError('No Snowflake reads')):
            data = self.create()
            restarted = type(self.config)(self.store).read()
        job = next(j for j in restarted['jobs'] if j['JOB_ID'] == data['jobId'])
        self.assertEqual((job['JOB_NAME'], job['SQL_COMMAND'], job['CREATED_BY']), ('New SQL', 'SELECT 42', 'EDITOR'))
        self.assertIsNone(job['TIMEOUT_SECONDS'])
        self.assertFalse(any(a['JOB_ID'] == data['jobId'] for a in restarted['assignments']))
        self.assertEqual([(r['revision'], r['changed_by']) for r in restarted['revisions']], [(2, 'EDITOR'), (1, 'IMPORTER')])
        self.assertEqual(self.store.status()['runs'], [])

    def test_create_and_append_is_atomic_and_accepted_plan_keeps_its_jobs(self):
        cascade = self.start(include_children=False)
        before = deepcopy(self.graphs.read(cascade)['cascade']['snapshot'])
        workflow = self.ids['WF1']; previous = self.assigned(self.config.read(), workflow)
        data = self.create(workflowId=workflow)
        self.assertEqual(self.assigned(data, workflow), [*previous, data['jobId']])
        self.assertEqual(self.graphs.read(cascade)['cascade']['snapshot'], before)
        DependencyWorker(self.store).step()
        node = self.graphs.read(cascade)['nodes'][0]
        self.assertEqual(len(self.store.read(node['run_id'])['jobs']), len(previous))
        current = master(self.store)
        key = current['definition']['workflowKeys'][workflow]
        plan = next(n['plan'] for n in current['definition']['nodes'] if n['key'] == key)
        self.assertEqual([j['key'] for j in plan['jobs']], [*previous, data['jobId']])
        self.assertEqual(plan['jobs'][-1]['dependsOn'], previous[-1:])

    def test_dbt_creation_preserves_portable_project_target_and_type(self):
        data = self.config.create_job(dict(revision=1, jobName='New DBT', jobType='DBT', workflowId=self.ids['WF1'],
            dbtCommand='dbt build --select models/data/SDL/EXAMPLE', dbtProjectFqn='[DATABASE].[DBT_SCHEMA].[DBT_PROJECT]',
            dbtTarget='[DBT_TARGET]', jobLayer='SDL', enabled=True), 'DBT_EDITOR')
        job = next(j for j in data['jobs'] if j['JOB_ID'] == data['jobId'])
        self.assertEqual((job['JOB_TYPE'], job['DBT_TARGET']), ('DBT', '[DBT_TARGET]'))
        key = self.graph['definition']['workflowKeys'][self.ids['WF1']]
        node = next(n for n in master(self.store)['definition']['nodes'] if n['key'] == key)
        self.assertEqual(node['plan']['jobs'][-1]['command']['workflowType'], 'DBT')
        self.assertEqual(data['executionIssues'][self.ids['WF1']], [])

    def test_existing_job_can_be_shared_and_reordered_without_changing_parent_rules(self):
        original = self.config.read(); workflow = self.ids['WF2']
        previous = self.assigned(original, workflow)
        shared = self.assigned(original, self.ids['WF1'])[0]
        headers = [r for r in self.raw['raw_records'] if not r.get('JOB_ID')]
        data = self.config.orders(dict(revision=1, orders=[dict(workflowId=workflow, jobIds=[shared, *previous])]), 'ASSIGNER')
        self.assertEqual(self.assigned(data, workflow), [shared, *previous])
        self.assertEqual(self.assigned(data, self.ids['WF1']), self.assigned(original, self.ids['WF1']))
        self.assertEqual([r for r in master(self.store)['definition']['catalog']['raw_records'] if not r.get('JOB_ID')], headers)
        self.assertEqual(len(data['jobs']), len(original['jobs']))

    def test_invalid_creation_and_stale_revision_leave_no_orphan_job(self):
        before = self.config.read()
        for values in [dict(jobName='WF1 SQL'), dict(jobName=''), dict(jobType='COMMAND', commandLine='echo hi'),
                       dict(enabled='false'), dict(jobLayer='UNKNOWN'), dict(sqlCommand=''), dict(timeoutSeconds=10),
                       dict(workflowId='missing'), dict(workflowId=[]), dict(jobType='DBT', dbtCommand=''),
                       dict(sqlCommand='SELECT * FROM KUMO_DEV.MONITOR_META.JOB')]:
            body = dict(revision=1, jobName='Invalid candidate', jobType='SQL', sqlCommand='SELECT 1')
            body.update(values)
            with self.subTest(values=values), self.assertRaises((ValueError, LookupError)):
                self.config.create_job(body, 'INVALID')
            self.assertEqual(self.config.read(), before)
        with self.assertRaises(Conflict):
            self.config.create_job(dict(revision=0, jobName='Stale', sqlCommand='SELECT 1'), 'STALE')
        self.assertEqual(self.config.read(), before)

    def test_invalid_assignments_and_over_capacity_create_roll_back(self):
        before = self.config.read(); workflow = self.ids['WF1']; previous = self.assigned(before, workflow)
        for ids in [previous * 2, ['missing'], [], [previous[0], {}]]:
            with self.subTest(ids=ids), self.assertRaises(ValueError):
                self.config.orders(dict(revision=1, orders=[dict(workflowId=workflow, jobIds=ids)]), 'INVALID')
        def fill(raw):
            for index in range(15):
                identity = str(uuid.uuid4())
                raw['jobs'].append(dict(JOB_ID=identity, JOB_NAME=f'Extra {index}', JOB_TYPE='SQL', IS_ENABLED=True, SQL_COMMAND='SELECT 1'))
                previous.append(identity)
            self.config.assign_jobs(raw, workflow, previous)
        data = self.config.change(dict(revision=1), 'FILL', fill)
        with self.assertRaisesRegex(ValueError, '16'):
            self.config.create_job(dict(revision=2, jobName='Seventeenth', sqlCommand='SELECT 1', workflowId=workflow), 'INVALID')
        self.assertEqual(self.config.read(), data)

    def test_concurrent_creators_have_one_winner_and_history_failure_rolls_back(self):
        def create(name):
            try: return self.config.create_job(dict(revision=1, jobName=name, sqlCommand='SELECT 1'), name)['revision']
            except Conflict: return 'CONFLICT'
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(create, ['A', 'B']))
        self.assertCountEqual(results, [2, 'CONFLICT'])
        before = self.config.read()
        with patch('task_engine.catalog.record_revision', side_effect=RuntimeError('Disk failure')), self.assertRaises(RuntimeError):
            self.config.create_job(dict(revision=2, jobName='Rollback', sqlCommand='SELECT 1', workflowId=self.ids['WF1']), 'INVALID')
        self.assertEqual(self.config.read(), before)

    def test_post_route_uses_trusted_actor_and_revision_errors_are_conflicts(self):
        app = Flask(__name__); register(app, lambda: dict(userName='TRUSTED_USER'))
        client = app.test_client(); path = '/api/orchestration/task-engine/configuration/jobs'
        body = dict(revision=1, jobName='API job', sqlCommand='SELECT 1', workflowId=self.ids['WF1'])
        with patch('task_engine.integration.store', return_value=self.store):
            response = client.post(path, json=body)
            self.assertEqual(response.status_code, 201, response.json)
            job = next(j for j in response.json['jobs'] if j['JOB_ID'] == response.json['jobId'])
            self.assertEqual(job['CREATED_BY'], 'TRUSTED_USER')
            self.assertEqual(client.post(path, json=body).status_code, 409)
            self.assertEqual(client.post(path, json=[]).status_code, 400)
            self.assertEqual(client.post(path, json=dict(body, revision=2, actor='SPOOF')).status_code, 400)

    def test_new_business_tasks_use_snowflake_timeout_and_existing_snapshots_are_retained(self):
        graph = master(self.store); first = graph['definition']['nodes'][0]['plan']['jobs'][0]
        self.assertEqual(first['timeoutSeconds'], 0)
        settings = self.store.settings; tasks = SnowflakeTasks(settings); attempt = str(uuid.uuid4())
        job = dict(id=attempt, task_fqn=settings.namespace+'.TMP_PG_ORCH_'+uuid.UUID(attempt).hex.upper(),
                   run_id=str(uuid.uuid4()), snapshot=first)
        with patch.object(tasks, 'query') as query, patch.object(tasks, 'inspect', return_value=dict(id='native-id')):
            tasks.ensure(job)
            self.assertIn('USER_TASK_TIMEOUT_MS=0 ', query.call_args.args[0])
            job['snapshot'] = dict(first, timeoutSeconds=45)
            tasks.ensure(job)
            self.assertIn('USER_TASK_TIMEOUT_MS=45000 ', query.call_args.args[0])
        with self.assertRaises(ValueError):
            normalize(dict(requestId='bounded-prototype', jobs=[dict(sql='SELECT 1', timeoutSeconds=0)]))


@unittest.skipUnless(os.getenv('KUMO_TASK_ENGINE_TEST_DSN'), 'Requires isolated PostgreSQL test database')
class WorkflowCreationTests(unittest.TestCase):
    setUp = JobManagementTests.setUp
    start = fixtures.PostgresMonitorTests.start

    def test_empty_workflow_is_durable_and_can_receive_its_first_job(self):
        with patch('snowflake_client.query_service', side_effect=AssertionError('No Snowflake reads')):
            data = self.config.create_workflow(dict(revision=1, workflowName=' New workflow ', workflowGroup='NEW'), 'CREATOR')
            restarted = type(self.config)(self.store).read()
        identity = data['workflowId']; uuid.UUID(identity)
        row = next(w for w in restarted['workflows'] if w['WORKFLOW_ID'] == identity)
        self.assertEqual((row['WORKFLOW_NAME'], row['WORKFLOW_GROUP'], row['CREATED_BY']), ('New workflow', 'NEW', 'CREATOR'))
        self.assertTrue(row['ALLOW_MANUAL_TRIGGER']); self.assertFalse(row['IS_SCHEDULE_ENABLED'])
        self.assertEqual(restarted['executionIssues'][identity], ['No jobs assigned'])
        headers = [r for r in restarted['rows'] if r['workflowId'] == identity]
        self.assertEqual(len(headers), 1); self.assertIsNone(headers[0]['parentId'])
        self.assertEqual(self.store.status()['runs'], [])
        with self.store.connect() as conn:
            self.assertEqual(conn.execute('SELECT count(*) AS n FROM kumo_task_engine.schedules').fetchone()['n'], 0)
        job = self.raw['jobs'][0]['JOB_ID']
        added = self.config.orders(dict(revision=2, orders=[dict(workflowId=identity, jobIds=[job])]), 'ASSIGNER')
        self.assertEqual(added['executionIssues'][identity], [])
        assignment = next(a for a in added['assignments'] if a['WORKFLOW_ID'] == identity)
        self.assertEqual((assignment['JOB_ID'], assignment['PARENT_WORKFLOW_ID']), (job, identity))
        self.assertEqual([(r['revision'], r['changed_by']) for r in added['revisions']], [(3, 'ASSIGNER'), (2, 'CREATOR'), (1, 'IMPORTER')])

    def test_creation_with_entry_job_is_executable_and_reuses_the_job_definition(self):
        job = self.raw['jobs'][0]['JOB_ID']; before = self.config.read()
        data = self.config.create_workflow(dict(revision=1, workflowName='New parallel', entryJobId=job,
            jobExecutionMode='PARALLEL', description='A new workflow'), 'CREATOR')
        self.assertEqual(data['jobs'], before['jobs'])
        self.assertEqual(data['executionIssues'][data['workflowId']], [])
        cascade = self.graphs.start(self.graph['id'], dict(requestId='new-workflow', workflowId=data['workflowId'], includeChildren=False), 'RUNNER')['cascadeId']
        DependencyWorker(self.store).step()
        node = self.graphs.read(cascade)['nodes'][0]
        run = self.store.read(node['run_id'])
        self.assertEqual(run['run']['definition']['mode'], 'PARALLEL')
        self.assertEqual([j['job_key'] for j in run['jobs']], [job])
        self.assertEqual(run['jobs'][0]['state'], 'QUEUED')

    def test_invalid_or_duplicate_workflows_roll_back_without_orphan_headers(self):
        before = self.config.read()
        for values in [dict(workflowName=' wf1 '), dict(workflowName=''), dict(workflowName='x'*101),
                       dict(workflowGroup='x'*101), dict(description='x'*2001), dict(enabled='true'),
                       dict(allowManualTrigger='true'), dict(jobExecutionMode='MIXED'), dict(entryJobId='missing'),
                       dict(entryJobId=[]), dict(schedule='* * * * *'), dict(scheduleEnabled=True),
                       dict(allowExternalTrigger=True), dict(scheduleTimezone=[]), dict(actor='SPOOF')]:
            body = dict(revision=1, workflowName='Invalid candidate', **{k:v for k,v in values.items() if k != 'workflowName'})
            if 'workflowName' in values: body['workflowName'] = values['workflowName']
            with self.subTest(values=values), self.assertRaises((ValueError, LookupError)):
                self.config.create_workflow(body, 'INVALID')
            self.assertEqual(self.config.read(), before)

    def test_concurrent_creators_have_one_winner_and_history_failure_rolls_back(self):
        def create(name):
            try: return self.config.create_workflow(dict(revision=1, workflowName=name), name)['revision']
            except Conflict: return 'CONFLICT'
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(create, ['A', 'B']))
        self.assertCountEqual(results, [2, 'CONFLICT'])
        before = self.config.read()
        with patch('task_engine.catalog.record_revision', side_effect=RuntimeError('Disk failure')), self.assertRaises(RuntimeError):
            self.config.create_workflow(dict(revision=2, workflowName='Rollback', entryJobId=self.raw['jobs'][0]['JOB_ID']), 'INVALID')
        self.assertEqual(self.config.read(), before)

    def test_creation_keeps_accepted_execution_snapshots_and_other_rules(self):
        cascade = self.start(include_children=False)
        before = deepcopy(self.graphs.read(cascade)['cascade']['snapshot'])
        rules = deepcopy(self.raw['raw_records'])
        self.config.create_workflow(dict(revision=1, workflowName='Independent new'), 'CREATOR')
        self.assertEqual(self.graphs.read(cascade)['cascade']['snapshot'], before)
        self.assertEqual(master(self.store)['definition']['catalog']['raw_records'][:-1], rules)

    def test_post_route_creates_with_trusted_actor_and_rejects_stale_requests(self):
        app = Flask(__name__); register(app, lambda: dict(userName='TRUSTED_CREATOR'))
        client = app.test_client(); path = '/api/orchestration/task-engine/configuration/workflows'
        body = dict(revision=1, workflowName='API workflow', entryJobId=self.raw['jobs'][0]['JOB_ID'])
        with patch('task_engine.integration.store', return_value=self.store):
            response = client.post(path, json=body)
            self.assertEqual(response.status_code, 201, response.json)
            row = next(w for w in response.json['workflows'] if w['WORKFLOW_ID'] == response.json['workflowId'])
            self.assertEqual(row['CREATED_BY'], 'TRUSTED_CREATOR')
            self.assertEqual(client.post(path, json=body).status_code, 409)
            self.assertEqual(client.post(path, json=[]).status_code, 400)
            self.assertEqual(client.post(path, json=dict(body, revision=2, actor='SPOOF')).status_code, 400)


if __name__ == '__main__':
    unittest.main()
