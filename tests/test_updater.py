"""自动更新：全部用临时目录和假的网络/子进程，不碰真实网络与系统。"""
import hashlib
import io
import json
import os
import plistlib
import subprocess
import sys
import threading
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest
import requests
from PySide6.QtCore import QSettings
from PySide6.QtWidgets import QApplication

from camera_monitor import updater as u

BASE = 'https://tj.example.cn/api/bedside-monitor'
URL = 'https://tj.example.cn/downloads/updates/bedside-monitor'
BED = u.BEDSIDE_MONITOR


@pytest.fixture(scope='module')
def qapp():
    return QApplication.instance() or QApplication([])


def asset_dict(url='https://tj.example.cn/software/B.zip', sha='a' * 64, size=10):
    return dict(file='B.zip', url=url, sha256=sha, size=size)


def manifest(**over):
    data = dict(product='bedside-monitor', version='0.1.7', notes='说明',
                download_page='https://tj.example.cn/downloads#bedside-monitor', min_version=None,
                platforms=dict(windows=asset_dict(), mac=asset_dict()))
    data.update(over)
    return data


# ---------- 版本 ----------

def test_version_compare_is_numeric_not_lexical():
    assert u.is_newer('0.1.10', '0.1.9')
    assert u.is_newer('1.0', '0.9.9')
    assert not u.is_newer('0.1.6', '0.1.6')
    assert not u.is_newer('0.1.5', '0.1.6')
    assert not u.is_newer('1.0', '1.0.0')
    assert u.is_newer('v0.2.0', '0.1.9')


@pytest.mark.parametrize('bad', ['', 'abc', '1.2.x', None, 5, '1..2', '1.2-beta'])
def test_unparsable_version_never_updates(bad):
    assert u.parse_version(bad) is None
    assert not u.is_newer(bad, '0.1.0')
    assert not u.is_newer('9.9.9', bad)


# ---------- 清单 ----------

def test_manifest_url_requires_https_and_uses_host_only():
    assert u.manifest_url(BASE, 'bedside-monitor') == URL
    assert u.manifest_url('https://h.cn:8443/api/camera-monitor', 'camera-monitor') == \
        'https://h.cn:8443/downloads/updates/camera-monitor'
    with pytest.raises(u.UpdateError):
        u.manifest_url('http://h.cn/api/x', 'camera-monitor')
    with pytest.raises(u.UpdateError):
        u.manifest_url('', 'camera-monitor')


def test_parse_manifest_ok_and_platform_selection():
    info = u.parse_manifest(manifest(), URL, 'bedside-monitor', 'windows')
    assert info.version == '0.1.7' and info.asset.sha256 == 'a' * 64 and info.asset.size == 10
    assert info.download_page.startswith('https://')


def test_parse_manifest_missing_platform_gives_no_asset():
    data = manifest(platforms=dict(mac=asset_dict()))
    assert u.parse_manifest(data, URL, 'bedside-monitor', 'windows').asset is None
    assert u.parse_manifest(data, URL, 'bedside-monitor', None).asset is None


@pytest.mark.parametrize('mutate', [
    lambda d: d['platforms']['windows'].update(url='http://tj.example.cn/software/B.zip'),   # 非 https
    lambda d: d['platforms']['windows'].update(url='https://evil.example.com/B.zip'),        # 跨主机
    lambda d: d['platforms']['windows'].update(url='https://tj.example.cn:8443/B.zip'),      # 端口不同也算跨
    lambda d: d['platforms']['windows'].pop('sha256'),
    lambda d: d['platforms']['windows'].update(sha256='xyz'),
    lambda d: d['platforms']['windows'].pop('size'),
    lambda d: d['platforms']['windows'].update(size=0),
    lambda d: d['platforms']['windows'].update(size=2 * 1024 ** 3),                          # 超上限
    lambda d: d['platforms']['windows'].pop('url'),
    lambda d: d.pop('version'),
    lambda d: d.update(version='bad'),
    lambda d: d.pop('platforms'),
    lambda d: d.update(product='camera-monitor'),
])
def test_parse_manifest_rejects_bad_data(mutate):
    data = manifest()
    mutate(data)
    with pytest.raises(u.UpdateError):
        u.parse_manifest(data, URL, 'bedside-monitor', 'windows')


def test_parse_manifest_rejects_non_dict():
    with pytest.raises(u.UpdateError):
        u.parse_manifest([], URL, 'bedside-monitor', 'windows')


