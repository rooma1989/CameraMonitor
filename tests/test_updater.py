"""自动更新：全部用临时目录和假的网络/子进程，不碰真实网络与系统。

纯标准库 unittest（CI 用 `python -m unittest discover -s tests` 跑，环境里不装第三方测试框架）。
平台差异一律用注入的平台参数（'win32' / 'darwin'），不依赖真实操作系统。
"""
import hashlib
import inspect
import json
import os
import plistlib
import tempfile
import threading
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import requests
from PySide6.QtCore import QSettings
from PySide6.QtWidgets import QApplication

from camera_monitor import updater as u

BASE = 'https://tj.example.cn/api/bedside-monitor'
URL = 'https://tj.example.cn/downloads/updates/bedside-monitor'
BED = u.BEDSIDE_MONITOR


class UpdaterCase(unittest.TestCase):
    """公共底座：每个用例一个临时目录（self.tmp），并隔离全局 QApplication 上的控制器。

    控制器会往全局 QApplication 的 aboutToQuit 上挂 _finish：每个测试结束后把它们都解除，
    并默认把强制退出的 os._exit 换成空操作，免得后面的真实事件循环测试误触发别的测试留下的控制器。
    """

    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)   # 最先登记，最后执行：别的清理（关句柄等）都在它之前
        self.tmp = Path(folder.name)
        created = []
        real = u.UpdateController.__init__
        self.patch(u, '_hard_exit', lambda code: None)

        def tracking(ctl, *a, **k):
            real(ctl, *a, **k)
            created.append(ctl)

        self.patch(u.UpdateController, '__init__', tracking)

        def release():
            for ctl in created:
                ctl.relaunch_pending = False

        self.addCleanup(release)

    def patch(self, target, name, value):
        patcher = mock.patch.object(target, name, value)
        patcher.start()
        self.addCleanup(patcher.stop)
        return value


def asset_dict(url='https://tj.example.cn/software/B.zip', sha='a' * 64, size=10):
    return dict(file='B.zip', url=url, sha256=sha, size=size)


def manifest(**over):
    data = dict(product='bedside-monitor', version='0.1.7', notes='说明',
                download_page='https://tj.example.cn/downloads#bedside-monitor', min_version=None,
                platforms=dict(windows=asset_dict(), mac=asset_dict()))
    data.update(over)
    return data


# ---------- 版本 ----------

class VersionTests(unittest.TestCase):
    def test_version_compare_is_numeric_not_lexical(self):
        self.assertTrue(u.is_newer('0.1.10', '0.1.9'))
        self.assertTrue(u.is_newer('1.0', '0.9.9'))
        self.assertFalse(u.is_newer('0.1.6', '0.1.6'))
        self.assertFalse(u.is_newer('0.1.5', '0.1.6'))
        self.assertFalse(u.is_newer('1.0', '1.0.0'))
        self.assertTrue(u.is_newer('v0.2.0', '0.1.9'))

    def test_unparsable_version_never_updates(self):
        for bad in ['', 'abc', '1.2.x', None, 5, '1..2', '1.2-beta']:
            with self.subTest(bad=bad):
                self.assertIsNone(u.parse_version(bad))
                self.assertFalse(u.is_newer(bad, '0.1.0'))
                self.assertFalse(u.is_newer('9.9.9', bad))


# ---------- 清单 ----------

def _mutations():
    return [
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
    ]


class ManifestTests(unittest.TestCase):
    def test_manifest_url_requires_https_and_uses_host_only(self):
        self.assertEqual(u.manifest_url(BASE, 'bedside-monitor'), URL)
        self.assertEqual(u.manifest_url('https://h.cn:8443/api/camera-monitor', 'camera-monitor'),
                         'https://h.cn:8443/downloads/updates/camera-monitor')
        with self.assertRaises(u.UpdateError):
            u.manifest_url('http://h.cn/api/x', 'camera-monitor')
        with self.assertRaises(u.UpdateError):
            u.manifest_url('', 'camera-monitor')

    def test_parse_manifest_ok_and_platform_selection(self):
        info = u.parse_manifest(manifest(), URL, 'bedside-monitor', 'windows')
        self.assertTrue(info.version == '0.1.7' and info.asset.sha256 == 'a' * 64 and info.asset.size == 10)
        self.assertTrue(info.download_page.startswith('https://'))

    def test_parse_manifest_missing_platform_gives_no_asset(self):
        data = manifest(platforms=dict(mac=asset_dict()))
        self.assertIsNone(u.parse_manifest(data, URL, 'bedside-monitor', 'windows').asset)
        self.assertIsNone(u.parse_manifest(data, URL, 'bedside-monitor', None).asset)

    def test_parse_manifest_rejects_bad_data(self):
        for i, mutate in enumerate(_mutations()):
            with self.subTest(case=i):
                data = manifest()
                mutate(data)
                with self.assertRaises(u.UpdateError):
                    u.parse_manifest(data, URL, 'bedside-monitor', 'windows')

    def test_parse_manifest_rejects_non_dict(self):
        with self.assertRaises(u.UpdateError):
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


class FetchTests(unittest.TestCase):
    def test_fetch_manifest_parses_and_never_hangs_on_network_errors(self):
        session = FakeSession(FakeResponse(json.dumps(manifest()).encode()))
        self.assertEqual(u.fetch_manifest(URL, session)['version'], '0.1.7')
        self.assertEqual(session.calls[0][1]['timeout'][0], 10)
        with self.assertRaises(u.UpdateError):
            u.fetch_manifest(URL, FakeSession(exc=requests.exceptions.ConnectionError()))
        with self.assertRaises(u.UpdateError):
            u.fetch_manifest(URL, FakeSession(FakeResponse(b'not json')))
        with self.assertRaises(u.UpdateError):
            u.fetch_manifest(URL, FakeSession(FakeResponse(b'{}', status=500)))
        with self.assertRaises(u.UpdateError):  # 跳转到别的主机
            u.fetch_manifest(URL, FakeSession(FakeResponse(b'{}', url='https://evil.example.com/x')))

    def test_check_for_update_end_to_end(self):
        session = FakeSession(FakeResponse(json.dumps(manifest()).encode()))
        info, newer = u.check_for_update(BASE, BED, '0.1.6', 'win32', session)
        self.assertTrue(newer and info.asset.file == 'B.zip')
        info, newer = u.check_for_update(BASE, BED, '0.1.7', 'win32',
                                         FakeSession(FakeResponse(json.dumps(manifest()).encode())))
        self.assertFalse(newer)


# ---------- 下载与 sha256 ----------

