"""Shared canvas saves: validation, durable reads and concurrent editors."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import sys
import unittest
import uuid
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import dependency_layout as layout
from task_engine.layout import Layout
from task_engine.settings import Settings
from task_engine.store import Store


def draft(revision=0):
    return dict(revision=revision, layout=dict(positions={'workflow': dict(x=-80, y=180)}, notes=[dict(
        id='note:group', position=dict(x=-120, y=-80), width=600, height=400,
        text='Daily workflows\nShared group', color='#7ba7e1')]))


def views_draft(revision=0):
    body = draft(revision)
    body['layout']['views'] = [dict(id='view:daily', name='Daily load', workflowIds=['workflow'],
        positions={'workflow': dict(x=300, y=40)}, notes=draft()['layout']['notes'])]
    return body


class ValidationTests(unittest.TestCase):
    def test_views_have_independent_layouts_and_validate_membership_names_and_bounds(self):
        body = views_draft()
        self.assertEqual(layout.validate(body), (0, body['layout']))
        invalid = [dict(id='all'), dict(name='ALL WORKFLOWS'), dict(name=' '), dict(name='a' * 81),
                   dict(workflowIds=['workflow', 'workflow']), dict(workflowIds=[None]), dict(workflowIds=[]),
                   dict(notes=[dict(draft()['layout']['notes'][0], color='#ffffff')])]
        for change in invalid:
            body = views_draft(); body['layout']['views'][0].update(change)
            with self.subTest(change=change), self.assertRaises(ValueError): layout.validate(body)
        for change in [dict(id='view:daily', name='Other'), dict(id='view:other', name=' DAILY LOAD ')]:
            body = views_draft(); body['layout']['views'].append(dict(body['layout']['views'][0], **change))
            with self.subTest(change=change), self.assertRaises(ValueError): layout.validate(body)
        body = views_draft(); body['layout']['views'][0]['name'] = ' Daily load '
        self.assertEqual(layout.validate(body)[1]['views'][0]['name'], 'Daily load')
        body = views_draft(); body['layout']['views'] *= 101
        with self.assertRaises(ValueError): layout.validate(body)

    @patch('orchestration_configuration.lock_configuration')
    @patch('dependency_layout.sf.execute_service')
    @patch('dependency_layout.sf.query_one_service')
    def test_snowflake_named_views_roundtrip_and_old_clients_cannot_remove_them(self, query, execute, lock):
        query.return_value = {}
        saved = layout.save_snowflake(views_draft())
        query.return_value = dict(PARAMETER_VALUE=json.dumps({key: saved[key] for key in ('revision', 'layout')}))
        self.assertEqual(layout.read_snowflake(), saved)
        with self.assertRaises(layout.LayoutConflict): layout.save_snowflake(draft(1))
        deleted = views_draft(1); deleted['layout']['views'] = []
        self.assertEqual(layout.save_snowflake(deleted)['layout']['views'], [])

    @patch('orchestration_configuration.lock_configuration')
    @patch('dependency_layout.sf.execute_service')
    @patch('dependency_layout.sf.query_one_service', return_value={})
    def test_snowflake_layout_reports_the_request_actor_after_a_new_read(self, query, execute, lock):
        saved = layout.save_snowflake(draft(), 'ALICE')
        stored = next(call.args[1]['value'] for call in execute.call_args_list if 'INSERT INTO' in call.args[0])
        query.return_value = dict(PARAMETER_VALUE=stored)
        self.assertEqual(layout.read_snowflake(), saved)
        self.assertEqual(saved['updated_by'], 'ALICE')

    def test_roundtrip_preserves_text_color_coordinates_and_dimensions(self):
        self.assertEqual(layout.validate(draft()), (0, draft()['layout']))
        self.assertEqual(layout.validate(dict(revision=1, layout=dict(positions={}, notes=[]))), (1, dict(positions={}, notes=[])))

    def test_invalid_layouts_cannot_reach_storage(self):
        cases = [None, [], dict(draft(), revision=True), dict(draft(), revision=-1), dict(draft(), revision='0')]
        for field, value in [('color', '#ffffff'), ('text', ' '), ('width', 239), ('height', True), ('id', 'workflow'), ('position', dict(x=float('nan'), y=0))]:
            body = draft(); body['layout']['notes'][0][field] = value; cases.append(body)
        for value in [float('inf'), '12', True]:
            body = draft(); body['layout']['positions']['workflow']['x'] = value; cases.append(body)
        body = draft(); body['layout']['notes'] *= 2; cases.append(body)
        for body in cases:
            with self.subTest(body=body), self.assertRaises(ValueError): layout.validate(body)

    @patch('orchestration_configuration.lock_configuration')
    @patch('dependency_layout.sf.execute_service')
    @patch('dependency_layout.sf.query_one_service')
    def test_snowflake_saves_separate_instance_and_rejects_stale_revision(self, query, execute, lock):
        query.return_value = {}
        result = layout.save_snowflake(draft())
        self.assertEqual(result['layout'], draft()['layout'])
        insert = next(call for call in execute.call_args_list if 'INSERT INTO' in call.args[0])
        self.assertNotEqual(insert.args[1]['instance'], 'DEFAULT')
        self.assertEqual(json.loads(insert.args[1]['value'])['revision'], 1)
        query.return_value = dict(PARAMETER_VALUE=insert.args[1]['value'])
        self.assertEqual(layout.read_snowflake(), result)
        execute.reset_mock()
        with self.assertRaises(layout.LayoutConflict): layout.save_snowflake(draft())
        self.assertEqual([call.args[0] for call in execute.call_args_list], ['BEGIN', 'ROLLBACK'])
        self.assertEqual(layout.save_snowflake(draft(1))['revision'], 2)

    @patch('orchestration_configuration.lock_configuration')
    @patch('dependency_layout.sf.execute_service')
    @patch('dependency_layout.sf.query_one_service', return_value={})
    def test_snowflake_write_failure_rolls_back(self, query, execute, lock):
        def fail(sql, *args):
            if 'INSERT INTO' in sql: raise RuntimeError('Unavailable')
        execute.side_effect = fail
        with self.assertRaises(RuntimeError): layout.save_snowflake(draft())
        self.assertEqual(execute.call_args.args[0], 'ROLLBACK')


@unittest.skipUnless(os.getenv('KUMO_TASK_ENGINE_TEST_DSN'), 'Requires isolated PostgreSQL test database')
class PostgresTests(unittest.TestCase):
    def setUp(self):
        self.store = Store(Settings(os.environ['KUMO_TASK_ENGINE_TEST_DSN']))
        with self.store.connect() as conn:
            assert conn.execute('SELECT current_database() AS name').fetchone()['name'].endswith('_test')
        self.store.initialize()
        with self.store.connect() as conn: conn.execute('TRUNCATE kumo_task_engine.dependency_layout')
        self.service = Layout(self.store)

    def test_independent_clients_restart_and_delete_without_changing_engine(self):
        from task_engine.dependencies import Graphs
        from test_postgres_dependencies import diamond
        body = diamond(); body['key'] = 'layout-' + uuid.uuid4().hex
        graph = Graphs(self.store).install(body, 'IMPORTER')['graph']
        self.assertEqual(self.service.read(), layout.empty())
        saved = self.service.save(draft(), 'ALICE')
        second = Layout(Store(self.store.settings))
        self.assertEqual(second.read(), saved)
        self.assertEqual(second.read()['updated_by'], 'ALICE')
        current = next(item for item in Graphs(self.store).status()['graphs'] if item['id'] == graph['id'])
        for field in ['revision', 'definition', 'definition_hash']:
            self.assertEqual(current[field], graph[field])
        with self.assertRaises(layout.LayoutConflict): second.save(draft(), 'BOB')
        self.assertEqual(second.read(), saved)
        deleted = second.save(dict(revision=1, layout=dict(positions={}, notes=[])), 'BOB')
        self.assertEqual(Layout(Store(self.store.settings)).read(), deleted)
        self.assertEqual(deleted['updated_by'], 'BOB')
        with self.store.connect() as conn:
            self.assertEqual(conn.execute('SELECT updated_by FROM kumo_task_engine.dependency_layout').fetchone()['updated_by'], 'BOB')

    def test_simultaneous_first_saves_and_edits_have_one_winner(self):
        for revision in [0, 1]:
            def save(actor):
                try: return Layout(Store(self.store.settings)).save(draft(revision), actor)['revision']
                except layout.LayoutConflict: return 'CONFLICT'
            with ThreadPoolExecutor(max_workers=2) as pool: results = list(pool.map(save, ['ALICE', 'BOB']))
            self.assertCountEqual(results, [revision + 1, 'CONFLICT'])

    def test_named_views_survive_restart_and_protect_against_stale_and_legacy_clients(self):
        saved = self.service.save(views_draft(), 'ALICE')
        second = Layout(Store(self.store.settings))
        self.assertEqual(second.read(), saved)
        with self.assertRaises(layout.LayoutConflict): second.save(views_draft(), 'BOB')
        with self.assertRaises(layout.LayoutConflict): second.save(draft(1), 'OLD_CLIENT')
        self.assertEqual(second.read(), saved)
        renamed = views_draft(1); renamed['layout']['views'][0]['name'] = 'Renamed'
        self.assertEqual(second.save(renamed, 'BOB')['layout']['views'][0]['name'], 'Renamed')
        deleted = views_draft(2); deleted['layout']['views'] = []
        self.assertEqual(second.save(deleted, 'BOB')['layout']['views'], [])

    def test_api_roundtrip_and_conflict_status_across_users(self):
        from flask import Flask, request
        from task_engine.integration import blueprint
        app = Flask(__name__); app.register_blueprint(blueprint)
        app.extensions['task_prototype_actor_context'] = lambda: dict(userName=request.headers.get('X-User'))
        path = '/api/orchestration/task-engine/configuration/layout'
        with patch('task_engine.integration.store', return_value=self.store):
            alice, bob = app.test_client(), app.test_client()
            self.assertEqual(alice.get(path).json, layout.empty())
            response = alice.put(path, json=draft(), headers={'X-User': 'ALICE'})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(bob.get(path).json, response.json)
            self.assertEqual(bob.put(path, json=draft(), headers={'X-User': 'BOB'}).status_code, 409)
            self.assertEqual(bob.put(path, json=dict(revision=True), headers={'X-User': 'BOB'}).status_code, 400)


if __name__ == '__main__': unittest.main()