class FakeResponse:
    def __init__(self, body=b'', status=200, url=URL, history=()):
        self.body, self.status_code, self.url, self.history = body, status, url, list(history)
        self.closed = False

    def iter_content(self, size):
        for i in range(0, len(self.body), size):
            yield self.body[i:i + size]

    def close(self):
        self.closed = True


class FakeSession:
    def __init__(self, response=None, exc=None):
        self.response, self.exc, self.calls = response, exc, []

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        if self.exc:
            raise self.exc
        return self.response


def test_fetch_manifest_parses_and_never_hangs_on_network_errors():
    session = FakeSession(FakeResponse(json.dumps(manifest()).encode()))
    assert u.fetch_manifest(URL, session)['version'] == '0.1.7'
    assert session.calls[0][1]['timeout'][0] == 10
    with pytest.raises(u.UpdateError):
        u.fetch_manifest(URL, FakeSession(exc=requests.exceptions.ConnectionError()))
    with pytest.raises(u.UpdateError):
        u.fetch_manifest(URL, FakeSession(FakeResponse(b'not json')))
    with pytest.raises(u.UpdateError):
        u.fetch_manifest(URL, FakeSession(FakeResponse(b'{}', status=500)))
    with pytest.raises(u.UpdateError):  # 跳转到别的主机
        u.fetch_manifest(URL, FakeSession(FakeResponse(b'{}', url='https://evil.example.com/x')))


def test_check_for_update_end_to_end():
    session = FakeSession(FakeResponse(json.dumps(manifest()).encode()))
    info, newer = u.check_for_update(BASE, BED, '0.1.6', 'win32', session)
    assert newer and info.asset.file == 'B.zip'
    info, newer = u.check_for_update(BASE, BED, '0.1.7', 'win32', FakeSession(FakeResponse(json.dumps(manifest()).encode())))
    assert not newer


# ---------- 下载与 sha256 ----------

def test_download_verifies_sha256_and_reports_progress(tmp_path):
    body = os.urandom(300_000)
    asset = u.Asset('B.zip', 'https://tj.example.cn/software/B.zip', hashlib.sha256(body).hexdigest(), len(body))
    seen = []
    dest = u.download_file(asset, tmp_path / 'd.zip', FakeSession(FakeResponse(body, url=asset.url)),
                           progress=lambda d, t: seen.append((d, t)))
    assert dest.read_bytes() == body and seen[-1] == (len(body), len(body))


def test_download_sha_mismatch_deletes_file(tmp_path):
    body = b'x' * 1000
    asset = u.Asset('B.zip', 'https://tj.example.cn/software/B.zip', '0' * 64, len(body))
    dest = tmp_path / 'd.zip'
    with pytest.raises(u.UpdateError):
        u.download_file(asset, dest, FakeSession(FakeResponse(body, url=asset.url)))
    assert not dest.exists()


def test_download_size_mismatch_and_overrun_rejected(tmp_path):
    body = b'x' * 1000
    sha = hashlib.sha256(body).hexdigest()
    for declared in (500, 2000):  # 比声明的多 / 比声明的少
        asset = u.Asset('B.zip', 'https://tj.example.cn/s.zip', sha, declared)
        dest = tmp_path / f'd{declared}.zip'
        with pytest.raises(u.UpdateError):
            u.download_file(asset, dest, FakeSession(FakeResponse(body, url=asset.url)))
        assert not dest.exists()


def test_download_cancel_cleans_up(tmp_path):
    body = b'x' * 1_000_000
    asset = u.Asset('B.zip', 'https://tj.example.cn/s.zip', hashlib.sha256(body).hexdigest(), len(body))
    cancel = threading.Event()
    cancel.set()
    dest = tmp_path / 'd.zip'
    with pytest.raises(u.UpdateCancelled):
        u.download_file(asset, dest, FakeSession(FakeResponse(body, url=asset.url)), cancel=cancel)
    assert not dest.exists()


def test_download_rejects_redirect_to_other_host(tmp_path):
    asset = u.Asset('B.zip', 'https://tj.example.cn/s.zip', '0' * 64, 3)
    session = FakeSession(FakeResponse(b'abc', url='https://tj.example.cn/s.zip',
                                       history=[FakeResponse(url='https://cdn.evil.com/s.zip')]))
    with pytest.raises(u.UpdateError):
        u.download_file(asset, tmp_path / 'd.zip', session)


# ---------- zip ----------

def make_zip(path, entries):
    with zipfile.ZipFile(path, 'w') as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return path


