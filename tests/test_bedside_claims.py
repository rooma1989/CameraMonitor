"""勾选即认领/取消即释放、意向床位记忆与恢复、断网自动认回、每行画面数。

控制器用手动工作线程和内存钥匙串，窗口用合成解码器；QSettings 是临时文件，不碰真实配置。
"""
import os
os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
import json
from unittest.mock import patch
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QMessageBox
from bedside_monitor.api import ApiError
from bedside_monitor import sync
from test_bedside_audit_fixes import ControllerFixture, UiFixture, APP
from test_bedside_monitor import claim


def bed(i, state='free', **extra):
    return dict(dict(bed_id=i, room_name=str(i), bed_name='1床', device={'online': True, 'lan_ip': '192.168.1.46'},
                     claim={'state': state, 'profile_name': '三楼工作站'}), **extra)


def kinds(controller, prefix):
    return sorted(v['kind'] for v in controller.pending.values() if v['kind'].startswith(prefix))


class MemoryFixture(ControllerFixture):
    def sign_in(self, claims=(), beds=(), profile=None):
        self.c.login('code')
        self.complete('login', {'token': 'one', 'profile': profile or {'id': 1}, 'claims': list(claims)})
        self.complete('beds', {'beds': list(beds)})

    def finish(self, kind, data=None):
        self.worker.result.emit(self.tag(kind), data if data is not None else {})

    def memory(self):
        raw = self.settings.value('beds/1')
        return None if raw is None else set(json.loads(raw))


class RestoreTests(MemoryFixture):
    def test_first_use_claims_every_free_bed_and_remembers_successes(self):
        self.sign_in(beds=[bed(10), bed(11), bed(12, 'other')])
        self.assertEqual(kinds(self.c, 'claim:'), ['claim:10', 'claim:11'])
        self.assertIsNone(self.memory(), 'nothing is remembered before a claim succeeds')
        self.finish('claim:10', claim(id=7, claim_id=7, bed_id=10))
        self.worker.failure.emit(self.tag('claim:11'), ApiError('BED_CLAIMED', 409, {'occupant': {'profile_name': '二楼'}}))
        self.assertEqual(self.memory(), {10})

    def test_memory_is_replayed_and_not_changed_by_restore_outcomes(self):
        self.settings.setValue('beds/1', json.dumps([10, 11, 12, 99]))
        notices = []; self.c.notice.connect(notices.append)
        self.sign_in(beds=[bed(10), bed(11, 'other'), bed(12)])
        self.assertEqual(kinds(self.c, 'claim:'), ['claim:10', 'claim:12'])
        self.assertFalse(any('占用' in n or '三楼工作站' in n for n in notices), '占用不再进入顶部提示')
        self.assertEqual(self.c.occupied, {11})
        self.assertEqual(self.memory(), {10, 11, 12}, 'vanished bed 99 is dropped, an occupied bed is kept')
        self.worker.failure.emit(self.tag('claim:10'), ApiError('BED_CLAIMED', 409, {'occupant': {'profile_name': '二楼'}}))
        self.worker.failure.emit(self.tag('claim:12'), ApiError('BED_NOT_FOUND', 404))
        self.assertEqual(self.memory(), {10, 11})
        self.assertFalse(any('二楼' in n for n in notices))
        self.assertIn(10, self.c.occupied)

    def test_empty_memory_means_claim_nothing(self):
        self.settings.setValue('beds/1', '[]')
        self.sign_in(beds=[bed(10), bed(11)])
        self.assertEqual(kinds(self.c, 'claim:'), [])

    def test_restore_runs_once_per_login_and_skips_already_held_beds(self):
        self.settings.setValue('beds/1', json.dumps([10, 11]))
        self.sign_in(claims=[claim()], beds=[bed(10, 'free'), bed(11)])
        self.assertEqual(kinds(self.c, 'claim:'), ['claim:11'])
        self.worker.failure.emit(self.tag('claim:11'), ApiError('BED_CLAIMED', 409))
        self.c.refresh(); self.complete('beds', {'beds': [bed(10), bed(11)]})
        self.assertEqual(kinds(self.c, 'claim:'), [], 'periodic refresh must not grab beds again')

    def test_empty_bed_list_does_not_wipe_memory(self):
        self.settings.setValue('beds/1', json.dumps([10]))
        self.sign_in(beds=[])
        self.assertEqual(self.memory(), {10})
        self.c.refresh(); self.complete('beds', {'beds': [bed(10)]})
        self.assertEqual(kinds(self.c, 'claim:'), ['claim:10'])

    def test_memory_is_keyed_by_profile_and_never_by_auth_code(self):
        self.settings.setValue('beds/1', json.dumps([10]))
        self.sign_in(beds=[bed(10), bed(11)], profile={'id': 2})
        self.assertEqual(kinds(self.c, 'claim:'), ['claim:10', 'claim:11'], 'profile 2 has no memory yet')
        self.assertTrue(all('code' not in k for k in self.settings.allKeys()))
        self.assertEqual(self.memory(), {10}, 'other profiles keep their memory')

    def test_profile_without_id_uses_hash_key(self):
        self.sign_in(beds=[], profile={'name': 'x'})
        key = self.c._intent_key()
        self.assertTrue(key.startswith('beds/h'))
        self.assertNotIn('code', key)


