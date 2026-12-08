"""Qt 主线程保持长连接；阻塞 HTTP 在单独线程执行，不阻塞视频和界面。"""
from __future__ import annotations

import hashlib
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
from .api import ApiError, BedsideClient, PERMANENT_FAILURES
from .state import (SessionStore, active_claim, bed_claim_state, claim_id, device_ip, occupant_name,
                    route_ip, timeout_release, title)

# 断网被后台释放后的自动认回：最多尝试这么多次，间隔指数退避，避免后台持续拒绝时死循环。
RECLAIM_MAX_ATTEMPTS = 6
RECLAIM_BASE_DELAY = 5
RECLAIM_MAX_DELAY = 60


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
    network_notice = Signal(str)     # 网络失败类提示；网络恢复后窗口可自动收起
    network_restored = Signal()
    session_changed = Signal(object)
    connection_changed = Signal(bool)
    busy_changed = Signal(bool)
    exit_ready = Signal()
    lost_claims_changed = Signal(object)
    pending_changed = Signal()

    def __init__(self, client, settings, store=None, parent=None, clock=time.monotonic,
                 worker=None, channel_factory=BedsideChannel, ip_resolver=route_ip):
        super().__init__(parent)
        self.client, self.settings = client, settings
        self.store = store or SessionStore()
        self.clock, self.channel_factory, self.ip_resolver = clock, channel_factory, ip_resolver
        # requests.Session is not shared across the two worker threads.
        self.renewal_client = BedsideClient(client.base_url) if worker is None and isinstance(client, BedsideClient) else client
        self.worker = worker or Requests(self)
        self.worker.result.connect(self._result)
        self.worker.failure.connect(self._failure)
        self.worker.finished.connect(self._worker_finished)
        # Renewal has its own queue: slow bed/detail/alert requests cannot starve the lease.
        self.renewal_worker = Requests(self) if worker is None else self.worker
        self.exit_worker = self.exit_client = None
        self.workers_closed = False
        self.finish_release_after_mutations = False
        self.alert_generation = 0
        if self.renewal_worker is not self.worker:
            self.renewal_worker.result.connect(self._result)
            self.renewal_worker.failure.connect(self._failure)
            self.renewal_worker.finished.connect(self._worker_finished)
            self.renewal_worker.start()
        self.worker.start()
        self.token = self.auth_code = ''
        self.profile = {}
        self.beds, self.claims, self.alerts = [], {}, {}
        self.released_ids = set()
        self.intentional_releases = set()
        self.lost_claims = {}
        self.occupied = set()   # 被其他工作站占用的床位（仅床位编号，不保存占用方名称）
        self.claim_origin = {}   # bed_id -> user/first/restore/auto，决定成功或失败后是否改记忆
        self.reclaim = {}        # bed_id -> 心跳超时后等待自动认回的状态
        self.restore_pending = False
        self.restore_notes = []
        self.login_retry_at = None
        self.login_attempt = 0
        self.persisted_token = ''
        self.channel = None
        self.pending = {}
        self.epoch = 0
        self.logged_in = self.closing = self.logging_out = False
        self.last_beat = self.last_alerts = self.last_beds = -1000.0
        self.local_ip = ''
        self.network_down = False
        self.uid = str(settings.value('client_uid', '') or uuid.uuid4().hex)
        settings.setValue('client_uid', self.uid)
        settings.sync()
        self.timer = QTimer(self)
        self.timer.setInterval(1000)
        self.timer.timeout.connect(self.tick)

    def restore(self):
        if str(self.settings.value('session_restore_disabled', False)).lower() in ('true', '1'):
            return
        try:
            session = self.store.load_session()
        except CredentialError as exc:
            self.notice.emit(str(exc))
            return
        if session and session.get('auth_code'):
            self.persisted_token = session.get('token', '')
            self.login(session['auth_code'])

    def _notify_error(self, text, error):
        if getattr(error, 'network', False):
            self.network_down = True
            self.network_notice.emit(text)
        else:
            self.notice.emit(text)

    def _network_ok(self):
        if self.network_down:
            self.network_down = False
            self.network_restored.emit()

    def _request(self, kind, fn, args=(), priority=10, release_bed_id=None):
        if (self.closing and kind != 'quit') or (self.logging_out and kind not in ('logout', 'quit')):
            return
        if any(v['kind'] == kind for v in self.pending.values()):
            return
        tag = f'{self.epoch}:{uuid.uuid4().hex}'
        self.pending[tag] = dict(kind=kind, epoch=self.epoch)
        if kind.startswith('detail:'):
            self.pending[tag]['revision'] = self.claims.get(int(kind.split(':')[1]), {}).get('revision')
        if kind.startswith('release:'):
            self.pending[tag]['bed_id'] = release_bed_id if release_bed_id is not None else \
                self.claims.get(int(kind[8:]), {}).get('bed_id')
        if kind == 'alerts':
            self.pending[tag]['alert_generation'] = self.alert_generation
        if kind == 'heartbeat':
            self.pending[tag]['revisions'] = {cid: c.get('revision') for cid, c in self.claims.items()}
        worker = self.renewal_worker if kind in ('heartbeat', 'quit') else self.worker
        if kind == 'quit' and self.exit_worker is not None:
            worker = self.exit_worker
        worker.submit(tag, fn, args, priority)
        if kind.startswith(('claim:', 'release:')) or kind == 'release-all':
            self.pending_changed.emit()

    def in_flight(self):
        """在途的认领/释放请求：bed_id -> 'claim' | 'release'，界面据此显示进行中并防重复点击。"""
        result = {}
        for context in self.pending.values():
            kind = context['kind']
            if kind.startswith('claim:'):
                result[int(kind[6:])] = 'claim'
            elif kind.startswith('release:'):
                bed = self.claims.get(int(kind[8:]), {}).get('bed_id')
                if bed:
                    result[int(bed)] = 'release'
            elif kind == 'release-all':
                result.update({int(c['bed_id']): 'release' for c in self.claims.values()})
        return result

    # ---- 意向床位记忆：按档案 id 保存在本机 QSettings，仅主动操作才会改动 ----
    def _intent_key(self):
        pid = self.profile.get('id') if isinstance(self.profile, dict) else None
        if pid in (None, ''):
            digest = hashlib.sha256((self.uid + '\0' + self.auth_code).encode()).hexdigest()[:16]
            return f'beds/h{digest}'
        return f'beds/{pid}'

    def intent(self):
        """返回记住的床位集合；从未记录过返回 None（空集合表示明确记录为“一张也不认领”）。"""
        raw = self.settings.value(self._intent_key(), None)
        if raw is None:
            return None
        try:
            rows = json.loads(raw) if isinstance(raw, str) else raw
            return {int(v) for v in rows} if isinstance(rows, (list, tuple)) else None
        except (ValueError, TypeError):
            return None

    def _save_intent(self, ids):
        self.settings.setValue(self._intent_key(), json.dumps(sorted(int(v) for v in ids)))
        self.settings.sync()

    def _remember(self, bed_id):
        self._save_intent((self.intent() or set()) | {int(bed_id)})

    def _forget(self, bed_id):
        self.reclaim.pop(int(bed_id), None)
        memory = self.intent()
        if memory is not None and int(bed_id) in memory:
            self._save_intent(memory - {int(bed_id)})

    def _note(self, text):
        self.restore_notes.append(text)
        self.notice.emit('\n'.join(self.restore_notes))

    def login(self, auth_code, restore=True):
        """restore=False 仅用于令牌失效后的内部自动重登：不算一次新登录，不重新按记忆认领。"""
        if self.logging_out or self.closing:
            self.notice.emit('正在结束原工作站登录，请稍候。')
            return
        if not auth_code.strip():
            self.notice.emit('请输入管理员提供的床位监护授权码。')
            return
        self.epoch += 1
        self.pending.clear()
        self.claim_origin.clear()
        self.reclaim.clear()
        self.restore_pending = bool(restore)
        self.restore_notes = []
        self.pending_changed.emit()
        self.worker.discard_pending()
        if self.renewal_worker is not self.worker:
            self.renewal_worker.discard_pending()
        self.logged_in = False
        self.connection_changed.emit(False)
        if self.channel:
            self.channel.stop()
        self.auth_code = auth_code.strip()
        self.login_attempt = 0
        self.login_retry_at = None
        self.timer.start()
        self._login_request()

    def _login_request(self):
        self.login_retry_at = None
        self.busy_changed.emit(True)
        self._request('login', self.client.login, (self.auth_code, self.uid, platform.node()[:120], __version__), 0)

    def _retry_login(self, message, error=None):
        delay = min(30, 2 ** min(self.login_attempt + 1, 5))
        self.login_attempt += 1
        self.login_retry_at = self.clock() + delay
        self.timer.start()
        self._notify_error(f'{message} 将在{delay}秒后自动重试。', error)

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

    def claim(self, bed, origin='user'):
        """发起认领；origin: user=护工主动，first=首次登录全部认领，restore=按记忆恢复，auto=断网后自动认回。"""
        if not self.logged_in or self.logging_out or self.closing:
            return False
        ip = self._ip(device_ip(bed))
        if not ip:
            self.notice.emit('未找到通往床旁屏的网络，请先连接机构局域网。')
            return False
        if self.claims and self.local_ip and ip != self.local_ip:
            self.notice.emit('此床旁屏使用了不同网络，请让所有床旁屏与电脑连接同一局域网后再认领。')
            return False
        self.local_ip = ip
        bed_id = int(bed['bed_id'])
        self.claim_origin[bed_id] = origin
        self._request(f"claim:{bed_id}", self.client.claim, (self.token, bed_id, ip), 2)
        return True

    def claim_all(self):
        """全部认领：对所有无人占用、未认领且无在途请求的床逐张认领（复用按床去重的请求）。"""
        mine = {int(c['bed_id']) for c in self.claims.values()}
        busy = self.in_flight()
        count = 0
        for bed in list(self.beds):
            bid = int(bed['bed_id'])
            if bid not in busy and bed_claim_state(bed, mine) == 'free' and self.claim(bed):
                count += 1
        return count

    def release(self, cid, bed_id=None):
        """护工主动释放：请求一发出就把该床移出记忆和自动认回队列，失败也不会被自动认回。"""
        cid = int(cid)
        self.intentional_releases.add(cid)
        bed = bed_id if bed_id is not None else self.claims.get(cid, {}).get('bed_id')
        if bed:
            self._forget(bed)
        self._request(f'release:{cid}', self.client.release, (self.token, cid), 1, release_bed_id=bed)

    def refresh_claim(self, cid):
        if int(cid) in self.claims:
            self._request(f'detail:{int(cid)}', self.client.claim_detail, (self.token, int(cid)), 4)

    def release_all(self):
        """全部取消：清空记忆、自动认回队列和待恢复；在途认领打取消标记，成功返回后立即释放且不写记忆。"""
        self.intentional_releases.update(self.claims)
        self._save_intent(set())
        self.reclaim.clear()
        self.restore_pending = False
        for context in self.pending.values():
            if context['kind'].startswith('claim:'):
                context['cancelled'] = True
        self._request('release-all', self.client.release_all, (self.token,), 1)

    def logout(self):
        if self.logging_out or self.closing:
            return
        self.logging_out = True
        self.settings.setValue('session_restore_disabled', True)
        self.settings.sync()
        try:
            if self.persisted_token:
                self.store.clear_session(expected_token=self.persisted_token)
        except CredentialError as exc:
            self.notice.emit(str(exc))
        self.auth_code = ''
        self.epoch += 1
        self.pending.clear()
        self.worker.discard_pending()
        if self.renewal_worker is not self.worker:
            self.renewal_worker.discard_pending()
        self.login_retry_at = None
        self.timer.stop()
        self.logged_in = False
        self.intentional_releases.update(self.claims)
        if self.channel:
            self.channel.stop()
        if self.token:
            self._request('logout', self.client.release_all, (self.token,), 0)
        else:
            self._revoke('已退出登录。')

    def tick(self):
        if self.closing:
            return
        if not self.logged_in:
            if self.auth_code and self.login_retry_at is not None and self.clock() >= self.login_retry_at:
                self._login_request()
            return
        now = self.clock()
        ip = self._ip()
        changed = bool(ip and ip != self.local_ip)
        if ip:
            self.local_ip = ip
        online = self.channel is not None and self.channel.online
        if changed or now - self.last_beat >= 10:
            self.last_beat = now
            if online:
                self.channel.send(dict(self.heartbeat_payload(), type='heartbeat'))
            if self.local_ip:
                self._request('heartbeat', self.renewal_client.heartbeat,
                              (self.token, self.local_ip, list(self.claims)), 1)
        if not online and now - self.last_alerts >= 2:
            self.last_alerts = now
            self._request('alerts', self.client.alerts, (self.token,), 3)
        if now - self.last_beds >= 10:
            self.refresh()
        self._process_reclaims(now)

    def _process_reclaims(self, now):
        busy = self.in_flight()
        memory = self.intent() or set()
        for bed_id, state in list(self.reclaim.items()):
            if bed_id not in memory:
                self.reclaim.pop(bed_id, None)
            elif bed_id in busy or now < state['next_at']:
                continue
            elif any(int(c['bed_id']) == bed_id for c in self.claims.values()):
                self.reclaim.pop(bed_id, None)
            else:
                bed = next((b for b in self.beds if int(b['bed_id']) == bed_id), None) or state['bed']
                if not self.claim(bed, origin='auto'):
                    self._reclaim_failed(bed_id, now)

    def _reclaim_failed(self, bed_id, now=None):
        state = self.reclaim.get(bed_id)
        if state is None:
            return
        state['attempts'] += 1
        if state['attempts'] >= RECLAIM_MAX_ATTEMPTS:
            self.reclaim.pop(bed_id, None)
            self._lost_message(state, '自动重新认领多次未成功，请手动勾选认领，或联系管理员。')
            return
        delay = min(RECLAIM_MAX_DELAY, RECLAIM_BASE_DELAY * 2 ** (state['attempts'] - 1))
        state['next_at'] = (self.clock() if now is None else now) + delay

    def _lost_message(self, state, suffix):
        lost = self.lost_claims.get(state.get('cid'))
        if lost is not None:
            lost['message'] = f"{lost['label']}：{suffix}"
            self.lost_claims_changed.emit(dict(self.lost_claims))

    def _restore(self):
        """登录后第一份床位列表：按记忆恢复；没有记忆（此授权码首次在本机使用）则认领全部无人占用的床。"""
        memory = self.intent()
        mine = {int(c['bed_id']) for c in self.claims.values()}
        by_id = {int(b['bed_id']): b for b in self.beds}
        self.restore_notes = []
        if memory is None:
            if mine:
                self._save_intent(mine)   # 登录回包里已持有的认领也算本机意向
            for bed in self.beds:
                if bed_claim_state(bed, mine) == 'free':
                    self.claim(bed, origin='first')
            return
        missing = 0
        for bed_id in sorted(memory - mine):
            bed = by_id.get(bed_id)
            if bed is None:
                self._forget(bed_id)
                missing += 1
            elif bed_claim_state(bed, mine) == 'other':
                self.occupied.add(bed_id)   # 只在床位卡片上提示，不再占用顶部横条
            else:
                self.claim(bed, origin='restore')
        if missing:
            self._note(f'有 {missing} 张记住的床位已不在机构床位列表中，已从自动认领中移除。')

    def _result(self, tag, data):
        kind = self.pending.get(tag, {}).get('kind', '')
        try:
            self._handle_result(tag, data)
        finally:
            if self._claim_kind(kind):
                self.pending_changed.emit()

    def _handle_result(self, tag, data):
        context = self.pending.pop(tag, None)
        if not context or context['epoch'] != self.epoch:
            return
        self._network_ok()
        kind = context['kind']
        if kind == 'quit':
            self._finish_quit()
        elif kind == 'login':
            self.busy_changed.emit(False)
            token = data.get('token')
            if not isinstance(token, str) or not token:
                self._retry_login('登录响应不完整。')
                return
            self.login_retry_at = None
            self.login_attempt = 0
            self.token, self.profile, self.logged_in = token, data.get('profile') or {}, True
            try:
                self.store.save_session(self.auth_code, self.token)
                self.settings.setValue('session_restore_disabled', False)
                self.settings.sync()
                self.persisted_token = self.token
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
            self.occupied = {int(b['bed_id']) for b in self.beds if bed_claim_state(b, set()) == 'other'}
            self.beds_changed.emit(self.beds)
            if self.restore_pending and self.beds:
                self.restore_pending = False
                self._restore()
            # 屏换IP或由离线恢复时重新取权威凭据；不把列表里的占用信息当播放授权。
            for cid in list(self.claims):
                self.refresh_claim(cid)
        elif kind.startswith('claim:') or kind.startswith('detail:'):
            if kind.startswith('detail:'):
                cid = int(kind.split(':')[1])
                current = self.claims.get(cid, {})
                if current.get('revision') != context.get('revision') and data.get('revision') != current.get('revision'):
                    return
            if kind.startswith('claim:'):
                bed_id = int(kind.split(':')[1])
                origin = self.claim_origin.pop(bed_id, 'user')
                if context.get('cancelled'):
                    # “全部取消”时还在途的认领：成功返回后立即释放，不写记忆也不显示。
                    try:
                        cid = claim_id(data)
                    except (ValueError, TypeError):
                        cid = 0
                    if cid > 0:
                        self.release(cid, bed_id=bed_id)
                    return
                if origin in ('user', 'first'):
                    self._remember(bed_id)
            self._claims([data])
            if kind.startswith('claim:'):
                self.refresh()
        elif kind.startswith('release:'):
            cid = int(kind.split(':')[1])
            if context.get('bed_id'):
                self._forget(context['bed_id'])
            self.released_ids.add(cid)
            self.claims.pop(cid, None)
            self._emit_claims()
            self.refresh()
        elif kind == 'release-all':
            self._save_intent(set())
            self.reclaim.clear()
            self.released_ids.update(self.claims)
            self.claims.clear()
            self._emit_claims()
            self.refresh()
        elif kind == 'logout':
            self._revoke('已退出登录。')
            if self.closing:
                self._finish_quit()
        elif kind == 'heartbeat':
            revisions = context.get('revisions', {})
            rows = [row for row in self._valid_claim_rows(data.get('claims', []))
                    if self.claims.get(claim_id(row), {}).get('revision') == revisions.get(claim_id(row))]
            self._claims(rows)
        elif kind == 'alerts' and context.get('alert_generation') == self.alert_generation:
            self._alerts(data.get('alerts', []), replace=True)

    def _failure(self, tag, error):
        kind = self.pending.get(tag, {}).get('kind', '')
        try:
            self._handle_failure(tag, error)
        finally:
            if self._claim_kind(kind):
                self.pending_changed.emit()

    @staticmethod
    def _claim_kind(kind):
        return kind.startswith(('claim:', 'release:')) or kind == 'release-all'

    def _claim_failed(self, bed_id, error):
        origin = self.claim_origin.pop(bed_id, 'user')
        code = error.failure_code
        bed = next((b for b in self.beds if int(b['bed_id']) == bed_id), None)
        label = title(bed) if bed else f'床位 {bed_id}'
        text = f'{label}：{error}'
        if code == 'BED_CLAIMED':
            self.occupied.add(bed_id)   # 占用只在床位卡片上显示“被他人调取”，不进顶部横条
        if code == 'BED_NOT_FOUND':
            self._forget(bed_id)
        if origin == 'auto':
            state = self.reclaim.get(bed_id)
            if code == 'BED_CLAIMED' and state is not None:
                self.reclaim.pop(bed_id, None)
                # 本机失去了床且被他人占用：保留顶部红条（不含占用方信息），可关闭。
                self._lost_message(state, '床头屏已被他人调取，未能自动认回，画面和报警已停止')
            elif code == 'BED_NOT_FOUND':
                if state is not None:
                    self._lost_message(state, '床位已变更或未绑定床旁屏，已取消自动认回。')
            else:
                self._reclaim_failed(bed_id)
        elif code == 'BED_CLAIMED':
            pass
        elif origin in ('restore', 'first'):
            self._note(text)
        else:
            self._notify_error(text, error)

    def _handle_failure(self, tag, error):
        context = self.pending.pop(tag, None)
        if not context or context['epoch'] != self.epoch:
            return
        kind = context['kind']
        if kind == 'quit':
            self.notice.emit('暂未收到释放确认，关闭后认领会在心跳超时后自动释放。')
            self._finish_quit()
            return
        self.busy_changed.emit(False)
        if kind.startswith('detail:') and self.claims.get(int(kind.split(':')[1]), {}).get('revision') != context.get('revision'):
            return
        if kind.startswith('detail:') and error.failure_code in ('CLAIM_NOT_FOUND', 'BED_NOT_FOUND'):
            self._lost_claim(int(kind.split(':')[1]))
            self._emit_claims()
        elif error.failure_code in PERMANENT_FAILURES:
            self._revoke(str(error))
        elif self.logged_in and (error.failure_code == 'INVALID_TOKEN' or error.status == 401):
            self._denied('INVALID_TOKEN')
        elif kind == 'login' and error.status in (401, 403):
            self._revoke('工作站登录授权被拒绝，请联系管理员核对授权码。')
        elif kind == 'login':
            self._retry_login(str(error), error)
        elif kind == 'logout':
            self._revoke('已退出登录；暂未收到释放确认，认领将在心跳超时后自动释放。')
            if self.closing:
                self._finish_quit()
        elif kind.startswith('claim:'):
            self._claim_failed(int(kind.split(':')[1]), error)
        else:
            if kind.startswith('release:'):
                self.intentional_releases.discard(int(kind.split(':')[1]))
            elif kind == 'release-all':
                self.intentional_releases.clear()
            self._notify_error(str(error), error)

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
        channel, epoch = self.channel, self.epoch
        def current(callback, *args):
            if self.channel is channel and self.epoch == epoch and self.logged_in and not self.closing:
                callback(*args)
        channel.online_changed.connect(lambda online: current(self._online, online))
        channel.message.connect(lambda message: current(self._message, message))
        channel.denied.connect(lambda code: current(self._denied, code))
        channel.replaced.connect(lambda: current(self._replaced))
        self.channel.start()

    def _online(self, online):
        self.connection_changed.emit(online)
        if online:
            self._network_ok()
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
            self.alert_generation += 1
            payload = message.get('data') if isinstance(message.get('data'), dict) else message
            self._alerts(payload.get('alerts') or [payload])
        elif kind == 'revoked':
            self._denied(str(message.get('failure_code') or 'INVALID_TOKEN'))
        elif kind == 'ping' and self.channel:
            self.channel.send({'type': 'pong'})

    def _denied(self, code):
        if code == 'INVALID_TOKEN' and self.auth_code:
            self.claims = {cid: dict(row, grant_state='revoked') for cid, row in self.claims.items()}
            self._emit_claims()
            if self.channel:
                self.channel.stop()
            self.login(self.auth_code, restore=False)
        else:
            self._revoke(str(ApiError(code)))

    def _replaced(self):
        self._revoke('本工作站的连接已被新的登录替代，请重新登录。', clear_session=False)

    @staticmethod
    def _valid_claim_rows(rows):
        valid = []
        for row in rows if isinstance(rows, (list, tuple)) else []:
            if isinstance(row, dict):
                try:
                    if claim_id(row) > 0:
                        valid.append(row)
                except (ValueError, TypeError):
                    continue
        return valid

    def _claims(self, rows, replace=False):
        rows = self._valid_claim_rows(rows)
        if replace:
            incoming = {claim_id(row) for row in rows if isinstance(row, dict)}
            for cid in set(self.claims) - incoming:
                self._lost_claim(cid)
        fresh = {} if replace else dict(self.claims)
        for row in rows:
            cid = claim_id(row)
            if not active_claim(row):
                self._lost_claim(cid, row)
                fresh.pop(cid, None)
                continue
            if cid in self.released_ids:
                continue
            previous = self.claims.get(cid, {})
            same_revision = not row.get('revision') or previous.get('revision') == row.get('revision')
            merged = dict(previous if same_revision else {}, **row)
            # Metadata may be partial, but absent authorization fields never inherit
            # a previous playable snapshot.
            for field in ('grant_state', 'username', 'password', 'device_ip', 'video_unavailable_reason', 'grant_error', 'reason'):
                if field not in row:
                    merged.pop(field, None)
            if merged.get('bed_id'):
                fresh[cid] = merged
                for lost_id, lost in list(self.lost_claims.items()):
                    if lost.get('bed_id') == merged['bed_id']:
                        self.lost_claims.pop(lost_id)
                self.reclaim.pop(int(merged['bed_id']), None)
                self.occupied.discard(int(merged['bed_id']))
        self.claims = fresh
        self.lost_claims_changed.emit(dict(self.lost_claims))
        self._emit_claims()

    def _lost_claim(self, cid, row=None):
        previous = self.claims.pop(cid, None)
        if previous and cid not in self.intentional_releases and not self.closing:
            bed = next((b for b in self.beds if b.get('bed_id') == previous.get('bed_id')), previous)
            bed_id = int(previous.get('bed_id') or 0)
            label = title(bed)
            auto = bed_id and timeout_release(row) and bed_id in (self.intent() or set())
            if auto:
                message = f'{label}：因网络中断或心跳超时，认领被后台释放，画面和报警已停止；正在自动重新认领…'
                self.reclaim[bed_id] = dict(attempts=0, next_at=self.clock(), cid=cid,
                                            bed=dict(bed_id=bed_id, device_ip=previous.get('device_ip')))
            else:
                message = f'{label}：认领已被释放或到期，画面和报警已停止。请确认后手动重新认领；如为管理员释放，请联系管理员。'
            self.lost_claims[cid] = dict(bed_id=previous.get('bed_id'), message=message, label=label)
        self.released_ids.add(cid)
        self.lost_claims_changed.emit(dict(self.lost_claims))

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

    def _revoke(self, message, clear_session=True):
        self.logging_out = False
        self.timer.stop()
        self.login_retry_at = None
        self.logged_in = False
        self.epoch += 1
        self.pending.clear()
        self.worker.discard_pending()
        if self.renewal_worker is not self.worker:
            self.renewal_worker.discard_pending()
        if self.channel:
            self.channel.stop()
        self.claims.clear()
        self.alerts.clear()
        self.reclaim.clear()
        self.claim_origin.clear()
        self.restore_pending = False
        self.token = ''
        self.auth_code = ''
        self.beds = []
        self.profile = {}
        self.local_ip = ''
        self.beds_changed.emit([])
        self.lost_claims.clear()
        self.occupied.clear()
        self.lost_claims_changed.emit({})
        self._emit_claims()
        self.session_changed.emit(None)
        self.notice.emit(message)
        try:
            if clear_session and self.persisted_token:
                self.store.clear_session(expected_token=self.persisted_token)
        except CredentialError as exc:
            self.notice.emit(str(exc))

    def shutdown(self):
        if self.closing:
            return
        self.closing = True
        if self.logging_out:
            # Preserve the queued release, fenced behind any in-flight claim.
            return
        self.finish_release_after_mutations = any(v['kind'].startswith('claim:') for v in self.pending.values())
        self.epoch += 1
        self.login_retry_at = None
        self.intentional_releases.update(self.claims)
        self.timer.stop()
        if self.channel:
            self.channel.stop()
        self.worker.discard_pending()
        self.pending.clear()
        if self.renewal_worker is not self.worker:
            self.renewal_worker.discard_pending()
        if self.logged_in:
            release_client = self.renewal_client
            if self.renewal_worker is not self.worker:
                # A pending heartbeat may be waiting on its read timeout. Start the
                # exit attempt immediately, without sharing its Session or queue.
                self.exit_client = BedsideClient(self.client.base_url) if isinstance(self.client, BedsideClient) else self.client
                self.exit_worker = Requests(self)
                self.exit_worker.result.connect(self._result)
                self.exit_worker.failure.connect(self._failure)
                self.exit_worker.finished.connect(self._worker_finished)
                self.exit_worker.start()
                release_client = self.exit_client
            self._request('quit', release_client.release_all, (self.token,), -100)
        else:
            self._finish_quit()

    def _finish_quit(self):
        self.claims.clear()
        self._emit_claims()
        self.worker.stop()
        if self.renewal_worker is not self.worker:
            self.renewal_worker.stop()
        if self.exit_worker is not None:
            self.exit_worker.stop()

    def _worker_finished(self):
        workers = [self.worker, self.renewal_worker, self.exit_worker]
        if self.workers_closed or (self.renewal_worker is not self.worker and any(w and w.isRunning() for w in workers)):
            return
        if self.closing and self.finish_release_after_mutations:
            # The first release is immediate. A claim already executing in the
            # ordinary worker may commit afterwards; fence its completion before
            # this final release and only then allow voluntary process exit.
            self.finish_release_after_mutations = False
            previous = self.exit_worker
            self.exit_worker = Requests(self)
            self.exit_worker.result.connect(self._result)
            self.exit_worker.failure.connect(self._failure)
            self.exit_worker.finished.connect(self._worker_finished)
            self.exit_worker.start()
            if previous is not None:
                previous.deleteLater()
            self._request('quit', (self.exit_client or self.renewal_client).release_all, (self.token,), -100)
            return
        self.workers_closed = True
        self.client.close()
        if self.renewal_client is not self.client:
            self.renewal_client.close()
        if self.exit_client is not None and self.exit_client is not self.client:
            self.exit_client.close()
        if self.closing:
            self.exit_ready.emit()