class DownloadTests(UpdaterCase):
    def test_download_verifies_sha256_and_reports_progress(self):
        body = os.urandom(300_000)
        asset = u.Asset('B.zip', 'https://tj.example.cn/software/B.zip', hashlib.sha256(body).hexdigest(), len(body))
        seen = []
        dest = u.download_file(asset, self.tmp / 'd.zip', FakeSession(FakeResponse(body, url=asset.url)),
                               progress=lambda d, t: seen.append((d, t)))
        self.assertEqual(dest.read_bytes(), body)
        self.assertEqual(seen[-1], (len(body), len(body)))

    def test_download_sha_mismatch_deletes_file(self):
        body = b'x' * 1000
        asset = u.Asset('B.zip', 'https://tj.example.cn/software/B.zip', '0' * 64, len(body))
        dest = self.tmp / 'd.zip'
        with self.assertRaises(u.UpdateError):
            u.download_file(asset, dest, FakeSession(FakeResponse(body, url=asset.url)))
        self.assertFalse(dest.exists())

    def test_download_size_mismatch_and_overrun_rejected(self):
        body = b'x' * 1000
        sha = hashlib.sha256(body).hexdigest()
        for declared in (500, 2000):  # 比声明的多 / 比声明的少
            with self.subTest(declared=declared):
                asset = u.Asset('B.zip', 'https://tj.example.cn/s.zip', sha, declared)
                dest = self.tmp / f'd{declared}.zip'
                with self.assertRaises(u.UpdateError):
                    u.download_file(asset, dest, FakeSession(FakeResponse(body, url=asset.url)))
                self.assertFalse(dest.exists())

    def test_download_cancel_cleans_up(self):
        body = b'x' * 1_000_000
        asset = u.Asset('B.zip', 'https://tj.example.cn/s.zip', hashlib.sha256(body).hexdigest(), len(body))
        cancel = threading.Event()
        cancel.set()
        dest = self.tmp / 'd.zip'
        with self.assertRaises(u.UpdateCancelled):
            u.download_file(asset, dest, FakeSession(FakeResponse(body, url=asset.url)), cancel=cancel)
        self.assertFalse(dest.exists())

    def test_download_rejects_redirect_to_other_host(self):
        asset = u.Asset('B.zip', 'https://tj.example.cn/s.zip', '0' * 64, 3)
        session = FakeSession(FakeResponse(b'abc', url='https://tj.example.cn/s.zip',
                                           history=[FakeResponse(url='https://cdn.evil.com/s.zip')]))
        with self.assertRaises(u.UpdateError):
            u.download_file(asset, self.tmp / 'd.zip', session)


# ---------- zip ----------

def make_zip(path, entries):
    with zipfile.ZipFile(path, 'w') as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return path


def make_app(path, bundle_id='com.example.bedside', marker=b'x'):
    (path / 'Contents').mkdir(parents=True)
    with open(path / 'Contents' / 'Info.plist', 'wb') as fh:
        plistlib.dump({'CFBundleIdentifier': bundle_id}, fh)
    (path / 'Contents' / 'marker').write_bytes(marker)
    return path


class ZipTests(UpdaterCase):
    def test_zip_slip_rejected(self):
        for name in ['../evil.exe', 'a/../../evil.exe', '/abs/evil.exe', 'C:/evil.exe', '..\\evil.exe']:
            with self.subTest(name=name):
                z = make_zip(self.tmp / 'a.zip', {'BedsideMonitor.exe': b'ok', name: b'bad'})
                with self.assertRaises(u.UpdateError):
                    u.extract_windows_payload(z, self.tmp / 'st', 'BedsideMonitor.exe')
                self.assertFalse((self.tmp / 'evil.exe').exists())

    def test_windows_payload_at_root_or_one_level_down(self):
        tmp = self.tmp
        z = make_zip(tmp / 'root.zip', {'BedsideMonitor.exe': b'ROOT', '使用说明.txt': b'x'})
        self.assertEqual(u.extract_windows_payload(z, tmp / 's1', 'BedsideMonitor.exe').read_bytes(), b'ROOT')
        z = make_zip(tmp / 'sub.zip', {'BedsideMonitor/BedsideMonitor.exe': b'SUB', 'BedsideMonitor/BUILD.txt': b'x'})
        self.assertEqual(u.extract_windows_payload(z, tmp / 's2', 'BedsideMonitor.exe').read_bytes(), b'SUB')
        z = make_zip(tmp / 'deep.zip', {'a/b/BedsideMonitor.exe': b'DEEP'})
        with self.assertRaises(u.UpdateError):
            u.extract_windows_payload(z, tmp / 's3', 'BedsideMonitor.exe')
        z = make_zip(tmp / 'none.zip', {'readme.txt': b'x'})
        with self.assertRaises(u.UpdateError):
            u.extract_windows_payload(z, tmp / 's4', 'BedsideMonitor.exe')

    def test_find_payload_root_and_subdir(self):
        tmp = self.tmp
        (tmp / 'a' / 'X.app').mkdir(parents=True)
        self.assertEqual(u.find_payload(tmp / 'a', 'X.app'), tmp / 'a' / 'X.app')
        (tmp / 'b' / 'pkg' / 'X.app').mkdir(parents=True)
        (tmp / 'b' / '__MACOSX' / 'X.app').mkdir(parents=True)
        self.assertEqual(u.find_payload(tmp / 'b', 'X.app'), tmp / 'b' / 'pkg' / 'X.app')
        (tmp / 'c').mkdir()
        self.assertIsNone(u.find_payload(tmp / 'c', 'X.app'))

    def test_extract_mac_payload_uses_ditto_and_rejects_slip(self):
        tmp = self.tmp
        z = make_zip(tmp / 'm.zip', {'Bedside Monitor.app/Contents/Info.plist': b'x'})
        calls = []

        def runner(cmd, **kw):
            calls.append(cmd)
            out = Path(cmd[-1])
            (out / 'pkg' / 'Bedside Monitor.app').mkdir(parents=True)
            return SimpleNamespace(returncode=0)

        payload = u.extract_mac_payload(z, tmp / 'st', 'Bedside Monitor.app', runner)
        self.assertEqual(calls[0][:3], ['/usr/bin/ditto', '-x', '-k'])
        self.assertEqual(payload.name, 'Bedside Monitor.app')
        bad = make_zip(tmp / 'bad.zip', {'../x': b'1'})
        with self.assertRaises(u.UpdateError):
            u.extract_mac_payload(bad, tmp / 'st2', 'Bedside Monitor.app', runner)
        self.assertEqual(len(calls), 1)  # 没有对恶意包调用 ditto
        with self.assertRaises(u.UpdateError):
            u.extract_mac_payload(z, tmp / 'st3', 'Bedside Monitor.app',
                                  lambda cmd, **kw: SimpleNamespace(returncode=1))

    # ---------- 符号链接 ----------

    def zip_with_link(self, name, link_name, target):
        path = self.tmp / name
        with zipfile.ZipFile(path, 'w') as zf:
            zi = zipfile.ZipInfo(link_name)
            zi.external_attr = (0o120755 << 16)
            zf.writestr(zi, target)
            zf.writestr('ok.txt', 'x')
        return path

    def test_symlink_escaping_archive_rejected(self):
        for link, target in [
            ('A.app/Contents/Frameworks/x', '/etc/passwd'),
            ('A.app/Contents/Frameworks/x', '../../../../outside'),
            ('A.app/x', '../../outside'),
            ('x', '..'),
        ]:
            with self.subTest(link=link, target=target):
                z = self.zip_with_link('l.zip', link, target)
                with zipfile.ZipFile(z) as zf:
                    with self.assertRaises(u.UpdateError):
                        u.check_zip(zf)

    def test_symlink_inside_archive_allowed(self):
        z = self.zip_with_link('l.zip', 'A.app/Contents/Frameworks/Current', 'A')
        with zipfile.ZipFile(z) as zf:
            u.check_zip(zf)
        z = self.zip_with_link('l2.zip', 'A.app/Contents/Frameworks/Y/Current', '../../Resources')
        with zipfile.ZipFile(z) as zf:
            u.check_zip(zf)


# ---------- 安装位置 ----------

