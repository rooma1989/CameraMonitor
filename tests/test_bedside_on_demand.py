"""按需播放：真实窗口、内存会话和合成解码器，不接触本机登录与真实设备。"""
import unittest
from unittest.mock import patch
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QPushButton
from bedside_monitor.app import BedsideWindow
from bedside_monitor.attention import ALARM_TYPES
from test_bedside_audit_fixes import ControllerFixture, APP
from test_bedside_attention import TestAudioOutput, event
from test_bedside_monitor import claim
from test_bedside_ui import PreviewDecoder


class OnDemandPlaybackTests(unittest.TestCase):
    def setUp(self):
        audio = patch('bedside_monitor.app.AudioOutput', TestAudioOutput)
        audio.start(); self.addCleanup(audio.stop)
        self.base = ControllerFixture('runTest'); self.base.setUp()
        self.addCleanup(self.base.doCleanups)
        self.c = self.base.c
        self.w = self.make_window()
        self.base.login()
        self.c.beds = [dict(bed_id=10, room_name='201', bed_name='1床', elder_name='测试甲', device={'online': True}),
                       dict(bed_id=11, room_name='201', bed_name='2床', elder_name='测试乙', device={'online': True})]
        self.c._claims([claim(id=8, claim_id=8, bed_id=11)])
        self.c.beds_changed.emit(self.c.beds)
        self.w.show(); APP.processEvents()

    def make_window(self):
        w = BedsideWindow(self.c, self.base.settings, decoder_factory=PreviewDecoder)
        self.addCleanup(lambda: self.close_window(w))
        return w

    def close_window(self, w):
        for t in w.tiles.values():
            t.active_url = ''; t.stop_decoder()
        APP.processEvents()
        w.close_allowed = True; w.close(); w.deleteLater(); APP.processEvents()

    def send(self, *rows):
        self.c._alerts(list(rows), replace=True); APP.processEvents()

    def alarm(self, bed_id=10, alarm_type='alarmLeftBed', identity=10):
        return dict(bed_id=bed_id, bed_band=dict(show=True, alarm_id=identity, alarm_short_name=ALARM_TYPES[alarm_type]),
                    focus_events=[event('bed_band', identity, identity * 100, alarm_type)])

    def test_login_and_claim_restore_do_not_start_or_show_video(self):
        self.assertEqual(len(self.w.tiles), 2)
        self.assertTrue(all(not t.want_video and t.decoder is None and t.isHidden() for t in self.w.tiles.values()))
        self.assertFalse(self.w.empty.isHidden())
        self.assertTrue(self.w.scroll.isHidden())
        for _ in range(3): self.c._emit_claims(); APP.processEvents()
        self.assertTrue(all(t.decoder is None for t in self.w.tiles.values()))

    def test_manual_view_starts_only_the_chosen_bed_and_marks_its_source(self):
        self.w.open_alarm_bed(10); APP.processEvents()
        self.assertTrue(self.w.tiles[7].want_video)
        self.assertFalse(self.w.tiles[8].want_video)
        self.assertIn('手动播放', self.w.tiles[7].source_label.text())
        self.assertFalse(self.w.tiles[7].isHidden())
        self.assertTrue(self.w.tiles[8].isHidden())

    def test_left_play_button_is_explicit_and_checking_claim_is_not_play(self):
        button = next((b for b in self.w.findChildren(QPushButton) if b.text() == '播放选中床位'), None)
        self.assertIsNotNone(button, '左侧必须有明确的手动播放入口')
        self.w.bed_list.setCurrentRow(0); APP.processEvents()
        self.assertFalse(any(t.want_video for t in self.w.tiles.values()))
        self.assertTrue(button.isEnabled())
        button.click(); APP.processEvents()
        self.assertTrue(self.w.tiles[7].want_video)
        self.assertFalse(self.w.tiles[8].want_video)

    def test_new_claim_checkbox_subscribes_without_opening_video(self):
        self.c.beds.append(dict(bed_id=12, room_name='202', bed_name='1床',
                                device={'online': True}, claim={'state': 'free'}))
        self.c.beds_changed.emit(self.c.beds); APP.processEvents()
        item = next(self.w.bed_list.item(i) for i in range(self.w.bed_list.count())
                    if self.w.bed_list.item(i).data(Qt.ItemDataRole.UserRole)['bed_id'] == 12)
        item.setCheckState(Qt.CheckState.Checked); APP.processEvents()
        self.assertIsNotNone(self.base.tag('claim:12'))
        self.base.complete('claim:12', claim(id=9, claim_id=9, bed_id=12)); APP.processEvents()
        self.assertIn(9, self.w.tiles)
        self.assertFalse(self.w.tiles[9].want_video)
        self.assertIsNone(self.w.tiles[9].decoder)
        self.assertTrue(self.w.tiles[9].isHidden())

    def test_real_double_click_event_opens_only_the_clicked_owned_bed(self):
        from PySide6.QtTest import QTest
        item = self.w.bed_list.item(0)
        point = self.w.bed_list.visualItemRect(item).center()
        QTest.mouseClick(self.w.bed_list.viewport(), Qt.MouseButton.LeftButton, pos=point)
        self.assertFalse(any(tile.want_video for tile in self.w.tiles.values()))
        QTest.mouseDClick(self.w.bed_list.viewport(), Qt.MouseButton.LeftButton, pos=point)
        APP.processEvents()
        self.assertTrue(self.w.tiles[7].want_video)
        self.assertFalse(self.w.tiles[8].want_video)
        self.assertIn('手动播放', self.w.tiles[7].source_label.text())

    def test_excluded_left_bed_alert_only_shows_alarm_and_never_opens_stream(self):
        self.w.sleep_auto_action.trigger()
        self.w.alarm_type_actions['alarmLeftBed'].trigger()
        self.send(self.alarm())
        self.assertEqual(self.w.alarm_list.count(), 1)
        self.assertTrue(self.w.tiles[7].property('alarm'))
        self.assertFalse(any(t.want_video for t in self.w.tiles.values()))
        self.assertFalse(self.w.empty.isHidden())

    def test_mouse_menu_path_applies_alarm_type_filter(self):
        from PySide6.QtTest import QTest
        from PySide6.QtCore import QTimer
        def use_menu(select):
            errors = []
            timer, watchdog = QTimer(self.w), QTimer(self.w)
            timer.setSingleShot(True); watchdog.setSingleShot(True)
            watchdog.timeout.connect(self.w.settings_menu.close)
            def selecting():
                try:
                    self.assertTrue(self.w.settings_menu.isVisible())
                    select()
                except BaseException as failure:
                    errors.append(failure); self.w.settings_menu.close()
            timer.timeout.connect(selecting)
            # InstantPopup executes a nested event loop during the press.
            timer.start(0); watchdog.start(3000)
            QTest.mouseClick(self.w.settings_button, Qt.MouseButton.LeftButton)
            timer.stop(); watchdog.stop(); timer.deleteLater(); watchdog.deleteLater()
            APP.processEvents()
            if errors: raise errors[0]
        use_menu(lambda: QTest.mouseClick(self.w.settings_menu, Qt.MouseButton.LeftButton,
                 pos=self.w.settings_menu.actionGeometry(self.w.sleep_auto_action).center()))
        self.assertTrue(self.w.attention.sleep_auto)
        type_action = next(a for a in self.w.settings_menu.actions()
                           if a.text() == '自动播放视频的床带报警类型')
        def select_left_bed():
            self.w.settings_menu.setActiveAction(type_action)
            QTest.keyClick(self.w.settings_menu, Qt.Key.Key_Right)
            submenu = type_action.menu()
            self.assertTrue(submenu.isVisible())
            action = self.w.alarm_type_actions['alarmLeftBed']
            QTest.mouseClick(submenu, Qt.MouseButton.LeftButton,
                             pos=submenu.actionGeometry(action).center())
        use_menu(select_left_bed)
        self.assertNotIn('alarmLeftBed', self.w.attention.types)
        self.send(self.alarm())
        self.assertFalse(self.w.tiles[7].want_video)
        self.assertEqual(self.w.alarm_list.count(), 1)
        use_menu(select_left_bed)
        self.assertTrue(self.w.tiles[7].want_video)
        self.assertIn('报警自动播放 · 离床', self.w.tiles[7].source_label.text())

    def test_selected_alarm_adds_video_without_hiding_manual_video_or_locking_layout(self):
        self.w.choose_columns(4)
        self.w.open_alarm_bed(10)
        self.w.sleep_auto_action.trigger()
        self.send(self.alarm(11, 'alarmSitup', 11))
        self.assertTrue(all(t.want_video and not t.isHidden() for t in self.w.tiles.values()))
        self.assertTrue(all(b.isEnabled() for b in self.w.column_buttons.values()))
        self.assertEqual(self.w.columns.currentText(), '4')
        self.assertIn('手动播放', self.w.tiles[7].source_label.text())
        self.assertIn('报警自动播放', self.w.tiles[8].source_label.text())
        self.assertIn('坐起', self.w.tiles[8].source_label.text())

    def test_all_matching_beds_play_together(self):
        self.w.sleep_auto_action.trigger()
        self.send(self.alarm(), self.alarm(11, 'alarmSitup', 11))
        self.assertTrue(all(t.want_video and not t.isHidden() for t in self.w.tiles.values()))
        self.assertEqual(self.w.grid.count(), 2)

    def test_new_alarm_updates_source_without_restarting_playing_video(self):
        self.w.sleep_auto_action.trigger()
        self.send(self.alarm())
        decoder = self.w.tiles[7].decoder
        self.send(self.alarm(alarm_type='alarmSitup', identity=12))
        self.assertIn('坐起', self.w.tiles[7].source_label.text())
        self.assertIs(self.w.tiles[7].decoder, decoder)

    def test_alarm_clear_does_not_rewind_user_scrolling(self):
        self.c._claims([claim(id=7+i, claim_id=7+i, bed_id=10+i) for i in range(8)], replace=True)
        for tile in self.w.tiles.values(): tile.play_video()
        self.w.choose_columns(1)
        for _ in range(3): APP.processEvents()
        bar = self.w.scroll.verticalScrollBar()
        bar.setValue(150)
        self.w.sleep_auto_action.trigger(); self.send(self.alarm())
        bar.setValue(350)
        self.assertEqual(bar.value(), 350)
        self.send()
        for _ in range(3): APP.processEvents()
        self.assertEqual(bar.value(), 350)

    def test_manual_stop_hides_card_and_same_event_does_not_reopen_it(self):
        self.w.sleep_auto_action.trigger()
        row = self.alarm()
        self.send(row)
        self.w.tiles[7].stop_video(); APP.processEvents()
        for _ in range(3): self.send(row); self.c._emit_claims(); APP.processEvents()
        self.assertFalse(self.w.tiles[7].want_video)
        self.assertTrue(self.w.tiles[7].isHidden())
        self.assertEqual(self.w.alarm_list.count(), 1)
        self.send(self.alarm(identity=12))
        self.assertTrue(self.w.tiles[7].want_video)

    def test_stopped_event_does_not_reopen_after_newer_event_or_empty_snapshot(self):
        self.w.sleep_auto_action.trigger()
        original = self.alarm(identity=10)
        self.send(original); self.w.tiles[7].stop_video()
        self.send(self.alarm(identity=11)); self.w.tiles[7].stop_video()
        self.send(original)
        self.assertFalse(self.w.tiles[7].want_video)
        self.send(); self.send(original)
        self.assertFalse(self.w.tiles[7].want_video)
        self.w.sleep_auto_action.trigger(); self.w.sleep_auto_action.trigger()
        self.assertTrue(self.w.tiles[7].want_video, '主动重新开启自动播放设置时允许接通当前有效报警')

    def test_only_reenabling_the_matching_type_resets_stopped_event(self):
        self.w.sleep_auto_action.trigger(); self.send(self.alarm())
        self.w.tiles[7].stop_video()
        self.w.call_auto_action.trigger(); self.w.default_audio_action.trigger()
        self.w.alarm_type_actions['alarmSitup'].trigger()
        self.w.alarm_type_actions['alarmSitup'].trigger()
        self.assertFalse(self.w.tiles[7].want_video)
        self.w.alarm_type_actions['alarmLeftBed'].trigger()
        self.w.alarm_type_actions['alarmLeftBed'].trigger()
        self.assertTrue(self.w.tiles[7].want_video)

    def test_alarm_batch_does_not_start_audio_on_the_non_target_bed(self):
        started = []
        class CountingDecoder(PreviewDecoder):
            def start(self):
                started.append(self.parent().cid)
                super().start()
        for tile in self.w.tiles.values(): tile.decoder_factory = CountingDecoder
        self.w.default_audio_action.trigger(); self.w.sleep_auto_action.trigger()
        self.send(self.alarm(identity=10), self.alarm(11, 'alarmSitup', 11))
        for _ in range(4): APP.processEvents()
        self.assertEqual(started.count(7), 1, '非收听目标床不能因同批报警的音频切换而重启视频')
        self.assertIsNone(self.w.tiles[7].audio_output)
        self.assertFalse(self.w.tiles[7].want_audio)
        self.assertTrue(self.w.tiles[8].want_audio)

    def test_four_columns_leave_video_space_between_status_strips(self):
        self.c._claims([claim(id=7+i, claim_id=7+i, bed_id=10+i) for i in range(4)], replace=True)
        for tile in self.w.tiles.values(): tile.play_video()
        self.w.resize(1280, 720); self.w.choose_columns(4)
        for _ in range(4): APP.processEvents()
        for tile in self.w.tiles.values():
            header_bottom = tile.header_strip.mapTo(tile, tile.header_strip.rect().bottomLeft()).y()
            footer = tile.status.parentWidget()
            footer_top = footer.mapTo(tile, footer.rect().topLeft()).y()
            self.assertGreater(footer_top - header_bottom, 40, '来源提示不能占满视频的净显示区域')

    def test_new_session_does_not_restore_manual_playback(self):
        self.w.open_alarm_bed(10)
        w2 = self.make_window(); w2.show()
        self.c._emit_claims(); APP.processEvents()
        self.assertTrue(all(not t.want_video and t.decoder is None for t in w2.tiles.values()))
        self.assertFalse(w2.empty.isHidden())

    def test_current_matching_alarm_on_session_restore_can_open_video(self):
        self.w.sleep_auto_action.trigger()
        self.send(self.alarm())
        w2 = self.make_window(); w2.show()
        self.c._emit_claims(); APP.processEvents()
        self.assertTrue(w2.tiles[7].want_video)
        self.assertFalse(w2.tiles[8].want_video)

    def test_switching_off_does_not_close_manual_video(self):
        self.w.open_alarm_bed(10)
        self.w.sleep_auto_action.trigger(); self.w.sleep_auto_action.trigger()
        self.send(self.alarm())
        self.assertTrue(self.w.tiles[7].want_video)
        self.assertFalse(self.w.tiles[8].want_video)
        self.assertIn('手动播放', self.w.tiles[7].source_label.text())

    def test_legacy_payload_does_not_guess_which_video_to_play(self):
        self.w.sleep_auto_action.trigger()
        row = self.alarm(); row.pop('focus_events')
        self.send(row)
        self.assertFalse(any(t.want_video for t in self.w.tiles.values()))
        self.assertEqual(self.w.alarm_list.count(), 1)