@pytest.mark.parametrize('name', ['../evil.exe', 'a/../../evil.exe', '/abs/evil.exe', 'C:/evil.exe', '..\\evil.exe'])
def test_zip_slip_rejected(tmp_path, name):
    z = make_zip(tmp_path / 'a.zip', {'BedsideMonitor.exe': b'ok', name: b'bad'})
    with pytest.raises(u.UpdateError):
        u.extract_windows_payload(z, tmp_path / 'st', 'BedsideMonitor.exe')
    assert not (tmp_path / 'evil.exe').exists()


def test_windows_payload_at_root_or_one_level_down(tmp_path):
    z = make_zip(tmp_path / 'root.zip', {'BedsideMonitor.exe': b'ROOT', '使用说明.txt': b'x'})
    assert u.extract_windows_payload(z, tmp_path / 's1', 'BedsideMonitor.exe').read_bytes() == b'ROOT'
    z = make_zip(tmp_path / 'sub.zip', {'BedsideMonitor/BedsideMonitor.exe': b'SUB', 'BedsideMonitor/BUILD.txt': b'x'})
    assert u.extract_windows_payload(z, tmp_path / 's2', 'BedsideMonitor.exe').read_bytes() == b'SUB'
    z = make_zip(tmp_path / 'deep.zip', {'a/b/BedsideMonitor.exe': b'DEEP'})
    with pytest.raises(u.UpdateError):
        u.extract_windows_payload(z, tmp_path / 's3', 'BedsideMonitor.exe')
    z = make_zip(tmp_path / 'none.zip', {'readme.txt': b'x'})
    with pytest.raises(u.UpdateError):
        u.extract_windows_payload(z, tmp_path / 's4', 'BedsideMonitor.exe')


def test_find_payload_root_and_subdir(tmp_path):
    (tmp_path / 'a' / 'X.app').mkdir(parents=True)
    assert u.find_payload(tmp_path / 'a', 'X.app') == tmp_path / 'a' / 'X.app'
    (tmp_path / 'b' / 'pkg' / 'X.app').mkdir(parents=True)
    (tmp_path / 'b' / '__MACOSX' / 'X.app').mkdir(parents=True)
    assert u.find_payload(tmp_path / 'b', 'X.app') == tmp_path / 'b' / 'pkg' / 'X.app'
    (tmp_path / 'c').mkdir()
    assert u.find_payload(tmp_path / 'c', 'X.app') is None


def test_extract_mac_payload_uses_ditto_and_rejects_slip(tmp_path):
    z = make_zip(tmp_path / 'm.zip', {'Bedside Monitor.app/Contents/Info.plist': b'x'})
    calls = []

    def runner(cmd, **kw):
        calls.append(cmd)
        out = Path(cmd[-1])
        (out / 'pkg' / 'Bedside Monitor.app').mkdir(parents=True)
        return SimpleNamespace(returncode=0)

    payload = u.extract_mac_payload(z, tmp_path / 'st', 'Bedside Monitor.app', runner)
    assert calls[0][:3] == ['/usr/bin/ditto', '-x', '-k'] and payload.name == 'Bedside Monitor.app'
    bad = make_zip(tmp_path / 'bad.zip', {'../x': b'1'})
    with pytest.raises(u.UpdateError):
        u.extract_mac_payload(bad, tmp_path / 'st2', 'Bedside Monitor.app', runner)
    assert len(calls) == 1  # 没有对恶意包调用 ditto
    with pytest.raises(u.UpdateError):
        u.extract_mac_payload(z, tmp_path / 'st3', 'Bedside Monitor.app',
                              lambda cmd, **kw: SimpleNamespace(returncode=1))


# ---------- 安装位置 ----------

def test_plan_install_windows(tmp_path):
    exe = tmp_path / 'apps' / 'BedsideMonitor.exe'
    exe.parent.mkdir()
    exe.write_bytes(b'old')
    plan = u.plan_install(BED, 'win32', str(exe), temp_dir=str(tmp_path / 'elsewhere'))
    assert plan.path == exe and plan.staging.parent == exe.parent and plan.payload_name == 'BedsideMonitor.exe'


