"""Reported menu-indicator and alarm-card alignment regressions."""
from PySide6.QtWidgets import QLabel, QPushButton
import unittest
import test_bedside_ui as fixtures
from bedside_monitor.design import colors
APP = fixtures.APP


class AlignmentTests(unittest.TestCase):
    setUp = fixtures.UiContracts.setUp
    cleanup = fixtures.UiContracts.cleanup
    def test_menu_indicators_do_not_drop_below_the_button_center(self):
        for theme in ('dark', 'light'):
            self.window.apply_theme(theme)
            APP.processEvents()
            foreground = colors(theme)['ink-muted'].lstrip('#')
            target = tuple(int(foreground[i:i+2], 16) for i in (0, 2, 4))
            for name, button in (('settings', self.window.settings_button), ('account', self.window.account_button)):
                image = button.grab().toImage()
                scale = image.devicePixelRatio()
                ys = []
                for x in range(image.width()-round(11*scale), image.width()-round(2*scale)):
                    for y in range(round(3*scale), image.height()-round(3*scale)):
                        c = image.pixelColor(x, y)
                        if max(abs(a-b) for a,b in zip((c.red(),c.green(),c.blue()),target)) < 30:
                            ys.append(y / scale)
                if name == 'account':
                    self.assertTrue(ys, 'The account menu must retain a visible indicator')
                if ys:
                    self.assertLessEqual(abs((min(ys)+max(ys))/2 - button.height()/2), 3,
                                         (theme, name, min(ys), max(ys), button.height()))

    def test_alarm_details_and_action_align_after_the_icon(self):
        frame = self.window.alarm_list.itemWidget(self.window.alarm_list.item(0))
        title = frame.findChild(QLabel, 'alarmTitle')
        labels = [w for w in frame.findChildren(QLabel) if w.text()]
        action = frame.findChild(QPushButton)
        x = title.mapTo(frame, title.rect().topLeft()).x()
        for widget in labels + [action]:
            self.assertEqual(widget.mapTo(frame, widget.rect().topLeft()).x(), x)

    def test_alarm_card_reflows_long_details_without_clipping(self):
        self.controller.beds[0].update(building_name='很长的养老院区名称示例楼栋',
            room_name='护理专区第201号房间', elder_name='示例长者姓名较长')
        for width in (1280, 1440, 1920):
            self.window.resize(width, 820)
            self.window.alerts_changed(self.controller.alerts)
            for _ in range(5):
                APP.processEvents()
            frame = self.window.alarm_list.itemWidget(self.window.alarm_list.item(0))
            for widget in frame.findChildren(QLabel) + frame.findChildren(QPushButton):
                bottom = widget.mapTo(frame, widget.rect().bottomRight()).y()
                self.assertLessEqual(bottom, frame.height() - 12)
                self.assertGreaterEqual(widget.height(), widget.minimumSizeHint().height())
