"""Independent review regressions: newer alarms, camera fault and late claims on exit."""
import os
os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
import tempfile
import threading
import time
import unittest
from PySide6.QtCore import QSettings
from test_bedside_audit_fixes import ControllerFixture, APP
from test_bedside_monitor import FakeChannel, Vault, claim
from bedside_monitor.state import SessionStore, playback_url
from bedside_monitor.sync import Controller


class ReviewStateTests(ControllerFixture):
    def test_old_http_snapshot_cannot_erase_new_websocket_alarm(self):
        self.login()
        old = self.tag('alerts')
        bed = 10
        self.c._message({'type': 'bed_alert', 'bed_id': bed, 'call': {'show': True, 'record_id': 102}})
        self.assertEqual(self.c.alerts[bed]['call']['record_id'], 102)
        self.worker.result.emit(old, {'alerts': []})
        self.assertEqual(self.c.alerts[bed]['call']['record_id'], 102)

    def test_camera_fault_overrides_an_applied_grant(self):
        for reason in ('camera_fault', 'listener_failed', 'device_offline', 'firmware_unsupported'):
            self.assertFalse(playback_url(claim(video_unavailable_reason=reason)), reason)


class LateClaimExitTests(unittest.TestCase):
    def test_exit_releases_again_after_an_inflight_claim_finishes(self):
        class Api:
            base_url = 'https://test.invalid/api/bedside-monitor'
            def __init__(self):
                self.claim_started = threading.Event(); self.allow_claim = threading.Event()
                self.first_release = threading.Event(); self.claimed = False; self.releases = 0
            def login(self, *_): return {'token': 'one', 'profile': {'id': 1}, 'claims': []}
            def beds(self, *_): return {'beds': []}
            def heartbeat(self, *_): return {'claims': []}
            def alerts(self, *_): return {'alerts': []}
            def claim(self, *_):
                self.claim_started.set(); self.allow_claim.wait(3); self.claimed = True; return claim()
            def release_all(self, *_):
                self.releases += 1; self.claimed = False; self.first_release.set(); return {}
            def close(self): pass
        def until(predicate, seconds=3):
            deadline = time.monotonic() + seconds
            while time.monotonic() < deadline:
                APP.processEvents()
                if predicate(): return True
                time.sleep(.005)
            return False
        with tempfile.TemporaryDirectory() as folder:
            api = Api()
            c = Controller(api, QSettings(folder + '/test.ini', QSettings.Format.IniFormat), SessionStore(Vault()),
                           channel_factory=FakeChannel, ip_resolver=lambda _: '192.168.1.20')
            ready = []
            c.exit_ready.connect(lambda: ready.append(True))
            try:
                c.login('code'); self.assertTrue(until(lambda: c.logged_in))
                c.claim({'bed_id': 9, 'device_ip': '192.168.1.46'})
                self.assertTrue(until(api.claim_started.is_set))
                c.shutdown(); self.assertTrue(until(api.first_release.is_set))
                self.assertFalse(ready)
                api.allow_claim.set()
                self.assertTrue(until(lambda: bool(ready)))
                self.assertFalse(api.claimed, 'late POST claim must be covered by a final release')
                self.assertGreaterEqual(api.releases, 2)
            finally:
                api.allow_claim.set(); c.shutdown()
                until(lambda: not any(w and w.isRunning() for w in (c.worker, c.renewal_worker, c.exit_worker)))
                c.timer.stop(); c.deleteLater(); APP.processEvents()
