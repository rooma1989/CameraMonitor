"""可选：真 PHP 隔离后端 + 真 Qt 客户端联调；只允许本机，默认跳过。

BEDSIDE_TEST_BASE_URL=http://127.0.0.1:18781/api/bedside-monitor
BEDSIDE_TEST_AUTH_CODE=<隔离fixture授权码> BEDSIDE_TEST_UID=<fixture电脑标识>
QT_QPA_PLATFORM=offscreen .venv/bin/python tests/bedside_backend_smoke.py
"""
import os
os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
import json
from pathlib import Path
import sys
import tempfile
from urllib.parse import urlsplit
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from PySide6.QtCore import QSettings
from PySide6.QtWidgets import QApplication
from bedside_monitor.api import BedsideClient
from bedside_monitor.sync import Controller
from bedside_monitor.state import SessionStore
from bedside_monitor.app import BedsideWindow
from test_bedside_monitor import Vault
from test_bedside_ui import PreviewDecoder
from test_bedside_integration import until


def main():
    base = os.environ.get('BEDSIDE_TEST_BASE_URL', '')
    code = os.environ.get('BEDSIDE_TEST_AUTH_CODE', '')
    if not base or not code:
        print('bedside real-backend smoke: skipped (set BEDSIDE_TEST_BASE_URL and BEDSIDE_TEST_AUTH_CODE)')
        return 0
    if urlsplit(base).hostname not in ('localhost', '127.0.0.1', '::1'):
        raise SystemExit('bedside backend smoke refuses non-loopback targets')
    app = QApplication.instance() or QApplication([])
    with tempfile.TemporaryDirectory() as folder:
        settings = QSettings(folder + '/prefs.ini', QSettings.Format.IniFormat)
        settings.setValue('client_uid', os.environ.get('BEDSIDE_TEST_UID') or 'fixture-' + uuid.uuid4().hex)
        # 内存Vault与预览解码器不可替换为真实凭据存储或真实设备连接。
        controller = Controller(BedsideClient(base), settings, SessionStore(Vault()), ip_resolver=lambda _: '192.168.1.20')
        window = BedsideWindow(controller, settings, decoder_factory=PreviewDecoder)
        window.show()
        frames, notices = [], []
        controller.notice.connect(notices.append)
        try:
            # 登录后默认按记忆/首次全部认领；预置“空记忆”让脚本仍只认领 beds[0]。
            controller.session_changed.connect(
                lambda profile: profile is not None and settings.setValue(controller._intent_key(), '[]'))
            controller.login(code)
            if not until(lambda: controller.logged_in and controller.beds and controller.channel and controller.channel.online, 8):
                raise RuntimeError('isolated backend login/beds/WS did not become ready')
            controller.channel.message.connect(lambda message: frames.append(message.get('type')))
            controller.claim(controller.beds[0])
            if not until(lambda: bool(controller.claims), 6):
                raise RuntimeError('isolated backend claim did not complete')
            cid = next(iter(controller.claims))
            controller.channel._beat()
            if not until(lambda: 'heartbeat_ack' in frames and 'bed_alert' in frames, 6):
                raise RuntimeError('isolated backend heartbeat/alarm push did not arrive')
            for tile in window.tiles.values():
                tile.render()
            app.processEvents()
            artifacts = Path(__file__).resolve().parents[1] / 'artifacts'
            artifacts.mkdir(exist_ok=True)
            window.grab().save(str(artifacts / 'bedside-monitor-real-backend-preview.png'))
            controller.release(cid)
            if not until(lambda: cid not in controller.claims, 6):
                raise RuntimeError('isolated backend release did not complete')
            if not until(lambda: 'claim_state' in frames, 6):
                raise RuntimeError('isolated backend claim_state push did not arrive')
            completed = []
            controller.exit_ready.connect(lambda: completed.append(True))
            controller.shutdown()
            if not until(lambda: bool(completed), 6):
                raise RuntimeError('isolated backend exit release did not complete')
            print(json.dumps(dict(actual_backend_login=True, beds=len(controller.beds), real_websocket=True,
                claim_and_release=True, ws_message_types=sorted(set(frames)),
                ui_tiles_after_release=len(window.tiles), exit_release_all=True)))
            return 0
        finally:
            controller.timer.stop()
            if controller.channel:
                controller.channel.stop()
            if controller.worker.isRunning():
                # 失败也先尝试释放已创建的fixture认领，不触碰服务器进程生命周期。
                if controller.logged_in and not controller.closing:
                    controller.shutdown()
                    until(lambda: not controller.worker.isRunning(), 6)
                controller.worker.stop()
                controller.worker.wait(6000)
            for tile in list(window.tiles.values()):
                tile.active_url = ''
                tile.stop_decoder()
            app.processEvents()
            window.close_allowed = True
            window.close()
            window.deleteLater()
            app.processEvents()


if __name__ == '__main__':
    raise SystemExit(main())