class MemoryWriteTests(MemoryFixture):
    def test_only_user_actions_change_memory(self):
        self.settings.setValue('beds/1', json.dumps([10, 11]))
        self.sign_in(claims=[claim(), claim(id=8, claim_id=8, bed_id=11)], beds=[bed(10), bed(11)])
        # 后台释放（非心跳超时）和被他人占用：记忆不变
        self.c._claims([claim(status='released', state='released', release_reason='admin_force')])
        self.assertEqual(self.memory(), {10, 11})
        # 主动释放单张：请求一发出就移出记忆
        self.c.release(8)
        self.assertEqual(self.memory(), {10})
        self.finish('release:8')
        self.assertEqual(self.memory(), {10})

    def test_exit_never_touches_memory(self):
        self.settings.setValue('beds/1', json.dumps([10]))
        self.sign_in(claims=[claim()], beds=[bed(10)])
        self.c.shutdown()
        self.assertEqual(self.memory(), {10})

    def test_release_memory_removed_even_if_heartbeat_dropped_claim_first(self):
        self.settings.setValue('beds/1', json.dumps([10]))
        self.sign_in(claims=[claim()], beds=[bed(10)])
        self.c.release(7)
        self.c.claims.pop(7)   # 心跳先把认领移走
        self.settings.setValue('beds/1', json.dumps([10]))   # 模拟记忆仍在
        self.finish('release:7')
        self.assertEqual(self.memory(), set())

    def test_failed_user_release_is_never_auto_reclaimed(self):
        self.settings.setValue('beds/1', json.dumps([10]))
        self.sign_in(claims=[claim()], beds=[bed(10)])
        self.c.release(7)
        self.worker.failure.emit(self.tag('release:7'), ApiError())
        self.assertEqual(self.memory(), set())
        self.c._claims([claim(status='released', state='expired', release_reason='heartbeat_timeout')])
        self.c.tick()
        self.assertEqual(kinds(self.c, 'claim:'), [])

    def test_cancel_all_releases_inflight_claims_without_remembering(self):
        self.settings.setValue('beds/1', '[]')
        self.sign_in(beds=[bed(11), bed(12)])
        self.assertTrue(self.c.claim(bed(11), origin='user'))
        self.c.release_all()
        self.assertEqual(self.memory(), set())
        self.finish('claim:11', claim(id=8, claim_id=8, bed_id=11))
        self.assertNotIn(8, self.c.claims)
        self.assertEqual(self.memory(), set())
        self.assertEqual(kinds(self.c, 'release:'), ['release:8'])

    def test_cancel_all_clears_reclaim_queue_and_pending_restore(self):
        self.settings.setValue('beds/1', json.dumps([10]))
        self.sign_in(claims=[claim()], beds=[bed(10)])
        self.c._claims([claim(status='released', state='expired', release_reason='heartbeat_timeout')])
        self.assertTrue(self.c.reclaim)
        self.c.release_all()
        self.assertFalse(self.c.reclaim)
        self.c.tick()
        self.assertEqual(kinds(self.c, 'claim:'), [])
        self.c.login('code'); self.c.release_all()
        self.assertFalse(self.c.restore_pending)

    def test_internal_relogin_after_invalid_token_does_not_restore(self):
        self.settings.setValue('beds/1', json.dumps([10]))
        self.sign_in(claims=[claim()], beds=[bed(10)])
        self.c._denied('INVALID_TOKEN')
        self.assertFalse(self.c.restore_pending)
        self.complete('login', {'token': 'two', 'profile': {'id': 1}, 'claims': []})
        self.complete('beds', {'beds': [bed(10)]})
        self.assertEqual(kinds(self.c, 'claim:'), [], 'admin-released beds are not grabbed back after silent relogin')
        self.c.login('code')
        self.assertTrue(self.c.restore_pending, 'a user login still restores')

    def test_first_use_remembers_claims_already_held_in_login_reply(self):
        self.sign_in(claims=[claim()], beds=[bed(10), bed(11)])
        self.assertEqual(self.memory(), {10})
        self.finish('claim:11', claim(id=8, claim_id=8, bed_id=11))
        self.assertEqual(self.memory(), {10, 11})

    def test_lost_claim_only_uses_closable_red_bar_not_notice(self):
        self.sign_in(claims=[claim()], beds=[bed(10)])
        notices = []; self.c.notice.connect(notices.append)
        self.c._claims([claim(status='released', state='released', release_reason='admin_force')])
        self.assertIn(7, self.c.lost_claims)
        self.assertFalse([n for n in notices if '释放' in n])

    def test_pending_changed_only_for_claim_and_release_requests(self):
        self.sign_in(claims=[claim()], beds=[bed(10)])
        seen = []; self.c.pending_changed.connect(lambda: seen.append(1))
        self.c.last_alerts = -1000; self.c.tick()
        for kind in ('alerts', 'heartbeat', 'beds'):
            if self.tag(kind):
                self.finish(kind, {})
        self.assertEqual(seen, [])
        self.c.release(7)
        self.assertTrue(seen)

    def test_release_all_clears_memory(self):
        self.settings.setValue('beds/1', json.dumps([10, 11]))
        self.sign_in(claims=[claim()], beds=[bed(10), bed(11, 'other')])
        self.c.release_all()
        self.assertEqual(self.memory(), set())
        self.finish('release-all')
        self.assertEqual(self.memory(), set())

    def test_logout_release_keeps_memory(self):
        self.settings.setValue('beds/1', json.dumps([10]))
        self.sign_in(claims=[claim()], beds=[bed(10)])
        self.c.logout(); self.finish('logout')
        self.assertEqual(self.memory(), {10})

    def test_claim_all_claims_only_free_beds_without_inflight_request(self):
        self.settings.setValue('beds/1', '[]')
        self.sign_in(claims=[claim()], beds=[bed(10, 'mine'), bed(11), bed(12), bed(13, 'other')])
        self.assertEqual(self.c.claim_all(), 2)
        self.assertEqual(kinds(self.c, 'claim:'), ['claim:11', 'claim:12'])
        self.assertEqual(self.c.claim_all(), 0, 'in-flight beds are not requested twice')


