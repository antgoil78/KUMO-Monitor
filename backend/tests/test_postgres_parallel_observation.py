"""Submission and cleanup delays must not hide an executing parallel sibling."""
from concurrent.futures import ThreadPoolExecutor
import os
import threading
import time
import unittest
from unittest.mock import patch

import test_postgres_task_engine as fixtures
from task_engine.runtime import native_workers
from task_engine.worker import Worker


@unittest.skipUnless(os.getenv('KUMO_TASK_ENGINE_TEST_DSN'), 'Requires isolated PostgreSQL test database')
class ParallelObservationTests(unittest.TestCase):
    setUp = fixtures.PostgresWorkerTests.setUp
    submit = fixtures.PostgresWorkerTests.submit

    def wait_state(self, run, index, state):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if self.store.read(run)['jobs'][index]['state'] == state:
                return
            time.sleep(.01)
        self.fail(f'Job {index} did not reach {state}')

    def test_running_sibling_is_observed_while_another_task_is_being_created(self):
        run = self.submit(fixtures.plan('PARALLEL', [dict(key=str(i), sql='SELECT 1') for i in range(6)]))
        entered, release = threading.Event(), threading.Event()
        original = self.tasks.ensure
        def ensure(job):
            if job['position'] == 1:
                entered.set()
                if not release.wait(5):raise AssertionError('Submission gate timed out')
            return original(job)
        with patch.object(self.tasks, 'ensure', side_effect=ensure), \
             patch('task_engine.snowflake_tasks.SnowflakeTasks', return_value=self.tasks), \
             patch.dict(os.environ, KUMO_TASK_ENGINE_WORKER_ENABLED='true'), \
             native_workers(self.store) as submission, ThreadPoolExecutor(max_workers=1) as pool:
            self.assertTrue(submission.step())
            future = pool.submit(submission.step)
            try:
                self.assertTrue(entered.wait(5))
                self.wait_state(run, 0, 'RUNNING')
                jobs = self.store.read(run)['jobs']
                self.assertEqual([j['state'] for j in jobs[1:]], ['CREATING'] + ['QUEUED'] * 4)
                self.assertEqual(len(self.tasks.executions), 1)
            finally:
                release.set()
                self.assertTrue(future.result(timeout=5))

    def test_slow_cleanup_does_not_delay_another_jobs_running_status(self):
        run = self.submit(fixtures.plan('PARALLEL', [dict(key='a', sql='SELECT 1'), dict(key='b', sql='SELECT 2')]))
        entered, release = threading.Event(), threading.Event()
        original = self.tasks.drop
        def drop(job):
            entered.set()
            if not release.wait(5):raise AssertionError('Cleanup gate timed out')
            original(job)
        with patch.object(self.tasks, 'drop', side_effect=drop), \
             patch('task_engine.snowflake_tasks.SnowflakeTasks', return_value=self.tasks), \
             patch.dict(os.environ, KUMO_TASK_ENGINE_WORKER_ENABLED='true'), native_workers(self.store) as submission:
            try:
                submission.step()
                self.tasks.native[self.tasks.executions[0]]['state'] = 'SUCCEEDED'
                self.assertTrue(entered.wait(5))
                submission.step()
                self.wait_state(run, 1, 'RUNNING')
                jobs = self.store.read(run)['jobs']
                self.assertEqual(jobs[0]['state'], 'SUCCESS')
                self.assertEqual(jobs[0]['cleanup_state'], 'PENDING')
                self.assertEqual(len(self.tasks.executions), 2)
            finally:
                release.set()

    def test_observer_cannot_claim_a_submission_until_its_lease_is_released(self):
        run = self.submit()
        entered, release = threading.Event(), threading.Event()
        original = self.tasks.execute
        def execute(job):
            original(job)
            entered.set()
            if not release.wait(5):raise AssertionError('Execute gate timed out')
        submission = Worker(self.store, self.tasks, phase='SUBMIT')
        observer = Worker(self.store, self.tasks, phase='OBSERVE')
        with patch.object(self.tasks, 'execute', side_effect=execute), ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(submission.step)
            try:
                self.assertTrue(entered.wait(5))
                self.assertFalse(observer.step())
                self.assertFalse(self.tasks.polls)
            finally:
                release.set()
                future.result(timeout=5)
        self.assertTrue(observer.step())
        self.assertEqual(self.store.read(run)['jobs'][0]['state'], 'RUNNING')
        self.assertEqual(len(self.tasks.executions), 1)

    def test_observer_recovers_lost_submission_ack_without_reexecuting(self):
        run = self.submit()
        self.tasks.lost_ack = True
        Worker(self.store, self.tasks, phase='SUBMIT').step()
        self.assertEqual(self.store.read(run)['jobs'][0]['state'], 'SUBMITTING')
        self.assertFalse(Worker(self.store, self.tasks, phase='SUBMIT').step())
        with self.store.connect() as conn:
            conn.execute('UPDATE kumo_task_engine.attempts SET next_check_at=clock_timestamp() WHERE run_id=%s', (run,))
        self.assertTrue(Worker(self.store, self.tasks, phase='OBSERVE').step())
        self.assertEqual(self.store.read(run)['jobs'][0]['state'], 'RUNNING')
        self.assertEqual(len(self.tasks.executions), 1)

    def test_idle_observation_and_cleanup_do_not_contact_snowflake_or_claim_queued_jobs(self):
        run = self.submit()
        for phase in ('OBSERVE', 'CLEANUP'):
            worker = Worker(self.store, self.tasks, phase=phase)
            for _ in range(3):self.assertFalse(worker.step())
        self.assertFalse(self.tasks.polls)
        self.assertFalse(self.tasks.drops)
        self.assertFalse(self.tasks.executions)
        self.assertEqual(self.store.read(run)['jobs'][0]['state'], 'QUEUED')

    def test_fast_terminal_outcome_is_not_replaced_with_fabricated_running(self):
        run = self.submit()
        Worker(self.store, self.tasks, phase='SUBMIT').step()
        self.tasks.native[self.tasks.executions[0]]['state'] = 'SUCCEEDED'
        Worker(self.store, self.tasks, phase='OBSERVE').step()
        self.assertEqual(self.store.read(run)['jobs'][0]['state'], 'SUCCESS')
        polls = len(self.tasks.polls)
        self.assertFalse(Worker(self.store, self.tasks, phase='OBSERVE').step())
        Worker(self.store, self.tasks, phase='CLEANUP').step()
        self.assertEqual(len(self.tasks.polls), polls)


