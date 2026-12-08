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


@pytest.fixture(autouse=True)
def isolate_controllers(monkeypatch):
    """控制器会往全局 QApplication 的 aboutToQuit 上挂 _finish：每个测试结束后把它们都解除，
    并默认把强制退出的 os._exit 换成空操作，免得后面的真实事件循环测试误触发别的测试留下的控制器。"""
    created = []
    real = u.UpdateController.__init__
    monkeypatch.setattr(u, '_hard_exit', lambda code: None)

    def tracking(self, *a, **k):
        real(self, *a, **k)
        created.append(self)

    monkeypatch.setattr(u.UpdateController, '__init__', tracking)
    yield
    for ctl in created:
        ctl.relaunch_pending = False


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
        ([12], ['--server', 'x', '--fullscreen'])
    assert u.extract_wait_pid(['--after-update-wait-pid=9', '--autostart']) == ([9], ['--autostart'])
    assert u.extract_wait_pid(['--autostart']) == ([], ['--autostart'])
    assert u.extract_wait_pid(['--after-update-wait-pid']) == ([], [])
    # 可重复：自己的 pid + Windows bootloader 父进程的 pid
    assert u.extract_wait_pid(['--after-update-wait-pid', '1', '--after-update-wait-pid', '2']) == ([1, 2], [])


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


def test_cleanup_old_always_but_staging_only_when_asked(tmp_path):
    exe = tmp_path / 'B.exe'
    exe.write_bytes(b'n')
    (tmp_path / 'B.exe.old-update').write_bytes(b'o')
    (tmp_path / '.bedside-monitor-update').mkdir()
    u.cleanup_leftovers('win32', str(exe), BED)             # 没有锁保护：不能动暂存目录
    assert not (tmp_path / 'B.exe.old-update').exists() and (tmp_path / '.bedside-monitor-update').exists()
    u.cleanup_leftovers('win32', str(exe), BED, staging=True)
    assert not (tmp_path / '.bedside-monitor-update').exists() and exe.exists()
    u.cleanup_staging('win32', str(exe), BED)               # 没有也不报错

    app = make_app(tmp_path / 'Bedside Monitor.app')
    old = make_app(tmp_path / 'Bedside Monitor.app.old-update')
    u.cleanup_leftovers('darwin', str(app / 'Contents' / 'MacOS' / 'BedsideMonitor'), BED)
    assert not old.exists() and app.exists()


def test_cleanup_failure_is_ignored(tmp_path, monkeypatch):
    exe = tmp_path / 'B.exe'
    (tmp_path / 'B.exe.old-update').write_bytes(b'o')
    monkeypatch.setattr(u, '_clear', lambda p: (_ for _ in ()).throw(PermissionError('locked')))
    assert u.cleanup_old('win32', str(exe)) is False  # 不抛，报告没清干净


def test_keep_cleaning_retries_until_gone():
    results = iter([False, False, True])
    sleeps = []
    u.keep_cleaning_old('win32', 'x', tries=12, interval=5, sleep=sleeps.append,
                        cleanup=lambda p, e: next(results), background=False)
    assert sleeps == [5, 5]
    sleeps.clear()
    u.keep_cleaning_old('win32', 'x', tries=4, interval=5, sleep=sleeps.append,
                        cleanup=lambda p, e: False, background=False)
    assert len(sleeps) == 4  # 最多试 tries 次，约一分钟


def test_startup_housekeeping_waits_then_cleans_and_strips_flag():
    order = []
    rest, pids = u.startup_housekeeping(
        ['--fullscreen', '--after-update-wait-pid', '99', '--after-update-wait-pid', '98'], BED,
        platform='win32', executable='C:/B.exe', frozen=True,
        wait=lambda p: order.append(('wait', tuple(p))) or True,
        cleanup=lambda *a, **k: order.append(('cleanup', k.get('staging'))),
        keep_cleaning=lambda *a: order.append(('keep',)))
    assert rest == ['--fullscreen'] and pids == [99, 98]
    assert order == [('wait', (99, 98)), ('cleanup', True), ('keep',)]


def test_startup_housekeeping_without_flag_cleans_old_only_not_staging():
    order = []
    rest, pids = u.startup_housekeeping(
        ['--autostart'], BED, frozen=True, wait=lambda p: order.append('wait'),
        cleanup=lambda *a, **k: order.append(('cleanup', k.get('staging'))),
        keep_cleaning=lambda *a: order.append('keep'))
    assert rest == ['--autostart'] and pids == [] and order == [('cleanup', False)]