def test_plan_install_refuses_temporary_and_unwritable(tmp_path):
    exe = tmp_path / 'Temp' / 'Temp1_x.zip' / 'BedsideMonitor.exe'
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b'x')
    with pytest.raises(u.UpdateError):
        u.plan_install(BED, 'win32', str(exe), temp_dir=str(tmp_path / 'Temp'))
    for path in ('/private/var/AppTranslocation/X/d/Bedside Monitor.app/Contents/MacOS/BedsideMonitor',
                 '/Volumes/Bedside/Bedside Monitor.app/Contents/MacOS/BedsideMonitor'):
        with pytest.raises(u.UpdateError):
            u.plan_install(BED, 'darwin', path)
    with pytest.raises(u.UpdateError):  # 不在 .app 里
        u.plan_install(BED, 'darwin', str(tmp_path / 'BedsideMonitor'))
    ro = tmp_path / 'ro'
    ro.mkdir()
    (ro / 'BedsideMonitor.exe').write_bytes(b'x')
    ro.chmod(0o555)
    try:
        if os.access(ro, os.W_OK):
            pytest.skip('以 root 运行，无法制造只读目录')
        with pytest.raises(u.UpdateError):
            u.plan_install(BED, 'win32', str(ro / 'BedsideMonitor.exe'), temp_dir=str(tmp_path / 'e'))
    finally:
        ro.chmod(0o755)


def test_bundle_path_from_executable():
    assert u.bundle_path_from_executable('/Applications/Bedside Monitor.app/Contents/MacOS/BedsideMonitor') == \
        Path('/Applications/Bedside Monitor.app')
    assert u.bundle_path_from_executable('/usr/bin/python3') is None


# ---------- Windows 替换 ----------

def test_windows_swap_success(tmp_path):
    target = tmp_path / 'BedsideMonitor.exe'
    target.write_bytes(b'OLD')
    new = tmp_path / '.st' / 'new' / 'BedsideMonitor.exe'
    new.parent.mkdir(parents=True)
    new.write_bytes(b'NEW')
    old = u.install_windows(new, target)
    assert target.read_bytes() == b'NEW'
    assert old == tmp_path / 'BedsideMonitor.exe.old-update' and old.read_bytes() == b'OLD'


def test_windows_swap_replaces_stale_old_file(tmp_path):
    target = tmp_path / 'B.exe'
    target.write_bytes(b'OLD')
    (tmp_path / 'B.exe.old-update').write_bytes(b'STALE')
    new = tmp_path / 'n.exe'
    new.write_bytes(b'NEW')
    u.install_windows(new, target)
    assert (tmp_path / 'B.exe.old-update').read_bytes() == b'OLD'


def test_windows_swap_rolls_back_when_second_step_fails(tmp_path):
    target = tmp_path / 'B.exe'
    target.write_bytes(b'OLD')
    new = tmp_path / 'n.exe'
    new.write_bytes(b'NEW')
    calls = []

    def flaky(src, dst):
        calls.append((Path(src).name, Path(dst).name))
        if len(calls) == 2:  # 把新 exe 挪过去时失败
            raise PermissionError('denied')
        os.replace(src, dst)

    with pytest.raises(u.UpdateError):
        u.install_windows(new, target, replace=flaky)
    assert target.read_bytes() == b'OLD'                      # 原 exe 已回滚
    assert not (tmp_path / 'B.exe.old-update').exists()
    assert new.read_bytes() == b'NEW'


def test_windows_swap_first_step_failure_leaves_everything(tmp_path):
    target = tmp_path / 'B.exe'
    target.write_bytes(b'OLD')
    new = tmp_path / 'n.exe'
    new.write_bytes(b'NEW')

    def deny(src, dst):
        raise PermissionError('denied')

    with pytest.raises(u.UpdateError):
        u.install_windows(new, target, replace=deny)
    assert target.read_bytes() == b'OLD'


# ---------- mac 替换 ----------

def make_app(path, bundle_id='com.example.bedside', marker=b'x'):
    (path / 'Contents').mkdir(parents=True)
    with open(path / 'Contents' / 'Info.plist', 'wb') as fh:
        plistlib.dump({'CFBundleIdentifier': bundle_id}, fh)
    (path / 'Contents' / 'marker').write_bytes(marker)
    return path


def test_mac_verify_runs_codesign_and_clears_quarantine(tmp_path):
    cur = make_app(tmp_path / 'Cur.app')
    new = make_app(tmp_path / 'New.app')
    calls = []

    def runner(cmd, **kw):
        calls.append(cmd)
        return SimpleNamespace(returncode=0)

    u.verify_mac_app(new, cur, runner)
    assert calls[0][:4] == ['/usr/bin/codesign', '--verify', '--deep', '--strict']
    assert calls[1][:3] == ['/usr/bin/xattr', '-dr', 'com.apple.quarantine']