class InstallPlanTests(UpdaterCase):
    def test_plan_install_windows(self):
        # Windows CI 的临时目录在 AppData\\Local\\Temp 下，会被判为临时位置；这里只测安装规划本身
        self.patch(u, '_is_temporary', lambda *a, **k: False)
        exe = self.tmp / 'apps' / 'BedsideMonitor.exe'
        exe.parent.mkdir()
        exe.write_bytes(b'old')
        plan = u.plan_install(BED, 'win32', str(exe), temp_dir=str(self.tmp / 'elsewhere'))
        self.assertTrue(plan.path == exe and plan.staging.parent == exe.parent
                        and plan.payload_name == 'BedsideMonitor.exe')

    def test_plan_install_refuses_temporary_and_wrong_location(self):
        tmp = self.tmp
        exe = tmp / 'Temp' / 'Temp1_x.zip' / 'BedsideMonitor.exe'
        exe.parent.mkdir(parents=True)
        exe.write_bytes(b'x')
        with self.assertRaises(u.UpdateError):
            u.plan_install(BED, 'win32', str(exe), temp_dir=str(tmp / 'Temp'))
        for path in ('/private/var/AppTranslocation/X/d/Bedside Monitor.app/Contents/MacOS/BedsideMonitor',
                     '/Volumes/Bedside/Bedside Monitor.app/Contents/MacOS/BedsideMonitor'):
            with self.assertRaises(u.UpdateError):
                u.plan_install(BED, 'darwin', path)
        with self.assertRaises(u.UpdateError):  # 不在 .app 里
            u.plan_install(BED, 'darwin', str(tmp / 'BedsideMonitor'))

    def test_plan_install_refuses_unwritable_directory(self):
        ro = self.tmp / 'ro'
        ro.mkdir()
        (ro / 'BedsideMonitor.exe').write_bytes(b'x')
        ro.chmod(0o555)
        self.addCleanup(ro.chmod, 0o755)
        if os.access(ro, os.W_OK):
            self.skipTest('以 root 运行或平台不支持只读目录，无法制造只读目录')
        with self.assertRaises(u.UpdateError):
            u.plan_install(BED, 'win32', str(ro / 'BedsideMonitor.exe'), temp_dir=str(self.tmp / 'e'))

    def test_bundle_path_from_executable(self):
        self.assertEqual(
            u.bundle_path_from_executable('/Applications/Bedside Monitor.app/Contents/MacOS/BedsideMonitor'),
            Path('/Applications/Bedside Monitor.app'))
        self.assertIsNone(u.bundle_path_from_executable('/usr/bin/python3'))

    def test_plan_install_probes_real_write_not_os_access(self):
        # Windows CI 的临时目录在 AppData\\Local\\Temp 下，会被判为临时位置；这里只测安装规划本身
        self.patch(u, '_is_temporary', lambda *a, **k: False)
        exe = self.tmp / 'apps' / 'BedsideMonitor.exe'
        exe.parent.mkdir()
        exe.write_bytes(b'x')
        self.patch(os, 'access', lambda *a, **k: True)   # Windows 上 os.access 总说可写
        real = u.tempfile.NamedTemporaryFile

        def deny(*a, **k):
            raise PermissionError('ACL')

        patcher = mock.patch.object(u.tempfile, 'NamedTemporaryFile', deny)
        patcher.start()
        try:
            with self.assertRaises(u.UpdateError) as err:
                u.plan_install(BED, 'win32', str(exe), temp_dir=str(self.tmp / 'e'))
        finally:
            patcher.stop()
        self.assertTrue(err.exception.offer_download)
        self.assertIs(u.tempfile.NamedTemporaryFile, real)
        self.assertEqual(list(exe.parent.glob('.update-probe-*')), [])
        u.plan_install(BED, 'win32', str(exe), temp_dir=str(self.tmp / 'e'))
        self.assertEqual(list(exe.parent.glob('.update-probe-*')), [])


# ---------- Windows / mac 替换 ----------

