"""床位监护启动自动全屏的保护期：被系统挤出自动拉回，密码退出和退出软件后不再拉回。"""
import unittest
from unittest.mock import patch
from PySide6.QtCore import QTimer
import test_bedside_ui as fixtures
from camera_monitor.fullscreen_guard import FULLSCREEN_GUARD_SECONDS
APP = fixtures.APP


class Clock:
    now = 1000.0
    def __call__(self): return self.now


class FullscreenGuardTests(unittest.TestCase):
    setUp = fixtures.UiContracts.setUp
    cleanup = fixtures.UiContracts.cleanup

    def start(self):
        self.clock = Clock(); w = self.window
        w.fullscreen_guard.clock = self.clock
        # offscreen 平台不真改窗口状态：用 showFullScreen/showNormal 的真实调用计数 + 状态伪造
        self.shown = []
        def full(): self.shown.append('full'); w.setWindowState(w.windowState() | fixtures.Qt.WindowState.WindowFullScreen)
        def normal(): self.shown.append('normal'); w.setWindowState(fixtures.Qt.WindowState.WindowNoState)
        w.showFullScreen = full; w.showNormal = normal
        w.start_fullscreen(); APP.processEvents()
        self.assertTrue(w.isFullScreen())

    def push_out(self):
        self.window.setWindowState(fixtures.Qt.WindowState.WindowNoState); APP.processEvents()

    def test_system_exit_within_guard_returns_to_fullscreen_without_password(self):
        self.start()
        with patch('bedside_monitor.app.request_unlock', side_effect=AssertionError('no password')):
            self.push_out()
        self.assertTrue(self.window.isFullScreen())

    def test_after_guard_expires_not_reasserted(self):
        self.start(); self.clock.now += FULLSCREEN_GUARD_SECONDS + 1
        self.push_out(); self.assertFalse(self.window.isFullScreen())

    def test_password_exit_cancels_guard(self):
        self.start()
        with patch('bedside_monitor.app.request_unlock', return_value=True):
            self.window.exit_fullscreen(); APP.processEvents()
        self.assertFalse(self.window.isFullScreen()); self.assertFalse(self.window.fullscreen_guard.active)
        APP.processEvents(); self.window.reassert_fullscreen()
        self.assertFalse(self.window.isFullScreen())

    def test_wrong_password_keeps_fullscreen(self):
        self.start()
        with patch('bedside_monitor.app.request_unlock', return_value=False):
            self.window.exit_fullscreen()
        self.assertTrue(self.window.isFullScreen())

    def test_quitting_does_not_reassert(self):
        self.start(); w = self.window
        w.quitting = True; w.fullscreen_guard.arm()   # 即使保护期没被清也不得重新全屏
        self.push_out(); w.reassert_fullscreen()
        self.assertFalse(w.isFullScreen())

    def test_begin_quit_cancels_guard(self):
        self.start(); self.window.begin_quit()
        self.assertFalse(self.window.fullscreen_guard.active)
        self.push_out(); self.assertFalse(self.window.isFullScreen())

    def test_check_fullscreen_reasserts_silent_loss(self):
        self.start(); w = self.window
        w.blockSignals(True); w.setWindowState(fixtures.Qt.WindowState.WindowNoState); w.blockSignals(False)
        w.check_fullscreen(); self.assertTrue(w.isFullScreen())

    def test_start_fullscreen_skipped_when_quitting_and_logs(self):
        w = self.window; w.quitting = True
        w.start_fullscreen(); self.assertFalse(w.isFullScreen())
        w.quitting = False
        with self.assertLogs('bedside_monitor.app', 'INFO') as logs:
            w.start_fullscreen(); APP.processEvents()
        self.assertTrue(any('进入全屏' in m for m in logs.output))

    def test_reassert_has_min_interval(self):
        self.start(); w = self.window
        self.shown.clear()
        self.push_out(); self.assertEqual(self.shown, ['full'])
        self.push_out(); self.push_out()                  # 1 秒内再被挤出：不再拉回
        self.assertEqual(self.shown, ['full']); self.assertFalse(w.isFullScreen())
        self.clock.now += 1.5
        w.check_fullscreen(); self.assertEqual(self.shown, ['full', 'full']); self.assertTrue(w.isFullScreen())