class ReclaimTests(MemoryFixture):
    def expired(self, reason='heartbeat_timeout', **extra):
        return claim(status='released', state='expired', release_reason=reason, **extra)

    def test_heartbeat_timeout_is_reclaimed_and_banner_cleared(self):
        self.settings.setValue('beds/1', json.dumps([10]))
        self.sign_in(claims=[claim()], beds=[bed(10)])
        self.c._claims([self.expired()])
        self.assertIn(7, self.c.lost_claims)
        self.assertIn('自动重新认领', self.c.lost_claims[7]['message'])
        self.c.tick()
        self.assertEqual(kinds(self.c, 'claim:'), ['claim:10'])
        self.finish('claim:10', claim(id=9, claim_id=9))
        self.assertFalse(self.c.lost_claims)
        self.assertIn(9, self.c.claims)
        self.assertEqual(self.memory(), {10})

    def test_state_expired_without_reason_counts_as_timeout(self):
        self.settings.setValue('beds/1', json.dumps([10]))
        self.sign_in(claims=[claim()], beds=[bed(10)])
        self.c._claims([claim(status='released', state='expired')])
        self.c.tick()
        self.assertEqual(kinds(self.c, 'claim:'), ['claim:10'])

    def test_admin_release_and_forgotten_beds_are_not_reclaimed(self):
        self.settings.setValue('beds/1', json.dumps([10]))
        self.sign_in(claims=[claim()], beds=[bed(10)])
        self.c._claims([self.expired('admin_force')])
        self.c.tick()
        self.assertEqual(kinds(self.c, 'claim:'), [])
        self.assertIn(7, self.c.lost_claims)
        self.assertNotIn('自动重新认领', self.c.lost_claims[7]['message'])
        # 没有记忆的床（例如护工之前取消过）即使心跳超时也不认回
        self.settings.setValue('beds/1', '[]')
        self.c._claims([claim(id=8, claim_id=8)]); self.c._claims([self.expired(id=8, claim_id=8)])
        self.c.tick()
        self.assertEqual(kinds(self.c, 'claim:'), [])

    def test_reclaim_backs_off_and_gives_up(self):
        self.settings.setValue('beds/1', json.dumps([10]))
        self.sign_in(claims=[claim()], beds=[bed(10)])
        self.c._claims([self.expired()])
        attempts = 0
        for _ in range(200):
            self.now += 1; self.c.tick()
            tag = self.tag('claim:10')
            if tag:
                attempts += 1
                self.worker.failure.emit(tag, ApiError())
        self.assertEqual(attempts, sync.RECLAIM_MAX_ATTEMPTS)
        self.assertIn('手动', self.c.lost_claims[7]['message'])
        self.assertEqual(self.memory(), {10})

    def test_taken_by_another_workstation_stops_without_changing_memory(self):
        self.settings.setValue('beds/1', json.dumps([10]))
        self.sign_in(claims=[claim()], beds=[bed(10)])
        self.c._claims([self.expired()]); self.c.tick()
        self.worker.failure.emit(self.tag('claim:10'), ApiError('BED_CLAIMED', 409, {'occupant': {'profile_name': '二楼'}}))
        # 评审后改回：本机失去了床且被他人占用时保留顶部红条，但文案不含占用方信息
        self.assertIn('已被他人调取', self.c.lost_claims[7]['message'])
        self.assertNotIn('二楼', self.c.lost_claims[7]['message'])
        self.assertIn(10, self.c.occupied)
        self.now += 100; self.c.tick()
        self.assertEqual(kinds(self.c, 'claim:'), [])
        self.assertEqual(self.memory(), {10})