class SwapTests(UpdaterCase):
    def test_windows_swap_success(self):
        tmp = self.tmp
        target = tmp / 'BedsideMonitor.exe'
        target.write_bytes(b'OLD')
        new = tmp / '.st' / 'new' / 'BedsideMonitor.exe'
        new.parent.mkdir(parents=True)
        new.write_bytes(b'NEW')
        old = u.install_windows(new, target)
        self.assertEqual(target.read_bytes(), b'NEW')
        self.assertEqual(old, tmp / 'BedsideMonitor.exe.old-update')
        self.assertEqual(old.read_bytes(), b'OLD')

    def test_windows_swap_replaces_stale_old_file(self):
        tmp = self.tmp
        target = tmp / 'B.exe'
        target.write_bytes(b'OLD')
        (tmp / 'B.exe.old-update').write_bytes(b'STALE')
        new = tmp / 'n.exe'
        new.write_bytes(b'NEW')
        u.install_windows(new, target)
        self.assertEqual((tmp / 'B.exe.old-update').read_bytes(), b'OLD')

    def test_windows_swap_rolls_back_when_second_step_fails(self):
        tmp = self.tmp
        target = tmp / 'B.exe'
        target.write_bytes(b'OLD')
        new = tmp / 'n.exe'
        new.write_bytes(b'NEW')
        calls = []

        def flaky(src, dst):
            calls.append((Path(src).name, Path(dst).name))
            if len(calls) == 2:  # 把新 exe 挪过去时失败
                raise PermissionError('denied')
            os.replace(src, dst)

        with self.assertRaises(u.UpdateError):
            u.install_windows(new, target, replace=flaky)
        self.assertEqual(target.read_bytes(), b'OLD')                      # 原 exe 已回滚
        self.assertFalse((tmp / 'B.exe.old-update').exists())
        self.assertEqual(new.read_bytes(), b'NEW')

    def test_windows_swap_first_step_failure_leaves_everything(self):
        target = self.tmp / 'B.exe'
        target.write_bytes(b'OLD')
        new = self.tmp / 'n.exe'
        new.write_bytes(b'NEW')

        def deny(src, dst):
            raise PermissionError('denied')

        with self.assertRaises(u.UpdateError):
            u.install_windows(new, target, replace=deny)
        self.assertEqual(target.read_bytes(), b'OLD')

    def test_mac_verify_runs_codesign_and_clears_quarantine(self):
        cur = make_app(self.tmp / 'Cur.app')
        new = make_app(self.tmp / 'New.app')
        calls = []

        def runner(cmd, **kw):
            calls.append(cmd)
            return SimpleNamespace(returncode=0)

        u.verify_mac_app(new, cur, runner)
        self.assertEqual(calls[0][:4], ['/usr/bin/codesign', '--verify', '--deep', '--strict'])
        self.assertEqual(calls[1][:3], ['/usr/bin/xattr', '-dr', 'com.apple.quarantine'])

    def test_mac_verify_rejects_bad_signature_and_identifier_mismatch(self):
        cur = make_app(self.tmp / 'Cur.app')
        new = make_app(self.tmp / 'New.app')
        with self.assertRaises(u.UpdateError):
            u.verify_mac_app(new, cur, lambda cmd, **kw: SimpleNamespace(returncode=1))
        other = make_app(self.tmp / 'Other.app', bundle_id='com.evil.app')
        with self.assertRaises(u.UpdateError):
            u.verify_mac_app(other, cur, lambda cmd, **kw: SimpleNamespace(returncode=0))

    def test_mac_verify_ignores_xattr_failure(self):
        cur, new = make_app(self.tmp / 'Cur.app'), make_app(self.tmp / 'New.app')

        def runner(cmd, **kw):
            if cmd[0].endswith('xattr'):
                raise OSError('no xattr')
            return SimpleNamespace(returncode=0)

        u.verify_mac_app(new, cur, runner)

    def test_mac_swap_and_rollback(self):
        tmp = self.tmp
        target = make_app(tmp / 'Bedside Monitor.app', marker=b'OLD')
        new = make_app(tmp / '.st' / 'Bedside Monitor.app', marker=b'NEW')
        old = u.install_mac(new, target)
        self.assertEqual((target / 'Contents' / 'marker').read_bytes(), b'NEW')
        self.assertEqual(old.name, 'Bedside Monitor.app.old-update')
        self.assertEqual((old / 'Contents' / 'marker').read_bytes(), b'OLD')

        target2 = make_app(tmp / 'B2.app', marker=b'OLD')
        new2 = make_app(tmp / 'N2.app', marker=b'NEW')
        n = []

        def flaky(src, dst):
            n.append(1)
            if len(n) == 2:
                raise OSError('x')
            os.replace(src, dst)

        with self.assertRaises(u.UpdateError):
            u.install_mac(new2, target2, replace=flaky)
        self.assertEqual((target2 / 'Contents' / 'marker').read_bytes(), b'OLD')

    def test_prepare_update_mac_cleans_staging_on_failure(self):
        tmp = self.tmp
        cur = make_app(tmp / 'apps' / 'Bedside Monitor.app')
        plan = u.InstallTarget(cur, cur.parent / '.bedside-monitor-update', 'Bedside Monitor.app')
        z = tmp / 'z.zip'
        make_zip(z, {'Bedside Monitor.app/x': b'1'})
        body = z.read_bytes()
        asset = u.Asset('z.zip', 'https://tj.example.cn/z.zip', hashlib.sha256(body).hexdigest(), len(body))

        def runner(cmd, **kw):
            if cmd[0].endswith('ditto'):
                make_app(Path(cmd[-1]) / 'Bedside Monitor.app')
                return SimpleNamespace(returncode=0)
            return SimpleNamespace(returncode=1)  # codesign 失败

        with self.assertRaises(u.UpdateError):
            u.prepare_update(asset, plan, 'darwin', FakeSession(FakeResponse(body, url=asset.url)), runner=runner)
        self.assertFalse(plan.staging.exists())

    def test_prepare_update_windows_end_to_end(self):
        tmp = self.tmp
        exe = tmp / 'BedsideMonitor.exe'
        exe.write_bytes(b'OLD')
        plan = u.InstallTarget(exe, tmp / '.bedside-monitor-update', 'BedsideMonitor.exe')
        z = tmp / 'z.zip'
        make_zip(z, {'BedsideMonitor.exe': b'NEW', 'BUILD.txt': b'x'})
        body = z.read_bytes()
        asset = u.Asset('z.zip', 'https://tj.example.cn/z.zip', hashlib.sha256(body).hexdigest(), len(body))
        payload = u.prepare_update(asset, plan, 'win32', FakeSession(FakeResponse(body, url=asset.url)))
        self.assertTrue(payload.read_bytes() == b'NEW' and payload.parent.parent == plan.staging)
        u.swap_in(payload, exe)
        self.assertEqual(exe.read_bytes(), b'NEW')

    def test_swap_retries_on_sharing_violation(self):
        tmp = self.tmp
        target = tmp / 'B.exe'
        target.write_bytes(b'OLD')
        new = tmp / 'n.exe'
        new.write_bytes(b'NEW')
        n = {'fail': 3}
        sleeps = []

        def flaky(src, dst):
            if n['fail'] > 0:
                n['fail'] -= 1
                raise PermissionError('sharing violation')   # 杀毒软件占着
            os.replace(src, dst)

        u.swap_in(new, target, replace=flaky, retries=10, sleep=sleeps.append)
        self.assertTrue(target.read_bytes() == b'NEW' and len(sleeps) == 3)
        # 一直占着：重试用尽后失败，并给出「打开下载页」
        n['fail'] = 99
        target2 = tmp / 'C.exe'
        target2.write_bytes(b'OLD')
        with self.assertRaises(u.UpdateError) as err:
            u.swap_in(new, target2, replace=flaky, retries=3, sleep=lambda s: None)
        self.assertTrue(err.exception.offer_download)
        self.assertEqual(target2.read_bytes(), b'OLD')

    def test_prepare_update_wraps_oserror_in_chinese_updateerror(self):
        exe = self.tmp / 'BedsideMonitor.exe'
        plan = u.InstallTarget(exe, self.tmp / '.st', 'BedsideMonitor.exe')
        asset = u.Asset('z.zip', 'https://tj.example.cn/z.zip', '0' * 64, 3)

        def boom(*a, **k):
            raise PermissionError(13, 'denied')

        self.patch(u, 'download_file', boom)
        with self.assertRaises(u.UpdateError) as err:
            u.prepare_update(asset, plan, 'win32')
        self.assertTrue(err.exception.offer_download and '权限' in str(err.exception)
                        and not plan.staging.exists())

        def full(*a, **k):
            raise OSError(28, 'No space left')

        self.patch(u, 'download_file', full)
        with self.assertRaises(u.UpdateError) as err:
            u.prepare_update(asset, plan, 'win32')
        self.assertTrue('磁盘空间' in str(err.exception) and not err.exception.offer_download)

    def test_rollback_keeps_new_version_when_original_cannot_be_restored(self):
        target = self.tmp / 'B.exe'
        old = self.tmp / 'B.exe.old-update'
        target.write_bytes(b'NEW')
        old.write_bytes(b'OLD')

        def flaky(src, dst):
            if Path(src).name == 'B.exe.old-update':
                raise PermissionError('locked')       # 原程序放不回来
            os.replace(src, dst)

        self.assertIs(u.rollback_swap(target, replace=flaky), False)
        self.assertEqual(target.read_bytes(), b'NEW')          # 至少新版在原路径可用


# ---------- finish_update ----------

class FinishUpdateTests(UpdaterCase):
    def _pair(self, name='B.exe'):
        exe = self.tmp / name
        exe.write_bytes(b'OLD')
        new = self.tmp / 'n.exe'
        new.write_bytes(b'NEW')
        return exe, new

    def test_finish_update_success_swaps_then_launches_new(self):
        exe, new = self._pair()
        launched = []
        ok, err = u.finish_update('win32', exe, new,
                                  popen=lambda cmd, **kw: launched.append((cmd, exe.read_bytes())))
        self.assertTrue(ok and not err and launched[0][1] == b'NEW')          # 先换文件，再拉起
        self.assertTrue(launched[0][0][0] == str(exe) and '--after-update-wait-pid' in launched[0][0])

    def test_finish_update_swap_failure_relaunches_original(self):
        exe, new = self._pair()
        launched = []

        def deny(src, dst):
            raise PermissionError('locked')

        ok, err = u.finish_update('win32', exe, new, popen=lambda cmd, **kw: launched.append(exe.read_bytes()),
                                  replace=deny)
        self.assertTrue(not ok and err and launched == [b'OLD'] and exe.read_bytes() == b'OLD')

    def test_finish_update_launch_failure_rolls_back_and_relaunches_original(self):
        exe, new = self._pair()
        calls = []

        def popen(cmd, **kw):
            calls.append(exe.read_bytes())
            if len(calls) == 1:
                raise OSError('bad image')       # 新 exe 起不来
            return None

        ok, err = u.finish_update('win32', exe, new, popen=popen)
        self.assertTrue(not ok and calls == [b'NEW', b'OLD'] and exe.read_bytes() == b'OLD')
        self.assertFalse((self.tmp / 'B.exe.old-update').exists())
        self.assertFalse((self.tmp / 'B.exe.failed-update').exists())

    def test_finish_update_mac_uses_open_for_both(self):
        target = make_app(self.tmp / 'Bedside Monitor.app', marker=b'OLD')
        new = make_app(self.tmp / 'N.app', marker=b'NEW')
        cmds = []
        ok, _ = u.finish_update('darwin', target, new, popen=lambda cmd, **kw: cmds.append(cmd))
        self.assertTrue(ok)
        self.assertEqual(cmds[0][:3], ['/usr/bin/open', '-n', str(target)])

    def test_finish_update_relaunches_new_when_rollback_cannot_restore_original(self):
        exe, new = self._pair()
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
        self.assertFalse(ok)
        self.assertEqual(calls, [b'NEW', b'NEW'])   # 总有一个程序再起来


