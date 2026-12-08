"""Named dependency conditions through validation, durable configuration and dispatch."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import sys
import unittest
import uuid
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from dependency_conditions import accepts_outcome, normalize_condition
import orchestration_configuration as configuration
from task_engine.catalog import CatalogConfiguration, import_catalog
from task_engine.dependencies import DependencyWorker, Graphs, graph_definition
from task_engine.decision_monitor import DecisionMonitor
from task_engine.monitor import Monitor
from task_engine.settings import Settings
from task_engine.store import Store
from task_engine.worker import Worker
from test_orchestration_configuration import catalog as configuration_fixture
from test_postgres_dependencies import source
from test_postgres_task_engine import FakeTasks


OUTCOMES = {
    'OnSuccess': {'SUCCESS'}, 'OnSuccessOrWarning': {'SUCCESS', 'WARNING'},
    'OnError': {'FAILED'}, 'OnErrorOrWarning': {'FAILED', 'WARNING'},
    'Unconditional': {'SUCCESS', 'WARNING', 'FAILED'},
}


class ConditionTests(unittest.TestCase):
    def test_named_rules_accept_only_their_outcomes_and_never_unresolved_or_skipped_parents(self):
        for condition, allowed in OUTCOMES.items():
            rule = normalize_condition(dict(condition=condition))
            for state in ['SUCCESS', 'WARNING', 'FAILED', 'ERROR', 'RUNNING', 'QUEUED', 'UNKNOWN', 'SKIPPED', 'CANCELLED', 'BLOCKED']:
                with self.subTest(condition=condition, state=state):
                    self.assertEqual(accepts_outcome(state, rule), ('FAILED' if state == 'ERROR' else state) in allowed)
                    self.assertFalse(accepts_outcome(state, dict(rule, allow=False)))

    def test_unknown_names_conflicting_flags_and_non_boolean_flags_are_rejected(self):
        for rule in [dict(condition='OnWarning'), dict(condition=True), dict(condition=[]),
                     dict(condition='OnSuccess', error=True), dict(condition='OnError', success=True),
                     dict(condition='Unconditional', warning=False), dict(success=1)]:
            with self.subTest(rule=rule), self.assertRaises(ValueError):
                normalize_condition(rule)
        self.assertFalse(accepts_outcome('SUCCESS', dict(condition='Invalid')))

    def test_custom_legacy_rules_and_nullable_values_are_preserved(self):
        for flags, name in [(dict(success=True, warning=None, error=False), 'OnSuccessOrWarning'),
                            (dict(success=True, warning=False, error=True), None),
                            (dict(success=False, warning=False, error=False), None)]:
            normalized = normalize_condition(flags)
            self.assertEqual(normalized, dict(flags, condition=name))
        frozen = dict(allow=True, success=None, warning=False, error=False)
        self.assertTrue(accepts_outcome('SUCCESS', frozen))
        self.assertFalse(accepts_outcome('WARNING', frozen))

    def test_configuration_accepts_named_only_requests_and_adapts_snowflake_writes(self):
        catalog = configuration_fixture()
        for name in OUTCOMES:
            rows = configuration.configuration_rows(catalog)
            child = next(row for row in rows if row['id'] == 'w2')
            for field in ('success', 'warning', 'error'):
                child.pop(field)
            child.update(condition=name, parentMustBeNewer=True)
            with self.subTest(condition=name):
                normalized = configuration.validate_rows(rows, catalog)
                self.assertEqual(next(row['condition'] for row in normalized if row['id'] == 'w2'), name)
                with patch.object(configuration, 'read_catalog', return_value=catalog), patch.object(configuration.sf, 'execute_service') as execute:
                    configuration.save(rows, configuration.revision(catalog))
                write = next(call.args[1] for call in execute.call_args_list
                             if call.args[0].startswith('UPDATE') and 'SET "PARENT_ID"' in call.args[0])
                self.assertTrue(write['PARENT_MUST_BE_NEWER'])
                self.assertEqual(normalize_condition({field.lower(): write[field] for field in ('SUCCESS', 'WARNING', 'ERROR')})['condition'], name)

    def test_graph_validation_records_named_conditions_and_rejects_disagreement(self):
        body = dict(key='named', name='Named rules', nodes=[
            dict(key='parent', plan=dict(jobs=[dict(sql='SELECT 1')])),
            dict(key='child', plan=dict(jobs=[dict(sql='SELECT 1')]), parents=[dict(key='parent', condition='OnErrorOrWarning', parentMustBeNewer=True)])])
        rule = graph_definition(body)['nodes'][1]['parents'][0]
        self.assertEqual(rule['condition'], 'OnErrorOrWarning')
        self.assertTrue(rule['parentMustBeNewer'])
        body['nodes'][1]['parents'][0]['success'] = True
        with self.assertRaisesRegex(ValueError, 'disagree'):
            graph_definition(body)


@unittest.skipUnless(os.getenv('KUMO_TASK_ENGINE_TEST_DSN'), 'Requires isolated PostgreSQL test database')
class ConditionPostgresTests(unittest.TestCase):
    def setUp(self):
        self.store = Store(Settings(os.environ['KUMO_TASK_ENGINE_TEST_DSN']))
        with self.store.connect() as conn:
            assert conn.execute('SELECT current_database() AS name').fetchone()['name'].endswith('_test')
        self.store.initialize()
        with self.store.connect() as conn:
            conn.execute('TRUNCATE kumo_task_engine.dependency_graphs,kumo_task_engine.dependency_workers,kumo_task_engine.schedules,kumo_task_engine.scheduler_workers,kumo_task_engine.runs RESTART IDENTITY CASCADE')
        self.graphs, self.worker = Graphs(self.store), DependencyWorker(self.store)
        no_snowflake = patch('snowflake_client.connection', side_effect=AssertionError('Condition tests must not contact Snowflake'))
        no_snowflake.start()
        self.addCleanup(no_snowflake.stop)

    def nodes(self, group):
        return {node['node_key']: node for node in self.graphs.read(group)['nodes']}

    def complete(self, group, key, outcome='SUCCESS', ended_at=None):
        run = self.nodes(group)[key]['run_id']
        self.assertIsNotNone(run)
        end = ended_at or datetime.now(timezone.utc)
        with self.store.transaction() as conn:
            conn.execute('UPDATE kumo_task_engine.attempts SET state=%s,native_started_at=%s,ended_at=%s,next_check_at=NULL WHERE run_id=%s',
                         (outcome, end-timedelta(seconds=1), end, run))
            self.store.refresh(conn, run)
        return run

    def drain(self):
        for _ in range(50):
            if not self.worker.step():
                return
        self.fail('Dependency work did not become idle')

    def install_catalog(self):
        raw = source()
        raw['raw_records'] = raw.pop('rules')
        for row in raw['raw_records']:
            if not row.get('PARENT_ID'):
                row['PARENT_MUST_BE_NEWER'] = False
        graph = import_catalog(self.store, raw, 'CONDITION TEST')
        return graph, {w['WORKFLOW_NAME']: w['WORKFLOW_ID'] for w in raw['workflows']}

    def test_dispatcher_evaluates_all_five_named_conditions_for_success_warning_and_failure(self):
        for outcome in ['SUCCESS', 'WARNING', 'FAILED']:
            body = dict(key='matrix-'+outcome, name='Matrix '+outcome, nodes=[dict(key='parent', plan=dict(jobs=[dict(sql='SELECT 1')]))]+[
                dict(key=name, plan=dict(jobs=[dict(sql='SELECT 1')]), parents=[dict(key='parent', condition=name)]) for name in OUTCOMES])
            graph = self.graphs.install(body, 'TEST')['graph']
            group = self.graphs.start(graph['id'], dict(requestId=str(uuid.uuid4())), 'TEST')['cascadeId']
            self.drain()
            self.assertTrue(all(node['state'] == 'WAITING' for key, node in self.nodes(group).items() if key != 'parent'))
            self.complete(group, 'parent', outcome)
            self.drain()
            nodes = self.nodes(group)
            self.assertEqual(nodes['parent']['state'], outcome)
            for name, allowed in OUTCOMES.items():
                with self.subTest(condition=name, outcome=outcome):
                    self.assertEqual(nodes[name]['state'], 'ADMITTED' if outcome in allowed else 'BLOCKED')
                    if outcome in allowed:
                        self.complete(group, name)
            self.drain()

    def test_catalog_named_saves_survive_restart_and_do_not_change_accepted_snapshots(self):
        graph, ids = self.install_catalog()
        service = CatalogConfiguration(self.store)
        group = self.graphs.start(graph['id'], dict(requestId='frozen', workflowId=ids['WF1']), 'TEST')['cascadeId']
        frozen = deepcopy(self.graphs.read(group)['cascade']['snapshot'])
        for name in OUTCOMES:
            data = service.read()
            jobs = deepcopy([row for row in data['rows'] if row['jobId']])
            child = next(row for row in data['rows'] if row['id'] == ids['WF2'])
            for field in ('success', 'warning', 'error'):
                child.pop(field)
            child.update(condition=name, parentMustBeNewer=True)
            saved = service.dependencies(dict(rows=data['rows'], revision=data['revision']), 'CONDITION EDITOR')
            restarted = CatalogConfiguration(Store(self.store.settings)).read()
            self.assertEqual(saved, restarted)
            self.assertEqual(next(row['condition'] for row in restarted['rows'] if row['id'] == ids['WF2']), name)
            self.assertEqual([row for row in restarted['rows'] if row['jobId']], jobs)
            with self.store.connect() as conn:
                compiled = service.graph(conn)['definition']
                rule = next(node for node in compiled['nodes'] if node['name'] == 'WF2')['parents'][0]
                self.assertEqual(rule['condition'], name)
                self.assertTrue(rule['parentMustBeNewer'])
            self.assertEqual(self.graphs.read(group)['cascade']['snapshot'], frozen)
        invalid = service.read()
        next(row for row in invalid['rows'] if row['id'] == ids['WF2'])['condition'] = 'Invalid'
        with self.assertRaises(ValueError):
            service.dependencies(dict(rows=invalid['rows'], revision=invalid['revision']), 'INVALID')
        self.assertEqual(service.read()['revision'], invalid['revision'])

    def test_all_conditions_still_enforce_parent_freshness(self):
        for name, outcomes in OUTCOMES.items():
            graph = self.graphs.install(dict(key='fresh-'+name, name='Fresh '+name, nodes=[
                dict(key='parent', plan=dict(jobs=[dict(sql='SELECT 1')])),
                dict(key='child', plan=dict(jobs=[dict(sql='SELECT 1')]), parents=[dict(key='parent', condition=name, parentMustBeNewer=True)])]), 'TEST')['graph']
            group = self.graphs.start(graph['id'], dict(requestId=str(uuid.uuid4())), 'TEST')['cascadeId']
            child_key = self.nodes(group)['child']['workflow_key']
            with self.store.transaction() as conn:
                prior = self.store.submit_in_transaction(conn, dict(requestId=str(uuid.uuid4()), workflowKey=child_key, jobs=[dict(sql='SELECT 1')]), 'HISTORY', dependency_admission=True)
                conn.execute("UPDATE kumo_task_engine.attempts SET state='SUCCESS',native_started_at=clock_timestamp(),ended_at=clock_timestamp(),next_check_at=NULL WHERE run_id=%s", (uuid.UUID(prior['runId']),))
                self.store.refresh(conn, uuid.UUID(prior['runId']))
            self.drain()
            self.complete(group, 'parent', sorted(outcomes)[0], datetime.now(timezone.utc)-timedelta(seconds=30))
            self.drain()
            child = self.nodes(group)['child']
            with self.subTest(condition=name):
                self.assertEqual(child['state'], 'BLOCKED')
                self.assertEqual(child['blockers'][0]['state'], 'STALE_PARENT')

    def test_warning_parent_releases_a_scheduled_external_child_and_monitor_finishes_progress(self):
        graph, ids = self.install_catalog()
        service = CatalogConfiguration(self.store)
        data = service.read()
        child = next(row for row in data['rows'] if row['id'] == ids['WF2'])
        for field in ('success', 'warning', 'error'):
            child.pop(field)
        child.update(condition='OnErrorOrWarning', parentMustBeNewer=True)
        service.dependencies(dict(rows=data['rows'], revision=data['revision']), 'TEST')
        parent = self.graphs.start(graph['id'], dict(requestId='parent', workflowId=ids['WF1'], includeChildren=False), 'TEST')['cascadeId']
        self.drain()
        root = next(iter(self.nodes(parent)))
        self.complete(parent, root, 'WARNING')
        self.drain()
        self.assertEqual(self.graphs.read(parent)['cascade']['state'], 'WARNING')
        self.assertEqual(len(DecisionMonitor(self.store).plans(dict(status='WARNING'))['plans']), 1)
        row = next(row for row in Monitor(self.store).payload()['rows'] if row['WORKFLOW_NAME'] == 'WF1')
        self.assertEqual(row['lastResult']['status'], 'WARNING')
        self.assertEqual(row['progress']['percent'], 100)
        with self.store.transaction() as conn:
            child_group = self.graphs.start_in_transaction(conn, graph['id'], dict(requestId='scheduled-child', workflowId=ids['WF2'], includeChildren=False), 'SCHEDULER', trigger='SCHEDULED')['cascadeId']
        self.drain()
        self.assertEqual(next(iter(self.nodes(child_group).values()))['state'], 'ADMITTED')

    def test_worker_persists_warning_before_cleanup_and_continues_the_job_chain(self):
        tasks = FakeTasks(self.store)
        worker = Worker(self.store, tasks)
        run = self.store.submit(dict(requestId='warning-chain', jobs=[dict(key='a', sql='SELECT 1'), dict(key='b', sql='SELECT 2')]), 'TEST')['runId']
        def tick():
            with self.store.connect() as conn:
                conn.execute('UPDATE kumo_task_engine.attempts SET next_check_at=clock_timestamp() WHERE next_check_at IS NOT NULL')
            worker.step()
        for _ in range(10):
            tick()
            if tasks.executions:
                break
        tasks.native[tasks.executions[0]]['state'] = 'WARNING'
        for _ in range(15):
            tick()
            if len(tasks.executions) == 2:
                break
        self.assertEqual(len(tasks.executions), 2)
        tasks.native[tasks.executions[1]]['state'] = 'SUCCEEDED'
        for _ in range(10):
            tick()
            if self.store.read(run)['run']['state'] == 'WARNING':
                break
        self.assertEqual(self.store.read(run)['run']['state'], 'WARNING')
        self.assertEqual([job['state'] for job in self.store.read(run)['jobs']], ['WARNING', 'SUCCESS'])

    def test_warning_migration_is_repeatable_and_keeps_accepted_work_unchanged(self):
        graph = self.graphs.install(dict(key='migration', name='Migration', nodes=[
            dict(key='root', plan=dict(jobs=[dict(sql='SELECT 1')]))]), 'TEST')['graph']
        group = self.graphs.start(graph['id'], dict(requestId='migration'), 'TEST')['cascadeId']
        self.drain()
        before = self.graphs.read(group)
        migration = Path(__file__).resolve().parents[1] / 'task_engine/migrations/010_dependency_conditions.sql'
        with self.store.transaction() as conn:
            conn.execute(migration.read_text())
            conn.execute(migration.read_text())
        self.assertEqual(self.graphs.read(group), before)
