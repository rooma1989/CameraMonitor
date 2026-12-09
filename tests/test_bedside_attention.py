"""报警聚焦与音频跟随，真实策略及 Qt 窗口行为回归。"""
import tempfile
import unittest
from PySide6.QtCore import QSettings, Qt, QObject, Signal
from PySide6.QtTest import QTest
from bedside_monitor.attention import AttentionPolicy, ALARM_TYPES
import test_bedside_ui as fixtures
from unittest.mock import patch
from test_bedside_monitor import claim
APP = fixtures.APP


class TestAudioOutput(QObject):
    error = Signal(str)
    last_error = ''
    def start(self): return True
    def stop(self): pass


def event(kind='call', event_id=1, occurred_at=100, type=''):
    return dict(kind=kind, event_id=event_id, occurred_at=occurred_at, type=type)


def snapshot(bed_id, *events):
    return dict(bed_id=bed_id, focus_events=list(events), call=dict(show=bool(events), record_id=1))


class PolicyTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory(); self.addCleanup(self.folder.cleanup)
        self.settings = QSettings(self.folder.name+'/prefs.ini', QSettings.Format.IniFormat)
        self.p = AttentionPolicy(self.settings)

    def test_existing_user_defaults_preserve_grid_and_mute(self):
        rows = {10: snapshot(10, event()), 11: snapshot(11, event('bed_band', type='alarmLeftBed'))}
        self.assertIsNone(self.p.latest(rows, {10, 11}))
        self.assertFalse(self.p.default_audio)
        self.assertEqual(set(self.p.types), set(ALARM_TYPES))

    def test_type_filter_does_not_mutate_alarm_snapshot(self):
        self.p.sleep_auto = True; self.p.types = {'alarmLeftBed'}
        rows = {10: snapshot(10, event('bed_band', 10, 200, 'alarmSitup')),
                11: snapshot(11, event('bed_band', 11, 100, 'alarmLeftBed'))}
        self.assertEqual(self.p.latest(rows, {10, 11})['bed_id'], 11)
        self.assertEqual(len(rows[10]['focus_events']), 1)

    def test_latest_uses_server_time_then_stable_identity_and_owned_beds(self):
        self.p.call_auto = True
        rows = {10: snapshot(10, event('call', 500, 100)), 11: snapshot(11, event('room_call', 1, 200)),
                12: snapshot(12, event('call', 800, 300))}
        self.assertEqual(self.p.latest(rows, {10, 11})['bed_id'], 11)
        self.assertEqual(self.p.latest(dict(reversed(list(rows.items()))), {10, 11})['bed_id'], 11)
        rows[11]['focus_events'] = []
        self.assertEqual(self.p.latest(rows, {10, 11})['bed_id'], 10)
        self.assertIsNone(self.p.latest(rows, set()))

    def test_settings_roundtrip_preserves_empty_type_selection(self):
        self.p.call_auto = self.p.sleep_auto = self.p.default_audio = True
        self.p.types = set(); self.p.save(self.settings)
        loaded = AttentionPolicy(self.settings)
        # 旧设置“总开关开 + 类型为空”加载时归一为总开关关，并写回设置
        self.assertTrue(loaded.call_auto and loaded.default_audio)
        self.assertFalse(loaded.sleep_auto); self.assertEqual(loaded.types, set())
        self.assertFalse(AttentionPolicy(self.settings).sleep_auto)
        self.assertEqual(str(self.settings.value('attention/sleep_auto')).lower(), 'false')

    def test_legacy_and_malformed_events_never_guess_alarm_type_or_time(self):
        self.p.call_auto = self.p.sleep_auto = True
        for raw in (None, 'bad', {}, [None, 'bad', event(occurred_at=None), event(event_id=0),
                                         event('bed_band', type='unknown'), event('bed_band', type=[]), event(kind='unknown')]):
            self.assertIsNone(self.p.latest({10: dict(focus_events=raw)}, {10}))