# ---------- 重启命令 ----------

class RelaunchTests(unittest.TestCase):
    def test_relaunch_command_windows_detached_with_wait_pid(self):
        cmd, kw = u.relaunch_command('win32', r'C:\App\BedsideMonitor.exe', 4321)
        self.assertEqual(cmd, [r'C:\App\BedsideMonitor.exe', '--after-update-wait-pid', '4321'])
        self.assertEqual(kw['creationflags'], 0x8 | 0x200)
        self.assertIs(kw['close_fds'], True)
        self.assertEqual(kw['env'][u.PYI_RESET_ENV], '1')

    def test_relaunch_command_mac_uses_open_n(self):
        cmd, kw = u.relaunch_command('darwin', '/Applications/Bedside Monitor.app', 77)
        self.assertEqual(cmd, ['/usr/bin/open', '-n', '/Applications/Bedside Monitor.app', '--args',
                               '--after-update-wait-pid', '77'])
        self.assertNotIn('creationflags', kw)

    def test_relaunch_calls_popen_with_current_pid(self):
        seen = []
        u.relaunch('darwin', '/A/B.app', popen=lambda cmd, **kw: seen.append(cmd))
        self.assertEqual(seen[0][-1], str(os.getpid()))

    def test_relaunch_waits_for_bootloader_parent_on_frozen_windows(self):
        self.assertEqual(u.wait_pids_for_relaunch('win32', pid=10, ppid=20, frozen=True), [10, 20])
        self.assertEqual(u.wait_pids_for_relaunch('win32', pid=10, ppid=20, frozen=False), [10])
        self.assertEqual(u.wait_pids_for_relaunch('darwin', pid=10, ppid=20, frozen=True), [10])
        cmd, _ = u.relaunch_command('win32', r'C:\B.exe', [10, 20])
        self.assertEqual(cmd, [r'C:\B.exe', '--after-update-wait-pid', '10', '--after-update-wait-pid', '20'])

    def test_unrelated_guard_session_flag_constant(self):
        self.assertEqual(u.STARTUP_FLAG, '--after-update-wait-pid')


# ---------- 启动参数：等 pid、清理残留 ----------

