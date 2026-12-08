"""床位监护 HTTP 协议；密码、令牌、响应及底层异常不得写日志。"""
from __future__ import annotations

from urllib.parse import urlsplit
import ipaddress
import requests

DEFAULT_BASE_URL = 'https://tj.xqq.zhongkangyang.cn/api/bedside-monitor'
MESSAGES = {
    'INVALID_AUTH_CODE': '授权码不正确或已失效，请重新输入。',
    'INVALID_TOKEN': '登录已过期，正在重新连接。',
    'AUTH_CODE_LOCKED': '输入错误次数过多，请稍后重试。',
    'PROFILE_DISABLED': '该授权码已停用，请联系管理员。',
    'PROFILE_PURPOSE_MISMATCH': '这是监控屏软件的授权码，请向管理员申请床位监护授权码。',
    'PROFILE_IN_USE': '该授权码已绑定其他电脑，请联系管理员解绑后重试。',
    'FEATURE_DISABLED': '本机构尚未开启床位监护，请联系管理员。',
    'INVALID_CLIENT_UID': '本机标识无效，请重新启动软件。',
    'BED_CLAIMED': '这张床已被其他工作站认领，请选择其他床位。',
    'BED_NOT_FOUND': '床位已变更或未绑定床旁屏，请刷新床位列表。',
    'CLAIM_NOT_FOUND': '该认领已释放，请重新认领床位。',
    'INVALID_LAN_IP': '未找到通往床旁屏的本机网络地址，请检查局域网连接。',
    'BUSY': '其他工作站正在操作，请稍后重试。',
}
PERMANENT_FAILURES = frozenset(('INVALID_AUTH_CODE', 'PROFILE_DISABLED', 'PROFILE_PURPOSE_MISMATCH',
                              'PROFILE_IN_USE', 'FEATURE_DISABLED', 'INVALID_CLIENT_UID'))


class ApiError(Exception):
    def __init__(self, code='', status=0, data=None, message=None, network=False):
        self.failure_code, self.status = code, status
        self.network = bool(network)   # 请求没到达机构服务（连接失败/超时），恢复后提示可自动收起
        # 仅保留不含凭据的占用者信息；不把任意服务端 JSON 挂到异常上。
        self.occupant = (data or {}).get('occupant', {})
        super().__init__(message or MESSAGES.get(code, '暂时无法完成操作，请稍后重试。'))


def validate_base_url(url):
    parts = urlsplit(url)
    local = parts.hostname in ('localhost', '127.0.0.1', '::1')
    if parts.scheme not in ('https', 'http') or (parts.scheme == 'http' and not local):
        raise ValueError('服务器地址必须使用 HTTPS；本机开发地址可以使用 HTTP。')
    if not parts.hostname or parts.username or parts.password or parts.query or parts.fragment:
        raise ValueError('服务器地址格式不正确。')
    return url.rstrip('/')


class BedsideClient:
    def __init__(self, base_url=DEFAULT_BASE_URL, session=None):
        self.base_url = validate_base_url(base_url)
        self.session = session or requests.Session()
        if session is None:
            self.session.trust_env = False

    def close(self):
        self.session.close()

    def login(self, auth_code, client_uid, device_name, version):
        return self.call('POST', '/auth/login', body=dict(auth_code=auth_code, client_uid=client_uid,
                         device_name=device_name, app_version=version))

    def beds(self, token):
        return self.call('GET', '/beds', token)

    def claim(self, token, bed_id, pc_lan_ip):
        return self.call('POST', '/claims', token, dict(bed_id=int(bed_id), pc_lan_ip=pc_lan_ip))

    def claim_detail(self, token, claim_id):
        return self.call('GET', f'/claims/{int(claim_id)}', token)

    def release(self, token, claim_id):
        return self.call('DELETE', f'/claims/{int(claim_id)}', token)

    def release_all(self, token):
        return self.call('POST', '/claims/release-all', token, timeout=(1.0, 1.5))

    def heartbeat(self, token, ip, claim_ids):
        return self.call('POST', '/heartbeat', token, dict(pc_lan_ip=ip, claim_ids=claim_ids))

    def alerts(self, token):
        return self.call('GET', '/alerts', token)

    def call(self, method, path, token='', body=None, timeout=(2.0, 3.0)):
        headers = {'Accept': 'application/json'}
        if token:
            headers['Authorization'] = 'Bearer ' + token
            headers['token'] = token
        try:
            response = self.session.request(method, self.base_url + path, headers=headers, json=body,
                                            timeout=timeout, allow_redirects=False)
        except requests.RequestException:
            raise ApiError(message='无法连接机构服务，正在尝试恢复，请检查网络。', network=True) from None
        try:
            envelope = response.json()
        except Exception:
            raise ApiError(status=response.status_code, message='机构服务返回异常，请稍后重试。') from None
        if not isinstance(envelope, dict):
            raise ApiError(status=response.status_code, message='机构服务返回异常，请稍后重试。')
        data = envelope.get('data')
        data = data if isinstance(data, dict) else {}
        if response.status_code == 200 and envelope.get('code') == 1:
            return data
        code = str(data.get('failure_code') or '')
        if response.status_code == 429:
            raise ApiError(code or 'RATE_LIMITED', 429, message='请求过于频繁，请稍后重试。')
        raise ApiError(code, response.status_code, data)
