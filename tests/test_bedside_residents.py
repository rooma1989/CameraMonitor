"""Resident summaries and in-memory avatar lifecycle, without real network data."""
import unittest
import threading
import time
from PySide6.QtCore import QObject, Signal, QByteArray, QBuffer, QIODevice, Qt
from PySide6.QtGui import QImage, QColor, QImageReader
from PySide6.QtNetwork import QNetworkReply
from PySide6.QtCore import QTimer
from PySide6.QtTest import QTest
import test_bedside_ui as fixtures
from bedside_monitor.residents import AvatarCache, resident_summary
APP = fixtures.APP


def png():
    image = QImage(64, 64, QImage.Format.Format_RGB32)
    image.fill(QColor('#2255cc'))
    buffer = QBuffer()
    buffer.open(QIODevice.OpenModeFlag.WriteOnly)
    image.save(buffer, 'PNG')
    return bytes(buffer.data())


def bed(url, elder_id=1, bed_id=10):
    return dict(bed_id=bed_id, elder_name='原姓名', resident=dict(id=elder_id, name='测试老人',
        avatar_url=url, gender_text='女', age=82, care_level_name='三级'))


class Reply(QObject):
    readyRead = Signal()
    finished = Signal()
    def __init__(self):
        super().__init__(); self.data = b''; self.aborted = False
    def readAll(self):
        data, self.data = self.data, b''
        return QByteArray(data)
    def setReadBufferSize(self, _): pass
    def attribute(self, _): return 200
    def error(self): return QNetworkReply.NetworkError.NoError
    def abort(self): self.aborted = True
    def complete(self, data):
        self.data = data; self.readyRead.emit(); self.finished.emit()


class Network(QObject):
    def __init__(self): super().__init__(); self.requests = []
    def get(self, request):
        reply = Reply(); self.requests.append((request, reply)); return reply