def test_startup_housekeeping_not_frozen_does_nothing():
    order = []
    rest, pids = u.startup_housekeeping(['--autostart'], BED, frozen=False, wait=lambda p: order.append('w'),
                                        cleanup=lambda *a, **k: order.append('c'))
    assert rest == ['--autostart'] and order == []


def test_startup_housekeeping_continues_after_wait_timeout():
    rest, pids = u.startup_housekeeping(['--after-update-wait-pid', '1'], BED, frozen=False, wait=lambda p: False)
    assert rest == [] and pids == [1]


def test_wait_for_multiple_pids_shares_one_deadline():
    now = [0.0]
    ok = u.wait_for_pid_exit([5, 6], timeout=30, is_alive=lambda p: True,
                             sleep=lambda s: now.__setitem__(0, now[0] + s), clock=lambda: now[0])
    assert ok is False and now[0] <= 31


def test_pid_alive_treats_access_denied_as_alive(monkeypatch):
    import psutil
    monkeypatch.setattr(psutil, 'pid_exists', lambda pid: True)

    class P:
        def __init__(self, pid):
            raise psutil.AccessDenied(pid)

    monkeypatch.setattr(psutil, 'Process', P)
    assert u._pid_alive(4321) is True

    class Gone:
        def __init__(self, pid):
            raise psutil.NoSuchProcess(pid)

    monkeypatch.setattr(psutil, 'Process', Gone)
    assert u._pid_alive(4321) is False


def test_pid_alive_unexpected_error_means_alive(monkeypatch):
    import psutil
    monkeypatch.setattr(psutil, 'pid_exists', lambda pid: (_ for _ in ()).throw(OSError('boom')))
    assert u._pid_alive(1) is True


def test_acquire_lock_after_update_retries_while_old_pid_alive():
    now = [0.0]
    tries = []

    def try_lock():
        tries.append(1)
        return 'LOCK' if len(tries) == 50 else None   # 老进程第 50 秒才放锁（超过单次 30 秒等待）

    lock = u.acquire_lock_after_update(try_lock, [7], total=180, is_alive=lambda p: True,
                                       sleep=lambda s: now.__setitem__(0, now[0] + s), clock=lambda: now[0])
    assert lock == 'LOCK' and now[0] >= 49


def test_acquire_lock_gives_up_after_total_or_when_old_pids_gone():
    now = [0.0]
    assert u.acquire_lock_after_update(lambda: None, [7], total=180, is_alive=lambda p: True,
                                       sleep=lambda s: now.__setitem__(0, now[0] + s),
                                       clock=lambda: now[0]) is None
    assert 179 <= now[0] <= 182
    now[0] = 0.0
    assert u.acquire_lock_after_update(lambda: None, [7], total=180, is_alive=lambda p: False,
                                       sleep=lambda s: now.__setitem__(0, now[0] + s),
                                       clock=lambda: now[0]) is None
    assert now[0] < 10   # 真有别的实例：不白等 3 分钟


def test_bedside_main_accepts_update_flag_and_retries_lock(monkeypatch):
    """带 --after-update-wait-pid 时 argparse 不报错；锁一直被占才放弃，且不弹「已运行」前先重试。"""
    import bedside_monitor.app as bedside
    monkeypatch.setattr(bedside, 'QApplication', SimpleNamespace(instance=lambda: object()))
    monkeypatch.setattr(bedside, 'QCoreApplication', SimpleNamespace(
        setOrganizationName=lambda n: None, setApplicationName=lambda n: None))
    monkeypatch.setattr(bedside, 'instance_lock', lambda: None)
    retried = []
    from camera_monitor import updater
    monkeypatch.setattr(updater, 'acquire_lock_after_update', lambda f, pids, **k: retried.append(pids))
    shown = []
    monkeypatch.setattr(updater, 'WaitNotice', lambda title: shown.append('open') or SimpleNamespace(
        pump=lambda s: None, close=lambda: shown.append('close')))
    monkeypatch.setattr(bedside.QMessageBox, 'information', lambda *a, **k: None)
    assert bedside.main(['--after-update-wait-pid', '999999', '--after-update-wait-pid', '5', '--autostart']) == 0
    assert retried == [[999999, 5]] and shown == ['open', 'close']   # 等待期间有提示窗，结束后关闭


