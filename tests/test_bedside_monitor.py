"""Independent bedside client contracts; settings/vault/network are isolated."""
import os
os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
import json
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch
from PySide6.QtCore import QObject, QSettings, Signal
from PySide6.QtWidgets import QApplication
from bedside_monitor.api import BedsideClient, ApiError, validate_base_url
from bedside_monitor.state import SessionStore, SESSION_SERVICE, playback_url, alert_entries, active_claim, route_ip
from bedside_monitor.sync import Controller
from bedside_monitor.video import live_options

APP = QApplication.instance() or QApplication([])


class Vault:
    def __init__(self): self.rows = {}
    def get_password(self, service, account): return self.rows.get((service, account))
    def set_password(self, service, account, value): self.rows[service, account] = value
    def delete_password(self, service, account): self.rows.pop((service, account), None)


class ManualWorker(QObject):
    result = Signal(str, object)
    failure = Signal(str, object)
    finished = Signal()
    def __init__(self): super().__init__(); self.jobs = []; self.started = False
    def start(self): self.started = True
    def submit(self, tag, fn, args, priority): self.jobs.append((tag, fn, args, priority))
    def discard_pending(self): self.jobs.clear()
    def stop(self): self.finished.emit()


class FakeChannel(QObject):
    online_changed = Signal(bool)
    message = Signal(dict)
    denied = Signal(str)
    replaced = Signal()
    def __init__(self, url, hello, payload, parent):
        super().__init__(parent); self.online = False; self.url = url; self.hello = hello; self.frames = []
    def start(self): pass
    def stop(self): self.online = False
    def send(self, data): self.frames.append(data); return self.online


def claim(**extra):
    return dict(dict(id=7, claim_id=7, bed_id=10, status='active', grant_state='applied',
                     device_ip='192.168.1.46', rtsp_url='rtsp://192.168.1.46:8554/live',
                     username='carepad', password='Abcd1234Efgh5678', revision='a' * 32), **extra)


class ApiContracts(unittest.TestCase):
    def test_https_and_local_development_only(self):
        self.assertEqual(validate_base_url('http://127.0.0.1:8000/api/bedside-monitor/'), 'http://127.0.0.1:8000/api/bedside-monitor')
        for url in ('http://example.com/api', 'https://name:password@example.com/api', 'ftp://example.com', 'https:///api'):
            with self.assertRaises(ValueError): validate_base_url(url)

    def test_backend_success_envelope_and_auth_headers(self):
        session = Mock()
        session.request.return_value.status_code = 200
        session.request.return_value.json.return_value = {'code': 1, 'data': {'beds': []}}
        api = BedsideClient(session=session)
        self.assertEqual(api.beds('test-token'), {'beds': []})
        self.assertEqual(session.request.call_args.kwargs['headers']['Authorization'], 'Bearer test-token')
        self.assertFalse(session.request.call_args.kwargs['allow_redirects'])

    def test_purpose_failure_has_authored_chinese_and_no_server_payload(self):
        session = Mock()
        session.request.return_value.status_code = 403
        session.request.return_value.json.return_value = {'code': 0, 'message': 'SECRET_SERVER_MESSAGE',
            'data': {'failure_code': 'PROFILE_PURPOSE_MISMATCH', 'password': 'SECRET_PASSWORD'}}
        with self.assertRaises(ApiError) as caught:
            BedsideClient(session=session).login('test-code', 'test-client', 'test', '0')
        self.assertIn('监控屏', str(caught.exception))
        self.assertNotIn('SECRET', repr(caught.exception))

    def test_vault_namespace_is_distinct_and_no_rtsp_secret_is_saved(self):
        vault = Vault(); store = SessionStore(vault)
        store.save_session('code', 'token')
        self.assertEqual(store.load_session(), {'auth_code': 'code', 'token': 'token'})
        self.assertEqual(next(iter(vault.rows))[0], SESSION_SERVICE)
        self.assertNotIn('password', next(iter(vault.rows.values())))
        store.clear_session(); self.assertIsNone(store.load_session())

    def test_playback_is_authorized_tcp_video_and_safe_endpoint(self):
        self.assertIn('carepad:Abcd1234Efgh5678@192.168.1.46:8554/live', playback_url(claim()))
        for row in (claim(grant_state='released'), claim(grant_state='unsupported'), claim(password='bad'),
                    claim(rtsp_url='rtsp://203.0.113.5:8554/live'), claim(rtsp_url='rtsp://name:secret@192.168.1.46:8554/live')):
            self.assertEqual(playback_url(row), '')
        self.assertEqual(live_options()['rtsp_transport'], 'tcp')
        self.assertEqual(live_options()['allowed_media_types'], 'video')
        self.assertLessEqual(int(live_options()['analyzeduration']), 300000)

    def test_only_show_true_current_alerts_and_released_state(self):
        self.assertFalse(active_claim({'id': 1, 'state': 'released'}))
        alerts = alert_entries({'call': {'show': True, 'record_id': 5}, 'room_call': {'show': False},
                                'bed_band': [{'show': True, 'alarm_id': 8, 'alarm_short_name': '离床'}]})
        self.assertEqual([a['key'] for a in alerts], ['call:5', 'bed_band:8'])

    def test_route_ip_uses_device_route_and_sends_no_data(self):
        channel = Mock(); channel.getsockname.return_value = ('192.168.1.20', 50000)
        socket = Mock(); socket.__enter__ = Mock(return_value=channel); socket.__exit__ = Mock(return_value=False)
        with patch('bedside_monitor.state.socket.socket', return_value=socket):
            self.assertEqual(route_ip('192.168.1.46'), '192.168.1.20')
        channel.connect.assert_called_once_with(('192.168.1.46', 8554))
        channel.send.assert_not_called()