class AvatarTests(unittest.TestCase):
    def setUp(self):
        self.network = Network(); self.cache = AvatarCache(manager=self.network)
        self.addCleanup(self.cache.clear)
    def settle(self):
        for _ in range(3): APP.processEvents()
    def wait_for(self, predicate):
        deadline = time.monotonic() + 2
        while not predicate() and time.monotonic() < deadline:
            QTest.qWait(10)
        self.assertTrue(predicate(), 'Asynchronous photo operation did not finish')
    def test_old_api_and_missing_values_are_explicit(self):
        summary = resident_summary({'elder_name': '旧接口姓名'})
        self.assertEqual(summary['name'], '旧接口姓名')
        self.assertEqual(summary['demographics'], '性别未填写 · 年龄未填写')
        self.assertEqual(summary['care'], '护理：未填写')
        summary = resident_summary(bed('https://cdn.example/one.png'))
        self.assertEqual(summary['name'], '测试老人')
        self.assertEqual(summary['demographics'], '女 · 82岁')
        self.assertEqual(summary['care'], '护理：三级')
    def test_avatar_is_decoded_in_memory_without_api_credentials(self):
        url = 'https://cdn.example/one.png'; self.cache.set_beds([bed(url)])
        self.assertIsNone(self.cache.image(url)); self.settle()
        request, reply = self.network.requests[0]
        headers = [bytes(header).lower() for header in request.rawHeaderList()]
        self.assertNotIn(b'authorization', headers)
        self.assertNotIn(b'token', headers)
        reply.complete(png()); self.settle()
        self.wait_for(lambda: url in self.cache.images)
        self.assertEqual(self.cache.image(url).pixelColor(10, 10).name(), '#2255cc')
    def test_old_resident_and_logout_discard_late_photo(self):
        old = 'https://cdn.example/old.png'; new = 'https://cdn.example/new.png'
        self.cache.set_beds([bed(old)]); self.cache.image(old); self.settle()
        reply = self.network.requests[0][1]
        self.cache.set_beds([bed(new, elder_id=2)])
        self.assertTrue(reply.aborted)
        reply.complete(png()); self.settle()
        self.assertIsNone(self.cache.image(old))
        self.cache.image(new); self.settle(); late = self.network.requests[-1][1]
        self.cache.clear(); late.complete(png()); self.settle()
        self.assertIsNone(self.cache.image(new))
    def test_oversize_and_unsafe_photos_do_not_block_or_load(self):
        urls = ['http://cdn.example/one.png', 'file:///tmp/private.png', 'https://user:secret@cdn.example/one.png']
        self.cache.set_beds([bed(url, i, i) for i, url in enumerate(urls)])
        for url in urls: self.cache.image(url)
        self.settle(); self.assertFalse(self.network.requests)
        url = 'https://cdn.example/large.png'
        self.cache.set_beds([bed(url)]); self.cache.image(url); self.settle()
        reply = self.network.requests[-1][1]; reply.complete(b'x' * (2 * 1024 * 1024 + 1)); self.settle()
        self.assertTrue(reply.aborted); self.assertIsNone(self.cache.image(url))
    def test_only_two_avatar_downloads_run_at_once(self):
        urls = [f'https://cdn.example/{i}.png' for i in range(5)]
        self.cache.set_beds([bed(url, i, i) for i,url in enumerate(urls)])
        for url in urls: self.cache.image(url)
        self.settle(); self.assertEqual(len(self.network.requests), 2)
        self.network.requests[0][1].complete(png()); self.settle()
        self.wait_for(lambda: len(self.network.requests) == 3)
        self.assertEqual(len(self.network.requests), 3)

    def test_avatar_requests_never_load_or_save_host_cookies(self):
        from PySide6.QtNetwork import QNetworkRequest
        url = 'https://cdn.example/one.png'
        self.cache.set_beds([bed(url)]); self.cache.image(url); self.settle()
        request = self.network.requests[0][0]
        for attr in (QNetworkRequest.Attribute.CookieLoadControlAttribute, QNetworkRequest.Attribute.CookieSaveControlAttribute):
            self.assertEqual(request.attribute(attr), QNetworkRequest.LoadControl.Manual)

    def test_slow_photo_decode_keeps_ui_timer_running_and_discards_logout_result(self):
        from unittest.mock import patch
        started, release = threading.Event(), threading.Event()
        gui_thread = threading.get_ident()
        threads, ticks = [], []
        original = QImageReader.read
        def slow_read(reader):
            threads.append(threading.get_ident()); started.set()
            release.wait(3)
            return original(reader)
        timer = QTimer(); timer.setInterval(10); timer.timeout.connect(lambda: ticks.append(1))
        timer.start()
        try:
            with patch('bedside_monitor.residents.QImageReader.read', slow_read):
                url = 'https://cdn.example/one.png'
                self.cache.set_beds([bed(url)]); self.cache.image(url); self.settle()
                self.network.requests[0][1].complete(png())
                deadline = time.monotonic() + 1
                while not started.is_set() and time.monotonic() < deadline: QTest.qWait(5)
                self.assertTrue(started.is_set())
                self.assertNotEqual(threads[0], gui_thread, 'Image decoding must not block the GUI/heartbeat thread')
                # Wait for observed ticks, not a 70ms wall-clock deadline on a busy CI host.
                self.wait_for(lambda: len(ticks) >= 3)
                self.assertNotIn(url, self.cache.images, 'The test decoder must still be blocked')
                self.cache.clear(); release.set(); QTest.qWait(50)
                self.assertNotIn(url, self.cache.images)
        finally:
            release.set(); timer.stop()
            self.cache.decode_pool.waitForDone(1000)
            APP.processEvents()


class ResidentUiTests(unittest.TestCase):
    setUp = fixtures.UiContracts.setUp
    cleanup = fixtures.UiContracts.cleanup
    def test_left_bed_row_exposes_approved_information_and_real_avatar(self):
        row = self.controller.beds[0]
        row.update(bed('https://cdn.example/one.png'))
        self.window.avatar_cache.set_beds(self.controller.beds)
        self.window.avatar_cache.images['https://cdn.example/one.png'] = QImage.fromData(png())
        self.window.render_beds()
        for _ in range(4): APP.processEvents()
        item = self.window.bed_list.item(0)
        for value in ('测试老人', '女', '82岁', '护理：三级'):
            self.assertIn(value, item.text())
        rect = self.window.bed_list.visualItemRect(item)
        image = self.window.bed_list.viewport().grab().toImage()
        self.assertEqual(image.pixelColor(rect.right()-36, rect.center().y()).name(), '#2255cc')