class WindowAttentionTests(unittest.TestCase):
    def setUp(self):
        # Device output is external; the real Tile/decoder lifecycle and policy stay live.
        self.audio_patch = patch('bedside_monitor.app.AudioOutput', TestAudioOutput)
        self.audio_patch.start(); self.addCleanup(self.audio_patch.stop)
        fixtures.UiContracts.setUp(self)
    cleanup = fixtures.UiContracts.cleanup

    def playable(self):
        self.controller._claims([claim(), claim(id=8, claim_id=8, bed_id=11)], replace=True)
        APP.processEvents()

    def send(self, *rows):
        self.controller._alerts(list(rows), replace=True)
        APP.processEvents()

    def test_actions_default_off_and_alarm_types_all_checked(self):
        w = self.window
        self.assertFalse(w.call_auto_action.isChecked())
        self.assertFalse(w.sleep_auto_action.isChecked())
        self.assertFalse(w.default_audio_action.isChecked())
        self.assertTrue(all(a.isChecked() for a in w.alarm_type_actions.values()))
        self.send(snapshot(10, event()))
        self.assertFalse(any(t.isHidden() for t in w.tiles.values()))
        self.assertFalse(any(t.want_audio for t in w.tiles.values()))

    def test_latest_alarm_focus_clear_fallback_and_original_columns(self):
        w = self.window; w.columns.setCurrentIndex(2)
        w.call_auto_action.trigger()
        self.send(snapshot(10, event()), snapshot(11, event('room_call', 2, 200)))
        self.assertEqual(w.focus_bed, 11)
        self.assertFalse(w.tiles[7].isHidden()); self.assertFalse(w.tiles[8].isHidden())
        self.assertEqual(w.settings.value('columns'), '2')
        self.send(snapshot(10, event()), snapshot(11))
        self.assertEqual(w.focus_bed, 10)
        self.send(snapshot(10), snapshot(11))
        self.assertIsNone(w.focus_bed)
        self.assertFalse(any(t.isHidden() for t in w.tiles.values()))
        self.assertEqual(w.columns.currentText(), '2')

    def test_unchecked_type_stays_in_alarm_panel_without_focusing(self):
        w = self.window; w.sleep_auto_action.trigger()
        w.alarm_type_actions['alarmSitup'].trigger()
        row = snapshot(10, event('bed_band', type='alarmSitup'))
        row.pop('call'); row['bed_band'] = dict(show=True, alarm_id=1, alarm_short_name='坐起')
        self.send(row)
        self.assertEqual(w.alarm_list.count(), 1); self.assertIsNone(w.focus_bed)

    def test_default_sound_follows_selection_then_focus_and_restores_selection(self):
        self.playable(); w = self.window
        w.default_audio_action.trigger()
        # 新规则：没有放大也没有点选时听第一床（旧规则是未选中时静音）
        self.assertTrue(w.tiles[7].want_audio); self.assertFalse(w.tiles[8].want_audio)
        QTest.mouseClick(w.tiles[7].surface, Qt.MouseButton.LeftButton)
        APP.processEvents(); self.assertTrue(w.tiles[7].want_audio)
        w.call_auto_action.trigger()
        self.send(snapshot(11, event()))
        self.assertFalse(w.tiles[7].want_audio); self.assertTrue(w.tiles[8].want_audio)
        self.send(snapshot(11))
        self.assertTrue(w.tiles[7].want_audio); self.assertFalse(w.tiles[8].want_audio)
        w.default_audio_action.trigger()
        self.assertFalse(any(t.want_audio for t in w.tiles.values()))

    def test_manual_mute_and_audio_failure_survive_repeated_refresh(self):
        self.playable(); w = self.window; w.default_audio_action.trigger()
        w.select_bed(10); APP.processEvents()
        w.toggle_listen(7); APP.processEvents()
        self.assertFalse(w.tiles[7].want_audio)
        for _ in range(3): self.controller._emit_claims(); APP.processEvents()
        self.assertFalse(w.tiles[7].want_audio)
        w.toggle_listen(7); APP.processEvents(); self.assertTrue(w.tiles[7].want_audio)
        w.tiles[7].audio_state('unavailable'); APP.processEvents()
        for _ in range(3): self.controller._emit_claims(); APP.processEvents()
        self.assertFalse(w.tiles[7].want_audio)

    def test_release_target_stops_focus_and_audio(self):
        self.playable(); w = self.window
        w.call_auto_action.trigger(); w.default_audio_action.trigger()
        self.send(snapshot(10, event()))
        self.assertTrue(w.tiles[7].want_audio)
        old = w.tiles[7]
        self.controller._claims([claim(id=8, claim_id=8, bed_id=11)], replace=True)
        APP.processEvents()
        self.assertFalse(old.want_audio); self.assertIsNone(w.focus_bed)
        # 新规则：目标释放后顺延到剩下的第一床（旧规则是静音）
        self.assertTrue(w.tiles[8].want_audio)

    def test_repeat_snapshot_does_not_restart_listening_decoder(self):
        self.playable(); w = self.window
        w.call_auto_action.trigger(); w.default_audio_action.trigger()
        row = snapshot(10, event()); self.send(row)
        APP.processEvents(); decoder = w.tiles[7].decoder
        for _ in range(4): self.send(row)
        self.assertIs(w.tiles[7].decoder, decoder)

    def test_legacy_backend_explains_auto_focus_and_preserves_alarm(self):
        w = self.window; w.call_auto_action.trigger()
        self.send(dict(bed_id=10, call=dict(show=True, record_id=7)))
        self.assertEqual(w.alarm_list.count(), 1); self.assertIsNone(w.focus_bed)
        self.assertFalse(w.focus_hint.isHidden()); self.assertIn('后台', w.focus_hint.text())

    def test_click_other_alarm_can_show_it_without_repeated_snapshot_stealing_focus(self):
        w = self.window; w.call_auto_action.trigger()
        self.send(snapshot(10, event()), snapshot(11, event('call', 2, 200)))
        w.open_alarm_bed(10); APP.processEvents()
        self.assertEqual(w.focus_bed, 10); self.assertFalse(w.tiles[7].isHidden())
        self.send(snapshot(10, event()), snapshot(11, event('call', 2, 200)))
        self.assertEqual(w.focus_bed, 10)
        self.send(snapshot(10, event()), snapshot(11, event('call', 3, 300)))
        self.assertEqual(w.focus_bed, 11)

    def test_stop_focused_video_does_not_reopen_on_refresh_but_play_resumes_sound(self):
        self.playable(); w = self.window
        w.call_auto_action.trigger(); w.default_audio_action.trigger()
        self.send(snapshot(10, event())); w.tiles[7].toggle_video(); APP.processEvents()
        self.send(snapshot(10, event()))
        self.assertFalse(w.tiles[7].want_video or w.tiles[7].want_audio)
        w.tiles[7].toggle_video(); APP.processEvents()
        self.assertTrue(w.tiles[7].want_video and w.tiles[7].want_audio)

    def test_focus_survives_theme_and_resize_then_restores_original_grid(self):
        w = self.window; w.columns.setCurrentIndex(2); w.call_auto_action.trigger()
        self.send(snapshot(10, event()))
        for theme in ('dark', 'light'):
            w.apply_theme(theme)
            for width in (1024, 1280, 1920):
                w.resize(width, 820); APP.processEvents(); w.relayout()
                self.assertFalse(w.tiles[7].isHidden()); self.assertFalse(w.tiles[8].isHidden())
                self.assertGreater(w.tiles[7].width(), 200)
                self.assertTrue(all(b.isEnabled() for b in w.column_buttons.values()))
        self.send(snapshot(10))
        self.assertTrue(all(b.isEnabled() for b in w.column_buttons.values()))
        self.assertEqual(w.columns.currentText(), '2')

    def test_follow_audio_left_selection_and_unclaimed_selection_mutes(self):
        self.playable(); w = self.window; w.default_audio_action.trigger()
        w.bed_list.setCurrentRow(0); APP.processEvents()
        self.assertTrue(w.tiles[7].want_audio)
        w.bed_list.setCurrentRow(1); APP.processEvents()
        self.assertFalse(w.tiles[7].want_audio); self.assertTrue(w.tiles[8].want_audio)
        w.bed_list.setCurrentRow(2); APP.processEvents()
        # 新规则：选了未认领的床等于没选，回到第一床（旧规则是静音）
        self.assertTrue(w.tiles[7].want_audio); self.assertFalse(w.tiles[8].want_audio)

    def test_scroll_position_restores_after_last_alarm_clears(self):
        w = self.window
        rows = [claim(id=7+i, claim_id=7+i, bed_id=10+i) for i in range(6)]
        self.controller._claims(rows, replace=True)
        for tile in w.tiles.values(): tile.play_video()
        w.columns.setCurrentIndex(1); APP.processEvents(); w.relayout(); APP.processEvents()
        bar = w.scroll.verticalScrollBar()
        bar.setValue(300); self.assertEqual(bar.value(), 300)
        w.call_auto_action.trigger(); self.send(snapshot(10, event()))
        self.send(snapshot(10))
        for _ in range(4): APP.processEvents()
        self.assertEqual(bar.value(), 300)

    def test_menu_preferences_persist_and_empty_selection_keeps_sleep_auto_idle(self):
        w = self.window
        w.call_auto_action.trigger(); w.sleep_auto_action.trigger(); w.default_audio_action.trigger()
        for action in w.alarm_type_actions.values(): action.trigger()
        loaded = AttentionPolicy(w.settings)
        # 新规则：类型全部取消会自动关闭总开关（旧规则是总开关保持开着但不放大）
        self.assertTrue(loaded.call_auto and loaded.default_audio)
        self.assertFalse(loaded.sleep_auto); self.assertFalse(w.sleep_auto_action.isChecked())
        self.assertEqual(loaded.types, set())
        self.send(snapshot(10, event('bed_band', type='alarmLeftBed')))
        self.assertIsNone(w.focus_bed)

    def test_heartbeat_does_not_replace_video_selection_with_old_sidebar_selection(self):
        self.playable(); w = self.window; w.default_audio_action.trigger()
        w.bed_list.setCurrentRow(0)
        QTest.mouseClick(w.tiles[8].surface, Qt.MouseButton.LeftButton); APP.processEvents()
        self.assertTrue(w.tiles[8].want_audio)
        self.controller._emit_claims(); APP.processEvents()
        self.assertEqual(w.selected_bed, 11)
        self.assertFalse(w.tiles[7].want_audio); self.assertTrue(w.tiles[8].want_audio)

    def test_manual_mute_persists_for_same_bed_after_credentials_rotate(self):
        self.playable(); w = self.window; w.default_audio_action.trigger(); w.select_bed(10)
        w.toggle_listen(7); APP.processEvents(); self.assertFalse(w.tiles[7].want_audio)
        self.controller._claims([claim(revision='b'*32, password='NewP1234NewP5678')])
        APP.processEvents(); self.assertFalse(w.tiles[7].want_audio)

    def test_muting_auto_focus_does_not_replace_previously_manual_selection(self):
        self.playable(); w = self.window; w.default_audio_action.trigger(); w.select_bed(11)
        w.call_auto_action.trigger(); self.send(snapshot(10, event()))
        w.toggle_listen(7); APP.processEvents(); self.assertFalse(w.tiles[7].want_audio)
        self.send(snapshot(10))
        self.assertEqual(w.selected_bed, 11)
        self.assertTrue(w.tiles[8].want_audio); self.assertFalse(w.tiles[7].want_audio)


