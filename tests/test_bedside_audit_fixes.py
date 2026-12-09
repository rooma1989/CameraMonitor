"""Behavioral regressions from bedside audit; isolated vault, fake transport, real Qt UI."""
import os
os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
import tempfile
import unittest
from unittest.mock import Mock, patch
from PySide6.QtCore import QCoreApplication, QEvent, QSettings, Qt
from PySide6.QtWidgets import QApplication, QPushButton, QToolButton
from bedside_monitor.api import ApiError
from bedside_monitor.app import BedsideWindow, Tile
from bedside_monitor.state import SessionStore, unavailable
from bedside_monitor.sync import Controller
from test_bedside_monitor import ManualWorker, FakeChannel, Vault, claim
from test_bedside_ui import PreviewDecoder

APP = QApplication.instance() or QApplication([])


def video_packet(frame):
    """最小的“视频包”替身：解码出给定的帧；未开启录像时录像调度不会读取其他字段。"""
    from types import SimpleNamespace
    return SimpleNamespace(stream=SimpleNamespace(type='video'), decode=lambda: [frame], size=1,
                           dts=None, pts=None, time_base=None, is_keyframe=False)


class ControllerFixture(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory(); self.addCleanup(self.folder.cleanup)
        self.settings = QSettings(self.folder.name + '/test.ini', QSettings.Format.IniFormat)
        self.now = 0
        self.api = Mock(); self.api.base_url = 'https://test.invalid/api/bedside-monitor'
        self.worker = ManualWorker(); self.store = SessionStore(Vault())
        self.c = Controller(self.api, self.settings, self.store, clock=lambda: self.now,
                            worker=self.worker, channel_factory=FakeChannel, ip_resolver=lambda _: '192.168.1.20')
        self.addCleanup(self.c.timer.stop)
    def tag(self, kind):
        return next((t for t, v in self.c.pending.items() if v['kind'] == kind), None)
    def complete(self, kind, data):
        self.worker.result.emit(self.tag(kind), data)
    def login(self):
        self.c.login('code'); self.complete('login', {'token': 'one', 'profile': {'id': 1}, 'claims': [claim()]})
class AuditControllerTests(ControllerFixture):
    def test_offline_restore_retries_with_bounded_backoff_and_recovers(self):
        self.store.save_session('code', 'old'); self.c.restore()
        for wait in (2, 4, 8, 16, 30, 30):
            self.worker.failure.emit(self.tag('login'), ApiError())
            self.assertTrue(self.c.timer.isActive())
            self.now += wait - .1; self.c.tick(); self.assertIsNone(self.tag('login'))
            self.now += .1; self.c.tick(); self.assertIsNotNone(self.tag('login'))
        self.complete('login', {'token': 'restored', 'profile': {'id': 1}})
        self.assertTrue(self.c.logged_in)
    def test_manual_new_login_ignores_previous_success(self):
        self.c.login('old-code'); old = self.tag('login'); self.c.login('new-code')
        self.worker.result.emit(old, {'token': 'stale', 'profile': {'id': 1}})
        self.assertFalse(self.c.logged_in)
        self.complete('login', {'token': 'new', 'profile': {'id': 2}})
        self.assertEqual(self.c.profile['id'], 2)
    def test_logout_stops_restore_retry_and_old_login_reply(self):
        self.c.login('code'); old = self.tag('login'); self.c.logout()
        self.worker.result.emit(old, {'token': 'stale', 'profile': {'id': 1}})
        self.now += 100; self.c.tick()
        self.assertFalse(self.c.logged_in); self.assertIsNone(self.tag('login'))
    def test_permanent_login_refusal_stops_retries(self):
        self.c.login('bad'); self.worker.failure.emit(self.tag('login'), ApiError('INVALID_AUTH_CODE', 403))
        self.now += 100; self.c.tick()
        self.assertIsNone(self.tag('login')); self.assertFalse(self.c.timer.isActive())
    def test_http_renewal_runs_while_websocket_is_half_open(self):
        self.login(); self.complete('heartbeat', {'claims': [claim()]}); self.c.channel.online = True
        self.now = 10; self.c.tick()
        self.assertIsNotNone(self.tag('heartbeat'), 'HTTP must renew before the 30-second lease even while WS looks online')
    def test_unexpected_release_persists_until_bed_is_explicitly_reclaimed(self):
        self.login(); losses = []; self.c.lost_claims_changed.connect(losses.append)
        self.c._claims([claim(status=0, grant_state='released')])
        self.assertTrue(losses and losses[-1], 'lost monitoring must be visible in the (closable) red bar')
        self.assertNotIn(7, self.c.claims)
        self.c.tick(); self.c._claims([])
        self.assertIn(7, self.c.lost_claims)
        self.assertFalse(any(v['kind'].startswith('claim:') for v in self.c.pending.values()))
        self.c._claims([claim(id=8, claim_id=8)])
        self.assertFalse(self.c.lost_claims)
    def test_intentional_release_does_not_raise_lost_monitoring_warning(self):
        self.login(); self.c.release(7)
        self.c._claims([claim(status=0, grant_state='released')])
        self.assertFalse(getattr(self.c, 'lost_claims', {}))
    def test_replaced_instance_cannot_delete_newer_saved_session(self):
        self.login(); self.store.save_session('code', 'new-instance')
        self.c._replaced()
        self.assertEqual(self.store.load_session()['token'], 'new-instance')
    def test_old_http_heartbeat_cannot_replace_new_revision(self):
        self.login(); self.c._claims([claim(revision='b' * 32, password='NewP1234NewP5678')])
        self.complete('heartbeat', {'claims': [claim()]})
        self.assertEqual(self.c.claims[7]['revision'], 'b' * 32)

class UiFixture(unittest.TestCase):
    def setUp(self):
        self.base = ControllerFixture(); self.base.setUp(); self.addCleanup(self.base.doCleanups)
        self.c = self.base.c
        self.window = BedsideWindow(self.c, self.base.settings, decoder_factory=PreviewDecoder)
        self.window.show(); APP.processEvents(); self.addCleanup(self.cleanup)
    def login_and_play(self):
        """既有画面/音频测试显式打开认领床位；启动规则由按需播放专项覆盖。"""
        self.base.login()
        for tile in self.window.tiles.values(): tile.play_video()
        APP.processEvents()

    def cleanup(self):
        for tile in self.window.tiles.values():
            tile.want_video = False; tile.active_url = ''; tile.stop_decoder()
        APP.processEvents(); self.window.close_allowed = True; self.window.close(); self.window.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete); APP.processEvents()
