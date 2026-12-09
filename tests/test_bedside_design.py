"""Approved UI package: themes, rails, segments and read-only alarm behavior."""
from PySide6.QtCore import Qt
from test_bedside_audit_fixes import UiFixture, APP
from test_bedside_monitor import claim


class DesignTests(UiFixture):
    def settle(self):
        for _ in range(4):
            APP.processEvents()

    def test_theme_and_settings_move_low_frequency_controls_off_topbar(self):
        self.login_and_play()
        self.assertEqual(self.window.theme, 'dark')
        self.assertEqual(self.window.top.height(), 56)
        self.assertFalse(self.window.auto.isVisible())
        self.assertFalse(self.window.auto_fullscreen.isVisible())
        names = [a.text() for a in self.window.settings_menu.actions()]
        self.assertIn('开机启动', names)
        self.assertIn('启动时全屏', names)
        self.window.apply_theme('light')
        self.assertEqual(self.base.settings.value('theme'), 'light')
        self.assertIn('#eef2f6', self.window.styleSheet())
        self.window.apply_theme('dark')
        self.assertIn('#0b0f14', self.window.styleSheet())

    def test_segments_reflow_without_dropdown_and_keep_single_bed_large(self):
        self.login_and_play()
        self.c._claims([claim(id=8, claim_id=8, bed_id=11)])
        self.window.open_alarm_bed(11)
        self.window.column_buttons[1].click()
        self.settle()
        self.assertEqual(self.window.columns.currentText(), '1')
        self.assertEqual(self.window.grid.getItemPosition(1)[:2], (1, 0))
        self.window.column_buttons[2].click()
        self.settle()
        self.assertEqual(self.window.grid.getItemPosition(1)[:2], (0, 1))
        self.assertTrue(self.window.column_buttons[2].isChecked())

    def test_narrow_alarm_drawer_is_manual_and_does_not_steal_video_space(self):
        self.login_and_play()
        self.window.resize(1100, 760)
        self.settle()
        self.assertFalse(self.window.alarm_panel.isVisible())
        self.assertTrue(self.window.alarm_drawer_button.isVisible())
        before = self.window.scroll.viewport().width()
        self.c._alerts([{'bed_id': 10, 'call': {'show': True, 'record_id': 9}}])
        self.settle()
        self.assertFalse(self.window.alarm_panel.isVisible())
        self.window.alarm_drawer_button.click()
        self.settle()
        self.assertTrue(self.window.alarm_panel.isVisible())
        self.assertEqual(self.window.scroll.viewport().width(), before)
        self.window.alarm_drawer_button.click()
        self.window.resize(1440, 820)
        self.settle()
        self.assertTrue(self.window.alarm_panel.isVisible())

    def test_checkbox_claims_free_beds_only_and_survives_filters(self):
        self.login_and_play()
        self.c.beds = [dict(bed_id=i, room_name=str(i), device={'online': True},
                            claim={'state': state})
                       for i, state in ((10, 'mine'), (11, 'free'), (12, 'free'), (13, 'other'))]
        self.window.render_beds()
        flags = {self.window.bed_list.item(i).data(Qt.ItemDataRole.UserRole)['bed_id']: self.window.bed_list.item(i)
                 for i in range(self.window.bed_list.count())}
        self.assertEqual(flags[10].checkState(), Qt.CheckState.Checked)
        self.assertFalse(flags[13].flags() & Qt.ItemFlag.ItemIsUserCheckable)
        flags[11].setCheckState(Qt.CheckState.Checked)
        self.window.filter_buttons['mine'].click(); self.window.filter_buttons['free'].click()
        self.assertIsNotNone(self.base.tag('claim:11'))
        self.assertIsNone(self.base.tag('claim:12'))
        self.assertIsNone(self.base.tag('claim:13'))

    def test_alarm_highlight_survives_theme_switch_without_starting_audio(self):
        self.login_and_play()
        self.c._alerts([{'bed_id': 10, 'call': {'show': True, 'record_id': 9}}])
        t = self.window.tiles[7]
        self.assertTrue(t.property('alarm'))
        self.assertFalse(t.want_audio)
        self.window.apply_theme('light')
        self.assertTrue(t.property('alarm'))
        self.assertEqual(self.window.alarm_list.count(), 1)
        self.assertFalse(t.want_audio)
        self.c._alerts([{'bed_id': 10, 'call': {'show': False, 'record_id': 9}}])
        self.assertFalse(t.property('alarm'))

    def test_four_columns_fit_without_clipping_controls(self):
        self.login_and_play()
        self.c._claims([claim(id=8+i, claim_id=8+i, bed_id=11+i) for i in range(3)])
        for tile in self.window.tiles.values(): tile.play_video()
        self.window.resize(1280, 720)
        self.window.column_buttons[4].click()
        self.settle()
        self.assertLessEqual(self.window.wall.width(), self.window.scroll.viewport().width())
        for tile in self.window.tiles.values():
            self.assertLessEqual(tile.geometry().right(), self.window.wall.width())
            for control in (tile.listen_button, tile.toggle, tile.release_button):
                self.assertLessEqual(control.mapTo(tile, control.rect().bottomRight()).x(), tile.width())

    def test_multibed_video_boxes_follow_sixteen_by_nine(self):
        self.login_and_play()
        self.c._claims([claim(id=8+i, claim_id=8+i, bed_id=11+i) for i in range(3)])
        for tile in self.window.tiles.values(): tile.play_video()
        self.window.resize(1440, 820)
        self.window.column_buttons[2].click()
        self.settle()
        for tile in self.window.tiles.values():
            self.assertLessEqual(abs(tile.surface.width() * 9 / 16 - tile.surface.height()), 2)
