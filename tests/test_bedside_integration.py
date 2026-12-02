"""真实本机HTTP/WS传输，不访问生产，不启动RTSP或读取系统钥匙串。"""
import os
os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
import json
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from PySide6.QtCore import QSettings
from PySide6.QtNetwork import QHostAddress
from PySide6.QtWebSockets import QWebSocketServer
from PySide6.QtWidgets import QApplication
from bedside_monitor.api import BedsideClient
from bedside_monitor.sync import Controller
from bedside_monitor.state import SessionStore
from test_bedside_monitor import Vault, claim

APP = QApplication.instance() or QApplication([])


def until(predicate, seconds=4):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        APP.processEvents()
        if predicate():
            return True
        time.sleep(.005)
    return False


class LocalTransportTest(unittest.TestCase):
    def test_http_login_claim_ws_alert_fallback_and_exit_release(self):
        ws = QWebSocketServer('bedside-test', QWebSocketServer.SslMode.NonSecureMode)
        self.assertTrue(ws.listen(QHostAddress.SpecialAddress.LocalHost, 0))
        sockets, frames, http = [], [], []
        row = claim()
        state = {'claims': [], 'ws': f'ws://127.0.0.1:{ws.serverPort()}/api/bedside-monitor/ws'}

        def receive(socket, text):
            message = json.loads(text); frames.append(message)
            if message['type'] == 'hello':
                socket.sendTextMessage(json.dumps(dict(type='welcome', claims=state['claims'], heartbeat_interval=10, lease_seconds=30)))
            elif message['type'] == 'heartbeat':
                socket.sendTextMessage(json.dumps(dict(type='heartbeat_ack', claims=state['claims'])))
            elif message['type'] == 'ping':
                socket.sendTextMessage('{"type":"pong"}')

        def accept():
            socket = ws.nextPendingConnection(); sockets.append(socket)
            socket.textMessageReceived.connect(lambda text: receive(socket, text))
        ws.newConnection.connect(accept)

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_): pass
            def do_GET(self): self.respond()
            def do_POST(self): self.respond()
            def do_DELETE(self): self.respond()
            def respond(self):
                body = json.loads(self.rfile.read(int(self.headers.get('Content-Length') or 0)) or b'{}')
                path = self.path.removeprefix('/api/bedside-monitor')
                http.append((self.command, path, body))
                if path == '/auth/login':
                    data = dict(token='local-test-token', profile={'id': 1, 'name': '测试护士站'}, ws_url=state['ws'], claims=state['claims'])
                elif path == '/beds':
                    data = {'beds': [{'bed_id': 10, 'bed_name': '301-1床', 'elder_name': '示例长者',
                        'device': {'lan_ip': '192.168.1.46', 'online': True}, 'claim': {'state': 'mine' if state['claims'] else 'free'}}]}
                elif path == '/claims' and self.command == 'POST':
                    state['claims'] = [row]; data = row
                elif path == '/claims/7':
                    data = row
                elif path == '/heartbeat':
                    data = {'claims': state['claims']}
                elif path == '/alerts':
                    data = {'alerts': [{'bed_id': 10, 'call': {'show': True, 'record_id': 1}},
                                        {'bed_id': 99, 'call': {'show': True, 'record_id': 2}}]}
                elif path == '/claims/release-all':
                    state['claims'] = []; data = {'released': True}
                else:
                    data = {}
                content = json.dumps(dict(code=1, message='成功', data=data)).encode()
                self.send_response(200); self.send_header('Content-Type', 'application/json'); self.send_header('Content-Length', str(len(content)))
                self.end_headers(); self.wfile.write(content)

        with patch('socket.getfqdn', return_value='localhost'):
            server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        server_thread = threading.Thread(target=server.serve_forever, daemon=True); server_thread.start()
        folder = tempfile.TemporaryDirectory()
        controller = Controller(BedsideClient(f'http://127.0.0.1:{server.server_port}/api/bedside-monitor'),
            QSettings(folder.name + '/prefs.ini', QSettings.Format.IniFormat), SessionStore(Vault()),
            ip_resolver=lambda _: '192.168.1.20')
        try:
            controller.login('local-test-code')
            self.assertTrue(until(lambda: controller.logged_in and controller.channel and controller.channel.online and controller.beds))
            controller.claim(controller.beds[0])
            self.assertTrue(until(lambda: 7 in controller.claims))
            controller.channel._beat()
            self.assertTrue(until(lambda: any(frame.get('type') == 'heartbeat' and frame.get('claim_ids') == [7] for frame in frames)))
            sockets[0].sendTextMessage(json.dumps({'type': 'bed_alert', 'bed_id': 10, 'bed_band': {'show': True, 'alarm_id': 9}}))
            self.assertTrue(until(lambda: controller.alerts.get(10, {}).get('bed_band', {}).get('alarm_id') == 9))
            # 真实WS断开后立即切HTTP，报警仍按本机认领范围过滤。
            ws.close()
            for socket in sockets: socket.close()
            self.assertTrue(until(lambda: controller.channel is not None and not controller.channel.online))
            controller.tick()
            self.assertTrue(until(lambda: any(path == '/alerts' for _, path, _ in http) and controller.alerts.get(10, {}).get('call', {}).get('show')))
            self.assertNotIn(99, controller.alerts)
            completed = []; controller.exit_ready.connect(lambda: completed.append(True))
            controller.shutdown()
            self.assertTrue(until(lambda: completed))
            self.assertTrue(any(path == '/claims/release-all' for _, path, _ in http))
            self.assertFalse(state['claims'])
        finally:
            controller.timer.stop()
            if controller.channel: controller.channel.stop()
            if controller.worker.isRunning(): controller.worker.stop(); controller.worker.wait(6000)
            controller.deleteLater(); APP.processEvents()
            for socket in sockets: socket.abort(); socket.deleteLater()
            ws.close(); server.shutdown(); server.server_close(); server_thread.join(2); folder.cleanup()


if __name__ == '__main__':
    unittest.main()