class ControllerContracts(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory(); self.addCleanup(self.folder.cleanup)
        self.settings = QSettings(self.folder.name + '/bedside.ini', QSettings.Format.IniFormat)
        self.api = Mock(); self.api.base_url = 'https://test.invalid/api/bedside-monitor'
        self.worker = ManualWorker(); self.now = 1000; self.ip = '192.168.1.20'
        self.controller = Controller(self.api, self.settings, SessionStore(Vault()), clock=lambda: self.now,
            worker=self.worker, channel_factory=FakeChannel, ip_resolver=lambda target: self.ip)
        self.addCleanup(self.controller.timer.stop)

    def complete(self, kind, data):
        tag = next(tag for tag, c in self.controller.pending.items() if c['kind'] == kind)
        self.worker.result.emit(tag, data)

    def login(self, claims=None):
        self.controller.login('test-code')
        self.complete('login', dict(token='token', profile={'id': 1, 'name': '护士站'}, claims=claims or [],
            ws_url='wss://test.invalid/api/bedside-monitor/ws'))

    def test_login_restores_only_authoritative_claims_and_secrets_not_settings(self):
        self.login([claim()])
        self.assertIn(7, self.controller.claims)
        self.assertEqual(self.controller.local_ip, self.ip)
        self.assertFalse(any('token' in key or 'password' in key for key in self.settings.allKeys()))

    def test_ws_heartbeats_and_immediate_ip_change(self):
        self.login([claim()]); channel = self.controller.channel; channel.online = True
        self.ip = '192.168.1.30'; self.controller.tick()
        self.assertEqual(channel.frames[-1], dict(type='heartbeat', pc_lan_ip=self.ip, claim_ids=[7]))
        self.controller._message(dict(type='claim_state', **claim(revision='b' * 32, password='NewP1234NewP5678')))
        self.assertEqual(self.controller.claims[7]['password'], 'NewP1234NewP5678')

    def test_http_fallback_timing_does_not_duplicate_pending_work(self):
        self.login([claim()])
        before = len(self.worker.jobs)
        self.controller.tick(); self.assertEqual(len(self.worker.jobs), before)
        self.assertIn('heartbeat', [c['kind'] for c in self.controller.pending.values()])
        self.assertIn('alerts', [c['kind'] for c in self.controller.pending.values()])
        self.complete('heartbeat', {'claims': [claim()]}); self.complete('alerts', {'alerts': []})
        self.now += 2; self.controller.tick()
        self.assertIn('alerts', [c['kind'] for c in self.controller.pending.values()])
        self.assertNotIn('heartbeat', [c['kind'] for c in self.controller.pending.values()])

    def test_alerts_are_filtered_to_owned_beds_and_cleared_on_release(self):
        self.login([claim()])
        self.controller._message({'type': 'bed_alert', 'bed_id': 10, 'call': {'show': True}})
        self.controller._message({'type': 'bed_alert', 'bed_id': 99, 'call': {'show': True}})
        self.assertEqual(list(self.controller.alerts), [10])
        self.controller._message({'type': 'claim_state', 'id': 7, 'bed_id': 10, 'state': 'released', 'status': 0})
        self.assertFalse(self.controller.claims); self.assertFalse(self.controller.alerts)

    def test_details_do_not_create_infinite_beds_detail_loop(self):
        self.login([claim()])
        self.complete('beds', {'beds': [{'bed_id': 10}]})
        self.complete('detail:7', claim())
        self.assertNotIn('beds', [c['kind'] for c in self.controller.pending.values()])

    def test_401_uses_saved_code_and_permanent_denial_stops_playback(self):
        self.login([claim()])
        tag = next(tag for tag, c in self.controller.pending.items() if c['kind'] == 'beds')
        self.worker.failure.emit(tag, ApiError('INVALID_TOKEN', 401))
        self.assertIn('login', [c['kind'] for c in self.controller.pending.values()])
        self.controller._denied('PROFILE_PURPOSE_MISMATCH')
        self.assertFalse(self.controller.logged_in); self.assertFalse(self.controller.claims)
        self.assertFalse(self.controller.timer.isActive())

    def test_quit_releases_all_before_worker_stops(self):
        self.login([claim()]); ready = []; self.controller.exit_ready.connect(lambda: ready.append(True))
        self.controller.shutdown()
        self.assertFalse(ready)
        self.assertEqual([c['kind'] for c in self.controller.pending.values()], ['quit'])
        self.complete('quit', {})
        self.assertTrue(ready); self.assertFalse(self.controller.claims)

    def test_late_heartbeat_cannot_drop_new_claim_or_restore_released_claim(self):
        self.login([claim()])
        self.controller._message({'type': 'heartbeat_ack', 'claims': []})
        self.assertIn(7, self.controller.claims)
        self.controller.release(7); self.complete('release:7', {})
        self.controller._message({'type': 'heartbeat_ack', 'claims': [claim()]})
        self.assertNotIn(7, self.controller.claims)

    def test_http_detail_started_before_rotation_cannot_override_new_ws_credentials(self):
        self.login([claim()]); self.controller.refresh_claim(7)
        self.controller._message(dict(type='claim_state', **claim(revision='b' * 32, password='NewP1234NewP5678')))
        self.complete('detail:7', claim())
        self.assertEqual(self.controller.claims[7]['revision'], 'b' * 32)
        self.assertEqual(self.controller.claims[7]['password'], 'NewP1234NewP5678')


if __name__ == '__main__':
    unittest.main()