class WindowClaimTests(UiFixture):
    def setUp(self):
        super().setUp()
        self.login_and_play()
        self.c.beds = [bed(10, 'mine'), bed(11), bed(12), bed(13, 'other')]
        self.window.render_beds()

    def item(self, bed_id):
        return next(self.window.bed_list.item(i) for i in range(self.window.bed_list.count())
                    if self.window.bed_list.item(i).data(Qt.ItemDataRole.UserRole)['bed_id'] == bed_id)

    def settle(self):
        for _ in range(3):
            APP.processEvents()

    def test_mine_checked_free_unchecked_other_disabled(self):
        self.assertEqual(self.item(10).checkState(), Qt.CheckState.Checked)
        self.assertEqual(self.item(11).checkState(), Qt.CheckState.Unchecked)
        self.assertFalse(self.item(13).flags() & Qt.ItemFlag.ItemIsUserCheckable)
        self.assertIsNone(self.item(13).data(Qt.ItemDataRole.CheckStateRole))
        self.assertFalse(hasattr(self.window, 'claim_button'))

    def test_check_claims_once_shows_pending_and_blocks_double_click(self):
        self.item(11).setCheckState(Qt.CheckState.Checked); self.settle()
        self.assertEqual(kinds(self.c, 'claim:'), ['claim:11'])
        pending = self.item(11)
        self.assertEqual(pending.checkState(), Qt.CheckState.PartiallyChecked)
        self.assertIn('认领中', pending.data(int(Qt.ItemDataRole.UserRole) + 1))
        self.assertFalse(pending.flags() & Qt.ItemFlag.ItemIsUserCheckable)
        pending.setCheckState(Qt.CheckState.Unchecked); self.settle()   # even forced, nothing else is sent
        self.assertEqual(kinds(self.c, 'claim:'), ['claim:11'])
        self.assertEqual(kinds(self.c, 'release:'), [])
        self.base.worker.result.emit(self.base.tag('claim:11'), claim(id=8, claim_id=8, bed_id=11)); self.settle()
        self.assertEqual(self.item(11).checkState(), Qt.CheckState.Checked)

    def test_failed_claim_rolls_back_and_explains(self):
        self.item(11).setCheckState(Qt.CheckState.Checked); self.settle()
        self.base.worker.failure.emit(self.base.tag('claim:11'),
                                 ApiError('BED_CLAIMED', 409, {'occupant': {'profile_name': '三楼工作站'}})); self.settle()
        self.assertEqual(self.item(11).checkState(), Qt.CheckState.Unchecked)
        self.assertEqual(self.window.notice.text(), '')
        self.assertIn('被他人调取', self.item(11).data(int(Qt.ItemDataRole.UserRole) + 4))
        self.assertNotIn('三楼工作站', self.item(11).data(int(Qt.ItemDataRole.UserRole) + 4))

    def test_uncheck_releases_without_confirmation_and_rolls_back_on_failure(self):
        with patch('bedside_monitor.app.QMessageBox.question', side_effect=AssertionError('no confirm')):
            self.item(10).setCheckState(Qt.CheckState.Unchecked); self.settle()
        self.assertEqual(kinds(self.c, 'release:'), ['release:7'])
        self.assertEqual(self.item(10).checkState(), Qt.CheckState.PartiallyChecked)
        self.assertIn('释放中', self.item(10).data(int(Qt.ItemDataRole.UserRole) + 1))
        self.base.worker.failure.emit(self.base.tag('release:7'), ApiError()); self.settle()
        self.assertEqual(self.item(10).checkState(), Qt.CheckState.Checked)
        self.assertIn(7, self.c.claims)

    def test_uncheck_success_removes_tile_and_check(self):
        self.item(10).setCheckState(Qt.CheckState.Unchecked); self.settle()
        self.base.worker.result.emit(self.base.tag('release:7'), {}); self.settle()
        self.assertNotIn(7, self.window.tiles)
        self.assertEqual(self.item(10).checkState(), Qt.CheckState.Unchecked)

    def test_tile_release_button_needs_no_confirmation_either(self):
        with patch('bedside_monitor.app.QMessageBox.question', side_effect=AssertionError('no confirm')):
            self.window.tiles[7].release_button.click()
        self.assertEqual(kinds(self.c, 'release:'), ['release:7'])

    def test_programmatic_refresh_never_claims_or_releases(self):
        for _ in range(3):
            self.c.beds_changed.emit(self.c.beds)
            self.c._claims([claim()])
            self.window.render_beds()
            self.window.claims_changed(self.c.claims)
            self.window.set_bed_filter('free'); self.window.set_bed_filter('all')
            self.window.search.setText('1'); self.window.search.clear()
            self.settle()
        self.assertEqual(kinds(self.c, 'claim:') + kinds(self.c, 'release:'), [])

    def test_render_during_pending_keeps_pending_state(self):
        self.item(11).setCheckState(Qt.CheckState.Checked); self.settle()
        self.c._claims([claim()]); self.window.render_beds()
        self.assertEqual(self.item(11).checkState(), Qt.CheckState.PartiallyChecked)

    def test_claim_all_and_cancel_all_buttons(self):
        self.window.claim_all_button.click(); self.settle()
        self.assertEqual(kinds(self.c, 'claim:'), ['claim:11', 'claim:12'])
        self.window.claim_all_button.click(); self.settle()
        self.assertEqual(kinds(self.c, 'claim:'), ['claim:11', 'claim:12'])
        with patch('bedside_monitor.app.QMessageBox.question', return_value=QMessageBox.StandardButton.No) as ask:
            self.window.cancel_all_button.click()
        ask.assert_called_once()
        self.assertIsNone(self.base.tag('release-all'))
        with patch('bedside_monitor.app.QMessageBox.question', return_value=QMessageBox.StandardButton.Yes):
            self.window.cancel_all_button.click()
        self.assertIsNotNone(self.base.tag('release-all'))

    def test_toolbar_has_no_duplicate_release_all(self):
        texts = [b.text() for b in self.window.findChildren(type(self.window.refresh_button))]
        self.assertNotIn('释放全部', texts)
        self.assertEqual(texts.count('全部取消'), 1)

    def test_no_double_click_claim(self):
        self.assertFalse(hasattr(self.window, 'claim_selected'))

    def test_lost_banner_can_be_closed_and_returns_for_new_loss(self):
        self.c._claims([claim(status='released', state='released', release_reason='admin_force')]); self.settle()
        self.assertFalse(self.window.claim_bar.isHidden())
        self.window.claim_close.click()
        self.assertTrue(self.window.claim_bar.isHidden())
        self.c._claims([claim(id=8, claim_id=8, bed_id=11)]); self.c._claims([claim(id=8, claim_id=8, bed_id=11, status='released')])
        self.assertFalse(self.window.claim_bar.isHidden())