def test_mac_verify_rejects_bad_signature_and_identifier_mismatch(tmp_path):
    cur = make_app(tmp_path / 'Cur.app')
    new = make_app(tmp_path / 'New.app')
    with pytest.raises(u.UpdateError):
        u.verify_mac_app(new, cur, lambda cmd, **kw: SimpleNamespace(returncode=1))
    other = make_app(tmp_path / 'Other.app', bundle_id='com.evil.app')
    with pytest.raises(u.UpdateError):
        u.verify_mac_app(other, cur, lambda cmd, **kw: SimpleNamespace(returncode=0))


def test_mac_verify_ignores_xattr_failure(tmp_path):
    cur, new = make_app(tmp_path / 'Cur.app'), make_app(tmp_path / 'New.app')

    def runner(cmd, **kw):
        if cmd[0].endswith('xattr'):
            raise OSError('no xattr')
        return SimpleNamespace(returncode=0)

    u.verify_mac_app(new, cur, runner)


def test_mac_swap_and_rollback(tmp_path):
    target = make_app(tmp_path / 'Bedside Monitor.app', marker=b'OLD')
    new = make_app(tmp_path / '.st' / 'Bedside Monitor.app', marker=b'NEW')
    old = u.install_mac(new, target)
    assert (target / 'Contents' / 'marker').read_bytes() == b'NEW'
    assert old.name == 'Bedside Monitor.app.old-update' and (old / 'Contents' / 'marker').read_bytes() == b'OLD'

    target2 = make_app(tmp_path / 'B2.app', marker=b'OLD')
    new2 = make_app(tmp_path / 'N2.app', marker=b'NEW')
    n = []

    def flaky(src, dst):
        n.append(1)
        if len(n) == 2:
            raise OSError('x')
        os.replace(src, dst)

    with pytest.raises(u.UpdateError):
        u.install_mac(new2, target2, replace=flaky)
    assert (target2 / 'Contents' / 'marker').read_bytes() == b'OLD'


def test_prepare_update_mac_cleans_staging_on_failure(tmp_path):
    cur = make_app(tmp_path / 'apps' / 'Bedside Monitor.app')
    plan = u.InstallTarget(cur, cur.parent / '.bedside-monitor-update', 'Bedside Monitor.app')
    z = tmp_path / 'z.zip'
    make_zip(z, {'Bedside Monitor.app/x': b'1'})
    body = z.read_bytes()
    asset = u.Asset('z.zip', 'https://tj.example.cn/z.zip', hashlib.sha256(body).hexdigest(), len(body))

    def runner(cmd, **kw):
        if cmd[0].endswith('ditto'):
            make_app(Path(cmd[-1]) / 'Bedside Monitor.app')
            return SimpleNamespace(returncode=0)
        return SimpleNamespace(returncode=1)  # codesign 失败

    with pytest.raises(u.UpdateError):
        u.prepare_update(asset, plan, 'darwin', FakeSession(FakeResponse(body, url=asset.url)), runner=runner)
    assert not plan.staging.exists()


def test_prepare_update_windows_end_to_end(tmp_path):
    exe = tmp_path / 'BedsideMonitor.exe'
    exe.write_bytes(b'OLD')
    plan = u.InstallTarget(exe, tmp_path / '.bedside-monitor-update', 'BedsideMonitor.exe')
    z = tmp_path / 'z.zip'
    make_zip(z, {'BedsideMonitor.exe': b'NEW', 'BUILD.txt': b'x'})
    body = z.read_bytes()
    asset = u.Asset('z.zip', 'https://tj.example.cn/z.zip', hashlib.sha256(body).hexdigest(), len(body))
    payload = u.prepare_update(asset, plan, 'win32', FakeSession(FakeResponse(body, url=asset.url)))
    assert payload.read_bytes() == b'NEW' and payload.parent.parent == plan.staging
    u.swap_in(payload, exe)
    assert exe.read_bytes() == b'NEW'


# ---------- 重启命令 ----------

def test_relaunch_command_windows_detached_with_wait_pid():
    cmd, kw = u.relaunch_command('win32', r'C:\App\BedsideMonitor.exe', 4321)
    assert cmd == [r'C:\App\BedsideMonitor.exe', '--after-update-wait-pid', '4321']
    assert kw['creationflags'] == (0x8 | 0x200) and kw['close_fds'] is True
    assert kw['env'][u.PYI_RESET_ENV] == '1'


def test_relaunch_command_mac_uses_open_n():
    cmd, kw = u.relaunch_command('darwin', '/Applications/Bedside Monitor.app', 77)
    assert cmd == ['/usr/bin/open', '-n', '/Applications/Bedside Monitor.app', '--args',
                   '--after-update-wait-pid', '77']
    assert 'creationflags' not in kw