class StartupTests(UpdaterCase):
    def test_extract_wait_pid_keeps_other_args(self):
        self.assertEqual(u.extract_wait_pid(['--server', 'x', '--after-update-wait-pid', '12', '--fullscreen']),
                         ([12], ['--server', 'x', '--fullscreen']))
        self.assertEqual(u.extract_wait_pid(['--after-update-wait-pid=9', '--autostart']), ([9], ['--autostart']))
        self.assertEqual(u.extract_wait_pid(['--autostart']), ([], ['--autostart']))
        self.assertEqual(u.extract_wait_pid(['--after-update-wait-pid']), ([], []))
        # 可重复：自己的 pid + Windows bootloader 父进程的 pid
        self.assertEqual(u.extract_wait_pid(['--after-update-wait-pid', '1', '--after-update-wait-pid', '2']),
                         ([1, 2], []))

    def test_wait_for_pid_exit_polls_until_gone_and_times_out(self):
        states = iter([True, True, False])
        sleeps = []
        self.assertIs(u.wait_for_pid_exit(5, is_alive=lambda p: next(states), sleep=sleeps.append), True)
        self.assertEqual(len(sleeps), 2)
        now = [0.0]

        def clock():
            return now[0]

        def sleep(s):
            now[0] += s

        self.assertIs(u.wait_for_pid_exit(5, timeout=30, is_alive=lambda p: True, sleep=sleep, clock=clock), False)
        self.assertTrue(29 <= now[0] <= 31)
        self.assertIs(u.wait_for_pid_exit(None), True)

    def test_cleanup_old_always_but_staging_only_when_asked(self):
        tmp = self.tmp
        exe = tmp / 'B.exe'
        exe.write_bytes(b'n')
        (tmp / 'B.exe.old-update').write_bytes(b'o')
        (tmp / '.bedside-monitor-update').mkdir()
        u.cleanup_leftovers('win32', str(exe), BED)             # 没有锁保护：不能动暂存目录
        self.assertFalse((tmp / 'B.exe.old-update').exists())
        self.assertTrue((tmp / '.bedside-monitor-update').exists())
        u.cleanup_leftovers('win32', str(exe), BED, staging=True)
        self.assertFalse((tmp / '.bedside-monitor-update').exists())
        self.assertTrue(exe.exists())
        u.cleanup_staging('win32', str(exe), BED)               # 没有也不报错

        app = make_app(tmp / 'Bedside Monitor.app')
        old = make_app(tmp / 'Bedside Monitor.app.old-update')
        u.cleanup_leftovers('darwin', str(app / 'Contents' / 'MacOS' / 'BedsideMonitor'), BED)
        self.assertFalse(old.exists())
        self.assertTrue(app.exists())

    def test_cleanup_failure_is_ignored(self):
        exe = self.tmp / 'B.exe'
        (self.tmp / 'B.exe.old-update').write_bytes(b'o')
        self.patch(u, '_clear', lambda p: (_ for _ in ()).throw(PermissionError('locked')))
        self.assertIs(u.cleanup_old('win32', str(exe)), False)  # 不抛，报告没清干净

    def test_keep_cleaning_retries_until_gone(self):
        results = iter([False, False, True])
        sleeps = []
        u.keep_cleaning_old('win32', 'x', tries=12, interval=5, sleep=sleeps.append,
                            cleanup=lambda p, e: next(results), background=False)
        self.assertEqual(sleeps, [5, 5])
        sleeps.clear()
        u.keep_cleaning_old('win32', 'x', tries=4, interval=5, sleep=sleeps.append,
                            cleanup=lambda p, e: False, background=False)
        self.assertEqual(len(sleeps), 4)  # 最多试 tries 次，约一分钟

    def test_startup_housekeeping_waits_then_cleans_and_strips_flag(self):
        order = []
        rest, pids = u.startup_housekeeping(
            ['--fullscreen', '--after-update-wait-pid', '99', '--after-update-wait-pid', '98'], BED,
            platform='win32', executable='C:/B.exe', frozen=True,
            wait=lambda p: order.append(('wait', tuple(p))) or True,
            cleanup=lambda *a, **k: order.append(('cleanup', k.get('staging'))),
            keep_cleaning=lambda *a: order.append(('keep',)))
        self.assertEqual(rest, ['--fullscreen'])
        self.assertEqual(pids, [99, 98])
        self.assertEqual(order, [('wait', (99, 98)), ('cleanup', True), ('keep',)])

    def test_startup_housekeeping_without_flag_cleans_old_only_not_staging(self):
        order = []
        rest, pids = u.startup_housekeeping(
            ['--autostart'], BED, frozen=True, wait=lambda p: order.append('wait'),
            cleanup=lambda *a, **k: order.append(('cleanup', k.get('staging'))),
            keep_cleaning=lambda *a: order.append('keep'))
        self.assertTrue(rest == ['--autostart'] and pids == [] and order == [('cleanup', False)])

    def test_startup_housekeeping_not_frozen_does_nothing(self):
        order = []
        rest, pids = u.startup_housekeeping(['--autostart'], BED, frozen=False,
                                            wait=lambda p: order.append('w'),
                                            cleanup=lambda *a, **k: order.append('c'))
        self.assertTrue(rest == ['--autostart'] and order == [])

    def test_startup_housekeeping_continues_after_wait_timeout(self):
        rest, pids = u.startup_housekeeping(['--after-update-wait-pid', '1'], BED, frozen=False,
                                            wait=lambda p: False)
        self.assertTrue(rest == [] and pids == [1])

    def test_wait_for_multiple_pids_shares_one_deadline(self):
        now = [0.0]
        ok = u.wait_for_pid_exit([5, 6], timeout=30, is_alive=lambda p: True,
                                 sleep=lambda s: now.__setitem__(0, now[0] + s), clock=lambda: now[0])
        self.assertTrue(ok is False and now[0] <= 31)

    def test_pid_alive_treats_access_denied_as_alive(self):
        import psutil
        self.patch(psutil, 'pid_exists', lambda pid: True)

        class P:
            def __init__(self, pid):
                raise psutil.AccessDenied(pid)

        self.patch(psutil, 'Process', P)
        self.assertIs(u._pid_alive(4321), True)

        class Gone:
            def __init__(self, pid):
                raise psutil.NoSuchProcess(pid)

        self.patch(psutil, 'Process', Gone)
        self.assertIs(u._pid_alive(4321), False)

    def test_pid_alive_unexpected_error_means_alive(self):
        import psutil
        self.patch(psutil, 'pid_exists', lambda pid: (_ for _ in ()).throw(OSError('boom')))
        self.assertIs(u._pid_alive(1), True)

    def test_acquire_lock_after_update_retries_while_old_pid_alive(self):
        now = [0.0]
        tries = []

        def try_lock():
            tries.append(1)
            return 'LOCK' if len(tries) == 50 else None   # 老进程第 50 秒才放锁（超过单次 30 秒等待）

        lock = u.acquire_lock_after_update(try_lock, [7], total=180, is_alive=lambda p: True,
                                           sleep=lambda s: now.__setitem__(0, now[0] + s), clock=lambda: now[0])
        self.assertTrue(lock == 'LOCK' and now[0] >= 49)

    def test_acquire_lock_gives_up_after_total_or_when_old_pids_gone(self):
        now = [0.0]
        self.assertIsNone(u.acquire_lock_after_update(
            lambda: None, [7], total=180, is_alive=lambda p: True,
            sleep=lambda s: now.__setitem__(0, now[0] + s), clock=lambda: now[0]))
        self.assertTrue(179 <= now[0] <= 182)
        now[0] = 0.0
        self.assertIsNone(u.acquire_lock_after_update(
            lambda: None, [7], total=180, is_alive=lambda p: False,
            sleep=lambda s: now.__setitem__(0, now[0] + s), clock=lambda: now[0]))
        self.assertLess(now[0], 10)   # 真有别的实例：不白等 3 分钟

    def test_bedside_main_accepts_update_flag_and_retries_lock(self):
        """带 --after-update-wait-pid 时 argparse 不报错；锁一直被占才放弃，且不弹「已运行」前先重试。"""
        import bedside_monitor.app as bedside
        self.patch(bedside, 'QApplication', SimpleNamespace(instance=lambda: object()))
        self.patch(bedside, 'QCoreApplication', SimpleNamespace(
            setOrganizationName=lambda n: None, setApplicationName=lambda n: None))
        self.patch(bedside, 'instance_lock', lambda: None)
        retried = []
        from camera_monitor import updater
        self.patch(updater, 'acquire_lock_after_update', lambda f, pids, **k: retried.append(pids))
        shown = []
        self.patch(updater, 'WaitNotice', lambda title: shown.append('open') or SimpleNamespace(
            pump=lambda s: None, close=lambda: shown.append('close')))
        self.patch(bedside.QMessageBox, 'information', lambda *a, **k: None)
        self.assertEqual(bedside.main(['--after-update-wait-pid', '999999', '--after-update-wait-pid', '5',
                                       '--autostart']), 0)
        self.assertEqual(retried, [[999999, 5]])
        self.assertEqual(shown, ['open', 'close'])   # 等待期间有提示窗，结束后关闭

    def test_bedside_finish_close_has_no_lazy_history_import(self):
        import bedside_monitor.app as bedside
        src = inspect.getsource(bedside.BedsideWindow.finish_close)
        self.assertTrue('import' not in src and hasattr(bedside, 'stop_retired'))


# ---------- 稍后 / 跳过此版本 ----------

class PolicyTests(UpdaterCase):
    def test_policy_later_is_per_run_and_skip_is_persistent(self):
        ini = str(self.tmp / 's.ini')
        policy = u.UpdatePolicy(QSettings(ini, QSettings.Format.IniFormat))
        self.assertTrue(policy.should_prompt('0.2.0', manual=False))
        policy.postpone('0.2.0')
        self.assertFalse(policy.should_prompt('0.2.0', manual=False))
        self.assertTrue(policy.should_prompt('0.2.0', manual=True))      # 手动检查总要反馈
        self.assertTrue(policy.should_prompt('0.2.1', manual=False))     # 更新的版本照常提示
        policy.skip('0.2.1')
        again = u.UpdatePolicy(QSettings(ini, QSettings.Format.IniFormat))  # 模拟重启
        self.assertFalse(again.should_prompt('0.2.1', manual=False))
        self.assertTrue(again.should_prompt('0.2.0', manual=False))      # 「稍后」不跨运行
        self.assertTrue(again.should_prompt('0.2.1', manual=True))
        self.assertTrue(again.should_prompt('0.3.0', manual=False))

    def test_skip_key_is_independent_per_settings_store(self):
        a = u.UpdatePolicy(QSettings(str(self.tmp / 'a.ini'), QSettings.Format.IniFormat))
        b = u.UpdatePolicy(QSettings(str(self.tmp / 'b.ini'), QSettings.Format.IniFormat))
        a.skip('1.0.0')
        self.assertEqual(b.skipped(), '')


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


class QuitHost(Host):
    def __init__(self, started):
        super().__init__()
        self.started, self.resumed = started, 0

    def quit_started(self):
        return self.started

    def resume_after_abort(self):
        self.resumed += 1


def info(version='0.1.7', asset=True):
    return u.UpdateInfo(version, '说明', 'https://tj.example.cn/downloads', '',
                        u.Asset('B.zip', 'https://tj.example.cn/B.zip', 'a' * 64, 10) if asset else None)


