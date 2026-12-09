import os
os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
import tempfile
import unittest
from PySide6.QtCore import QObject, QSettings, QTimer, Signal, Qt
from PySide6.QtGui import QImage, QPainter, QColor
from PySide6.QtWidgets import QApplication
from bedside_monitor.app import BedsideWindow
from bedside_monitor.sync import Controller
from bedside_monitor.state import SessionStore
from test_bedside_monitor import ManualWorker, FakeChannel, Vault, claim
from unittest.mock import Mock

APP = QApplication.instance() or QApplication([])


class PreviewDecoder(QObject):
    ready = Signal(str); recovering = Signal(str); error = Signal(str); finished = Signal()
    def __init__(self, url, parent=None, **_):
        super().__init__(parent); self.running = False; self.frame = None
        owner = self
        class Cancel:
            def set(self):
                if owner.running:
                    owner.running = False; QTimer.singleShot(0, owner.finished.emit)
        self.cancel = Cancel()
    def start(self):
        self.running = True
        self.frame = QImage(640, 360, QImage.Format.Format_RGB32)
        self.frame.fill(QColor('#dbe7e5'))
        painter = QPainter(self.frame)
        painter.fillRect(0, 250, 640, 110, QColor('#c3d1cf'))
        painter.fillRect(145, 170, 350, 100, QColor('#f9fafb'))
        painter.fillRect(160, 180, 80, 50, QColor('#e2e8f0'))
        painter.setPen(QColor('#475569')); painter.drawText(self.frame.rect(), Qt.AlignmentFlag.AlignCenter, '模拟预览 · 非真实设备画面')
        painter.end(); self.ready.emit('实时画面 · 无音频')
    def take_frame(self): image = self.frame; self.frame = None; return image
    def isRunning(self): return self.running


def build_preview(folder):
    settings = QSettings(folder + '/prefs.ini', QSettings.Format.IniFormat)
    api = Mock(); api.base_url = 'https://test.invalid/api/bedside-monitor'
    controller = Controller(api, settings, SessionStore(Vault()), worker=ManualWorker(), channel_factory=FakeChannel,
                            ip_resolver=lambda _: '192.168.1.20')
    window = BedsideWindow(controller, settings, decoder_factory=PreviewDecoder)
    controller.profile = {'id': 1, 'institution_name': '云栖示例院区 · 二楼护士站'}
    controller.logged_in = True; controller.session_changed.emit(controller.profile)
    controller.beds = [
        {'bed_id': 10, 'building_name': '颐养楼', 'floor_name': '2层', 'room_name': '201室', 'bed_name': '1床', 'elder_name': '示例长者甲', 'device': {'online': True}, 'claim': {'state': 'mine'}},
        {'bed_id': 11, 'building_name': '颐养楼', 'floor_name': '2层', 'room_name': '201室', 'bed_name': '2床', 'elder_name': '示例长者乙', 'device': {'online': True}, 'claim': {'state': 'mine'}},
        {'bed_id': 12, 'building_name': '颐养楼', 'floor_name': '2层', 'room_name': '202室', 'bed_name': '1床', 'elder_name': '示例长者丙', 'device': {'online': False}, 'claim': {'state': 'free'}},
        {'bed_id': 13, 'building_name': '颐养楼', 'floor_name': '2层', 'room_name': '202室', 'bed_name': '2床', 'elder_name': '示例长者丁', 'device': {'online': True}, 'claim': {'state': 'other', 'profile_name': '三楼工作站'}},
    ]
    controller.beds_changed.emit(controller.beds)
    controller._claims([claim(), claim(id=8, claim_id=8, bed_id=11, grant_state='unsupported', password=None)])
    # 预览夹具明确模拟护工手动打开；真实软件启动不播放。
    for tile in window.tiles.values(): tile.play_video()
    controller._alerts([{'bed_id': 10, 'bed_band': {'show': True, 'alarm_id': 1, 'alarm_short_name': '离床报警'}}])
    if getattr(window, 'alarm_popup', None): window.alarm_popup.close()
    window.connection_changed(True)
    return window, controller


class UiContracts(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory(); self.addCleanup(self.folder.cleanup)
        self.window, self.controller = build_preview(self.folder.name)
        self.window.show(); APP.processEvents()
        self.addCleanup(self.cleanup)

    def cleanup(self):
        self.controller.timer.stop()
        for tile in self.window.tiles.values(): tile.active_url = ''; tile.stop_decoder()
        APP.processEvents()
        self.window.close_allowed = True; self.window.close(); self.window.deleteLater(); APP.processEvents()

    def test_real_widget_beds_ownership_search_and_alert_scope(self):
        self.assertEqual(len(self.window.tiles), 2)
        self.assertEqual(self.window.alarm_list.count(), 1)
        self.window.search.setText('202')
        self.assertEqual(self.window.bed_list.count(), 2)
        free, other = self.window.bed_list.item(0), self.window.bed_list.item(1)
        self.assertTrue(free.flags() & Qt.ItemFlag.ItemIsUserCheckable)
        self.assertEqual(free.checkState(), Qt.CheckState.Unchecked)
        self.assertFalse(other.flags() & Qt.ItemFlag.ItemIsUserCheckable)

    def test_revoked_claim_immediately_removes_video_and_alarm(self):
        self.controller._message({'type': 'claim_state', 'id': 7, 'bed_id': 10, 'status': 0, 'state': 'released'})
        APP.processEvents()
        self.assertNotIn(7, self.window.tiles)
        self.assertEqual(self.window.alarm_list.count(), 0)

    def test_alarm_opens_correct_video_and_unsupported_reason_remains_visible(self):
        self.window.tiles[7].toggle_video(); self.assertFalse(self.window.tiles[7].want_video)
        self.window.open_alarm(self.window.alarm_list.item(0))
        self.assertTrue(self.window.tiles[7].want_video)
        self.assertIn('暂不支持视频', self.window.tiles[8].status.text())

    def test_layout_remains_usable_at_1024_and_1440(self):
        for width in (1024, 1440):
            self.window.resize(width, 800); APP.processEvents()
            self.assertGreater(self.window.bed_list.width(), 160)
            self.assertGreater(self.window.alarm_list.width(), 160)
            self.assertGreater(self.window.tiles[7].surface.width(), 150)


if __name__ == '__main__':
    unittest.main()