def test_relaunch_calls_popen_with_current_pid():
    seen = []
    u.relaunch('darwin', '/A/B.app', popen=lambda cmd, **kw: seen.append(cmd))
    assert seen[0][-1] == str(os.getpid())


# ---------- 启动参数：等 pid、清理残留 ----------

def test_extract_wait_pid_keeps_other_args():
    assert u.extract_wait_pid(['--server', 'x', '--after-update-wait-pid', '12', '--fullscreen']) == \
        (12, ['--server', 'x', '--fullscreen'])
    assert u.extract_wait_pid(['--after-update-wait-pid=9', '--autostart']) == (9, ['--autostart'])
    assert u.extract_wait_pid(['--autostart']) == (None, ['--autostart'])
    assert u.extract_wait_pid(['--after-update-wait-pid']) == (None, [])


def test_wait_for_pid_exit_polls_until_gone_and_times_out():
    states = iter([True, True, False])
    sleeps = []
    assert u.wait_for_pid_exit(5, is_alive=lambda p: next(states), sleep=sleeps.append) is True
    assert len(sleeps) == 2
    now = [0.0]

    def clock():
        return now[0]

    def sleep(s):
        now[0] += s

    assert u.wait_for_pid_exit(5, timeout=30, is_alive=lambda p: True, sleep=sleep, clock=clock) is False
    assert 29 <= now[0] <= 31
    assert u.wait_for_pid_exit(None) is True


def test_cleanup_leftovers_windows_and_mac(tmp_path):
    exe = tmp_path / 'B.exe'
    exe.write_bytes(b'n')
    (tmp_path / 'B.exe.old-update').write_bytes(b'o')
    (tmp_path / '.bedside-monitor-update').mkdir()
    u.cleanup_leftovers('win32', str(exe), BED)
    assert not (tmp_path / 'B.exe.old-update').exists() and not (tmp_path / '.bedside-monitor-update').exists()
    assert exe.exists()

    app = make_app(tmp_path / 'Bedside Monitor.app')
    old = make_app(tmp_path / 'Bedside Monitor.app.old-update')
    u.cleanup_leftovers('darwin', str(app / 'Contents' / 'MacOS' / 'BedsideMonitor'), BED)
    assert not old.exists() and app.exists()


def test_cleanup_failure_is_ignored(tmp_path, monkeypatch):
    exe = tmp_path / 'B.exe'
    (tmp_path / 'B.exe.old-update').write_bytes(b'o')
    monkeypatch.setattr(u, '_clear', lambda p: (_ for _ in ()).throw(PermissionError('locked')))
    u.cleanup_leftovers('win32', str(exe), BED)  # 不抛


def test_startup_housekeeping_waits_then_cleans_and_strips_flag():
    order = []
    rest = u.startup_housekeeping(['--fullscreen', '--after-update-wait-pid', '99'], BED, platform='win32',
                                  executable='C:/B.exe', frozen=True,
                                  wait=lambda pid: order.append(('wait', pid)) or True,
                                  cleanup=lambda *a: order.append(('cleanup',)))
    assert rest == ['--fullscreen'] and order == [('wait', 99), ('cleanup',)]


def test_startup_housekeeping_without_flag_or_frozen_does_nothing():
    order = []
    rest = u.startup_housekeeping(['--autostart'], BED, frozen=False,
                                  wait=lambda pid: order.append('wait'), cleanup=lambda *a: order.append('c'))
    assert rest == ['--autostart'] and order == []


def test_startup_housekeeping_continues_after_wait_timeout():
    rest = u.startup_housekeeping(['--after-update-wait-pid', '1'], BED, frozen=False, wait=lambda pid: False)
    assert rest == []


def test_bedside_main_accepts_update_flag(monkeypatch):
    """带 --after-update-wait-pid 时 argparse 不能报「未知参数」。"""
    import bedside_monitor.app as bedside
    monkeypatch.setattr(bedside, 'QApplication', SimpleNamespace(instance=lambda: object()))
    monkeypatch.setattr(bedside, 'QCoreApplication', SimpleNamespace(
        setOrganizationName=lambda n: None, setApplicationName=lambda n: None))
    monkeypatch.setattr(bedside, 'instance_lock', lambda: None)
    monkeypatch.setattr(bedside.QMessageBox, 'information', lambda *a, **k: None)
    assert bedside.main(['--after-update-wait-pid', '999999', '--autostart']) == 0


