"""不含界面的状态整理；播放凭据只存在当前进程内存。"""
from __future__ import annotations

import ipaddress
import socket
from urllib.parse import quote, urlsplit, urlunsplit
import psutil
from camera_monitor.credentials import CredentialStore, CredentialError, _store
import json

SESSION_SERVICE = 'BedsideMonitor.session.v1'
SESSION_ACCOUNT = 'session'
VIDEO_REASONS = {
    'device_offline': '床旁屏离线，报警仍会显示',
    'firmware_unsupported': '此床旁屏暂不支持视频，报警仍会显示',
    'unsupported': '此床旁屏暂不支持视频，报警仍会显示',
    'camera_fault': '摄像头暂不可用，报警仍会显示',
    'listener_failed': '床旁屏视频服务暂不可用，报警仍会显示',
    'grant_failed': '视频授权未生效，报警仍会显示',
    'lease_expired': '视频授权已到期，请等待更新或联系管理员；报警仍会显示',
    'invalid_lease': '视频授权期限不可用，请刷新或联系管理员；报警仍会显示',
    'pending': '正在准备视频授权…',
    'released': '认领已释放，视频授权已被撤销',
    'revoked': '视频授权已被撤销，报警仍会显示',
}


class SessionStore(CredentialStore):
    def load_session(self):
        try:
            raw = self.vault().get_password(SESSION_SERVICE, SESSION_ACCOUNT)
            if raw is None:
                return None
            data = json.loads(raw)
            if not isinstance(data, dict) or not all(isinstance(data.get(k), str) for k in ('auth_code', 'token')):
                raise ValueError()
            return data
        except Exception:
            raise CredentialError('无法读取床位监护的安全存储，请重新输入授权码。') from None

    def save_session(self, auth_code, token):
        try:
            _store(self.vault(), SESSION_SERVICE, SESSION_ACCOUNT,
                   json.dumps(dict(auth_code=auth_code, token=token)))
        except Exception:
            raise CredentialError('登录信息未能保存到系统安全存储；本次可用，下次启动需重新输入授权码。') from None

    def clear_session(self, expected_token=None):
        try:
            vault = self.vault()
            raw = vault.get_password(SESSION_SERVICE, SESSION_ACCOUNT)
            if expected_token is not None and (raw is None or json.loads(raw).get('token') != expected_token):
                return
            if raw is not None:
                vault.delete_password(SESSION_SERVICE, SESSION_ACCOUNT)
        except Exception:
            raise CredentialError('未能清除床位监护登录信息，请检查系统安全存储。') from None


def valid_ip(value):
    try:
        address = ipaddress.IPv4Address(value)
        return not (address.is_loopback or address.is_multicast or address.is_unspecified
                    or str(address) == '255.255.255.255')
    except (ValueError, TypeError, ipaddress.AddressValueError):
        return False


def route_ip(device_ip=''):
    """UDP connect 只询问系统路由，不发送报文；避免多网卡/VPN选错来源地址。"""
    if valid_ip(device_ip):
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as channel:
                channel.connect((device_ip, 8554))
                local = channel.getsockname()[0]
                if valid_ip(local):
                    return local
        except OSError:
            pass
    for addresses in psutil.net_if_addrs().values():
        for address in addresses:
            if address.family == socket.AF_INET and valid_ip(address.address):
                return address.address
    return ''


def claim_id(claim):
    return int(claim.get('claim_id') or claim.get('id') or 0)


def active_claim(claim):
    return claim.get('status') not in (0, '0', 'released', 'expired', 'revoked') \
        and claim.get('state') not in (0, '0', 'released', 'not_found', 'expired', 'revoked') and claim.get('grant_state') != 'released'


def bed_claim_state(bed, mine_ids):
    """mine=本站已认领；other=被其他工作站占用；free=无人占用。"""
    if int(bed['bed_id']) in mine_ids:
        return 'mine'
    claim = bed.get('claim') or {}
    state = claim if isinstance(claim, str) else claim.get('state') or claim.get('status')
    return 'other' if state == 'other' else 'free'


def occupant_name(source):
    """从占用者信息中取显示名；不读取其他字段。"""
    if isinstance(source, dict):
        for key in ('profile_name', 'name', 'workstation_name'):
            if source.get(key):
                return str(source[key])
    return '其他工作站'


def timeout_release(row):
    """后台因心跳超时（断网/睡眠）释放的认领；管理员强制释放等其他原因返回 False。"""
    if not isinstance(row, dict):
        return False
    reason = str(row.get('release_reason') or '')
    if reason:
        return reason == 'heartbeat_timeout'
    return 'expired' in (row.get('state'), row.get('status'))


def title(bed):
    components = [bed.get('build_name') or bed.get('building_name')]
    components += [bed.get(k) for k in ('floor_name', 'room_name', 'bed_name')]
    return ' · '.join(str(v) for v in components if v) or str(bed.get('location') or bed.get('name') or f"床位 {bed.get('bed_id', '')}")


def resident(bed):
    return str(bed.get('elder_name') or bed.get('resident_name') or bed.get('elderly_name') or '')


def device_ip(bed):
    return str((bed.get('device') or {}).get('lan_ip') or bed.get('device_ip') or '')


def unavailable(claim):
    reason = claim.get('video_unavailable_reason') or claim.get('grant_error') or claim.get('reason') or claim.get('grant_state') or ''
    if reason in VIDEO_REASONS:
        return VIDEO_REASONS[reason]
    if reason != 'applied':
        return '视频授权状态不可用，请刷新或联系管理员；报警仍会显示'
    if not playback_url(claim):
        return '视频播放凭据不可用，请刷新或联系管理员；报警仍会显示'
    return ''


def playback_url(claim):
    """只接受与设备地址一致的局域网 RTSP，拒绝带额外凭据的服务端 URL。"""
    if claim.get('video_unavailable_reason') or any(claim.get(field) in VIDEO_REASONS for field in ('grant_error', 'reason')):
        return ''
    if not active_claim(claim) or claim.get('grant_state') not in ('pending', 'applied'):
        return ''
    ip = str(claim.get('device_ip') or '')
    if not valid_ip(ip):
        return ''
    try:
        parts = urlsplit(str(claim.get('rtsp_url') or f'rtsp://{ip}:8554/live'))
        if parts.scheme != 'rtsp' or parts.hostname != ip or parts.username or parts.password:
            return ''
        port = parts.port or 8554
    except ValueError:
        return ''
    username, password = claim.get('username'), claim.get('password')
    if port != 8554 or parts.path != '/live' or parts.query or parts.fragment or username != 'carepad':
        return ''
    if not isinstance(password, str) or len(password) != 16 or not password.isascii() or not password.isalnum():
        return ''
    return urlunsplit(('rtsp', f'{quote(username, safe="")}:{quote(password, safe="")}@{ip}:8554', '/live', '', ''))


def alert_entries(snapshot):
    """仅消费有 show 标记的权威当前报警；不把历史记录回退成当前报警。"""
    result = []
    labels = {'call': '床头呼叫', 'room_call': '卫生间呼叫', 'bed_band': '床带报警'}
    for kind, label in labels.items():
        raw = snapshot.get(kind)
        for record in raw if isinstance(raw, list) else [raw]:
            if not isinstance(record, dict) or not record.get('show'):
                continue
            detail = str(record.get('alarm_short_name') or record.get('alarm_reason') or label)
            identity = str(record.get('alarm_id') or record.get('record_id') or kind)
            result.append(dict(key=f'{kind}:{identity}', kind=kind, label=detail))
    return result
