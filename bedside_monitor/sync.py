"""Qt 主线程保持长连接；阻塞 HTTP 在单独线程执行，不阻塞视频和界面。"""
from __future__ import annotations

import json
import platform
import queue
import threading
import time
import uuid
from urllib.parse import urlsplit
from PySide6.QtCore import QObject, QThread, QTimer, Signal
from camera_monitor.cloud_channel import CloudChannel, channel_url
from camera_monitor.credentials import CredentialError
from . import __version__
from .api import ApiError, PERMANENT_FAILURES
from .state import SessionStore, active_claim, claim_id, device_ip, route_ip


class Requests(QThread):
    result = Signal(str, object)
    failure = Signal(str, object)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.jobs = queue.PriorityQueue()
        self.cancel = threading.Event()
        self.serial = 0

    def submit(self, tag, fn, args, priority=10):
        self.serial += 1
        self.jobs.put((priority, self.serial, tag, fn, args))

    def discard_pending(self):
        while True:
            try:
                self.jobs.get_nowait()
            except queue.Empty:
                break

    def stop(self):
        self.cancel.set()
        self.discard_pending()

    def run(self):
        while not self.cancel.is_set():
            try:
                _, _, tag, fn, args = self.jobs.get(timeout=.2)
            except queue.Empty:
                continue
            try:
                data = fn(*args)
                if not self.cancel.is_set():
                    self.result.emit(tag, data)
            except ApiError as exc:
                if not self.cancel.is_set():
                    self.failure.emit(tag, exc)
            except Exception:
                if not self.cancel.is_set():
                    self.failure.emit(tag, ApiError(message='请求暂时未完成，请稍后重试。'))


class BedsideChannel(CloudChannel):
    def __init__(self, url, hello, heartbeat_payload, parent=None):
        super().__init__(url, hello, parent, heartbeat_ms=10_000, silence_limit=25)
        self.heartbeat_payload = heartbeat_payload

    def _beat(self):
        super()._beat()
        if self.online:
            self.send(dict(self.heartbeat_payload(), type='heartbeat'))

    def _log_once(self, text):
        # 不复用旧通道的底层错误文字；安全存储、服务器地址和请求均不进入日志。
        pass