class AuditUiTests(UiFixture):
    def test_heartbeat_does_not_overwrite_reconnecting_decoder_status(self):
        self.login_and_play(); tile = self.window.tiles[7]
        tile.recovering('画面中断，正在重新连接…')
        self.c._claims([claim()])
        self.assertIn('重新连接', tile.status.text())
        tile.render()
        self.assertIsNone(tile.surface._image, 'reconnecting must not redisplay a pending old frame')
    def test_invalid_credentials_and_unknown_grant_are_unavailable(self):
        for row in (claim(password='bad'), claim(grant_state='unknown'), claim(grant_state=None)):
            self.assertTrue(unavailable(row))
            tile = Tile(self.c, 7, decoder_factory=PreviewDecoder); tile.set_claim(row, {})
            self.assertNotIn('实时画面', tile.status.text()); self.assertIsNone(tile.decoder)
            tile.render_timer.stop(); tile.deleteLater()
    def test_released_claim_has_persistent_prominent_reason(self):
        self.login_and_play(); self.c._claims([claim(status=0, grant_state='released')]); APP.processEvents()
        self.assertNotIn(7, self.window.tiles)
        self.assertFalse(self.window.claim_notice.isHidden())
        self.assertIn('释放', self.window.claim_notice.text())
        self.window.show_notice('其他临时消息')
        self.assertIn('释放', self.window.claim_notice.text())
    def test_new_alarm_stays_in_list_and_opens_correct_bed_without_popup(self):
        self.login_and_play(); self.c._claims([claim(id=8, claim_id=8, bed_id=11)])
        self.c._alerts([{'bed_id': 10, 'call': {'show': True, 'record_id': 1}}])
        self.c._alerts([{'bed_id': 11, 'call': {'show': True, 'record_id': 2}}])
        APP.processEvents()
        self.assertIsNone(getattr(self.window,'alarm_popup',None))
        tile = self.window.tiles[8]; tile.want_video = False
        item=next(self.window.alarm_list.item(i) for i in range(self.window.alarm_list.count())
                  if self.window.alarm_list.item(i).data(Qt.ItemDataRole.UserRole)==11)
        self.window.open_alarm(item)
        self.assertTrue(tile.want_video, 'right-hand alarm must open its bed')
    def test_highlight_expires_and_retired_widget_reference_is_removed(self):
        self.login_and_play(); tile = self.window.tiles[7]
        self.window.open_alarm_bed(10)
        self.assertTrue(tile.styleSheet())
        self.assertTrue(tile.highlight_timer.isActive())
        tile.highlight_timer.timeout.emit(); self.assertFalse(tile.styleSheet())
        self.c._claims([claim(status=0, grant_state='released')])
        APP.processEvents(); QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        self.assertFalse(self.window.retired_tiles)
    def test_system_session_end_does_not_prompt_fullscreen_password(self):
        from bedside_monitor.app import allow_session_quit
        from test_session_quit import FakeApp
        self.login_and_play(); self.window.showFullScreen(); fake = FakeApp()
        allow_session_quit(fake, self.window)
        with patch('bedside_monitor.app.request_unlock', side_effect=AssertionError('must not block shutdown')):
            fake.commitDataRequest.emit(None)
            self.assertTrue(self.window.quitting)
            self.assertIsNotNone(self.base.tag('quit'))