class ControllerCase(UpdaterCase):
    def controller(self, host=None, frozen=True, executable=None, platform='win32'):
        ctl = u.UpdateController(BED, '0.1.6', QSettings(str(self.tmp / 'c.ini'), QSettings.Format.IniFormat),
                                 host or Host(), platform=platform, frozen=frozen,
                                 executable=executable or str(self.tmp / 'BedsideMonitor.exe'))
        ctl.messages = []
        ctl.message = lambda kind, title, text: ctl.messages.append((kind, text))
        return ctl

    def staged(self, host=None, **kw):
        exe = self.tmp / 'BedsideMonitor.exe'
        exe.write_bytes(b'OLD')
        new = self.tmp / '.st' / 'BedsideMonitor.exe'
        new.parent.mkdir()
        new.write_bytes(b'NEW')
        ctl = self.controller(host=host, executable=str(exe), **kw)
        ctl.plan = u.InstallTarget(exe, new.parent, 'BedsideMonitor.exe')
        ctl._on_checked((info(), True), '', True)
        return ctl, exe, new


class ControllerTests(ControllerCase):
    def test_source_run_says_unsupported_and_never_starts_timers(self):
        ctl = self.controller(frozen=False)
        ctl.check(manual=True)
        self.assertIn('源码运行不支持自动更新', ctl.messages[0][1])
        ctl.start()
        self.assertFalse(ctl.timer.isActive())
        ctl.check(manual=False)
        self.assertEqual(len(ctl.messages), 1)

    def test_manual_check_always_gives_feedback(self):
        ctl = self.controller()
        ctl._on_checked((info('0.1.6'), False), '', True)
        self.assertIn('已是最新', ctl.messages[-1][1])
        ctl._on_checked(None, '连不上更新服务器', True)
        self.assertTrue(ctl.messages[-1][0] == 'warn' and '连不上' in ctl.messages[-1][1])
        ctl._on_checked((info(asset=False), True), '', True)
        self.assertIn('没有适合', ctl.messages[-1][1])

    def test_auto_check_is_silent_when_up_to_date_or_failed(self):
        ctl = self.controller()
        ctl._on_checked((info('0.1.6'), False), '', False)
        ctl._on_checked(None, '失败', False)
        self.assertTrue(ctl.messages == [] and ctl.dialog is None)

    def test_new_version_opens_nonmodal_dialog_and_later_suppresses_auto(self):
        ctl = self.controller()
        ctl._on_checked((info(), True), '', False)
        self.assertTrue(ctl.dialog is not None and not ctl.dialog.isModal())
        ctl.dialog.later_clicked.emit()
        self.assertIsNone(ctl.dialog)
        ctl._on_checked((info(), True), '', False)
        self.assertIsNone(ctl.dialog)                       # 同一版本本次运行不再弹
        ctl._on_checked((info(), True), '', True)
        self.assertIsNotNone(ctl.dialog)                    # 手动检查仍然弹
        ctl.dialog.skip_clicked.emit()
        self.assertTrue(ctl.policy.skipped() == '0.1.7' and ctl.dialog is None)
        ctl._on_checked((info(), True), '', False)
        self.assertIsNone(ctl.dialog)

    def test_bedside_dialog_mentions_claim_interruption(self):
        ctl = self.controller()
        ctl._on_checked((info(), True), '', False)
        from PySide6.QtWidgets import QLabel
        texts = ' '.join(label.text() for label in ctl.dialog.findChildren(QLabel))
        self.assertTrue('认回床位' in texts and 'v0.1.7' in texts and 'v0.1.6' in texts)
        ctl._close_dialog()

    def test_update_refused_while_fullscreen_locked(self):
        host = Host(blocked='现在是全屏状态')
        ctl = self.controller(host=host)
        ctl._on_checked((info(), True), '', True)
        ctl.start_update()
        self.assertTrue(ctl.messages[-1][1] == '现在是全屏状态' and not ctl.preparing and host.quits == 0)
        ctl._close_dialog()

    def test_update_from_temporary_location_opens_download_page(self):
        ctl = self.controller(platform='darwin',
                              executable='/Volumes/X/Bedside Monitor.app/Contents/MacOS/BedsideMonitor')
        opened = []
        self.patch(ctl, 'open_download_page', lambda: opened.append(1))
        ctl._on_checked((info(), True), '', True)
        ctl.start_update()
        self.assertTrue(opened and not ctl.preparing)
        ctl._close_dialog()

    def test_prepared_does_not_touch_program_files_before_exit(self):
        """退出前不换文件：PyInstaller 延迟导入会按原路径读 exe / .app 里的模块。"""
        host = Host()
        ctl, exe, new = self.staged(host)
        ctl._on_prepared(str(new), '', False)
        self.assertTrue(exe.read_bytes() == b'OLD' and new.exists() and host.quits == 1 and ctl.dialog is None)
        self.assertFalse((self.tmp / 'BedsideMonitor.exe.old-update').exists())
        done = []
        self.patch(u, 'finish_update', lambda *a, **k: done.append(a) or (True, ''))
        ctl._finish()                              # aboutToQuit：这时才换文件并拉起
        self.assertTrue(len(done) == 1 and done[0][1] == exe and done[0][2] == new)
        ctl._finish()
        self.assertEqual(len(done), 1)
        ctl.quit_timer.stop()

    def test_failed_finish_is_recorded_and_reported_next_start(self):
        ctl, exe, new = self.staged()
        ctl.relaunch_pending = True
        self.patch(u, 'finish_update', lambda *a, **k: (False, '无法替换当前程序，可能被安全软件占用。'))
        ctl._finish()
        asked = []
        ctl.ask_open_page = lambda title, text: asked.append(text) or True
        opened = []
        ctl.open_download_page = lambda url=None: opened.append(url)
        ctl.report_last_failure()
        self.assertTrue('安全软件' in asked[0] and opened == ['https://tj.example.cn/downloads'])
        ctl.report_last_failure()               # 只报告一次
        self.assertEqual(len(asked), 1)
        ctl._close_dialog()

    def test_swap_not_attempted_if_blocked_again_before_exit(self):
        host = Host()
        ctl, exe, new = self.staged(host)
        host.blocked = '现在是全屏状态'
        ctl._on_prepared(str(new), '', False)
        self.assertTrue(host.quits == 0 and exe.read_bytes() == b'OLD' and not new.parent.exists())
        ctl._close_dialog()

    # ---------- 取消 ----------

    def test_cancel_during_unpack_discards_result_and_staging(self):
        host = Host()
        ctl, exe, new = self.staged(host)
        ctl.preparing = True
        ctl.cancel_event = threading.Event()
        ctl.dialog.show_downloading()
        ctl.dialog.cancel_clicked.emit()                 # 解压/校验期间点取消：界面立即收起
        self.assertTrue(ctl.dialog is None and ctl.cancel_event.is_set() and ctl.policy.postponed)
        ctl._on_prepared(str(new), '', False)            # 后台线程随后「成功」返回：照样放弃
        self.assertTrue(host.quits == 0 and not new.parent.exists() and exe.read_bytes() == b'OLD')
        self.assertTrue(not ctl.preparing and not ctl.relaunch_pending)

    def test_prepare_checks_cancel_between_stages(self):
        tmp = self.tmp
        cur = make_app(tmp / 'apps' / 'Bedside Monitor.app')
        plan = u.InstallTarget(cur, cur.parent / '.st', 'Bedside Monitor.app')
        z = tmp / 'z.zip'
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

        with self.assertRaises(u.UpdateCancelled):
            u.prepare_update(asset, plan, 'darwin', FakeSession(FakeResponse(body, url=asset.url)),
                             cancel=cancel, runner=runner)
        self.assertFalse(plan.staging.exists())

    # ---------- 对话框与版本一致 ----------

    def test_later_check_does_not_replace_info_while_dialog_open(self):
        ctl = self.controller()
        ctl._on_checked((info('0.1.7'), True), '', False)
        ctl._on_checked((info('0.1.8'), True), '', True)
        self.assertTrue(ctl.info.version == '0.1.7' and ctl.info.asset.url.endswith('B.zip'))
        from PySide6.QtWidgets import QLabel
        self.assertTrue(any('v0.1.7' in label.text() for label in ctl.dialog.findChildren(QLabel)))
        ctl._close_dialog()

    def test_failure_dialog_offers_download_page_button(self):
        ctl = self.controller()
        ctl._on_checked((info(), True), '', True)
        ctl.dialog.show_failure('没有权限', True)
        self.assertFalse(ctl.dialog.page_button.isHidden())
        ctl.dialog.show_failure('网络不通', False)
        self.assertTrue(ctl.dialog.page_button.isHidden())
        ctl._close_dialog()

    # ---------- 退出超时 ----------

    def test_quit_timeout_before_cleanup_aborts_update_and_keeps_files(self):
        host = QuitHost(started=False)
        ctl, exe, new = self.staged(host)
        ctl._on_prepared(str(new), '', False)
        ctl._quit_timed_out()
        self.assertTrue(host.resumed == 1 and not ctl.relaunch_pending and exe.read_bytes() == b'OLD')
        self.assertTrue('更新未完成' in ctl.messages[-1][1] and not new.parent.exists())
        ctl._finish()                                   # 已放弃：之后即使退出也不再换文件
        self.assertEqual(exe.read_bytes(), b'OLD')

    def test_quit_timeout_after_cleanup_started_does_not_abort(self):
        host = QuitHost(started=True)
        ctl, exe, new = self.staged(host)
        ctl._on_prepared(str(new), '', False)
        self.patch(QApplication.instance(), 'exit', lambda code=0: None)   # 真正的退出见强制退出的真实事件循环测试
        ctl._quit_timed_out()
        self.assertTrue(ctl.relaunch_pending and ctl.forced_exit and host.resumed == 0)  # 不放弃，继续退出并拉起
        ctl.quit_timer.stop()

    def test_abort_update_tells_user_when_windows_cannot_be_restored(self):
        class H(QuitHost):
            def resume_after_abort(self):
                return 2

        host = H(started=False)
        ctl, exe, new = self.staged(host)
        ctl._on_prepared(str(new), '', False)
        ctl._quit_timed_out()
        self.assertTrue('更新未完成' in ctl.messages[-1][1] and '没能恢复' in ctl.messages[-1][1])

    def test_normal_finish_does_not_hard_exit(self):
        ctl, exe, new = self.staged()
        ctl.relaunch_pending = True
        exits = []
        self.patch(u, 'finish_update', lambda *a, **k: (True, ''))
        self.patch(u, '_hard_exit', lambda code: exits.append(code))
        ctl._finish()
        self.assertEqual(exits, [])
        ctl._close_dialog()

    def test_forced_timeout_logs_unfinished_state(self):
        import logging
        host = QuitHost(started=True)
        host.describe = lambda: 'decoders_running=2'
        ctl, exe, new = self.staged(host)
        ctl.relaunch_pending = True
        self.patch(QApplication.instance(), 'exit', lambda code=0: None)
        with self.assertLogs(level=logging.WARNING) as logs:
            ctl._quit_timed_out()
        self.assertIn('decoders_running=2', '\n'.join(logs.output))
        self.assertTrue(ctl.forced_exit)
        ctl.quit_timer.stop()
        ctl._close_dialog()