class ColumnTests(UiFixture):
    def setUp(self):
        super().setUp()
        self.login_and_play()
        self.window.resize(1440, 820)
        self.settle()

    def settle(self):
        for _ in range(4):
            APP.processEvents()

    def test_manual_columns_apply_even_with_a_single_picture(self):
        full = self.window.tiles[7].width()
        self.window.column_buttons[3].click(); self.settle()
        self.assertEqual(self.window.columns.currentText(), '3')
        self.assertTrue(self.window.column_buttons[3].isChecked())
        self.assertFalse(self.window.column_buttons[1].isChecked())
        self.assertLess(self.window.tiles[7].width(), full * 0.45)
        self.assertEqual(self.window.grid.getItemPosition(0)[:2], (0, 0))
        self.window.column_buttons[1].click(); self.settle()
        self.assertTrue(self.window.column_buttons[1].isChecked())
        self.assertGreater(self.window.tiles[7].width(), full * 0.9)

    def test_clicking_selected_column_keeps_it_checked_and_auto_fills_single_picture(self):
        self.window.column_buttons[2].click(); self.window.column_buttons[2].click(); self.settle()
        self.assertTrue(self.window.column_buttons[2].isChecked())
        self.window.choose_columns(0); self.settle()
        self.assertEqual(self.window.columns.currentText(), '自动')
        self.assertFalse(any(b.isChecked() for b in self.window.column_buttons.values()))
        self.assertGreater(self.window.tiles[7].height(), 240)

    def test_auto_layout_menu_check_state(self):
        action = self.window.auto_layout_action
        self.assertTrue(action.isChecked())
        action.trigger(); self.settle()
        self.assertTrue(action.isChecked(), 'choosing auto while already auto keeps it checked')
        self.window.column_buttons[2].click(); self.settle()
        self.assertFalse(action.isChecked())
        action.trigger(); self.settle()
        self.assertTrue(action.isChecked())
        self.assertEqual(self.window.columns.currentText(), '自动')

    def test_manual_columns_are_not_overridden_by_alarm_audio_target(self):
        self.c._claims([claim(id=8, claim_id=8, bed_id=11)])
        self.window.open_alarm_bed(11)
        self.window.column_buttons[3].click(); self.settle()
        before = self.window.tiles[7].width()
        self.window.focus_bed = 10; self.window.relayout(); self.settle()
        self.assertAlmostEqual(self.window.tiles[7].width(), before, delta=3)
        self.assertFalse(self.window.tiles[8].isHidden())
        self.assertGreater(self.window.tiles[7].height(), self.window.tiles[7].width() * 0.4)
        self.assertTrue(self.window.column_buttons[3].isChecked(), 'the user choice is kept for after the alarm')
        self.window.focus_bed = None; self.window.relayout(); self.settle()
        self.assertAlmostEqual(self.window.tiles[7].width(), before, delta=3)

    def test_alarm_audio_target_keeps_column_buttons_usable(self):
        self.window.call_auto_action.trigger()
        self.c._alerts([{'bed_id': 10, 'call': {'show': True, 'record_id': 1},
                         'focus_events': [{'key': 'call:1', 'kind': 'call', 'started_at': 1}]}])
        self.window.focus_bed = 10; self.window.relayout()
        button = self.window.column_buttons[2]
        self.assertTrue(button.isEnabled())
        self.assertIn('每行', button.toolTip())
        self.window.focus_bed = None; self.window.relayout()
        self.assertTrue(button.isEnabled())
