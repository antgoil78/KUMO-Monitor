"""Deletion guards and durable history on an isolated PostgreSQL catalog."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import os
import unittest
from unittest.mock import patch

from flask import Flask
import test_postgres_monitor as fixtures
from task_engine.catalog import master
from task_engine.dependencies import DependencyWorker
from task_engine.integration import register
from task_engine.schedules import Schedules
from task_engine.store import Conflict


@unittest.skipUnless(os.getenv('KUMO_TASK_ENGINE_TEST_DSN'), 'Requires isolated PostgreSQL test database')
class CatalogDeletionTests(unittest.TestCase):
    setUp = fixtures.PostgresMonitorTests.setUp
    start = fixtures.PostgresMonitorTests.start
    schedule = fixtures.PostgresMonitorTests.schedule
    complete = fixtures.PostgresMonitorTests.complete
    finish = fixtures.PostgresMonitorTests.finish

    def remove_jobs(self, identity):
        data = self.config.read()
        return self.config.orders(dict(revision=data['revision'], orders=[dict(workflowId=identity, jobIds=[])]), 'UNASSIGNER')

    def delete(self, kind, identity):
        return self.config.delete(kind, identity, dict(revision=self.config.read()['revision']), 'DELETER')

    def test_workflow_requires_no_jobs_and_no_parent_or_child_even_when_disabled(self):
        before = self.config.read()
        with self.assertRaisesRegex(Conflict, 'job assignments'):
            self.delete('workflows', self.ids['Independent'])
        self.assertEqual(self.config.read(), before)
        for name in ('WF1', 'WF4'):
            self.remove_jobs(self.ids[name])
            before = self.config.read()
            with self.assertRaisesRegex(Conflict, 'parent and child'):
                self.delete('workflows', self.ids[name])
            self.assertEqual(self.config.read(), before)
        self.config.workflow(self.ids['WF1'], dict(revision=before['revision'], enabled=False), 'DISABLER')
        with self.assertRaisesRegex(Conflict, 'parent and child'):
            self.delete('workflows', self.ids['WF1'])

    def test_unassignment_rechains_remaining_rules_and_preserves_shared_job_definitions(self):
        identity = self.ids['WF1']; raw = deepcopy(self.raw)
        jobs = [r['JOB_ID'] for r in raw['raw_records'] if r['WORKFLOW_ID'] == identity and r.get('JOB_ID')]
        other = next(j['JOB_ID'] for j in raw['jobs'] if j['JOB_NAME'] == 'Unassigned SQL')
        self.config.orders(dict(revision=1, orders=[dict(workflowId=identity, jobIds=[jobs[0], other])]), 'ASSIGNER')
        def set_rule(raw):
            row = next(r for r in raw['raw_records'] if r.get('JOB_ID') == other)
            row.update(WARNING=True, ERROR=False, PARENT_MUST_BE_NEWER=True)
        data = self.config.change(dict(revision=2), 'RULES', set_rule)
        data = self.config.orders(dict(revision=data['revision'], orders=[dict(workflowId=identity, jobIds=[other])]), 'UNASSIGNER')
        row = next(r for r in master(self.store)['definition']['catalog']['raw_records'] if r.get('JOB_ID') == other)
        self.assertEqual((row['PARENT_ID'], row['WARNING'], row['ERROR'], row['PARENT_MUST_BE_NEWER']), (identity, True, False, True))
        self.assertEqual(len(data['jobs']), len(raw['jobs']))
        self.remove_jobs(identity)
        self.assertTrue(any(j['JOB_ID'] == other for j in self.config.read()['jobs']))

    def test_job_requires_all_assignments_removed_and_accepted_runs_keep_their_snapshot(self):
        identity = self.ids['Independent']
        job = next(r['JOB_ID'] for r in self.raw['raw_records'] if r['WORKFLOW_ID'] == identity and r.get('JOB_ID'))
        with self.assertRaisesRegex(Conflict, 'every workflow'):
            self.delete('jobs', job)
        cascade = self.start('Independent', include_children=False)
        snapshot = deepcopy(self.graphs.read(cascade)['cascade']['snapshot'])
        self.remove_jobs(identity)
        for kind, object_id in [('jobs', job), ('workflows', identity)]:
            with self.assertRaisesRegex(Conflict, 'outstanding executions'):
                self.delete(kind, object_id)
        self.graphs.cancel(cascade); DependencyWorker(self.store).step()
        data = self.delete('jobs', job)
        self.assertNotIn(job, [j['JOB_ID'] for j in data['jobs']])
        self.delete('workflows', identity)
        detail = self.graphs.read(cascade)
        self.assertEqual(detail['cascade']['snapshot'], snapshot)
        self.assertTrue(detail['nodes'])
        history = self.monitor.history(dict(workflowId=identity))['runs']
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0]['workflowName'], 'Independent')
        log = self.monitor.log(identity, detail['nodes'][0]['id'], job)
        self.assertEqual(log['jobExecutions'][0]['JOB_ID'], job)
        self.assertTrue(self.config.read()['revisions'])

    def test_enabled_schedule_blocks_deletion_and_paused_schedule_cannot_be_resumed(self):
        identity = self.ids['Independent']; schedule = self.schedule('Independent')
        self.remove_jobs(identity)
        with self.assertRaisesRegex(Conflict, 'Pause'):
            self.delete('workflows', identity)
        service = Schedules(self.store)
        paused = service.update(schedule['id'], dict(expectedRevision=schedule['revision'], enabled=False), 'PAUSER')['schedule']
        data = self.delete('workflows', identity)
        self.assertNotIn(identity, [w['WORKFLOW_ID'] for w in data['workflows']])
        with self.assertRaises((ValueError, LookupError, Conflict)):
            service.update(schedule['id'], dict(expectedRevision=paused['revision'], enabled=True), 'RESUMER')
        self.assertFalse(service.status()['schedules'][0]['enabled'])

    def test_all_definitions_can_be_deleted_without_dropping_history_or_the_catalog(self):
        # Remove links through the normal dependency editor before deleting.
        rows, seen = [], set()
        for row in self.config.read()['rows']:
            if not row['jobId']:
                if row['workflowId'] in seen: continue
                seen.add(row['workflowId'])
                row = dict(row, parentId=None, trigger=None, condition=None, success=None, warning=None, error=None, parentMustBeNewer=False)
            rows.append(row)
        self.config.dependencies(dict(revision=1, rows=rows), 'UNLINKER')
        for workflow in list(self.config.read()['workflows']):
            self.remove_jobs(workflow['WORKFLOW_ID'])
            self.delete('workflows', workflow['WORKFLOW_ID'])
        for job in list(self.config.read()['jobs']):
            self.delete('jobs', job['JOB_ID'])
        data = self.config.read()
        self.assertEqual((data['workflows'], data['jobs'], data['rows']), ([], [], []))
        self.assertEqual(master(self.store)['definition']['nodes'], [])
        self.assertGreater(len(data['revisions']), 1)

    def test_dangling_parent_references_in_invalid_assignment_chains_still_block_deletion(self):
        identity = next(j['JOB_ID'] for j in self.raw['jobs'] if j['JOB_NAME'] == 'Unassigned SQL')
        def invalid_parent(raw):
            row = next(r for r in raw['raw_records'] if r['WORKFLOW_ID'] == self.ids['WF2'] and r.get('JOB_ID'))
            row['PARENT_ID'] = identity
        self.config.change(dict(revision=1), 'BROKEN IMPORT', invalid_parent)
        with self.assertRaisesRegex(Conflict, 'every workflow'):
            self.delete('jobs', identity)

    def test_revision_concurrency_audit_rollback_and_api_actor(self):
        job = next(j['JOB_ID'] for j in self.raw['jobs'] if j['JOB_NAME'] == 'Unassigned SQL')
        body = dict(revision=1)
        def delete(actor):
            try: return self.config.delete('jobs', job, body, actor)['revision']
            except Conflict: return 'CONFLICT'
        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertCountEqual(list(pool.map(delete, ['A', 'B'])), [2, 'CONFLICT'])
        self.remove_jobs(self.ids['Independent']); before = self.config.read()
        with patch('task_engine.catalog.record_revision', side_effect=RuntimeError('Disk failure')), self.assertRaises(RuntimeError):
            self.delete('workflows', self.ids['Independent'])
        self.assertEqual(self.config.read(), before)
        app = Flask(__name__); register(app, lambda: dict(userName='TRUSTED'))
        path = '/api/orchestration/task-engine/configuration/workflows/' + self.ids['Independent']
        with patch('task_engine.integration.store', return_value=self.store):
            client = app.test_client()
            self.assertEqual(client.delete(path, json=body).status_code, 409)
            self.assertEqual(client.delete(path, json=dict(revision=before['revision'], actor='SPOOF')).status_code, 400)
            result = client.delete(path, json=dict(revision=before['revision']))
            self.assertEqual(result.status_code, 200, result.json)
            self.assertEqual(result.json['revisions'][0]['changed_by'], 'TRUSTED')