class AdditionalControllerTests(ControllerFixture):
    def test_relogin_snapshot_reports_expired_claims(self):
        self.login(); self.c.login('code')
        self.complete('login', {'token': 'two', 'profile': {'id': 1}, 'claims': []})
        self.assertIn(7, self.c.lost_claims)
    def test_expired_status_stops_monitoring_with_reason(self):
        self.login(); self.c._claims([claim(status='expired')])
        self.assertNotIn(7, self.c.claims)
        self.assertIn(7, self.c.lost_claims)
    def test_generic_forbidden_login_is_not_retried_forever(self):
        self.c.login('code'); self.worker.failure.emit(self.tag('login'), ApiError(status=403))
        self.now = 100; self.c.tick()
        self.assertIsNone(self.tag('login'))
    def test_malformed_rtsp_url_is_visible_unavailability_not_ui_exception(self):
        self.assertTrue(unavailable(claim(rtsp_url='rtsp://[broken')))

class DecoderAuditTests(unittest.TestCase):
    def test_eof_clears_pending_frame_before_reconnect_notice(self):
        from bedside_monitor.video import BedsideDecoder
        import av
        from types import SimpleNamespace
        d = BedsideDecoder('rtsp://example.invalid/live')
        frame = av.VideoFrame(32, 32, 'yuv420p')
        codec = SimpleNamespace(thread_count=0, skip_frame='DEFAULT', flags=0)
        source = Mock(); source.__enter__ = Mock(return_value=source); source.__exit__ = Mock(return_value=False)
        source.streams.video = [SimpleNamespace(thread_type='', codec_context=codec)]
        source.demux.return_value = [video_packet(frame)]   # 解码器始终按包读取（录像开关随时生效）
        notices, pending_frames = [], []
        def recovery(text):
            notices.append(text)
            pending_frames.append(d.take_frame())
            d.cancel.set()
        d.recovering.connect(recovery)
        # Never block if broken code silently reaches its reconnect delay.
        with patch('bedside_monitor.video.av.open', return_value=source), patch.object(d.cancel, 'wait', return_value=True):
            d.run()
        self.assertTrue(notices, 'EOF must visibly enter reconnect state')
        self.assertEqual(pending_frames, [None], 'EOF must never leave a stale frame')
    def test_lag_reconnect_cooldown_survives_reopened_stream(self):
        from bedside_monitor.video import BedsideDecoder
        import av
        from fractions import Fraction
        from types import SimpleNamespace
        d = BedsideDecoder('rtsp://example.invalid/live')
        opened = []; observed = []
        def frame(pts):
            f = av.VideoFrame(32, 32, 'yuv420p'); f.pts = pts; f.time_base = Fraction(1, 10); return f
        def source(*args, **kwargs):
            opened.append(True)
            if len(opened) > 2:
                d.cancel.set()
            codec = SimpleNamespace(thread_count=0, skip_frame='DEFAULT', flags=0)
            src = Mock(); src.__enter__ = Mock(return_value=src); src.__exit__ = Mock(return_value=False)
            src.streams.video = [SimpleNamespace(thread_type='', codec_context=codec)]
            if len(opened) == 1:
                src.demux.return_value = [video_packet(frame(0)), video_packet(frame(1))]
            else:
                def frames():
                    yield video_packet(frame(0))
                    yield video_packet(frame(1))
                    observed.append('second-session-third-frame'); d.cancel.set()
                src.demux.side_effect = lambda *_: frames()
            return src
        with patch('bedside_monitor.video.av.open', side_effect=source), \
             patch('bedside_monitor.video.time.monotonic', side_effect=[0, 3, 4, 7]), \
             patch.object(d.cancel, 'wait', return_value=False):
            d.run()
        self.assertEqual(len(opened), 2)
        self.assertEqual(observed, ['second-session-third-frame'])