class DecoderConnectionRecoveryTests(unittest.TestCase):
    def test_audio_enabled_initial_connect_failure_enters_retry_without_crashing(self):
        from bedside_monitor.video import BedsideDecoder
        d = BedsideDecoder('rtsp://private-user:private-password@example.invalid/live', listen=True)
        notices = []
        d.recovering.connect(notices.append)
        with patch('bedside_monitor.video.av.open', side_effect=ConnectionRefusedError(61, 'private-password')):
            with patch.object(d.cancel, 'wait', return_value=True):
                d.run()
        self.assertTrue(notices)
        self.assertTrue(all('private-' not in n for n in notices))

    def test_retry_after_initial_connect_failure_decodes_a_real_frame(self):
        import tempfile
        import av
        from bedside_monitor.video import BedsideDecoder
        with tempfile.TemporaryDirectory() as folder:
            path = folder + '/retry.mkv'
            with av.open(path, 'w') as output:
                stream = output.add_stream('libx264', rate=10)
                stream.width = stream.height = 32; stream.pix_fmt = 'yuv420p'
                frame = av.VideoFrame(32, 32, 'yuv420p')
                for plane in frame.planes: plane.update(bytes([90]) * plane.buffer_size)
                for packet in stream.encode(frame): output.mux(packet)
                for packet in stream.encode(): output.mux(packet)
            real_open = av.open
            decoder = BedsideDecoder('rtsp://example.invalid/live', listen=True)
            attempts, images, recovering = [], [], []
            def opening(*args, **kwargs):
                attempts.append(True)
                if len(attempts) == 1: raise ConnectionRefusedError(61, 'test refusal')
                if len(attempts) > 2:
                    decoder.cancel.set()
                    raise AssertionError('unexpected third attempt')
                return real_open(path)
            def ready(_message):
                images.append(decoder.take_frame()); decoder.cancel.set()
            decoder.ready.connect(ready); decoder.recovering.connect(recovering.append)
            with patch('bedside_monitor.video.av.open', side_effect=opening), \
                    patch.object(decoder.cancel, 'wait', return_value=False):
                decoder.run()
            self.assertEqual(len(attempts), 2)
            self.assertTrue(recovering)
            self.assertEqual(len(images), 1)
            self.assertFalse(images[0].isNull())
            self.assertEqual(images[0].width(), 32)

    def test_connection_refusal_explains_video_service_failure_without_secrets(self):
        from bedside_monitor.video import BedsideDecoder
        d = BedsideDecoder('rtsp://private-user:private-password@example.invalid/live')
        notices = []
        d.recovering.connect(notices.append)
        with patch('bedside_monitor.video.av.open', side_effect=ConnectionRefusedError(61, 'private-password')):
            with patch.object(d.cancel, 'wait', return_value=True):
                d.run()
        self.assertTrue(any('视频服务' in n for n in notices))
        self.assertFalse(any('private-' in n for n in notices))
