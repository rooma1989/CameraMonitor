"""检查更新、一键下载替换并重启（Camera Monitor 与床位监护共用，按产品参数化）。

分两层：
- 纯函数与小类（版本比较、清单校验、下载校验、解压、Windows/macOS 替换步骤、启动参数处理），
  平台、路径、子进程都可以注入，测试不碰真实网络和系统；
- UpdateController / UpdateDialog 是薄薄的一层 Qt 界面，只负责把上面的步骤串起来并提示用户。

只提示、不强制、不静默：用户点了「立即更新」才会下载并替换。
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import plistlib
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import zipfile
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

import requests

logger = logging.getLogger(__name__)

OLD_SUFFIX = '.old-update'
STARTUP_FLAG = '--after-update-wait-pid'
WAIT_PID_TIMEOUT = 30.0
CONNECT_TIMEOUT = 10
READ_TIMEOUT = 30
MAX_MANIFEST_BYTES = 1024 * 1024
MAX_DOWNLOAD_BYTES = 1024 ** 3          # 1 GB
MAX_UNPACKED_BYTES = 3 * 1024 ** 3      # 解压后总大小上限，防压缩炸弹
FIRST_CHECK_MS = 20_000
CHECK_INTERVAL_MS = 12 * 3600 * 1000
SKIP_KEY = 'update/skipped_version'
PYI_RESET_ENV = 'PYINSTALLER_RESET_ENVIRONMENT'
# subprocess.DETACHED_PROCESS / CREATE_NEW_PROCESS_GROUP 只在 Windows 上有，数值写死便于在别的系统上测试
DETACHED_PROCESS = 0x00000008
CREATE_NEW_PROCESS_GROUP = 0x00000200


@dataclass(frozen=True)
class ProductSpec:
    key: str            # 服务器接口里的产品标识
    title: str          # 界面上显示的名字
    windows_exe: str
    mac_app: str
    restart_hint: str   # 提示用户更新时会发生什么


CAMERA_MONITOR = ProductSpec('camera-monitor', 'Camera Monitor', 'CameraMonitor.exe', 'Camera Monitor.app',
                             '更新时程序会短暂关闭，约十几秒后自动重新打开。')
BEDSIDE_MONITOR = ProductSpec('bedside-monitor', '床位监护', 'BedsideMonitor.exe', 'Bedside Monitor.app',
                              '更新时会短暂中断监护画面，约十几秒后自动重新打开并认回床位。')


class UpdateError(Exception):
    """message 直接给护士/运营人员看，所以必须是中文、不带技术细节。"""


class UpdateCancelled(UpdateError):
    pass


# ---------- 版本 ----------

def parse_version(text):
    """'0.1.10' -> (0, 1, 10)；解析失败返回 None。"""
    if not isinstance(text, str):
        return None
    text = text.strip()
    if text[:1] in ('v', 'V'):
        text = text[1:]
    if not re.fullmatch(r'\d+(\.\d+)*', text):
        return None
    return tuple(int(part) for part in text.split('.'))


def _padded(a, b):
    size = max(len(a), len(b))
    return a + (0,) * (size - len(a)), b + (0,) * (size - len(b))


def is_newer(remote, current):
    """remote 比 current 新才返回 True；任一边解析失败都按「不更新」。"""
    r, c = parse_version(remote), parse_version(current)
    if r is None or c is None:
        return False
    r, c = _padded(r, c)
    return r > c


# ---------- 清单 ----------

def platform_key(sys_platform=None):
    sys_platform = sys_platform or sys.platform
    if sys_platform == 'win32':
        return 'windows'
    if sys_platform == 'darwin':
        return 'mac'
    return None


def server_origin(base_url):
    """从接口地址取 scheme+host（含端口）。"""
    parts = urlsplit(str(base_url or ''))
    if not parts.scheme or not parts.hostname:
        raise UpdateError('更新服务器地址不正确。')
    return f'{parts.scheme}://{parts.netloc}'


def manifest_url(base_url, product_key):
    url = f'{server_origin(base_url)}/downloads/updates/{product_key}'
    if urlsplit(url).scheme != 'https':
        raise UpdateError('更新服务器地址必须使用安全连接（HTTPS）。')
    return url


@dataclass(frozen=True)
class Asset:
    file: str
    url: str
    sha256: str
    size: int


@dataclass(frozen=True)
class UpdateInfo:
    version: str
    notes: str
    download_page: str
    min_version: str
    asset: object   # Asset 或 None（服务器没有本平台的安装包）


def _netloc(url):
    return urlsplit(url).netloc.lower()


def _https_same_host(url, netloc):
    parts = urlsplit(url)
    return parts.scheme == 'https' and parts.netloc.lower() == netloc and not parts.username


def parse_manifest(data, manifest, product_key, platform):
    """校验服务器返回的清单，返回 UpdateInfo；不合格一律抛 UpdateError。

    platform 是 'windows' / 'mac'（None 表示本系统没有安装包）。
    本平台没有安装包时 asset 为 None，由调用方决定怎么提示。
    """
    if not isinstance(data, dict):
        raise UpdateError('更新信息格式不正确，请稍后重试。')
    product = data.get('product')
    if product is not None and product != product_key:
        raise UpdateError('更新信息不属于本软件，已忽略。')
    version = data.get('version')
    if parse_version(version) is None:
        raise UpdateError('更新信息里的版本号不正确，请稍后重试。')
    netloc = _netloc(manifest)
    notes = data.get('notes')
    notes = notes if isinstance(notes, str) else ''
    page = data.get('download_page')
    page = page if isinstance(page, str) and urlsplit(page).scheme == 'https' else ''
    min_version = data.get('min_version')
    min_version = min_version if isinstance(min_version, str) else ''
    platforms = data.get('platforms')
    if not isinstance(platforms, dict):
        raise UpdateError('更新信息格式不正确，请稍后重试。')
    raw = platforms.get(platform) if platform else None
    asset = None
    if raw is not None:
        if not isinstance(raw, dict):
            raise UpdateError('更新信息格式不正确，请稍后重试。')
        file, url, digest, size = (raw.get(k) for k in ('file', 'url', 'sha256', 'size'))
        if not isinstance(file, str) or not file or not isinstance(url, str) or not isinstance(digest, str):
            raise UpdateError('更新信息缺少安装包地址，请稍后重试。')
        if not _https_same_host(url, netloc):
            raise UpdateError('安装包地址不在更新服务器上，已拒绝下载。')
        if not re.fullmatch(r'[0-9a-fA-F]{64}', digest):
            raise UpdateError('更新信息缺少安装包校验码，已拒绝下载。')
        if isinstance(size, bool) or not isinstance(size, int) or size <= 0:
            raise UpdateError('更新信息缺少安装包大小，已拒绝下载。')
        if size > MAX_DOWNLOAD_BYTES:
            raise UpdateError('安装包异常过大，已拒绝下载。')
        asset = Asset(file, url, digest.lower(), size)
    return UpdateInfo(str(version).strip(), notes, page, min_version, asset)


def _check_chain(response, netloc):
    for hop in list(getattr(response, 'history', []) or []) + [response]:
        if not _https_same_host(str(hop.url), netloc):
            raise UpdateError('更新服务器返回了异常的跳转，已拒绝。')


def _network_error(exc):
    if isinstance(exc, requests.exceptions.SSLError):
        return UpdateError('无法与更新服务器建立安全连接，请检查电脑时间和网络后重试。')
    if isinstance(exc, (requests.exceptions.ConnectionError, requests.exceptions.Timeout)):
        return UpdateError('连不上更新服务器，请检查网络后重试。')
    return UpdateError('获取更新信息失败，请稍后重试。')


def fetch_manifest(url, session=None, timeout=(CONNECT_TIMEOUT, READ_TIMEOUT)):
    getter = session or requests
    try:
        response = getter.get(url, timeout=timeout, stream=True, headers={'Accept': 'application/json'})
    except requests.exceptions.RequestException as exc:
        raise _network_error(exc) from None
    try:
        _check_chain(response, _netloc(url))
        if response.status_code != 200:
            raise UpdateError('更新服务器暂时无法使用，请稍后重试。')
        body = b''
        for chunk in response.iter_content(65536):
            body += chunk
            if len(body) > MAX_MANIFEST_BYTES:
                raise UpdateError('更新信息异常，已忽略。')
        try:
            return json.loads(body.decode('utf-8'))
        except (ValueError, UnicodeDecodeError):
            raise UpdateError('更新信息格式不正确，请稍后重试。') from None
    except requests.exceptions.RequestException as exc:
        raise _network_error(exc) from None
    finally:
        response.close()


def check_for_update(base_url, spec, current_version, sys_platform=None, session=None):
    """联网取清单并判断。返回 (UpdateInfo, 是否有新版)。"""
    url = manifest_url(base_url, spec.key)
    info = parse_manifest(fetch_manifest(url, session), url, spec.key, platform_key(sys_platform))
    return info, is_newer(info.version, current_version)


# ---------- 下载与校验 ----------

def download_file(asset, dest, session=None, progress=None, cancel=None,
                  timeout=(CONNECT_TIMEOUT, READ_TIMEOUT)):
    """流式下载到 dest，边下边算 sha256；不一致、超大小、被取消都删掉文件并抛错。"""
    dest = Path(dest)
    getter = session or requests
    try:
        response = getter.get(asset.url, timeout=timeout, stream=True)
    except requests.exceptions.RequestException as exc:
        raise _network_error(exc) from None
    digest = hashlib.sha256()
    received = 0
    try:
        _check_chain(response, _netloc(asset.url))
        if response.status_code != 200:
            raise UpdateError('下载安装包失败，请稍后重试。')
        with open(dest, 'wb') as out:
            for chunk in response.iter_content(256 * 1024):
                if cancel is not None and cancel.is_set():
                    raise UpdateCancelled('已取消更新。')
                if not chunk:
                    continue
                received += len(chunk)
                if received > min(asset.size, MAX_DOWNLOAD_BYTES):
                    raise UpdateError('下载的安装包大小异常，已删除，请稍后重试。')
                digest.update(chunk)
                out.write(chunk)
                if progress is not None:
                    progress(received, asset.size)
        if received != asset.size:
            raise UpdateError('安装包没有下载完整，已删除，请重试。')
        if digest.hexdigest() != asset.sha256:
            raise UpdateError('下载的安装包校验未通过，已删除。请稍后重试，仍然失败请联系管理员。')
    except requests.exceptions.RequestException as exc:
        _remove_file(dest)
        raise _network_error(exc) from None
    except BaseException:
        _remove_file(dest)
        raise
    finally:
        response.close()
    return dest


def _remove_file(path):
    try:
        Path(path).unlink()
    except OSError:
        pass


# ---------- 解压 ----------

def _bad_member(name):
    if not name or '\x00' in name:
        return True
    norm = name.replace('\\', '/')
    if norm.startswith('/') or re.match(r'^[A-Za-z]:', norm):
        return True
    return '..' in norm.split('/')


def check_zip(zf):
    """防 zip-slip：任何一个条目越出目标目录就整包拒绝；顺带限制解压后总大小。"""
    total = 0
    for info in zf.infolist():
        if _bad_member(info.filename):
            raise UpdateError('安装包内容异常，已拒绝安装。')
        total += info.file_size
        if total > MAX_UNPACKED_BYTES:
            raise UpdateError('安装包异常过大，已拒绝安装。')


def _member_candidates(names, target_name):
    """载荷在 zip 根或下一级目录里（跳过 __MACOSX）。"""
    found = []
    for name in names:
        parts = [p for p in name.replace('\\', '/').split('/') if p]
        if not parts or parts[0] == '__MACOSX':
            continue
        if len(parts) == 1 and parts[0] == target_name:
            found.append((0, name))
        elif len(parts) == 2 and parts[1] == target_name:
            found.append((1, name))
    return [n for _, n in sorted(found)]


def extract_windows_payload(zip_path, staging, exe_name):
    """只把新 exe 解到 staging 下，返回路径。"""
    staging = Path(staging)
    with zipfile.ZipFile(zip_path) as zf:
        check_zip(zf)
        members = _member_candidates([i.filename for i in zf.infolist() if not i.is_dir()], exe_name)
        if not members:
            raise UpdateError('安装包里没有找到程序文件，已拒绝安装。')
        target = staging / 'new' / exe_name
        target.parent.mkdir(parents=True, exist_ok=True)
        with zf.open(members[0]) as src, open(target, 'wb') as out:
            shutil.copyfileobj(src, out, 1024 * 1024)
    return target


def find_payload(root, name):
    """载荷在 root 下，或下一级目录里。"""
    root = Path(root)
    direct = root / name
    if direct.exists():
        return direct
    for child in sorted(root.iterdir()):
        if child.is_dir() and child.name != '__MACOSX' and (child / name).exists():
            return child / name
    return None


def extract_mac_payload(zip_path, staging, app_name, runner=subprocess.run):
    """用 ditto 解压（Python 的 zipfile 会丢权限与符号链接），返回新 app 路径。"""
    staging = Path(staging)
    with zipfile.ZipFile(zip_path) as zf:
        check_zip(zf)
    out = staging / 'extracted'
    out.mkdir(parents=True, exist_ok=True)
    try:
        result = runner(['/usr/bin/ditto', '-x', '-k', str(zip_path), str(out)],
                        capture_output=True, timeout=300)
    except (OSError, subprocess.SubprocessError):
        raise UpdateError('解压安装包失败，请稍后重试。') from None
    if result.returncode != 0:
        raise UpdateError('解压安装包失败，请稍后重试。')
    payload = find_payload(out, app_name)
    if payload is None:
        raise UpdateError('安装包里没有找到程序文件，已拒绝安装。')
    return payload


# ---------- 安装位置 ----------

def bundle_path_from_executable(executable):
    """.../X.app/Contents/MacOS/X -> .../X.app；不在 .app 里返回 None。"""
    for parent in Path(executable).parents:
        if parent.suffix == '.app':
            return parent
    return None


def _is_temporary(path, platform, temp_dir=None):
    text = str(path)
    if platform == 'darwin':
        # 与 autostart.py 同一判断：AppTranslocation 随机只读路径、DMG 挂载点
        return '/AppTranslocation/' in text or text.startswith('/Volumes/')
    temp_dir = str(temp_dir or tempfile.gettempdir()).replace('/', '\\').rstrip('\\').lower()
    norm = text.replace('/', '\\').lower()
    # 直接在压缩包里双击运行时，Windows 会解到 Temp 下的 Temp1_xxx.zip 目录
    return norm.startswith(temp_dir + '\\') or '\\temp\\temp' in norm or '\\appdata\\local\\temp\\' in norm


@dataclass(frozen=True)
class InstallTarget:
    path: Path        # 要被替换的 exe 或 .app
    staging: Path     # 与目标同目录（同一卷），后面的改名才是原子的
    payload_name: str


def plan_install(spec, platform, executable, temp_dir=None):
    """能原地替换就返回 InstallTarget，否则抛 UpdateError（调用方改为打开下载页）。"""
    if platform == 'darwin':
        target = bundle_path_from_executable(executable)
        payload_name = spec.mac_app
        if target is None:
            raise UpdateError('当前不是以应用程序方式运行，无法自动更新。')
    elif platform == 'win32':
        target = Path(executable)
        payload_name = spec.windows_exe
    else:
        raise UpdateError('这个操作系统暂不支持自动更新。')
    if _is_temporary(target, platform, temp_dir):
        raise UpdateError('程序现在运行在临时位置（例如压缩包或下载目录里），无法自动更新。'
                          '请先把程序放到固定的文件夹再打开。')
    folder = target.parent
    if not os.access(folder, os.W_OK) or (platform == 'darwin' and not os.access(target, os.W_OK)):
        raise UpdateError('程序所在的文件夹没有写入权限，无法自动更新。')
    return InstallTarget(target, folder / f'.{spec.key}-update', payload_name)


def prepare_update(asset, plan, platform, session=None, progress=None, cancel=None, runner=subprocess.run):
    """下载、校验、解压，返回新的 exe / .app 路径；任何失败都清掉 staging。"""
    shutil.rmtree(plan.staging, ignore_errors=True)
    try:
        plan.staging.mkdir(parents=True)
        archive = download_file(asset, plan.staging / 'download.zip', session, progress, cancel)
        if platform == 'darwin':
            payload = extract_mac_payload(archive, plan.staging, plan.payload_name, runner)
            verify_mac_app(payload, plan.path, runner)
        else:
            payload = extract_windows_payload(archive, plan.staging, plan.payload_name)
        _remove_file(archive)
        return payload
    except BaseException:
        shutil.rmtree(plan.staging, ignore_errors=True)
        raise


# ---------- 替换 ----------

def _clear(path):
    path = Path(path)
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    elif path.exists() or path.is_symlink():
        path.unlink()


def swap_in(new_path, target, replace=os.replace):
    """把运行中的 target 改名为 *.old-update，再把新文件挪到原路径；失败回滚。

    Windows 允许给正在运行的 exe 改名；macOS 对运行中的 .app 目录同理。
    """
    target = Path(target)
    old = target.with_name(target.name + OLD_SUFFIX)
    try:
        if old.exists() or old.is_symlink():
            _clear(old)
    except OSError:
        raise UpdateError('清理上一次更新的残留失败，请关闭占用它的程序后重试。') from None
    try:
        replace(target, old)
    except OSError:
        raise UpdateError('无法替换当前程序，请确认没有被安全软件拦截后重试。') from None
    try:
        replace(new_path, target)
    except OSError:
        try:
            replace(old, target)
        except OSError:
            logger.error('更新失败且回滚原程序也失败：%s', target)
            raise UpdateError('更新失败，而且恢复原程序时出错。请重新下载安装包安装。') from None
        raise UpdateError('更新失败，已恢复为原来的版本。') from None
    return old


def install_windows(new_exe, target, replace=os.replace):
    return swap_in(new_exe, target, replace)


def _bundle_id(app):
    try:
        with open(Path(app) / 'Contents' / 'Info.plist', 'rb') as fh:
            return plistlib.load(fh).get('CFBundleIdentifier')
    except (OSError, plistlib.InvalidFileException, ValueError):
        return None


def verify_mac_app(new_app, current_app, runner=subprocess.run):
    """签名完整、标识与当前一致才放行；顺手去掉下载带来的隔离标记。"""
    try:
        result = runner(['/usr/bin/codesign', '--verify', '--deep', '--strict', str(new_app)],
                        capture_output=True, timeout=300)
    except (OSError, subprocess.SubprocessError):
        raise UpdateError('无法验证新版程序的签名，已拒绝安装。') from None
    if result.returncode != 0:
        raise UpdateError('新版程序的签名验证未通过，已拒绝安装。')
    new_id, current_id = _bundle_id(new_app), _bundle_id(current_app)
    if not new_id or new_id != current_id:
        raise UpdateError('新版程序与当前软件不匹配，已拒绝安装。')
    try:
        runner(['/usr/bin/xattr', '-dr', 'com.apple.quarantine', str(new_app)], capture_output=True, timeout=120)
    except (OSError, subprocess.SubprocessError):
        pass


def install_mac(new_app, target, replace=os.replace):
    return swap_in(new_app, target, replace)


# ---------- 重启 ----------

def relaunch_command(platform, target, pid):
    """返回 (命令行, Popen 额外参数)。"""
    target = str(target)
    if platform == 'darwin':
        return ['/usr/bin/open', '-n', target, '--args', STARTUP_FLAG, str(pid)], {}
    env = dict(os.environ)
    # PyInstaller 单文件程序的子进程会继承父进程的临时解包目录，老进程一退出就被删；
    # 要让新 exe 自己重新解包，必须清掉
    env[PYI_RESET_ENV] = '1'
    return [target, STARTUP_FLAG, str(pid)], dict(
        creationflags=DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP, close_fds=True, env=env,
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        cwd=str(Path(target).parent))


def relaunch(platform, target, pid=None, popen=subprocess.Popen):
    command, kwargs = relaunch_command(platform, target, os.getpid() if pid is None else pid)
    popen(command, **kwargs)


# ---------- 新进程启动最早阶段 ----------

def extract_wait_pid(argv):
    """从命令行里取出 --after-update-wait-pid，返回 (pid 或 None, 其余参数)。

    不动其余参数，所以不影响已有的命令行解析。
    """
    rest, pid, i = [], None, 0
    argv = list(argv)
    while i < len(argv):
        arg = argv[i]
        if arg == STARTUP_FLAG:
            if i + 1 < len(argv) and argv[i + 1].isdigit():
                pid = int(argv[i + 1])
                i += 2
                continue
            i += 1
            continue
        if arg.startswith(STARTUP_FLAG + '='):
            value = arg.split('=', 1)[1]
            pid = int(value) if value.isdigit() else pid
            i += 1
            continue
        rest.append(arg)
        i += 1
    return pid, rest


def _pid_alive(pid):
    try:
        import psutil
        if not psutil.pid_exists(pid):
            return False
        return psutil.Process(pid).status() != psutil.STATUS_ZOMBIE
    except Exception:  # psutil 缺失或进程刚好消失：按已退出处理，别卡住启动
        return False


def wait_for_pid_exit(pid, timeout=WAIT_PID_TIMEOUT, is_alive=_pid_alive, sleep=time.sleep,
                      clock=time.monotonic):
    """等旧进程退出，最长 timeout 秒。返回是否确认已退出。"""
    if pid is None or pid == os.getpid():
        return True
    deadline = clock() + timeout
    while is_alive(pid):
        if clock() >= deadline:
            return False
        sleep(0.2)
    return True


def cleanup_leftovers(platform, executable, spec):
    """删掉上次更新留下的 .old-update 和下载暂存目录；删不掉就算了，下次再试。"""
    try:
        if platform == 'darwin':
            target = bundle_path_from_executable(executable)
        else:
            target = Path(executable)
        if target is None:
            return
        for leftover in (target.with_name(target.name + OLD_SUFFIX), target.parent / f'.{spec.key}-update'):
            try:
                if leftover.exists() or leftover.is_symlink():
                    _clear(leftover)
            except OSError:
                pass
    except Exception:  # 清理残留不能影响启动
        pass


def startup_housekeeping(argv, spec, platform=None, executable=None, frozen=None, wait=wait_for_pid_exit,
                         cleanup=cleanup_leftovers):
    """各应用 main() 的最早阶段调用：去掉更新参数、等旧进程退出、清理残留。返回其余参数。"""
    pid, rest = extract_wait_pid(argv)
    frozen = getattr(sys, 'frozen', False) if frozen is None else frozen
    if pid is not None:
        if not wait(pid):
            logger.warning('更新后启动：等待旧进程退出超时，继续启动')
    if frozen:
        cleanup(platform or sys.platform, executable or sys.executable, spec)
    return rest


# ---------- 稍后 / 跳过此版本 ----------

class UpdatePolicy:
    """「稍后」只在本次运行内不再提示同一版本；「跳过此版本」写进设置，每个产品独立。"""

    def __init__(self, settings, key=SKIP_KEY):
        self.settings, self.key = settings, key
        self.postponed = set()

    def skipped(self):
        return str(self.settings.value(self.key, '') or '')

    def skip(self, version):
        self.settings.setValue(self.key, version)
        self.settings.sync()

    def postpone(self, version):
        self.postponed.add(version)

    def should_prompt(self, version, manual):
        if manual:
            return True
        return version not in self.postponed and version != self.skipped()


# ---------- 界面 ----------

def _qt():
    from PySide6 import QtCore, QtGui, QtWidgets
    return QtCore, QtGui, QtWidgets


def _make_dialog_class():
    QtCore, QtGui, QtWidgets = _qt()

    class UpdateDialog(QtWidgets.QDialog):
        update_clicked = QtCore.Signal()
        later_clicked = QtCore.Signal()
        skip_clicked = QtCore.Signal()
        cancel_clicked = QtCore.Signal()

        def __init__(self, spec, info, current, parent=None):
            super().__init__(parent)
            self.setModal(False)
            self.setWindowTitle(f'{spec.title} · 发现新版本')
            self.setMinimumWidth(440)
            layout = QtWidgets.QVBoxLayout(self)
            title = QtWidgets.QLabel(f'发现新版本 v{info.version}（当前 v{current}）')
            font = title.font()
            font.setBold(True)
            font.setPointSize(font.pointSize() + 2)
            title.setFont(font)
            layout.addWidget(title)
            if info.notes.strip():
                notes = QtWidgets.QPlainTextEdit(info.notes.strip())
                notes.setReadOnly(True)
                notes.setMaximumHeight(160)
                layout.addWidget(notes)
            hint = QtWidgets.QLabel(spec.restart_hint)
            hint.setWordWrap(True)
            layout.addWidget(hint)
            self.status = QtWidgets.QLabel('')
            self.status.setWordWrap(True)
            self.status.hide()
            layout.addWidget(self.status)
            self.bar = QtWidgets.QProgressBar()
            self.bar.setRange(0, 100)
            self.bar.hide()
            layout.addWidget(self.bar)
            row = QtWidgets.QHBoxLayout()
            self.skip_button = QtWidgets.QPushButton('跳过此版本')
            self.later_button = QtWidgets.QPushButton('稍后')
            self.update_button = QtWidgets.QPushButton('立即更新')
            self.update_button.setDefault(True)
            self.cancel_button = QtWidgets.QPushButton('取消更新')
            self.cancel_button.hide()
            row.addWidget(self.skip_button)
            row.addStretch()
            row.addWidget(self.later_button)
            row.addWidget(self.update_button)
            row.addWidget(self.cancel_button)
            layout.addLayout(row)
            self.downloading = False
            self.skip_button.clicked.connect(self.skip_clicked)
            self.later_button.clicked.connect(self.later_clicked)
            self.update_button.clicked.connect(self.update_clicked)
            self.cancel_button.clicked.connect(self.cancel_clicked)

        def show_downloading(self):
            self.downloading = True
            for w in (self.skip_button, self.later_button, self.update_button):
                w.hide()
            self.cancel_button.show()
            self.cancel_button.setEnabled(True)
            self.status.setText('正在下载新版本，请稍候…')
            self.status.show()
            self.bar.setValue(0)
            self.bar.show()

        def show_progress(self, done, total):
            if total > 0:
                self.bar.setValue(min(100, int(done * 100 / total)))
                self.status.setText(f'正在下载新版本… {done / 1048576:.0f} / {total / 1048576:.0f} MB')

        def show_installing(self):
            self.cancel_button.setEnabled(False)
            self.bar.setRange(0, 0)
            self.status.setText('正在安装，马上重新打开，请不要关闭电脑…')

        def show_failure(self, message):
            self.downloading = False
            self.bar.hide()
            self.bar.setRange(0, 100)
            self.cancel_button.hide()
            self.status.setText(message)
            self.status.show()
            self.later_button.show()
            self.update_button.setText('重试')
            self.update_button.show()

        def closeEvent(self, event):
            # 下载中点右上角关闭等同取消；否则等同「稍后」
            if self.downloading:
                self.cancel_clicked.emit()
            else:
                self.later_clicked.emit()
            event.accept()

    return UpdateDialog


def _make_controller_class():
    QtCore, QtGui, QtWidgets = _qt()
    UpdateDialog = _make_dialog_class()

    class UpdateController(QtCore.QObject):
        """串起「检查 → 提示 → 下载校验 → 替换 → 重启」。

        host 由各应用提供：
          window()            父窗口（做对话框的父级）
          base_url()          服务器接口地址，只取 scheme+host
          blocked_reason()    返回非空字符串表示现在不能更新（全屏锁定、傻瓜模式等）
          quit_for_update()   走应用真正的退出路径
        """
        _checked = QtCore.Signal(object, str, bool)      # (info 或 None, 错误, manual)
        _progress = QtCore.Signal(int, int)
        _prepared = QtCore.Signal(object, str)           # (新文件路径 或 None, 错误)

        def __init__(self, spec, current_version, settings, host, platform=None, frozen=None,
                     executable=None, session=None, parent=None):
            super().__init__(parent)
            self.spec, self.current, self.host = spec, current_version, host
            self.platform = platform or sys.platform
            self.frozen = getattr(sys, 'frozen', False) if frozen is None else frozen
            self.executable = executable or sys.executable
            self.session = session
            self.policy = UpdatePolicy(settings)
            self.dialog = None
            self.info = None
            self.plan = None
            self.checking = False
            self.cancel_event = None
            self.preparing = False
            self.relaunch_pending = False
            self.timer = QtCore.QTimer(self)
            self.timer.setInterval(CHECK_INTERVAL_MS)
            self.timer.timeout.connect(lambda: self.check(manual=False))
            self._checked.connect(self._on_checked)
            self._progress.connect(self._on_progress)
            self._prepared.connect(self._on_prepared)

        # --- 对用户的反馈（测试里可替换） ---
        def message(self, kind, title, text):
            box = {'info': QtWidgets.QMessageBox.information, 'warn': QtWidgets.QMessageBox.warning}[kind]
            box(self.host.window(), title, text)

        def open_download_page(self):
            url = self.info.download_page if self.info is not None and self.info.download_page else ''
            if url:
                QtGui.QDesktopServices.openUrl(QtCore.QUrl(url))

        # --- 定时 ---
        def start(self):
            """启动后约 20 秒检查一次，之后每 12 小时一次。源码运行不启用。"""
            if not self.frozen:
                return
            QtCore.QTimer.singleShot(FIRST_CHECK_MS, lambda: self.check(manual=False))
            self.timer.start()

        # --- 检查 ---
        def check(self, manual=True):
            title = f'{self.spec.title} · 检查更新'
            if not self.frozen:
                if manual:
                    self.message('info', title, '源码运行不支持自动更新。')
                return
            if self.preparing or self.dialog is not None and self.dialog.downloading:
                if manual:
                    self.message('info', title, '正在下载新版本，请稍候。')
                return
            if self.checking:
                if manual:
                    self.message('info', title, '正在检查更新，请稍候。')
                return
            if not manual and (self.host.blocked_reason() or self.dialog is not None):
                return
            try:
                url = self.host.base_url()
                manifest_url(url, self.spec.key)
            except UpdateError as exc:
                if manual:
                    self.message('warn', title, f'检查更新失败：{exc}')
                return
            self.checking = True
            threading.Thread(target=self._check_worker, args=(url, manual), daemon=True).start()

        def _check_worker(self, base_url, manual):
            info, error = None, ''
            try:
                info, newer = check_for_update(base_url, self.spec, self.current, self.platform, self.session)
                info = (info, newer)
            except UpdateError as exc:
                error = str(exc)
            except Exception:  # 线程里的未知异常也要回到界面，不能让「检查中」永远卡着
                logger.exception('检查更新出错')
                error = '检查更新时出现意外错误，请稍后重试。'
            self._emit(self._checked, info, error, manual)

        def _emit(self, signal, *args):
            try:
                signal.emit(*args)
            except RuntimeError:  # 程序正在退出，对象已销毁
                pass

        def _on_checked(self, result, error, manual):
            self.checking = False
            title = f'{self.spec.title} · 检查更新'
            if error:
                logger.info('检查更新失败：%s', error)
                if manual:
                    self.message('warn', title, f'检查更新失败：{error}')
                return
            info, newer = result
            if not newer:
                if manual:
                    self.message('info', title, f'已是最新版本（v{self.current}）。')
                return
            self.info = info
            if info.asset is None:
                if manual:
                    self.message('info', title, f'新版本 v{info.version} 已发布，但暂时没有适合本电脑的安装包。'
                                 '请联系管理员。')
                return
            if not self.policy.should_prompt(info.version, manual):
                return
            if self.dialog is not None:
                self.dialog.raise_()
                return
            self.dialog = UpdateDialog(self.spec, info, self.current, self.host.window())
            self.dialog.update_clicked.connect(self.start_update)
            self.dialog.later_clicked.connect(self._later)
            self.dialog.skip_clicked.connect(self._skip)
            self.dialog.cancel_clicked.connect(self._cancel)
            self.dialog.show()
            self.dialog.raise_()

        def _close_dialog(self):
            dialog, self.dialog = self.dialog, None
            if dialog is not None:
                dialog.downloading = False
                dialog.blockSignals(True)
                dialog.close()
                dialog.deleteLater()

        def _later(self):
            if self.info is not None:
                self.policy.postpone(self.info.version)
            self._close_dialog()

        def _skip(self):
            if self.info is not None:
                self.policy.skip(self.info.version)
            self._close_dialog()

        # --- 更新 ---
        def start_update(self):
            title = f'{self.spec.title} · 更新'
            reason = self.host.blocked_reason()
            if reason:
                self.message('info', title, reason)
                return
            try:
                self.plan = plan_install(self.spec, self.platform, self.executable)
            except UpdateError as exc:
                self.message('info', title, f'{exc}\n\n将为您打开下载页面，请手动下载安装。')
                self.open_download_page()
                return
            self.preparing = True
            self.cancel_event = threading.Event()
            self.dialog.show_downloading()
            threading.Thread(target=self._prepare_worker, args=(self.info.asset, self.plan, self.cancel_event),
                             daemon=True).start()

        def _prepare_worker(self, asset, plan, cancel):
            try:
                payload = prepare_update(asset, plan, self.platform, self.session,
                                         lambda d, t: self._emit(self._progress, d, t), cancel)
                self._emit(self._prepared, str(payload), '')
            except UpdateCancelled:
                self._emit(self._prepared, '', 'cancelled')
            except UpdateError as exc:
                self._emit(self._prepared, '', str(exc))
            except Exception:
                logger.exception('下载更新出错')
                self._emit(self._prepared, '', '下载更新时出现意外错误，请稍后重试。')

        def _on_progress(self, done, total):
            if self.dialog is not None:
                self.dialog.show_progress(done, total)

        def _cancel(self):
            if self.cancel_event is not None:
                self.cancel_event.set()
            if not self.preparing:
                self._later()

        def _on_prepared(self, path, error):
            self.preparing = False
            if error == 'cancelled':
                self._later()
                return
            if error:
                if self.dialog is not None:
                    self.dialog.show_failure(error)
                return
            # 下载期间用户可能进了全屏锁定：此时不能无密码退出
            reason = self.host.blocked_reason()
            if reason:
                shutil.rmtree(self.plan.staging, ignore_errors=True)
                if self.dialog is not None:
                    self.dialog.show_failure(reason)
                return
            try:
                if self.dialog is not None:
                    self.dialog.show_installing()
                swap_in(Path(path), self.plan.path)
            except UpdateError as exc:
                shutil.rmtree(self.plan.staging, ignore_errors=True)
                if self.dialog is not None:
                    self.dialog.show_failure(str(exc))
                return
            shutil.rmtree(self.plan.staging, ignore_errors=True)
            self._restart()

        def _restart(self):
            """新程序已就位：先关掉本对话框，再走应用真正的退出路径，退出完成时拉起新程序。

            拉起放在 aboutToQuit：此时应用自己的清理（床位监护释放认领等）已经做完，
            新进程再用 --after-update-wait-pid 等本进程彻底退出，避免两个实例同时认领床位。
            """
            self._close_dialog()
            self.relaunch_pending = True
            app = QtWidgets.QApplication.instance()
            if app is not None:
                app.aboutToQuit.connect(self._launch_new)
            self.host.quit_for_update()

        def _launch_new(self):
            if not self.relaunch_pending:
                return
            self.relaunch_pending = False
            try:
                relaunch(self.platform, self.plan.path)
            except Exception:
                logger.exception('更新后重新打开程序失败')

        def shutdown(self):
            if self.cancel_event is not None:
                self.cancel_event.set()
            self.timer.stop()

    return UpdateController


def __getattr__(name):
    # 界面类延迟创建：纯函数部分（和它们的测试）不必导入 Qt
    if name == 'UpdateController':
        value = _make_controller_class()
    elif name == 'UpdateDialog':
        value = _make_dialog_class()
    else:
        raise AttributeError(name)
    globals()[name] = value
    return value