def test_bedside_finish_close_has_no_lazy_history_import():
    import inspect
    import bedside_monitor.app as bedside
    src = inspect.getsource(bedside.BedsideWindow.finish_close)
    assert 'import' not in src and hasattr(bedside, 'stop_retired')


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


def staged(tmp_path, host=None, **kw):
    exe = tmp_path / 'BedsideMonitor.exe'
    exe.write_bytes(b'OLD')
    new = tmp_path / '.st' / 'BedsideMonitor.exe'
    new.parent.mkdir()
    new.write_bytes(b'NEW')
    ctl = controller(kw.pop('qapp'), tmp_path, host=host, executable=str(exe), **kw)
    ctl.plan = u.InstallTarget(exe, new.parent, 'BedsideMonitor.exe')
    ctl._on_checked((info(), True), '', True)
    return ctl, exe, new


def test_prepared_does_not_touch_program_files_before_exit(qapp, tmp_path, monkeypatch):
    """退出前不换文件：PyInstaller 延迟导入会按原路径读 exe / .app 里的模块。"""
    host = Host()
    ctl, exe, new = staged(tmp_path, host, qapp=qapp)
    ctl._on_prepared(str(new), '', False)
    assert exe.read_bytes() == b'OLD' and new.exists() and host.quits == 1 and ctl.dialog is None
    assert not (tmp_path / 'BedsideMonitor.exe.old-update').exists()
    done = []
    monkeypatch.setattr(u, 'finish_update', lambda *a, **k: done.append(a) or (True, ''))
    ctl._finish()                              # aboutToQuit：这时才换文件并拉起
    assert len(done) == 1 and done[0][1] == exe and done[0][2] == new
    ctl._finish()
    assert len(done) == 1
    ctl.quit_timer.stop()


def test_finish_update_success_swaps_then_launches_new(tmp_path):
    exe = tmp_path / 'B.exe'
    exe.write_bytes(b'OLD')
    new = tmp_path / 'n.exe'
    new.write_bytes(b'NEW')
    launched = []
    ok, err = u.finish_update('win32', exe, new, popen=lambda cmd, **kw: launched.append((cmd, exe.read_bytes())))
    assert ok and not err and launched[0][1] == b'NEW'          # 先换文件，再拉起
    assert launched[0][0][0] == str(exe) and '--after-update-wait-pid' in launched[0][0]


def test_finish_update_swap_failure_relaunches_original(tmp_path):
    exe = tmp_path / 'B.exe'
    exe.write_bytes(b'OLD')
    new = tmp_path / 'n.exe'
    new.write_bytes(b'NEW')
    launched = []

    def deny(src, dst):
        raise PermissionError('locked')

    ok, err = u.finish_update('win32', exe, new, popen=lambda cmd, **kw: launched.append(exe.read_bytes()),
                              replace=deny)
    assert not ok and err and launched == [b'OLD'] and exe.read_bytes() == b'OLD'


def test_finish_update_launch_failure_rolls_back_and_relaunches_original(tmp_path):
    exe = tmp_path / 'B.exe'
    exe.write_bytes(b'OLD')
    new = tmp_path / 'n.exe'
    new.write_bytes(b'NEW')
    calls = []

    def popen(cmd, **kw):
        calls.append(exe.read_bytes())
        if len(calls) == 1:
            raise OSError('bad image')       # 新 exe 起不来
        return None

    ok, err = u.finish_update('win32', exe, new, popen=popen)
    assert not ok and calls == [b'NEW', b'OLD'] and exe.read_bytes() == b'OLD'
    assert not (tmp_path / 'B.exe.old-update').exists() and not (tmp_path / 'B.exe.failed-update').exists()


def test_finish_update_mac_uses_open_for_both(tmp_path):
    target = make_app(tmp_path / 'Bedside Monitor.app', marker=b'OLD')
    new = make_app(tmp_path / 'N.app', marker=b'NEW')
    cmds = []
    ok, _ = u.finish_update('darwin', target, new, popen=lambda cmd, **kw: cmds.append(cmd))
    assert ok and cmds[0][:3] == ['/usr/bin/open', '-n', str(target)]