class LifecycleAuditTests(UiFixture):
    def test_relogin_does_not_keep_green_realtime_connection_label(self):
        self.login_and_play(); self.window.connection_changed(True)
        self.c._denied('INVALID_TOKEN')
        self.assertNotIn('● 实时连接', self.window.connection.text())
        self.assertIn('登录', self.window.connection.text())

    def test_old_decoder_frames_and_ready_cannot_cross_credential_rotation(self):
        self.login_and_play(); tile = self.window.tiles[7]; old = tile.decoder
        self.c._claims([claim(revision='b' * 32, password='NewP1234NewP5678')])
        old.ready.emit('OLD LIVE')
        tile.render()
        self.assertNotEqual(tile.status.text(), 'OLD LIVE')
        self.assertIsNone(tile.surface._image)
    def test_unknown_grant_after_valid_claim_does_not_keep_merged_password_playing(self):
        self.login_and_play(); row = claim(); row.pop('grant_state')
        self.c._claims([row]); APP.processEvents()
        self.assertFalse(self.window.tiles[7].active_url)

class InstanceAuditTests(unittest.TestCase):
    def test_second_process_cannot_take_workstation_lock(self):
        import subprocess, sys
        from bedside_monitor.app import instance_lock
        with tempfile.TemporaryDirectory() as folder:
            path = folder + '/instance.lock'; lock = instance_lock(path)
            self.assertIsNotNone(lock)
            code = 'from bedside_monitor.app import instance_lock; import sys; sys.exit(1 if instance_lock(sys.argv[1]) else 0)'
            result = subprocess.run([sys.executable, '-c', code, path], capture_output=True, timeout=10)
            self.assertEqual(result.returncode, 0, result.stderr)
            lock.unlock()
            recovered = instance_lock(path); self.assertIsNotNone(recovered); recovered.unlock()