class AlarmVideoPreferenceTests(unittest.TestCase):
    """报警可以继续提示，但自动打开视频必须遵守本机偏好。"""
    cleanup = WindowAttentionTests.cleanup
    send = WindowAttentionTests.send
    playable = WindowAttentionTests.playable

    def setUp(self):
        WindowAttentionTests.setUp(self)
        self.playable()
        self.send(snapshot(10), snapshot(11))
        for tile in self.window.tiles.values():
            tile.cancel_keep_prompt()
            tile.stop_video()

    def bed_band(self, bed_id=10, alarm_type='alarmLeftBed', identity=20):
        return dict(bed_id=bed_id, call=dict(show=False),
                    bed_band=dict(show=True, alarm_id=identity, alarm_short_name=ALARM_TYPES[alarm_type]),
                    focus_events=[event('bed_band', identity, identity * 100, alarm_type)])

    def test_master_off_keeps_left_bed_video_stopped_even_with_call_auto_on(self):
        w = self.window
        w.call_auto_action.trigger()
        self.send(self.bed_band())
        self.assertFalse(w.tiles[7].want_video)
        self.assertIsNone(w.focus_bed)
        self.assertTrue(w.tiles[7].property('alarm'))
        self.assertEqual(w.alarm_list.count(), 1)

    def test_unchecked_left_bed_does_not_open_video_with_master_on(self):
        w = self.window
        w.sleep_auto_action.trigger()
        w.alarm_type_actions['alarmLeftBed'].trigger()
        self.send(self.bed_band())
        self.assertFalse(w.tiles[7].want_video)
        self.assertIsNone(w.focus_bed)
        self.assertTrue(w.tiles[7].property('alarm'))
        self.assertEqual(w.alarm_list.count(), 1)

    def test_empty_type_selection_keeps_left_bed_video_stopped(self):
        w = self.window
        for action in w.alarm_type_actions.values():
            action.trigger()
        self.assertFalse(w.sleep_auto_action.isChecked())
        self.send(self.bed_band())
        self.assertFalse(w.tiles[7].want_video)
        self.assertIsNone(w.focus_bed)

    def test_each_unchecked_bed_band_type_keeps_video_stopped(self):
        w = self.window
        w.sleep_auto_action.trigger()
        for alarm_type in ALARM_TYPES:
            with self.subTest(alarm_type=alarm_type):
                self.send(snapshot(10))
                w.tiles[7].cancel_keep_prompt()
                w.tiles[7].stop_video()
                w.alarm_type_actions[alarm_type].trigger()
                self.send(self.bed_band(alarm_type=alarm_type))
                self.assertFalse(w.tiles[7].want_video)
                self.assertIsNone(w.focus_bed)
                w.alarm_type_actions[alarm_type].trigger()

    def test_selected_type_opens_video_and_focuses(self):
        w = self.window
        w.sleep_auto_action.trigger()
        self.send(self.bed_band())
        self.assertTrue(w.tiles[7].want_video)
        self.assertEqual(w.focus_bed, 10)

    def test_selected_other_bed_does_not_open_excluded_left_bed(self):
        w = self.window
        w.sleep_auto_action.trigger()
        w.alarm_type_actions['alarmLeftBed'].trigger()
        self.send(self.bed_band(), self.bed_band(11, 'alarmSitup', 21))
        self.assertFalse(w.tiles[7].want_video)
        self.assertTrue(w.tiles[8].want_video)
        self.assertEqual(w.focus_bed, 11)
        self.assertEqual(w.alarm_list.count(), 2)

    def test_manual_view_still_opens_excluded_alarm(self):
        self.send(self.bed_band())
        self.window.open_alarm_bed(10)
        self.assertTrue(self.window.tiles[7].want_video)

    def test_legacy_alarm_without_focus_information_does_not_open_video(self):
        w = self.window
        w.sleep_auto_action.trigger()
        row = self.bed_band()
        row.pop('focus_events')
        self.send(row)
        self.assertFalse(w.tiles[7].want_video)
        self.assertTrue(w.tiles[7].property('alarm'))
        self.assertEqual(w.alarm_list.count(), 1)

    def test_call_auto_opens_stopped_video(self):
        w = self.window
        w.call_auto_action.trigger()
        self.send(snapshot(10, event()))
        self.assertTrue(w.tiles[7].want_video)
        self.assertEqual(w.focus_bed, 10)