def test_swap_retries_on_sharing_violation(tmp_path):
    target = tmp_path / 'B.exe'
    target.write_bytes(b'OLD')
    new = tmp_path / 'n.exe'
    new.write_bytes(b'NEW')
    n = {'fail': 3}
    sleeps = []

    def flaky(src, dst):
        if n['fail'] > 0:
            n['fail'] -= 1
            raise PermissionError('sharing violation')   # 杀毒软件占着
        os.replace(src, dst)

    u.swap_in(new, target, replace=flaky, retries=10, sleep=sleeps.append)
    assert target.read_bytes() == b'NEW' and len(sleeps) == 3
    # 一直占着：重试用尽后失败，并给出「打开下载页」
    n['fail'] = 99
    target2 = tmp_path / 'C.exe'
    target2.write_bytes(b'OLD')
    with pytest.raises(u.UpdateError) as err:
        u.swap_in(new, target2, replace=flaky, retries=3, sleep=lambda s: None)
    assert err.value.offer_download and target2.read_bytes() == b'OLD'


def test_failed_finish_is_recorded_and_reported_next_start(qapp, tmp_path, monkeypatch):
    ctl, exe, new = staged(tmp_path, qapp=qapp)
    ctl.relaunch_pending = True
    monkeypatch.setattr(u, 'finish_update', lambda *a, **k: (False, '无法替换当前程序，可能被安全软件占用。'))
    ctl._finish()
    asked = []
    ctl.ask_open_page = lambda title, text: asked.append(text) or True
    opened = []
    ctl.open_download_page = lambda url=None: opened.append(url)
    ctl.report_last_failure()
    assert '安全软件' in asked[0] and opened == ['https://tj.example.cn/downloads']
    ctl.report_last_failure()               # 只报告一次
    assert len(asked) == 1
    ctl._close_dialog()


def test_swap_not_attempted_if_blocked_again_before_exit(qapp, tmp_path):
    host = Host()
    ctl, exe, new = staged(tmp_path, host, qapp=qapp)
    host.blocked = '现在是全屏状态'
    ctl._on_prepared(str(new), '', False)
    assert host.quits == 0 and exe.read_bytes() == b'OLD' and not new.parent.exists()
    ctl._close_dialog()


# ---------- 取消 ----------

def test_cancel_during_unpack_discards_result_and_staging(qapp, tmp_path):
    host = Host()
    ctl, exe, new = staged(tmp_path, host, qapp=qapp)
    ctl.preparing = True
    ctl.cancel_event = threading.Event()
    ctl.dialog.show_downloading()
    ctl.dialog.cancel_clicked.emit()                 # 解压/校验期间点取消：界面立即收起
    assert ctl.dialog is None and ctl.cancel_event.is_set() and ctl.policy.postponed
    ctl._on_prepared(str(new), '', False)            # 后台线程随后「成功」返回：照样放弃
    assert host.quits == 0 and not new.parent.exists() and exe.read_bytes() == b'OLD'
    assert not ctl.preparing and not ctl.relaunch_pending


def test_prepare_checks_cancel_between_stages(tmp_path):
    cur = make_app(tmp_path / 'apps' / 'Bedside Monitor.app')
    plan = u.InstallTarget(cur, cur.parent / '.st', 'Bedside Monitor.app')
    z = tmp_path / 'z.zip'
    make_zip(z, {'Bedside Monitor.app/x': b'1'})
    body = z.read_bytes()
    asset = u.Asset('z.zip', 'https://tj.example.cn/z.zip', hashlib.sha256(body).hexdigest(), len(body))
    cancel = threading.Event()

    def runner(cmd, **kw):
        if cmd[0].endswith('ditto'):
            make_app(Path(cmd[-1]) / 'Bedside Monitor.app')
            cancel.set()                              # 解压过程中用户点了取消
            return SimpleNamespace(returncode=0)
        raise AssertionError('取消后不该再跑 codesign')

    with pytest.raises(u.UpdateCancelled):
        u.prepare_update(asset, plan, 'darwin', FakeSession(FakeResponse(body, url=asset.url)),
                         cancel=cancel, runner=runner)
    assert not plan.staging.exists()


# ---------- 对话框与版本一致 ----------

def test_later_check_does_not_replace_info_while_dialog_open(qapp, tmp_path):
    ctl = controller(qapp, tmp_path)
    ctl._on_checked((info('0.1.7'), True), '', False)
    ctl._on_checked((info('0.1.8'), True), '', True)
    assert ctl.info.version == '0.1.7' and ctl.info.asset.url.endswith('B.zip')
    from PySide6.QtWidgets import QLabel
    assert any('v0.1.7' in label.text() for label in ctl.dialog.findChildren(QLabel))
    ctl._close_dialog()