class StaleResponseTests(ControllerFixture):
    def test_old_channel_cannot_revoke_new_login(self):
        self.login(); old = self.c.channel; self.c.login('code')
        self.complete('login', {'token': 'two', 'profile': {'id': 1}, 'claims': [claim()]})
        old.message.emit({'type': 'revoked', 'failure_code': 'PROFILE_DISABLED'})
        self.assertTrue(self.c.logged_in)
        self.assertEqual(self.c.token, 'two')
    def test_stale_detail_not_found_cannot_drop_new_revision(self):
        self.login(); self.c.refresh_claim(7); tag = self.tag('detail:7')
        self.c._claims([claim(revision='b' * 32, password='NewP1234NewP5678')])
        self.worker.failure.emit(tag, ApiError('CLAIM_NOT_FOUND', 404))
        self.assertIn(7, self.c.claims)

class RenewalSchedulingTests(unittest.TestCase):
    def test_slow_beds_request_cannot_block_renewal_or_exit_release(self):
        import threading
        import time
        class Api:
            base_url = 'https://test.invalid/api/bedside-monitor'
            def __init__(self):
                self.block = threading.Event(); self.beds_started = threading.Event()
                self.renewed = threading.Event(); self.released = threading.Event()
            def login(self, *_): return {'token': 'one', 'profile': {'id': 1}, 'claims': [claim()]}
            def beds(self, *_): self.beds_started.set(); self.block.wait(4); return {'beds': []}
            def heartbeat(self, *_): self.renewed.set(); return {'claims': [claim()]}
            def alerts(self, *_): return {'alerts': []}
            def claim_detail(self, *_): return claim()
            def release_all(self, *_): self.released.set(); return {}
            def close(self): pass
        def until(predicate):
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline:
                APP.processEvents()
                if predicate(): return True
                time.sleep(.005)
            return False
        with tempfile.TemporaryDirectory() as folder:
            api = Api(); now = [0]
            c = Controller(api, QSettings(folder + '/test.ini', QSettings.Format.IniFormat), SessionStore(Vault()),
                           clock=lambda: now[0], channel_factory=FakeChannel, ip_resolver=lambda _: '192.168.1.20')
            try:
                c.login('code')
                self.assertTrue(until(lambda: api.beds_started.is_set() and api.renewed.is_set()))
                self.assertTrue(until(lambda: not any(v['kind'] == 'heartbeat' for v in c.pending.values())))
                api.renewed.clear(); c.channel.online = True; now[0] = 10; c.tick()
                self.assertTrue(until(api.renewed.is_set), 'renewal cannot wait behind a stalled bed list')
                self.assertFalse(api.block.is_set())
                c.shutdown()
                self.assertTrue(until(api.released.is_set), 'exit release must use the independent queue')
            finally:
                api.block.set()
                c.shutdown()
                self.assertTrue(until(lambda: not any(w and w.isRunning() for w in (c.worker, c.renewal_worker, c.exit_worker))))
                c.timer.stop(); c.deleteLater(); APP.processEvents()

class ReauthenticationTests(ControllerFixture):
    def test_token_expiry_keeps_bed_metadata_to_explain_lost_claim_after_relogin(self):
        self.login(); self.c._denied('INVALID_TOKEN')
        self.complete('login', {'token': 'two', 'profile': {'id': 1}, 'claims': []})
        self.assertIn(7, self.c.lost_claims)

class SnapshotSafetyTests(ControllerFixture):
    def test_old_heartbeat_release_cannot_drop_new_revision(self):
        self.login(); self.c._claims([claim(revision='b' * 32, password='NewP1234NewP5678')])
        self.complete('heartbeat', {'claims': [claim(status=0, grant_state='released')]})
        self.assertIn(7, self.c.claims)
    def test_malformed_relogin_claim_id_is_ignored(self):
        self.c.login('code')
        self.c._result(self.tag('login'), {'token': 'one', 'profile': {'id': 1}, 'claims': [claim(id='bad', claim_id='bad')]})
        self.assertFalse(self.c.claims)
        self.assertTrue(self.c.timer.isActive())

