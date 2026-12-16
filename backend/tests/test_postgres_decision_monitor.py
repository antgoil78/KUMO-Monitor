"""Saved plan/decision inspection is isolated, read-only, and PostgreSQL-only."""
import json
import os
import unittest
import uuid
from unittest.mock import patch

from flask import Flask
import test_postgres_monitor as fixtures
from task_engine.decision_monitor import DecisionMonitor
from task_engine.dependencies import DependencyWorker
from task_engine.integration import blueprint
from task_engine.decisions import record


@unittest.skipUnless(os.getenv('KUMO_TASK_ENGINE_TEST_DSN'), 'Requires isolated PostgreSQL test database')
class DecisionMonitorTests(unittest.TestCase):
    setUp = fixtures.PostgresMonitorTests.setUp
    start = fixtures.PostgresMonitorTests.start
    complete = fixtures.PostgresMonitorTests.complete
    finish = fixtures.PostgresMonitorTests.finish

    def service(self):
        return DecisionMonitor(self.store)

    def test_plan_numbers_are_stable_across_workflows_completion_and_history_search(self):
        previous=self.finish()
        number=self.service().plan(previous)['plan']['planNumber']
        current=self.start()
        current_number=self.service().plan(current)['plan']['planNumber']
        self.assertGreater(current_number,number)
        from task_engine.monitor import Monitor
        active=Monitor(self.store).payload()
        requests=[request for workflow in active['rows'] for request in workflow['requests'] if request['cascadeId']==current]
        self.assertEqual(len(requests),4)
        self.assertEqual({request['planNumber'] for request in requests},{current_number})
        self.config.workflow(self.ids['WF1'],dict(revision=1,description='After acceptance'),'EDITOR')
        self.store.initialize()
        self.assertEqual(self.service().plan(previous)['plan']['planNumber'],number)
        for search in [str(number),'Plan '+str(number),'#'+str(number)]:
            self.assertEqual([p['id'] for p in self.service().plans(dict(search=search))['plans']],[previous])
        history=Monitor(self.store).history(dict(workflowId=self.ids['WF1']))['runs']
        self.assertEqual({r['cascadeId']:r['planNumber'] for r in history},{previous:number,current:current_number})

    def test_number_migration_backfills_saved_plans_in_order_without_changing_decisions(self):
        previous=self.finish();current=self.start()
        before=self.service().decisions(previous,{})['decisions']
        with self.store.connect() as conn:
            conn.execute('ALTER TABLE kumo_task_engine.cascades DROP COLUMN plan_number')
            conn.execute('DELETE FROM kumo_task_engine.schema_version WHERE version=13')
        self.store.initialize();self.store.initialize()
        self.assertEqual(self.service().plan(previous)['plan']['planNumber'],1)
        self.assertEqual(self.service().plan(current)['plan']['planNumber'],2)
        self.assertEqual(self.service().decisions(previous,{})['decisions'],before)
        other=self.start('Independent')
        self.assertEqual(self.service().plan(other)['plan']['planNumber'],3)

    def test_saved_plan_survives_master_edits_and_never_exposes_commands(self):
        group = self.start()
        self.config.workflow(self.ids['WF1'], dict(revision=1, workflowName='Renamed later'), 'EDITOR')
        with self.store.connect() as conn:
            before = conn.execute('SELECT count(*) AS n FROM kumo_task_engine.dependency_decisions').fetchone()['n']
        with patch('snowflake_client.query_service', side_effect=AssertionError('No Snowflake reads')):
            plan = self.service().plan(group)['plan']
            decisions = self.service().decisions(group, {})['decisions']
        self.assertEqual(plan['name'], 'WF1')
        self.assertEqual(plan['configurationRevision'], 1)
        self.assertEqual(len(plan['nodes']), 4)
        self.assertTrue(plan['manualEntryParentsBypassed'])
        self.assertTrue(all(n['status'] == 'WAITING' for n in plan['nodes']))
        join = next(n for n in plan['nodes'] if n['name'] == 'WF4')
        self.assertEqual({p['name'] for p in join['parents']}, {'WF2', 'WF3'})
        self.assertTrue(all(p['inPlan'] for p in join['parents']))
        self.assertNotIn('SYSTEM$WAIT', json.dumps(plan, default=str))
        self.assertNotIn('sql', json.dumps(plan, default=str))
        self.assertEqual([d['decision'] for d in decisions], ['REQUEST_ACCEPTED'])
        with self.store.connect() as conn:
            self.assertEqual(conn.execute('SELECT count(*) AS n FROM kumo_task_engine.dependency_decisions').fetchone()['n'], before)
        self.assertFalse(self.store.status()['runs'])

    def test_current_and_completed_occurrences_never_share_status(self):
        previous = self.finish()
        current = self.start()
        old = self.service().plan(previous)['plan']
        new = self.service().plan(current)['plan']
        self.assertFalse(old['active']); self.assertTrue(new['active'])
        self.assertTrue(all(n['status'] == 'SUCCESS' for n in old['nodes']))
        self.assertTrue(all(n['status'] == 'WAITING' and n['start'] is None for n in new['nodes']))
        self.assertTrue(all(j['status'] == 'PENDING' for n in new['nodes'] for j in n['jobs']))
        self.assertEqual([p['id'] for p in self.service().plans(dict(status='ACTIVE'))['plans']], [current])

    def test_plan_search_pagination_and_external_parent_use_saved_names(self):
        previous = self.finish(); current = self.start('WF2')
        first = self.service().plans(dict(limit=1))
        self.assertEqual(first['plans'][0]['id'], current)
        second = self.service().plans(dict(limit=1, before=first['nextCursor']))
        self.assertEqual(second['plans'][0]['id'], previous)
        self.assertIsNone(second['nextCursor'])
        self.assertEqual([p['id'] for p in self.service().plans(dict(search=current[:9]))['plans']], [current])
        self.assertEqual(len(self.service().plans(dict(search='WF4'))['plans']), 2)
        plan = self.service().plan(current)['plan']
        join = next(n for n in plan['nodes'] if n['name'] == 'WF4')
        self.assertEqual({p['name']:p['inPlan'] for p in join['parents']}, {'WF2':True,'WF3':False})

    def test_workflow_filter_uses_saved_membership_including_downstream_and_excluding_external_parents(self):
        previous = self.finish(); current = self.start('WF2')
        service = self.service()
        for name, expected in [('WF1', [previous]), ('WF2', [current, previous]), ('WF4', [current, previous]), ('Independent', [])]:
            with self.subTest(workflow=name):
                self.assertEqual([p['id'] for p in service.plans(dict(workflowId=self.ids[name]))['plans']], expected)
        self.assertEqual(service.plans(dict(workflowId=self.ids['WF1'], status='ACTIVE'))['plans'], [])
        self.assertEqual([p['id'] for p in service.plans(dict(workflowId=self.ids['WF4'], status='ACTIVE'))['plans']], [current])
        first = service.plans(dict(workflowId=self.ids['WF4'], limit=1))
        self.assertEqual(first['plans'][0]['id'], current)
        older = service.plans(dict(workflowId=self.ids['WF4'], limit=1, before=first['nextCursor']))
        self.assertEqual([p['id'] for p in older['plans']], [previous])
        self.assertIsNone(older['nextCursor'])
        self.config.workflow(self.ids['WF4'], dict(revision=1, workflowName='Renamed workflow'), 'EDITOR')
        self.assertEqual([p['id'] for p in service.plans(dict(workflowId=self.ids['WF4']))['plans']], [current, previous])
        self.assertEqual(service.plans(dict(workflowId=str(uuid.uuid4())))['plans'], [])

    def test_decisions_retain_the_exact_freshness_comparison_and_bound_plan(self):
        previous = self.finish()
        child = next(n for n in self.graphs.read(previous)['nodes'] if n['node_key'] == self.graph['definition']['workflowKeys'][self.ids['WF4']])
        # The fixture backdates every start by a second. Set the old child
        # start after its parents, within its own completed interval.
        with self.store.connect() as conn:
            conn.execute("UPDATE kumo_task_engine.runs SET started_at=ended_at-interval '1 microsecond' WHERE id=%s", (child['run_id'],))
        current = self.start('WF3'); worker = DependencyWorker(self.store)
        worker.step(); self.complete(current, 'WF3'); worker.step()
        key = self.graph['definition']['workflowKeys'][self.ids['WF4']]
        decisions = self.service().decisions(current, dict(workflowKey=key))['decisions']
        blocked = next(d for d in decisions if d['decision'] == 'NODE_BLOCKED')
        stale = next(c for c in blocked['facts']['parentChecks'] if c['decision'] == 'STALE_PARENT')
        self.assertTrue(stale['rule']['parentMustBeNewer'])
        self.assertLessEqual(stale['endedAt'], stale['childLastStartedAt'])
        self.assertTrue(all(d['workflowKey'] in (None,key) for d in decisions))
        old_ids = {d['id'] for d in self.service().decisions(previous, {})['decisions']}
        self.assertFalse(old_ids & {d['id'] for d in decisions})
        self.assertTrue(all(d['workflowName'] in (None,'WF4') for d in decisions))

    def test_decision_pagination_does_not_shift_when_new_events_arrive(self):
        group = self.start(); DependencyWorker(self.store).step()
        first = self.service().decisions(group, dict(limit=2))
        with self.store.transaction() as conn:
            record(conn, 'dependency', 'DISPATCH_RETRY_REQUESTED', cascade_id=uuid.UUID(group))
        older = self.service().decisions(group, dict(limit=2, before=first['nextCursor']))
        self.assertTrue(all(int(d['id']) < int(first['nextCursor']) for d in older['decisions']))
        self.assertFalse({d['id'] for d in first['decisions']} & {d['id'] for d in older['decisions']})

    def test_readonly_routes_validate_ids_filters_and_page_bounds(self):
        group = self.start()
        app = Flask(__name__); app.register_blueprint(blueprint)
        client = app.test_client(); prefix = '/api/orchestration/task-engine/plans'
        with patch('task_engine.integration.store', return_value=self.store):
            self.assertEqual(client.get(prefix).status_code, 200)
            self.assertEqual(client.get(prefix + '/' + group).status_code, 200)
            self.assertEqual(client.get(prefix + '/' + group + '/decisions').status_code, 200)
            for query in [dict(limit=0), dict(limit=101), dict(status='INVALID'), dict(before='bad'), dict(workflowId='bad')]:
                self.assertEqual(client.get(prefix, query_string=query).status_code, 400)
            for query in [dict(limit='bad'), dict(before='bad'), dict(before=-1), dict(before=2**63)]:
                self.assertEqual(client.get(prefix + '/' + group + '/decisions', query_string=query).status_code, 400)
            self.assertEqual(client.get(prefix + '/not-a-uuid').status_code, 400)
            self.assertEqual(client.get(prefix + '/' + str(uuid.uuid4())).status_code, 404)
            self.assertEqual(client.post(prefix + '/' + group).status_code, 405)