class NativeWorkerRuntimeTests(unittest.TestCase):
    def test_continuous_runtime_uses_separate_adapters_and_stops_background_threads(self):
        adapters = []
        def adapter(settings):
            value = object();adapters.append(value);return value
        with patch('task_engine.snowflake_tasks.SnowflakeTasks', side_effect=adapter), \
             patch('task_engine.worker.Worker') as worker:
            worker.return_value.step.return_value = False
            with native_workers(unittest.mock.Mock()) as submission:
                self.assertIs(submission, worker.return_value)
                self.assertEqual([c.kwargs['phase'] for c in worker.call_args_list], ['SUBMIT', 'OBSERVE', 'CLEANUP'])
                self.assertEqual(len({id(a) for a in adapters}), 3)
            self.assertFalse(any(t.name in ('native-observe', 'native-cleanup') for t in threading.enumerate()))

    def test_once_keeps_one_step_and_starts_no_background_threads(self):
        with patch('task_engine.snowflake_tasks.SnowflakeTasks') as adapter, patch('task_engine.worker.Worker') as worker:
            with native_workers(unittest.mock.Mock(), once=True):pass
            self.assertEqual(adapter.call_count, 1)
            self.assertEqual(worker.call_args.kwargs['phase'], 'ALL')
            worker.return_value.step.assert_not_called()

    def test_disabled_runtime_does_not_process_background_work(self):
        with patch.dict(os.environ, KUMO_TASK_ENGINE_WORKER_ENABLED='false'), \
             patch('task_engine.snowflake_tasks.SnowflakeTasks'), patch('task_engine.worker.Worker') as worker:
            with native_workers(unittest.mock.Mock()):pass
            worker.return_value.step.assert_not_called()