class LeaseReasonTests(unittest.TestCase):
    def test_expired_or_invalid_device_lease_never_appears_live(self):
        for field in ('grant_error', 'reason', 'video_unavailable_reason'):
            for reason in ('lease_expired', 'invalid_lease'):
                row = claim(**{field: reason})
                self.assertTrue(unavailable(row), (field, reason))
                from bedside_monitor.state import playback_url
                self.assertFalse(playback_url(row), (field, reason))

class ShutdownQueueTests(unittest.TestCase):
    def test_exit_starts_release_even_when_a_renewal_request_is_stalled(self):
        import threading
        import time
        class Api:
            base_url = 'https://test.invalid/api/bedside-monitor'
            def __init__(self):
                self.block = threading.Event(); self.renewing = threading.Event(); self.released = threading.Event()
            def login(self, *_): return {'token': 'one', 'profile': {'id': 1}, 'claims': [claim()]}
            def beds(self, *_): return {'beds': []}
            def heartbeat(self, *_): self.renewing.set(); self.block.wait(3); return {'claims': [claim()]}
            def alerts(self, *_): return {'alerts': []}
            def claim_detail(self, *_): return claim()
            def release_all(self, *_): self.released.set(); return {}
            def close(self): pass
        def until(predicate, seconds=1):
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
            try:
                c.login('code'); self.assertTrue(until(api.renewing.is_set))
                c.shutdown()
                self.assertTrue(until(api.released.is_set), 'shutdown must attempt release without waiting for in-flight renewal')
            finally:
                api.block.set(); c.shutdown()
                until(lambda: not any(w and w.isRunning() for w in (c.worker, c.renewal_worker, c.exit_worker)), 4)
                c.timer.stop(); c.deleteLater(); APP.processEvents()


NETWORK_TEXT = '无法连接机构服务，正在尝试恢复，请检查网络。'


class NetworkNoticeTests(UiFixture):
    def fail_network(self, kind='alerts'):
        self.login_and_play()
        self.c._request(kind, self.c.client.alerts, ('one',), 3)
        self.worker_fail(kind)
    def worker_fail(self, kind, error=None):
        self.base.worker.failure.emit(self.base.tag(kind), error or ApiError(message=NETWORK_TEXT, network=True))
    def succeed(self, kind):
        self.base.worker.result.emit(self.base.tag(kind), {})
    def test_network_notice_hides_after_later_success(self):
        self.fail_network()
        self.assertFalse(self.window.notice.isHidden()); self.assertEqual(self.window.notice.text(), NETWORK_TEXT)
        self.c._request('alerts', self.c.client.alerts, ('one',), 3)
        self.succeed('alerts')
        self.assertTrue(self.window.notice.isHidden())
    def test_network_notice_hides_when_realtime_channel_online(self):
        self.fail_network()
        self.c._online(True)
        self.assertTrue(self.window.notice.isHidden())
    def test_network_notice_stays_while_failures_continue(self):
        self.fail_network()
        for _ in range(3):
            self.c._request('alerts', self.c.client.alerts, ('one',), 3)
            self.worker_fail('alerts')
            self.assertFalse(self.window.notice.isHidden()); self.assertEqual(self.window.notice.text(), NETWORK_TEXT)
    def test_other_notice_is_not_hidden_by_successful_request(self):
        self.fail_network()
        self.window.show_notice('暂未收到释放确认，关闭后认领会在心跳超时后自动释放。')
        self.c._request('alerts', self.c.client.alerts, ('one',), 3)
        self.succeed('alerts')
        self.assertFalse(self.window.notice.isHidden())
        self.assertIn('释放确认', self.window.notice.text())
    def test_non_network_failure_is_not_tracked_as_network(self):
        self.login_and_play()
        self.c._request('alerts', self.c.client.alerts, ('one',), 3)
        self.worker_fail('alerts', ApiError(message='机构服务返回异常，请稍后重试。'))
        self.assertFalse(self.window.notice.isHidden())
        self.c._request('alerts', self.c.client.alerts, ('one',), 3)
        self.succeed('alerts')
        self.assertFalse(self.window.notice.isHidden())