# ---------- 退出超时 ----------

class QuitHost(Host):
    def __init__(self, started):
        super().__init__()
        self.started, self.resumed = started, 0

    def quit_started(self):
        return self.started

    def resume_after_abort(self):
        self.resumed += 1


def test_quit_timeout_before_cleanup_aborts_update_and_keeps_files(qapp, tmp_path):
    host = QuitHost(started=False)
    ctl, exe, new = staged(tmp_path, host, qapp=qapp)
    ctl._on_prepared(str(new), '', False)
    ctl._quit_timed_out()
    assert host.resumed == 1 and not ctl.relaunch_pending and exe.read_bytes() == b'OLD'
    assert '更新未完成' in ctl.messages[-1][1] and not new.parent.exists()
    ctl._finish()                                   # 已放弃：之后即使退出也不再换文件
    assert exe.read_bytes() == b'OLD'


def test_quit_timeout_after_cleanup_started_does_not_abort(qapp, tmp_path, monkeypatch):
    host = QuitHost(started=True)
    ctl, exe, new = staged(tmp_path, host, qapp=qapp)
    ctl._on_prepared(str(new), '', False)
    monkeypatch.setattr(QApplication.instance(), 'exit', lambda code=0: None)   # 真正的退出见强制退出的真实事件循环测试
    ctl._quit_timed_out()
    assert ctl.relaunch_pending and ctl.forced_exit and host.resumed == 0       # 不放弃，继续退出并拉起
    ctl.quit_timer.stop()


# ---------- 宿主适配 ----------

def test_hosts_close_every_toplevel_and_report_quit_state():
    import bedside_monitor.app as bedside
    import camera_monitor.app as camera
    for module in (bedside, camera):
        src = __import__('inspect').getsource(module._UpdateHost.quit_for_update)
        assert 'close_other_windows' in src
    w = SimpleNamespace(quitting=True, closing=True)
    assert bedside._UpdateHost(w).quit_started() and camera._UpdateHost(w).quit_started()
    w = SimpleNamespace(quitting=False, closing=False)
    assert not bedside._UpdateHost(w).quit_started() and not camera._UpdateHost(w).quit_started()


# ---------- 重启命令里的父进程 ----------

def test_relaunch_waits_for_bootloader_parent_on_frozen_windows():
    assert u.wait_pids_for_relaunch('win32', pid=10, ppid=20, frozen=True) == [10, 20]
    assert u.wait_pids_for_relaunch('win32', pid=10, ppid=20, frozen=False) == [10]
    assert u.wait_pids_for_relaunch('darwin', pid=10, ppid=20, frozen=True) == [10]
    cmd, _ = u.relaunch_command('win32', r'C:\B.exe', [10, 20])
    assert cmd == [r'C:\B.exe', '--after-update-wait-pid', '10', '--after-update-wait-pid', '20']


# ---------- 符号链接 ----------

def zip_with_link(path, link_name, target):
    with zipfile.ZipFile(path, 'w') as zf:
        info = zipfile.ZipInfo(link_name)
        info.external_attr = (0o120755 << 16)
        zf.writestr(info, target)
        zf.writestr('ok.txt', 'x')
    return path


@pytest.mark.parametrize('link,target', [
    ('A.app/Contents/Frameworks/x', '/etc/passwd'),
    ('A.app/Contents/Frameworks/x', '../../../../outside'),
    ('A.app/x', '../../outside'),
    ('x', '..'),
])
def test_symlink_escaping_archive_rejected(tmp_path, link, target):
    z = zip_with_link(tmp_path / 'l.zip', link, target)
    with zipfile.ZipFile(z) as zf, pytest.raises(u.UpdateError):
        u.check_zip(zf)


def test_symlink_inside_archive_allowed(tmp_path):
    z = zip_with_link(tmp_path / 'l.zip', 'A.app/Contents/Frameworks/Current', 'A')
    with zipfile.ZipFile(z) as zf:
        u.check_zip(zf)
    z = zip_with_link(tmp_path / 'l2.zip', 'A.app/Contents/Frameworks/Y/Current', '../../Resources')
    with zipfile.ZipFile(z) as zf:
        u.check_zip(zf)


# ---------- 可写性与 OSError ----------