class AttentionLinkageTests(unittest.TestCase):
    """床带报警总开关与报警类型联动。"""
    setUp = WindowAttentionTests.setUp
    cleanup = WindowAttentionTests.cleanup
    send = WindowAttentionTests.send

    def saved(self):
        return AttentionPolicy(self.window.settings)

    def test_checking_any_type_turns_master_on(self):
        w = self.window
        for a in w.alarm_type_actions.values(): a.trigger()
        self.assertFalse(w.sleep_auto_action.isChecked())
        w.alarm_type_actions['alarmLeftBed'].trigger()
        self.assertTrue(w.sleep_auto_action.isChecked()); self.assertTrue(w.attention.sleep_auto)
        self.assertEqual(self.saved().types, {'alarmLeftBed'}); self.assertTrue(self.saved().sleep_auto)

    def test_unchecking_all_types_turns_master_off(self):
        w = self.window; w.sleep_auto_action.trigger()
        self.assertTrue(w.attention.sleep_auto)
        for a in w.alarm_type_actions.values(): a.trigger()
        self.assertFalse(w.sleep_auto_action.isChecked()); self.assertFalse(w.attention.sleep_auto)
        self.assertFalse(self.saved().sleep_auto); self.assertEqual(self.saved().types, set())

    def test_master_on_with_no_types_selects_all(self):
        w = self.window
        for a in w.alarm_type_actions.values(): a.trigger()
        w.sleep_auto_action.trigger()
        self.assertTrue(all(a.isChecked() for a in w.alarm_type_actions.values()))
        self.assertEqual(w.attention.types, set(ALARM_TYPES)); self.assertTrue(w.attention.sleep_auto)
        self.assertEqual(self.saved().types, set(ALARM_TYPES))

    def test_master_off_keeps_type_selection_and_state_survives_restart(self):
        w = self.window
        for k, a in w.alarm_type_actions.items():
            if k not in ('alarmSitup', 'alarmOnBed'): a.trigger()
        # 总开关本来是关的：取消类型不得把它打开
        self.assertFalse(w.sleep_auto_action.isChecked()); self.assertFalse(w.attention.sleep_auto)
        w.sleep_auto_action.trigger(); self.assertTrue(w.attention.sleep_auto)
        w.sleep_auto_action.trigger()
        self.assertFalse(w.attention.sleep_auto)
        self.assertEqual({k for k, a in w.alarm_type_actions.items() if a.isChecked()}, {'alarmSitup', 'alarmOnBed'})
        loaded = self.saved()
        self.assertFalse(loaded.sleep_auto); self.assertEqual(loaded.types, {'alarmSitup', 'alarmOnBed'})

    def test_unchecking_one_type_keeps_master_on_when_others_remain(self):
        w = self.window; w.sleep_auto_action.trigger()
        w.alarm_type_actions['alarmLeftBed'].trigger()
        self.assertTrue(w.sleep_auto_action.isChecked()); self.assertTrue(self.saved().sleep_auto)

    def test_legacy_master_on_without_types_is_normalised_at_window_build(self):
        w = self.window
        w.settings.setValue('attention/sleep_auto', True); w.settings.setValue('attention/types', [])
        from bedside_monitor.app import BedsideWindow
        built = BedsideWindow(w.controller, w.settings)
        self.addCleanup(lambda: (setattr(built, 'close_allowed', True), built.close(), built.deleteLater()))
        self.assertFalse(built.attention.sleep_auto); self.assertFalse(built.sleep_auto_action.isChecked())
        self.assertTrue(not any(a.isChecked() for a in built.alarm_type_actions.values()))
        self.assertFalse(self.saved().sleep_auto)

    def test_call_auto_is_independent(self):
        w = self.window; w.call_auto_action.trigger()
        for a in w.alarm_type_actions.values(): a.trigger()
        self.assertTrue(w.call_auto_action.isChecked()); self.assertFalse(w.sleep_auto_action.isChecked())