class SearchBoxTests(UiFixture):
    def test_search_has_single_icon_action_and_clear_button_for_both_themes(self):
        for theme in ('dark', 'light', 'dark'):
            self.window.apply_theme(theme); APP.processEvents()
            search = self.window.search
            self.assertEqual(search.actions(), [self.window.search_action])
            self.assertFalse(self.window.search_action.icon().isNull())
            self.assertTrue(search.isClearButtonEnabled())
            button = search.findChildren(QToolButton)[-1]
            self.assertLessEqual(abs(button.geometry().center().y() - search.rect().center().y()), 1)


class AlarmCardRebuildTests(UiFixture):
    def cards(self):
        lst = self.window.alarm_list
        return [lst.itemWidget(lst.item(i)) for i in range(lst.count())]
    def raise_alarm(self, record_id=1):
        self.login_and_play(); self.c._claims([claim(id=8, claim_id=8, bed_id=11)])
        self.c._alerts([{'bed_id': 11, 'call': {'show': True, 'record_id': record_id}}]); APP.processEvents()
        return self.cards()
    def test_identical_snapshots_keep_same_card_objects(self):
        first = self.raise_alarm(); self.assertTrue(first)
        self.window.alerts_changed(self.c.alerts); self.window.alerts_changed(self.c.alerts)
        self.assertEqual(self.cards(), first)
        self.assertEqual(self.window.alarm_count.text(), '1')
    def test_changed_alarm_rebuilds_cards(self):
        first = self.raise_alarm()
        self.c._alerts([{'bed_id': 11, 'call': {'show': True, 'record_id': 1}, 'room_call': {'show': True, 'record_id': 3}}])
        self.window.alerts_changed(self.c.alerts)
        now = self.cards()
        self.assertNotEqual(now, first)
        self.assertTrue(all(c not in first for c in now))
    def test_theme_switch_rebuilds_cards(self):
        first = self.raise_alarm()
        self.window.apply_theme('light' if self.window.theme == 'dark' else 'dark')
        now = self.cards()
        self.assertEqual(len(now), len(first))
        self.assertTrue(all(c not in first for c in now))


class SettingsMenuToggleTests(UiFixture):
    """设置菜单里的勾选项必须真正写入设置（PySide6 triggered 连 setChecked 会落到无参重载而失效）。"""

    def menu_action(self, text):
        return next(a for a in self.window.settings_menu.actions() if a.text() == text)

    def test_start_fullscreen_menu_saves_both_ways(self):
        self.login_and_play()
        action = self.menu_action('启动时全屏')
        action.trigger(); APP.processEvents()
        self.assertTrue(self.window.auto_fullscreen.isChecked())
        self.assertEqual(str(self.window.settings.value('start_fullscreen')).lower(), 'true')
        action.trigger(); APP.processEvents()
        self.assertFalse(self.window.auto_fullscreen.isChecked())
        self.assertEqual(str(self.window.settings.value('start_fullscreen')).lower(), 'false')
        self.assertFalse(action.isChecked())

    def test_autostart_menu_reaches_checkbox(self):
        self.login_and_play()
        self.window.autostart = Mock()
        self.window.autostart.enable.return_value = True
        self.window.autostart.disable.return_value = True
        action = self.menu_action('开机启动')
        action.trigger(); APP.processEvents()
        self.assertTrue(self.window.auto.isChecked())
        self.window.autostart.enable.assert_called_once()
        self.assertEqual(str(self.window.settings.value('autostart')).lower(), 'true')
        action.trigger(); APP.processEvents()
        self.assertFalse(self.window.auto.isChecked())
        self.window.autostart.disable.assert_called_once()