def test_plan_install_probes_real_write_not_os_access(tmp_path, monkeypatch):
    exe = tmp_path / 'apps' / 'BedsideMonitor.exe'
    exe.parent.mkdir()
    exe.write_bytes(b'x')
    monkeypatch.setattr(os, 'access', lambda *a, **k: True)   # Windows 上 os.access 总说可写
    real = u.tempfile.NamedTemporaryFile

    def deny(*a, **k):
        raise PermissionError('ACL')

    monkeypatch.setattr(u.tempfile, 'NamedTemporaryFile', deny)
    with pytest.raises(u.UpdateError) as err:
        u.plan_install(BED, 'win32', str(exe), temp_dir=str(tmp_path / 'e'))
    assert err.value.offer_download
    monkeypatch.setattr(u.tempfile, 'NamedTemporaryFile', real)
    assert not list(exe.parent.glob('.update-probe-*'))
    u.plan_install(BED, 'win32', str(exe), temp_dir=str(tmp_path / 'e'))
    assert not list(exe.parent.glob('.update-probe-*'))


def test_prepare_update_wraps_oserror_in_chinese_updateerror(tmp_path, monkeypatch):
    exe = tmp_path / 'BedsideMonitor.exe'
    plan = u.InstallTarget(exe, tmp_path / '.st', 'BedsideMonitor.exe')
    asset = u.Asset('z.zip', 'https://tj.example.cn/z.zip', '0' * 64, 3)

    def boom(*a, **k):
        raise PermissionError(13, 'denied')

    monkeypatch.setattr(u, 'download_file', boom)
    with pytest.raises(u.UpdateError) as err:
        u.prepare_update(asset, plan, 'win32')
    assert err.value.offer_download and '权限' in str(err.value) and not plan.staging.exists()

    def full(*a, **k):
        raise OSError(28, 'No space left')

    monkeypatch.setattr(u, 'download_file', full)
    with pytest.raises(u.UpdateError) as err:
        u.prepare_update(asset, plan, 'win32')
    assert '磁盘空间' in str(err.value) and not err.value.offer_download


def test_failure_dialog_offers_download_page_button(qapp, tmp_path):
    ctl = controller(qapp, tmp_path)
    ctl._on_checked((info(), True), '', True)
    ctl.dialog.show_failure('没有权限', True)
    assert not ctl.dialog.page_button.isHidden()
    ctl.dialog.show_failure('网络不通', False)
    assert ctl.dialog.page_button.isHidden()
    ctl._close_dialog()


def test_unrelated_guard_session_flag_constant():
    assert u.STARTUP_FLAG == '--after-update-wait-pid'


# ---------- 复核修复 ----------

def test_rollback_keeps_new_version_when_original_cannot_be_restored(tmp_path):
    target = tmp_path / 'B.exe'
    old = tmp_path / 'B.exe.old-update'
    target.write_bytes(b'NEW')
    old.write_bytes(b'OLD')

    def flaky(src, dst):
        if Path(src).name == 'B.exe.old-update':
            raise PermissionError('locked')       # 原程序放不回来
        os.replace(src, dst)

    assert u.rollback_swap(target, replace=flaky) is False
    assert target.read_bytes() == b'NEW'          # 至少新版在原路径可用


def test_finish_update_relaunches_new_when_rollback_cannot_restore_original(tmp_path):
    exe = tmp_path / 'B.exe'
    exe.write_bytes(b'OLD')
    new = tmp_path / 'n.exe'
    new.write_bytes(b'NEW')
    calls = []

    def popen(cmd, **kw):
        calls.append(exe.read_bytes())
        if len(calls) == 1:
            raise OSError('x')

    def replace(src, dst):
        if Path(src).name == 'B.exe.old-update' and len(calls) == 1:
            raise PermissionError('locked')
        os.replace(src, dst)

    ok, err = u.finish_update('win32', exe, new, popen=popen, replace=replace)
    assert not ok and calls == [b'NEW', b'NEW']   # 总有一个程序再起来


class RefusingWindow:
    """真实的 QMainWindow，closeEvent 一律拒绝（模拟有播放器/忙线程拦着）。"""


def make_refusing_window():
    from PySide6.QtWidgets import QMainWindow

    class W(QMainWindow):
        def closeEvent(self, event):
            event.ignore()

    return W()


