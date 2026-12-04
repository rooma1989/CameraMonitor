"""Packaged checks must leave the operator's settings, vault and startup alone."""
import importlib.util
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
from PySide6.QtWidgets import QApplication


class BedsideLauncherTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_smoke_window_has_isolated_settings_and_never_connects(self):
        path = Path(__file__).resolve().parents[1] / 'packaging/bedside_launcher.py'
        spec = importlib.util.spec_from_file_location('bedside_launcher_check', path)
        launcher = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(launcher)
        self.assertTrue(callable(getattr(launcher, 'smoke_window', None)), 'isolated packaged check is missing')
        with tempfile.TemporaryDirectory() as folder, \
                patch('bedside_monitor.app.BedsideAutoStart', side_effect=AssertionError('startup touched')), \
                patch('bedside_monitor.api.BedsideClient.call', side_effect=AssertionError('network touched')), \
                patch('bedside_monitor.state.SessionStore.vault', side_effect=AssertionError('session vault touched')):
            window = launcher.smoke_window(folder)
            try:
                window.show()
                self.app.processEvents()
                self.assertTrue(Path(window.settings.fileName()).resolve().is_relative_to(Path(folder).resolve()))
                self.assertEqual(window.settings.fileName(), window.lock.settings.fileName())
                self.assertFalse(window.controller.logged_in)
                self.assertFalse(window.isFullScreen())
                self.assertFalse(window.autostart.is_enabled())
                self.assertEqual({}, window.tiles)
            finally:
                window.begin_quit()
                until = time.monotonic() + 5
                while not window.close_allowed and time.monotonic() < until:
                    self.app.processEvents()
                    time.sleep(.01)
                self.assertTrue(window.close_allowed)
                self.assertTrue(window.controller.workers_closed)
                window.deleteLater()
                self.app.processEvents()

    def test_packaged_icon_works_without_old_camera_monitor_assets(self):
        import shutil
        import bedside_monitor.app as client_app
        root=Path(__file__).resolve().parents[1]
        spec=importlib.util.spec_from_file_location('bedside_icon_check',root/'packaging/bedside_launcher.py')
        launcher=importlib.util.module_from_spec(spec);spec.loader.exec_module(launcher)
        with tempfile.TemporaryDirectory() as folder:
            assets=Path(folder)/'bedside_monitor/assets';assets.mkdir(parents=True)
            shutil.copy(root/'bedside_monitor/assets/bedside-icon-v2.png',assets/'bedside-icon-v2.png')
            with patch.object(client_app,'__file__',str(assets.parent/'app.py')):
                window=launcher.smoke_window(folder)
            try:self.assertFalse(window.windowIcon().isNull(),'Bedside bundle must carry its own icon')
            finally:
                window.begin_quit();until=time.monotonic()+5
                while not window.close_allowed and time.monotonic()<until:self.app.processEvents();time.sleep(.01)
                self.assertTrue(window.close_allowed);window.deleteLater();self.app.processEvents()