class AutoListenTests(unittest.TestCase):
    setUp = WindowAttentionTests.setUp
    cleanup = WindowAttentionTests.cleanup
    send = WindowAttentionTests.send
    playable = WindowAttentionTests.playable

    def test_off_means_silent(self):
        self.playable()
        self.assertFalse(any(t.want_audio for t in self.window.tiles.values()))

    def test_first_bed_listens_when_connected_and_only_one(self):
        self.playable(); w = self.window; w.default_audio_action.trigger()
        self.assertEqual([c for c, t in w.tiles.items() if t.want_audio], [7])

    def test_priority_focus_over_selected_over_first(self):
        self.playable(); w = self.window; w.default_audio_action.trigger(); w.call_auto_action.trigger()
        w.select_bed(11); APP.processEvents()
        self.assertEqual([c for c, t in w.tiles.items() if t.want_audio], [8])
        self.send(snapshot(10, event()))
        self.assertEqual([c for c, t in w.tiles.items() if t.want_audio], [7])
        self.send(snapshot(10))
        self.assertEqual([c for c, t in w.tiles.items() if t.want_audio], [8])

    def test_manual_mute_of_first_bed_sticks_until_target_changes(self):
        self.playable(); w = self.window; w.default_audio_action.trigger()
        w.toggle_listen(7); APP.processEvents()
        self.assertFalse(any(t.want_audio for t in w.tiles.values()))
        for _ in range(3): self.controller._emit_claims(); APP.processEvents()
        self.assertFalse(any(t.want_audio for t in w.tiles.values()))
        w.select_bed(11); APP.processEvents()
        self.assertTrue(w.tiles[8].want_audio)

    def test_stopped_first_bed_hands_over_to_next_and_back(self):
        self.playable(); w = self.window; w.default_audio_action.trigger()
        w.tiles[7].toggle_video(); APP.processEvents()
        self.assertFalse(w.tiles[7].want_audio); self.assertTrue(w.tiles[8].want_audio)
        w.tiles[7].toggle_video(); APP.processEvents()
        self.assertTrue(w.tiles[7].want_audio); self.assertFalse(w.tiles[8].want_audio)

    def test_released_first_bed_moves_to_next(self):
        self.playable(); w = self.window; w.default_audio_action.trigger()
        self.controller._claims([claim(id=8, claim_id=8, bed_id=11)], replace=True); APP.processEvents()
        self.assertEqual([c for c, t in w.tiles.items() if t.want_audio], [8])

    def test_turning_off_stops_listening(self):
        self.playable(); w = self.window; w.default_audio_action.trigger(); w.default_audio_action.trigger()
        self.assertFalse(any(t.want_audio for t in w.tiles.values()))

    def test_manual_mute_is_per_bed_and_survives_target_handover(self):
        self.playable(); w = self.window; w.default_audio_action.trigger()
        w.toggle_listen(7); APP.processEvents()          # 手动静音第一床
        self.assertFalse(any(t.want_audio for t in w.tiles.values()))
        w.tiles[7].toggle_video(); APP.processEvents()   # 第一床不可播放，顺延到第二床：新目标照常收听
        self.assertTrue(w.tiles[8].want_audio)
        w.tiles[7].toggle_video(); APP.processEvents()   # 第一床恢复，跳回它：仍保持静音
        self.assertFalse(w.tiles[7].want_audio)
        self.assertIn(7, w.manually_muted_cids)
        w.toggle_listen(7); APP.processEvents()          # 再点收听才清除
        self.assertTrue(w.tiles[7].want_audio); self.assertNotIn(7, w.manually_muted_cids)

    def test_release_then_reclaim_clears_manual_mute(self):
        self.playable(); w = self.window; w.default_audio_action.trigger()
        w.toggle_listen(7); APP.processEvents(); self.assertIn(7, w.manually_muted_cids)
        self.controller._claims([claim(id=8, claim_id=8, bed_id=11)], replace=True); APP.processEvents()
        self.assertNotIn(7, w.manually_muted_cids)
        # 同一张床重新认领会是新的认领编号，没有任何静音记录
        self.controller._claims([claim(id=9, claim_id=9, bed_id=10), claim(id=8, claim_id=8, bed_id=11)], replace=True)
        APP.processEvents()
        self.assertEqual(w.manually_muted_cids, set())
        self.assertFalse(w.tiles[9].want_video)
        w.open_alarm_bed(10); APP.processEvents()
        self.assertTrue(w.tiles[9].want_audio)