class Controller(QObject):
    beds_changed = Signal(list)
    # QVariantMap 会丢掉整数键；保留Python对象，按claim_id/bed_id索引不可转成Qt字典。
    claims_changed = Signal(object)
    alerts_changed = Signal(object)
    notice = Signal(str)
    session_changed = Signal(object)
    connection_changed = Signal(bool)
    busy_changed = Signal(bool)
    exit_ready = Signal()

    def __init__(self, client, settings, store=None, parent=None, clock=time.monotonic,
                 worker=None, channel_factory=BedsideChannel, ip_resolver=route_ip):
        super().__init__(parent)
        self.client, self.settings = client, settings
        self.store = store or SessionStore()
        self.clock, self.channel_factory, self.ip_resolver = clock, channel_factory, ip_resolver
        self.worker = worker or Requests(self)
        self.worker.result.connect(self._result)
        self.worker.failure.connect(self._failure)
        self.worker.finished.connect(self._worker_finished)
        self.worker.start()
        self.token = self.auth_code = ''
        self.profile = {}
        self.beds, self.claims, self.alerts = [], {}, {}
        self.released_ids = set()
        self.channel = None
        self.pending = {}
        self.epoch = 0
        self.logged_in = self.closing = False
        self.last_beat = self.last_alerts = self.last_beds = -1000.0
        self.local_ip = ''
        self.uid = str(settings.value('client_uid', '') or uuid.uuid4().hex)
        settings.setValue('client_uid', self.uid)
        settings.sync()
        self.timer = QTimer(self)
        self.timer.setInterval(1000)
        self.timer.timeout.connect(self.tick)

    def restore(self):
        try:
            session = self.store.load_session()
        except CredentialError as exc:
            self.notice.emit(str(exc))
            return
        if session and session.get('auth_code'):
            self.login(session['auth_code'])

    def _request(self, kind, fn, args=(), priority=10):
        if self.closing and kind != 'quit':
            return
        if any(v['kind'] == kind for v in self.pending.values()):
            return
        tag = f'{self.epoch}:{uuid.uuid4().hex}'
        self.pending[tag] = dict(kind=kind, epoch=self.epoch)
        if kind.startswith('detail:'):
            self.pending[tag]['revision'] = self.claims.get(int(kind.split(':')[1]), {}).get('revision')
        self.worker.submit(tag, fn, args, priority)

    def login(self, auth_code):
        if not auth_code.strip():
            self.notice.emit('请输入管理员提供的床位监护授权码。')
            return
        self.auth_code = auth_code.strip()
        self.busy_changed.emit(True)
        self._request('login', self.client.login, (self.auth_code, self.uid, platform.node()[:120], __version__), 0)

    def refresh(self):
        if self.logged_in:
            self.last_beds = self.clock()
            self._request('beds', self.client.beds, (self.token,), 5)

    def _ip(self, requested_device=''):
        target = requested_device or next((str(c.get('device_ip') or '') for c in self.claims.values()
                                           if c.get('device_ip')), '')
        target = target or next((device_ip(b) for b in self.beds if device_ip(b)), '')
        return self.ip_resolver(target)

    def heartbeat_payload(self):
        return dict(pc_lan_ip=self.local_ip, claim_ids=list(self.claims))

    def claim(self, bed):
        ip = self._ip(device_ip(bed))
        if not ip:
            self.notice.emit('未找到通往床旁屏的网络，请先连接机构局域网。')
            return
        if self.claims and self.local_ip and ip != self.local_ip:
            self.notice.emit('此床旁屏使用了不同网络，请让所有床旁屏与电脑连接同一局域网后再认领。')
            return
        self.local_ip = ip
        self._request(f"claim:{int(bed['bed_id'])}", self.client.claim,
                      (self.token, int(bed['bed_id']), ip), 2)

    def release(self, cid):
        self._request(f'release:{int(cid)}', self.client.release, (self.token, int(cid)), 1)

    def refresh_claim(self, cid):
        if int(cid) in self.claims:
            self._request(f'detail:{int(cid)}', self.client.claim_detail, (self.token, int(cid)), 4)

    def release_all(self):
        self._request('release-all', self.client.release_all, (self.token,), 1)

    def logout(self):
        self._request('logout', self.client.release_all, (self.token,), 0)

    def tick(self):
        if not self.logged_in or self.closing:
            return
        now = self.clock()
        ip = self._ip()
        changed = bool(ip and ip != self.local_ip)
        if ip:
            self.local_ip = ip
        online = self.channel is not None and self.channel.online
        if changed or (not online and now - self.last_beat >= 10):
            self.last_beat = now
            if online:
                self.channel.send(dict(self.heartbeat_payload(), type='heartbeat'))
            elif self.local_ip:
                self._request('heartbeat', self.client.heartbeat,
                              (self.token, self.local_ip, list(self.claims)), 1)
        if not online and now - self.last_alerts >= 2:
            self.last_alerts = now
            self._request('alerts', self.client.alerts, (self.token,), 3)
        if now - self.last_beds >= 10:
            self.refresh()

    def _result(self, tag, data):
        context = self.pending.pop(tag, None)
        if not context or context['epoch'] != self.epoch:
            return
        kind = context['kind']
        if kind == 'quit':
            self._finish_quit()
        elif kind == 'login':
            self.busy_changed.emit(False)
            token = data.get('token')
            if not isinstance(token, str) or not token:
                self.notice.emit('登录响应不完整，请稍后重试。')
                return
            self.token, self.profile, self.logged_in = token, data.get('profile') or {}, True
            try:
                self.store.save_session(self.auth_code, self.token)
            except CredentialError as exc:
                self.notice.emit(str(exc))
            self.released_ids.clear()
            self._claims(data.get('claims', []), replace=True)
            self.session_changed.emit(self.profile)
            self.local_ip = self._ip()
            self._open_channel(data.get('ws_url') or channel_url(self.client.base_url))
            self.last_beds = self.last_beat = self.last_alerts = -1000.0
            self.timer.start()
            self.tick()
        elif kind == 'beds':
            rows = data.get('beds', [])
            self.beds = [b for b in rows if isinstance(b, dict) and b.get('bed_id')]
            self.beds_changed.emit(self.beds)
            # 屏换IP或由离线恢复时重新取权威凭据；不把列表里的占用信息当播放授权。
            for cid in list(self.claims):
                self.refresh_claim(cid)
        elif kind.startswith('claim:') or kind.startswith('detail:'):
            if kind.startswith('detail:'):
                cid = int(kind.split(':')[1])
                current = self.claims.get(cid, {})
                if current.get('revision') != context.get('revision') and data.get('revision') != current.get('revision'):
                    return
            self._claims([data])
            if kind.startswith('claim:'):
                self.refresh()
        elif kind.startswith('release:'):
            cid = int(kind.split(':')[1])
            self.released_ids.add(cid)
            self.claims.pop(cid, None)
            self._emit_claims()
            self.refresh()
        elif kind == 'release-all':
            self.released_ids.update(self.claims)
            self.claims.clear()
            self._emit_claims()
            self.refresh()
        elif kind == 'logout':
            self._revoke('已退出登录。')
        elif kind == 'heartbeat':
            self._claims(data.get('claims', []))
        elif kind == 'alerts':
            self._alerts(data.get('alerts', []), replace=True)

    def _failure(self, tag, error):
        context = self.pending.pop(tag, None)
        if not context or context['epoch'] != self.epoch:
            return
        kind = context['kind']
        if kind == 'quit':
            self.notice.emit('暂未收到释放确认，关闭后认领会在心跳超时后自动释放。')
            self._finish_quit()
            return
        self.busy_changed.emit(False)
        if kind.startswith('detail:') and error.failure_code in ('CLAIM_NOT_FOUND', 'BED_NOT_FOUND'):
            self.claims.pop(int(kind.split(':')[1]), None)
            self._emit_claims()
        elif error.failure_code in PERMANENT_FAILURES:
            self._revoke(str(error))
        elif self.logged_in and (error.failure_code == 'INVALID_TOKEN' or error.status == 401):
            if self.channel:
                self.channel.stop()
            self.login(self.auth_code)
        else:
            self.notice.emit(str(error))

    def _open_channel(self, url):
        if self.channel:
            self.channel.stop()
            self.channel.deleteLater()
        expected, actual = urlsplit(self.client.base_url), urlsplit(str(url))
        if actual.scheme not in ('wss', 'ws') or actual.hostname != expected.hostname \
                or (actual.scheme == 'ws' and expected.scheme != 'http') or actual.username or actual.password:
            self.notice.emit('实时连接地址不可用，已改用网络轮询保持监护。')
            self.channel = None
            return
        self.channel = self.channel_factory(str(url),
            lambda: dict(token=self.token, client_uid=self.uid, app_version=__version__), self.heartbeat_payload, self)
        self.channel.online_changed.connect(self._online)
        self.channel.message.connect(self._message)
        self.channel.denied.connect(self._denied)
        self.channel.replaced.connect(self._replaced)
        self.channel.start()

    def _online(self, online):
        self.connection_changed.emit(online)
        if online:
            self.channel.send(dict(self.heartbeat_payload(), type='heartbeat'))
        else:
            self.last_beat = self.last_alerts = -1000.0
            self.tick()

    def _message(self, message):
        kind = message.get('type')
        if kind in ('welcome', 'heartbeat_ack', 'claim_state'):
            rows = message.get('claims')
            if rows is None and isinstance(message.get('data'), dict):
                rows = message['data'].get('claims')
            if rows is None and isinstance(message.get('claim'), dict):
                rows = [message['claim']]
            if rows is None and (message.get('claim_id') or message.get('id')):
                rows = [message]
            if isinstance(rows, list):
                self._claims(rows)
        elif kind == 'bed_alert':
            payload = message.get('data') if isinstance(message.get('data'), dict) else message
            self._alerts(payload.get('alerts') or [payload])
        elif kind == 'revoked':
            self._denied(str(message.get('failure_code') or 'INVALID_TOKEN'))
        elif kind == 'ping' and self.channel:
            self.channel.send({'type': 'pong'})

    def _denied(self, code):
        if code == 'INVALID_TOKEN' and self.auth_code:
            self.claims.clear()
            self._emit_claims()
            if self.channel:
                self.channel.stop()
            self.login(self.auth_code)
        else:
            self._revoke(str(ApiError(code)))

    def _replaced(self):
        self._revoke('本工作站的连接已被新的登录替代，请重新登录。')

    def _claims(self, rows, replace=False):
        fresh = {} if replace else dict(self.claims)
        for row in rows:
            if not isinstance(row, dict):
                continue
            try:
                cid = claim_id(row)
            except (ValueError, TypeError):
                continue
            if not cid:
                continue
            if not active_claim(row):
                self.released_ids.add(cid)
                fresh.pop(cid, None)
                continue
            if cid in self.released_ids:
                continue
            previous = self.claims.get(cid, {})
            same_revision = not row.get('revision') or previous.get('revision') == row.get('revision')
            merged = dict(previous if same_revision else {}, **row)
            if merged.get('bed_id'):
                fresh[cid] = merged
        self.claims = fresh
        self._emit_claims()

    def _emit_claims(self):
        owned = {int(c['bed_id']) for c in self.claims.values()}
        self.alerts = {bed: value for bed, value in self.alerts.items() if bed in owned}
        self.claims_changed.emit(dict(self.claims))
        self.alerts_changed.emit(dict(self.alerts))

    def _alerts(self, rows, replace=False):
        owned = {int(c['bed_id']) for c in self.claims.values()}
        current = {} if replace else dict(self.alerts)
        for row in rows:
            if isinstance(row, dict):
                try:
                    bed = int(row.get('bed_id') or 0)
                except (ValueError, TypeError):
                    continue
                if bed in owned:
                    current[bed] = row
        self.alerts = current
        self.alerts_changed.emit(dict(current))

    def _revoke(self, message):
        self.timer.stop()
        self.logged_in = False
        self.epoch += 1
        self.pending.clear()
        self.worker.discard_pending()
        if self.channel:
            self.channel.stop()
        self.claims.clear()
        self.alerts.clear()
        self.token = ''
        self.auth_code = ''
        self._emit_claims()
        self.session_changed.emit(None)
        self.notice.emit(message)
        try:
            self.store.clear_session()
        except CredentialError as exc:
            self.notice.emit(str(exc))

    def shutdown(self):
        if self.closing:
            return
        self.closing = True
        self.timer.stop()
        if self.channel:
            self.channel.stop()
        self.worker.discard_pending()
        self.pending.clear()
        if self.logged_in:
            self._request('quit', self.client.release_all, (self.token,), -100)
        else:
            self._finish_quit()

    def _finish_quit(self):
        self.claims.clear()
        self._emit_claims()
        self.worker.stop()

    def _worker_finished(self):
        self.client.close()
        if self.closing:
            self.exit_ready.emit()