# ---------- 稍后 / 跳过此版本 ----------

def test_policy_later_is_per_run_and_skip_is_persistent(tmp_path):
    ini = str(tmp_path / 's.ini')
    policy = u.UpdatePolicy(QSettings(ini, QSettings.Format.IniFormat))
    assert policy.should_prompt('0.2.0', manual=False)
    policy.postpone('0.2.0')
    assert not policy.should_prompt('0.2.0', manual=False)
    assert policy.should_prompt('0.2.0', manual=True)      # 手动检查总要反馈
    assert policy.should_prompt('0.2.1', manual=False)     # 更新的版本照常提示
    policy.skip('0.2.1')
    again = u.UpdatePolicy(QSettings(ini, QSettings.Format.IniFormat))  # 模拟重启
    assert not again.should_prompt('0.2.1', manual=False)
    assert again.should_prompt('0.2.0', manual=False)      # 「稍后」不跨运行
    assert again.should_prompt('0.2.1', manual=True)
    assert again.should_prompt('0.3.0', manual=False)


def test_skip_key_is_independent_per_settings_store(tmp_path):
    a = u.UpdatePolicy(QSettings(str(tmp_path / 'a.ini'), QSettings.Format.IniFormat))
    b = u.UpdatePolicy(QSettings(str(tmp_path / 'b.ini'), QSettings.Format.IniFormat))
    a.skip('1.0.0')
    assert b.skipped() == ''


# ---------- 控制器（薄界面）----------

class Host:
    def __init__(self, blocked=''):
        self.blocked, self.quits, self.parent = blocked, 0, None

    def window(self):
        return None

    def base_url(self):
        return BASE

    def blocked_reason(self):
        return self.blocked

    def quit_for_update(self):
        self.quits += 1


def controller(qapp, tmp_path, host=None, frozen=True, executable=None, platform='win32'):
    ctl = u.UpdateController(BED, '0.1.6', QSettings(str(tmp_path / 'c.ini'), QSettings.Format.IniFormat),
                             host or Host(), platform=platform, frozen=frozen,
                             executable=executable or str(tmp_path / 'BedsideMonitor.exe'))
    ctl.messages = []
    ctl.message = lambda kind, title, text: ctl.messages.append((kind, text))
    return ctl


def info(version='0.1.7', asset=True):
    return u.UpdateInfo(version, '说明', 'https://tj.example.cn/downloads', '',
                        u.Asset('B.zip', 'https://tj.example.cn/B.zip', 'a' * 64, 10) if asset else None)


def test_source_run_says_unsupported_and_never_starts_timers(qapp, tmp_path):
    ctl = controller(qapp, tmp_path, frozen=False)
    ctl.check(manual=True)
    assert '源码运行不支持自动更新' in ctl.messages[0][1]
    ctl.start()
    assert not ctl.timer.isActive()
    ctl.check(manual=False)
    assert len(ctl.messages) == 1


def test_manual_check_always_gives_feedback(qapp, tmp_path):
    ctl = controller(qapp, tmp_path)
    ctl._on_checked((info('0.1.6'), False), '', True)
    assert '已是最新' in ctl.messages[-1][1]
    ctl._on_checked(None, '连不上更新服务器', True)
    assert ctl.messages[-1][0] == 'warn' and '连不上' in ctl.messages[-1][1]
    ctl._on_checked((info(asset=False), True), '', True)
    assert '没有适合' in ctl.messages[-1][1]


def test_auto_check_is_silent_when_up_to_date_or_failed(qapp, tmp_path):
    ctl = controller(qapp, tmp_path)
    ctl._on_checked((info('0.1.6'), False), '', False)
    ctl._on_checked(None, '失败', False)
    assert ctl.messages == [] and ctl.dialog is None


def test_new_version_opens_nonmodal_dialog_and_later_suppresses_auto(qapp, tmp_path):
    ctl = controller(qapp, tmp_path)
    ctl._on_checked((info(), True), '', False)
    assert ctl.dialog is not None and not ctl.dialog.isModal()
    ctl.dialog.later_clicked.emit()
    assert ctl.dialog is None
    ctl._on_checked((info(), True), '', False)
    assert ctl.dialog is None                       # 同一版本本次运行不再弹
    ctl._on_checked((info(), True), '', True)
    assert ctl.dialog is not None                   # 手动检查仍然弹
    ctl.dialog.skip_clicked.emit()
    assert ctl.policy.skipped() == '0.1.7' and ctl.dialog is None
    ctl._on_checked((info(), True), '', False)
    assert ctl.dialog is None