def run_forced_timeout(qapp, tmp_path, monkeypatch, with_quit_guard):
    from PySide6.QtCore import QEvent, QObject, QTimer
    window = make_refusing_window()
    window.show()
    host = QuitHost(started=True)
    ctl, exe, new = staged(tmp_path, host, qapp=qapp)
    ctl._on_prepared(str(new), '', False)
    qapp.processEvents()
    finished, exits = [], []
    monkeypatch.setattr(u, 'finish_update', lambda *a, **k: finished.append(a) or (True, ''))
    monkeypatch.setattr(u, '_hard_exit', lambda code: exits.append(code))
    guard = None
    if with_quit_guard:
        class Guard(QObject):
            def eventFilter(self, watched, event):
                return event.type() == QEvent.Type.Quit      # 吞掉 Quit，像床位监护的 QuitGuard
        guard = Guard()
        qapp.installEventFilter(guard)
    QTimer.singleShot(0, ctl._quit_timed_out)
    QTimer.singleShot(8000, lambda: qapp.exit(99))           # 兜底：兜底路径失效时 exec 以 99 返回
    code = qapp.exec()
    if guard is not None:
        qapp.removeEventFilter(guard)
    window.hide()
    return code, finished, exits, ctl


def test_forced_quit_reaches_about_to_quit_even_if_window_refuses_close(qapp, tmp_path, monkeypatch):
    code, finished, exits, ctl = run_forced_timeout(qapp, tmp_path, monkeypatch, with_quit_guard=False)
    assert code == 0 and len(finished) == 1 and exits == [0]
    ctl.quit_timer.stop()


def test_forced_quit_survives_quit_event_swallowing_filter(qapp, tmp_path, monkeypatch):
    code, finished, exits, ctl = run_forced_timeout(qapp, tmp_path, monkeypatch, with_quit_guard=True)
    assert code == 0 and len(finished) == 1 and exits == [0]
    ctl.quit_timer.stop()


def test_normal_finish_does_not_hard_exit(qapp, tmp_path, monkeypatch):
    ctl, exe, new = staged(tmp_path, qapp=qapp)
    ctl.relaunch_pending = True
    exits = []
    monkeypatch.setattr(u, 'finish_update', lambda *a, **k: (True, ''))
    monkeypatch.setattr(u, '_hard_exit', lambda code: exits.append(code))
    ctl._finish()
    assert exits == []
    ctl._close_dialog()


def test_forced_timeout_logs_unfinished_state(qapp, tmp_path, monkeypatch, caplog):
    import logging
    host = QuitHost(started=True)
    host.describe = lambda: 'decoders_running=2'
    ctl, exe, new = staged(tmp_path, host, qapp=qapp)
    ctl.relaunch_pending = True
    monkeypatch.setattr(QApplication.instance(), 'exit', lambda code=0: None)
    with caplog.at_level(logging.WARNING):
        ctl._quit_timed_out()
    assert 'decoders_running=2' in caplog.text and ctl.forced_exit
    ctl.quit_timer.stop()
    ctl._close_dialog()


def test_abort_restores_closed_windows_and_reports_unrestorable(qapp, tmp_path):
    from PySide6.QtWidgets import QWidget
    main, extra = QWidget(), QWidget()
    extra.show()
    main.show()
    closed = u.close_other_windows(main)
    assert closed == [extra] and not extra.isVisible() and main.isVisible()
    assert u.restore_windows(main, closed) == 0 and extra.isVisible() and main.isVisible()

    class Dead:
        def show(self):
            raise RuntimeError('deleted')

    assert u.restore_windows(main, [Dead(), extra]) == 1
    main.hide()
    assert u.restore_windows(main, []) == 0 and main.isVisible()      # 主窗口至少恢复可用
    main.close()
    extra.close()


def test_abort_update_tells_user_when_windows_cannot_be_restored(qapp, tmp_path):
    class H(QuitHost):
        def resume_after_abort(self):
            return 2

    host = H(started=False)
    ctl, exe, new = staged(tmp_path, host, qapp=qapp)
    ctl._on_prepared(str(new), '', False)
    ctl._quit_timed_out()
    assert '更新未完成' in ctl.messages[-1][1] and '没能恢复' in ctl.messages[-1][1]


def test_wait_notice_shows_pumps_and_closes(qapp):
    notice = u.WaitNotice('床位监护')
    assert notice.dialog.isVisible()
    notice.pump(0.05)
    notice.close()
