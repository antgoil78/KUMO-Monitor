"""Caller identity survives bootstrap failures/reconnects without crossing users."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path
import sys
import threading
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import app as application
from flask import request
from realtime_events import RealtimeEventBroker


class UserIdentityTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack(); self.addCleanup(self.stack.close)
        self.cache, self.clients = {}, {}
        self.broker = RealtimeEventBroker()
        for patcher in (
            patch.object(application.config, 'USE_MOCK', False),
            patch.object(application.config, 'ENVIRONMENT', 'DEV'),
            patch.object(application, '_session_cache', self.cache),
            patch.object(application, '_client_actors', self.clients),
            patch.object(application, '_active_users', {}),
            patch.object(application, 'realtime_broker', self.broker),
            patch.object(application, '_ensure_environment'),
            patch.object(application.sf, 'is_configured', return_value=True),
            patch.object(application.sf, 'connection_mode', side_effect=lambda: 'spcs-caller-oauth' if request.headers.get('Sf-Context-Current-User-Token') else 'spcs-service-oauth'),
            patch.object(application.sf, 'connection', side_effect=AssertionError('No database calls in identity tests')),
        ): self.stack.enter_context(patcher)
        self.lookup = self.stack.enter_context(patch.object(application.sf, 'session_context', side_effect=self.identity))
        self.http = application.app.test_client()

    def identity(self):
        name = request.headers.get('Sf-Context-Current-User-Token', '').split('-')[0].upper()
        return dict(userName=name, displayName=name.title(), roleName='TEST_ROLE', mode='spcs-caller-oauth', callerRightsActive=True, callerTokenPresent=True)

    def headers(self, token='alice-token', client='browser-one'):
        return {**({'Sf-Context-Current-User-Token': token} if token else {}), 'X-Kumo-Client-Id': client}

    def session(self, token='alice-token', client='browser-one'):
        return self.http.get('/api/session', headers=self.headers(token, client)).json

    def actor(self, token='alice-token', client='browser-one', resolve=False):
        with application.app.test_request_context('/api/user-check', headers=self.headers(token, client)):
            return application._request_activity_actor(resolve=resolve)

    def test_failed_bootstrap_is_retried_and_never_registers_an_unknown_user(self):
        self.lookup.side_effect = RuntimeError('Temporary caller lookup failure')
        self.assertFalse(self.session()['ok']); self.assertFalse(self.session()['ok'])
        self.assertEqual(self.lookup.call_count, 1); self.assertEqual(self.clients, {})
        next(iter(self.cache.values()))['retryAt'] = 0
        self.lookup.side_effect = self.identity
        self.assertEqual(self.session()['userName'], 'ALICE')
        self.assertEqual(self.actor(token=None)['userName'], 'ALICE')

    def test_placeholder_session_is_not_cached_as_a_success(self):
        self.lookup.return_value = dict(userName='UNIDENTIFIED'); self.lookup.side_effect = None
        self.assertFalse(self.session()['ok'])
        self.assertFalse(any(value.get('session') for value in self.cache.values()))
        self.assertEqual(self.clients, {})

    def test_current_caller_overrides_a_reused_client_id(self):
        self.assertEqual(self.session()['userName'], 'ALICE')
        self.assertEqual(self.actor('bob-token')['userName'], 'UNIDENTIFIED')
        self.assertEqual(self.actor('bob-token', resolve=True)['userName'], 'BOB')
        self.assertEqual(self.actor('alice-token')['userName'], 'ALICE')
        self.assertEqual(self.lookup.call_count, 2)

    def test_a_failed_new_caller_cannot_inherit_the_previous_users_identity(self):
        self.session()
        self.lookup.side_effect = RuntimeError('Identity not available')
        self.assertEqual(self.actor('bob-token', resolve=True)['userName'], 'UNIDENTIFIED')
        with application.app.test_request_context('/action', headers=self.headers('bob-token')):
            with self.assertRaises(PermissionError): application._action_actor_context()

    def test_token_rotation_rebinds_the_same_user(self):
        self.session(); self.assertEqual(self.session('alice-rotated-token')['userName'], 'ALICE')
        self.assertEqual(self.actor('alice-rotated-token')['userName'], 'ALICE')
        self.assertEqual(self.lookup.call_count, 2)

    def test_missing_caller_token_uses_only_an_existing_user_binding(self):
        self.session()
        token_key = self.clients['browser-one']['tokenKey']
        self.assertEqual(self.session(token=None)['userName'], 'ALICE')
        self.assertEqual(self.clients['browser-one']['tokenKey'], token_key)
        self.assertEqual(self.actor(token=None)['userName'], 'ALICE')
        self.assertEqual(self.lookup.call_count, 1)

    def test_service_identity_is_never_used_as_a_browser_user(self):
        self.cache['mode:spcs-service-oauth'] = dict(session=dict(userName='SERVICE_OWNER'))
        self.assertFalse(self.session(token=None)['ok'])
        self.assertEqual(self.actor(token=None)['userName'], 'UNIDENTIFIED')
        self.lookup.assert_not_called()

    def test_server_restart_restores_identity_on_event_stream_reconnect(self):
        self.session(); self.cache.clear(); self.clients.clear()
        with patch.object(self.broker, 'stream', return_value=iter(['connected'])) as stream:
            response = self.http.get('/api/events?orchestrationSource=POSTGRES', headers=self.headers())
            self.assertEqual(response.status_code, 200); response.close()
            self.assertEqual(stream.call_args.args[0]['userName'], 'ALICE')
        self.assertEqual(self.actor(token=None)['userName'], 'ALICE')
        self.assertEqual(self.lookup.call_count, 2)

    def test_stream_without_a_verified_identity_requests_a_new_handshake(self):
        response = self.http.get('/api/events?clientId=unregistered', headers={})
        self.assertEqual(response.status_code, 503)
        self.assertTrue(response.json['identityRequired']); self.assertEqual(self.broker.client_count(), 0)
        self.lookup.assert_not_called()

    def test_tokenless_stream_reuses_registration_without_new_database_calls(self):
        self.session()
        with patch.object(self.broker, 'stream', return_value=iter(['connected'])) as stream:
            response = self.http.get('/api/events?clientId=browser-one', headers={})
            self.assertEqual(response.status_code, 200); response.close()
            self.assertEqual(stream.call_args.args[0]['userName'], 'ALICE')
        self.assertEqual(self.lookup.call_count, 1)

    def test_expired_client_registration_is_restored_from_its_caller_cache(self):
        self.session(); self.clients['browser-one']['lastSeenMonotonic'] = time.monotonic() - 601
        self.assertEqual(self.actor()['userName'], 'ALICE')
        self.assertEqual(self.actor(token=None)['userName'], 'ALICE')
        self.assertEqual(self.lookup.call_count, 1)

    def test_one_callers_concurrent_bootstraps_share_one_lookup(self):
        barrier = threading.Barrier(8)
        def lookup():
            threading.Event().wait(.05)
            return self.identity()
        self.lookup.side_effect = lookup
        def resolve(index):
            barrier.wait(timeout=2)
            with application.app.test_request_context('/api/session', headers=self.headers(client=f'client-{index}')):
                return application._cached_session_context()['userName']
        with ThreadPoolExecutor(max_workers=8) as pool:
            self.assertEqual(list(pool.map(resolve, range(8))), ['ALICE'] * 8)
        self.assertEqual(self.lookup.call_count, 1)

    def test_different_callers_do_not_wait_for_each_others_lookup(self):
        barrier = threading.Barrier(2)
        def lookup():
            barrier.wait(timeout=2)
            return self.identity()
        self.lookup.side_effect = lookup
        def resolve(name):
            with application.app.test_request_context('/api/session', headers=self.headers(token=f'{name}-token', client=name)):
                return application._cached_session_context()['userName']
        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(list(pool.map(resolve, ['alice', 'bob'])), ['ALICE', 'BOB'])

    def test_unknown_user_cannot_save_layout_or_be_recorded_as_an_action_actor(self):
        with patch('task_engine.integration.store'), patch('task_engine.layout.Layout.save') as save:
            response = self.http.put('/api/orchestration/task-engine/configuration/layout', json={}, headers=self.headers(token=None))
        self.assertEqual(response.status_code, 503)
        self.assertIn('identity could not be verified', response.json['error'])
        save.assert_not_called()

    def test_unidentified_placeholder_is_not_an_active_user(self):
        self.assertIsNone(application._register_active_user(dict(userName='UNIDENTIFIED', displayName='Unidentified client')))

    def test_internal_readiness_probe_is_system_activity_without_a_user_lookup(self):
        with patch.object(application.activity_journal, 'start') as start, patch.object(application.activity_journal, 'finish') as finish:
            # Health has the same attribution path as SPCS readiness without needing PostgreSQL.
            self.http.get('/api/health')
        self.assertEqual(start.call_args.args[0], 'SYSTEM')
        self.assertEqual(start.call_args.kwargs['actor']['userName'], 'BACKEND')
        self.assertEqual(finish.call_args.kwargs['actor']['userName'], 'BACKEND')
        self.lookup.assert_not_called()

    def test_regular_api_activity_restores_a_new_caller_before_its_audit_entry(self):
        self.session()
        with patch.object(application.activity_journal, 'start', return_value='activity') as start:
            self.http.get('/api/users/active', headers=self.headers('bob-token'))
        self.assertEqual(start.call_args.kwargs['actor']['userName'], 'BOB')
        self.assertEqual(self.lookup.call_count, 2)

    def test_static_resources_are_system_activity_not_unidentified_people(self):
        with patch.object(application.activity_journal, 'start') as start, patch.object(application.activity_journal, 'finish') as finish:
            self.http.get('/robots.txt', headers=self.headers())
        self.assertEqual(start.call_args.args[0], 'SYSTEM')
        self.assertEqual(start.call_args.kwargs['actor']['userName'], 'BACKEND')
        self.assertEqual(finish.call_args.kwargs['actor']['userName'], 'BACKEND')
        self.lookup.assert_not_called()