# ---------- 强制退出（真实事件循环）----------

def make_refusing_window():
    """真实的 QMainWindow，closeEvent 一律拒绝（模拟有播放器/忙线程拦着）。"""
    from PySide6.QtWidgets import QMainWindow

    class W(QMainWindow):
        def closeEvent(self, event):
            event.ignore()

    return W()


class ForcedQuitTests(ControllerCase):
    def run_forced_timeout(self, with_quit_guard):
        from PySide6.QtCore import QEvent, QObject, QTimer
        qapp = self.app
        window = make_refusing_window()
        window.show()
        self.addCleanup(window.hide)
        host = QuitHost(started=True)
        ctl, exe, new = self.staged(host)
        ctl._on_prepared(str(new), '', False)
        qapp.processEvents()
        finished, exits = [], []
        self.patch(u, 'finish_update', lambda *a, **k: finished.append(a) or (True, ''))
        self.patch(u, '_hard_exit', lambda code: exits.append(code))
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

    def test_forced_quit_reaches_about_to_quit_even_if_window_refuses_close(self):
        code, finished, exits, ctl = self.run_forced_timeout(with_quit_guard=False)
        self.assertTrue(code == 0 and len(finished) == 1 and exits == [0])
        ctl.quit_timer.stop()

    def test_forced_quit_survives_quit_event_swallowing_filter(self):
        code, finished, exits, ctl = self.run_forced_timeout(with_quit_guard=True)
        self.assertTrue(code == 0 and len(finished) == 1 and exits == [0])
        ctl.quit_timer.stop()


# ---------- 宿主适配与窗口 ----------

class HostAndWindowTests(UpdaterCase):
    def test_hosts_close_every_toplevel_and_report_quit_state(self):
        import bedside_monitor.app as bedside
        import camera_monitor.app as camera
        for module in (bedside, camera):
            src = inspect.getsource(module._UpdateHost.quit_for_update)
            self.assertIn('close_other_windows', src)
        w = SimpleNamespace(quitting=True, closing=True)
        self.assertTrue(bedside._UpdateHost(w).quit_started() and camera._UpdateHost(w).quit_started())
        w = SimpleNamespace(quitting=False, closing=False)
        self.assertTrue(not bedside._UpdateHost(w).quit_started() and not camera._UpdateHost(w).quit_started())

    def test_abort_restores_closed_windows_and_reports_unrestorable(self):
        from PySide6.QtWidgets import QWidget
        main, extra = QWidget(), QWidget()
        self.addCleanup(extra.close)
        self.addCleanup(main.close)
        extra.show()
        main.show()
        closed = u.close_other_windows(main)
        self.assertTrue(closed == [extra] and not extra.isVisible() and main.isVisible())
        self.assertTrue(u.restore_windows(main, closed) == 0 and extra.isVisible() and main.isVisible())

        class Dead:
            def show(self):
                raise RuntimeError('deleted')

        self.assertEqual(u.restore_windows(main, [Dead(), extra]), 1)
        main.hide()
        self.assertTrue(u.restore_windows(main, []) == 0 and main.isVisible())      # 主窗口至少恢复可用

    def test_wait_notice_shows_pumps_and_closes(self):
        notice = u.WaitNotice('床位监护')
        self.addCleanup(notice.close)
        self.assertTrue(notice.dialog.isVisible())
        notice.pump(0.05)
        notice.close()


if __name__ == '__main__':
    unittest.main()