def test_bedside_dialog_mentions_claim_interruption(qapp, tmp_path):
    ctl = controller(qapp, tmp_path)
    ctl._on_checked((info(), True), '', False)
    from PySide6.QtWidgets import QLabel
    texts = ' '.join(label.text() for label in ctl.dialog.findChildren(QLabel))
    assert '认回床位' in texts and 'v0.1.7' in texts and 'v0.1.6' in texts
    ctl._close_dialog()


def test_update_refused_while_fullscreen_locked(qapp, tmp_path):
    host = Host(blocked='现在是全屏状态')
    ctl = controller(qapp, tmp_path, host=host)
    ctl._on_checked((info(), True), '', True)
    ctl.start_update()
    assert ctl.messages[-1][1] == '现在是全屏状态' and not ctl.preparing and host.quits == 0
    ctl._close_dialog()


def test_update_from_temporary_location_opens_download_page(qapp, tmp_path, monkeypatch):
    ctl = controller(qapp, tmp_path, platform='darwin',
                     executable='/Volumes/X/Bedside Monitor.app/Contents/MacOS/BedsideMonitor')
    opened = []
    monkeypatch.setattr(ctl, 'open_download_page', lambda: opened.append(1))
    ctl._on_checked((info(), True), '', True)
    ctl.start_update()
    assert opened and not ctl.preparing
    ctl._close_dialog()


def test_prepared_swaps_and_quits_through_host_then_relaunches_on_exit(qapp, tmp_path, monkeypatch):
    exe = tmp_path / 'BedsideMonitor.exe'
    exe.write_bytes(b'OLD')
    new = tmp_path / '.st' / 'BedsideMonitor.exe'
    new.parent.mkdir()
    new.write_bytes(b'NEW')
    host = Host()
    ctl = controller(qapp, tmp_path, host=host, executable=str(exe))
    ctl.plan = u.InstallTarget(exe, new.parent, 'BedsideMonitor.exe')
    ctl._on_checked((info(), True), '', True)
    launched = []
    monkeypatch.setattr(u, 'relaunch', lambda platform, target, pid=None, popen=None: launched.append((platform, target)))
    ctl._on_prepared(str(new), '')
    assert exe.read_bytes() == b'NEW' and host.quits == 1 and ctl.dialog is None
    assert launched == []                       # 还没退出，不抢先拉起新进程
    ctl._launch_new()                           # aboutToQuit
    assert launched == [('win32', exe)]
    ctl._launch_new()
    assert len(launched) == 1


def test_prepared_swap_failure_keeps_old_and_does_not_quit(qapp, tmp_path, monkeypatch):
    exe = tmp_path / 'BedsideMonitor.exe'
    exe.write_bytes(b'OLD')
    new = tmp_path / '.st' / 'BedsideMonitor.exe'
    new.parent.mkdir()
    new.write_bytes(b'NEW')
    host = Host()
    ctl = controller(qapp, tmp_path, host=host, executable=str(exe))
    ctl.plan = u.InstallTarget(exe, new.parent, 'BedsideMonitor.exe')
    ctl._on_checked((info(), True), '', True)
    monkeypatch.setattr(u, 'swap_in', lambda *a, **k: (_ for _ in ()).throw(u.UpdateError('更新失败，已恢复为原来的版本。')))
    ctl._on_prepared(str(new), '')
    assert exe.read_bytes() == b'OLD' and host.quits == 0 and ctl.dialog is not None
    ctl._close_dialog()


def test_fullscreen_entered_during_download_blocks_install(qapp, tmp_path):
    exe = tmp_path / 'BedsideMonitor.exe'
    exe.write_bytes(b'OLD')
    new = tmp_path / '.st' / 'BedsideMonitor.exe'
    new.parent.mkdir()
    new.write_bytes(b'NEW')
    host = Host()
    ctl = controller(qapp, tmp_path, host=host, executable=str(exe))
    ctl.plan = u.InstallTarget(exe, new.parent, 'BedsideMonitor.exe')
    ctl._on_checked((info(), True), '', True)
    host.blocked = '现在是全屏状态'
    ctl._on_prepared(str(new), '')
    assert exe.read_bytes() == b'OLD' and host.quits == 0 and not new.parent.exists()
    ctl._close_dialog()


def test_unrelated_guard_session_flag_constant():
    assert u.STARTUP_FLAG == '--after-update-wait-pid'
