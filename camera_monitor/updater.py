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
import errno
import plistlib
import posixpath
import re
import shutil
import stat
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
LOCK_RETRY_TOTAL = 180.0         # 旧进程迟迟不退时，继续等并重试拿单实例锁的总时长
UPDATE_QUIT_TIMEOUT_MS = 60_000  # 更新触发的退出，超过这么久还没退出就兜底
SWAP_RETRY_SECONDS = 5.0
OLD_CLEANUP_TRIES = 12
OLD_CLEANUP_INTERVAL = 5.0
FAILURE_KEY = 'update/last_failure'
FAILURE_PAGE_KEY = 'update/last_failure_page'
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
    """message 直接给护士/运营人员看，所以必须是中文、不带技术细节。

    offer_download：这类失败（权限、被占用）自动更新帮不上忙，界面要给「打开下载页」。
    """

    def __init__(self, message='', offer_download=False):
        super().__init__(message)
        self.offer_download = offer_download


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


def _bad_symlink(zf, info):
    """符号链接条目的目标不能是绝对路径，也不能解析到压缩包根目录之外。"""
    if info.file_size > 4096:
        return True
    target = zf.read(info).decode('utf-8', 'replace')
    if not target or '\x00' in target or target.startswith('/') or re.match(r'^[A-Za-z]:', target):
        return True
    resolved = posixpath.normpath(posixpath.join(posixpath.dirname(info.filename.replace('\\', '/')), target))
    return resolved == '..' or resolved.startswith('../')


def check_zip(zf):
    """防 zip-slip：任何一个条目越出目标目录就整包拒绝（含指向目录外的符号链接）；顺带限制解压后总大小。"""
    total = 0
    for info in zf.infolist():
        if _bad_member(info.filename):
            raise UpdateError('安装包内容异常，已拒绝安装。')
        if stat.S_ISLNK(info.external_attr >> 16) and _bad_symlink(zf, info):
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
            raise UpdateError('当前不是以应用程序方式运行，无法自动更新。', offer_download=True)
    elif platform == 'win32':
        target = Path(executable)
        payload_name = spec.windows_exe
    else:
        raise UpdateError('这个操作系统暂不支持自动更新。')
    if _is_temporary(target, platform, temp_dir):
        raise UpdateError('程序现在运行在临时位置（例如压缩包或下载目录里），无法自动更新。'
                          '请先把程序放到固定的文件夹再打开。', offer_download=True)
    folder = target.parent
    # os.access 在 Windows 上不看 ACL，所以实际试写一个临时文件
    try:
        with tempfile.NamedTemporaryFile(dir=folder, prefix='.update-probe-'):
            pass
    except OSError:
        raise UpdateError('程序所在的文件夹没有写入权限，无法自动更新。', offer_download=True) from None
    if platform == 'darwin' and not os.access(target, os.W_OK):
        raise UpdateError('程序所在的文件夹没有写入权限，无法自动更新。', offer_download=True)
    return InstallTarget(target, folder / f'.{spec.key}-update', payload_name)


def _os_error(exc):
    if isinstance(exc, PermissionError) or getattr(exc, 'errno', None) in (errno.EACCES, errno.EPERM):
        return UpdateError('没有权限写入程序所在的文件夹，无法自动更新。', offer_download=True)
    if getattr(exc, 'errno', None) == errno.ENOSPC:
        return UpdateError('电脑磁盘空间不足，无法下载更新，请清理空间后重试。')
    return UpdateError('保存更新文件时出错，请稍后重试。')


def _check_cancel(cancel):
    if cancel is not None and cancel.is_set():
        raise UpdateCancelled('已取消更新。')


def prepare_update(asset, plan, platform, session=None, progress=None, cancel=None, runner=subprocess.run):
    """下载、校验、解压，返回新的 exe / .app 路径；任何失败都清掉 staging。"""
    shutil.rmtree(plan.staging, ignore_errors=True)
    try:
        plan.staging.mkdir(parents=True)
        archive = download_file(asset, plan.staging / 'download.zip', session, progress, cancel)
        _check_cancel(cancel)
        if platform == 'darwin':
            payload = extract_mac_payload(archive, plan.staging, plan.payload_name, runner)
            _check_cancel(cancel)
            verify_mac_app(payload, plan.path, runner)
        else:
            payload = extract_windows_payload(archive, plan.staging, plan.payload_name)
        _check_cancel(cancel)
        _remove_file(archive)
        return payload
    except OSError as exc:
        shutil.rmtree(plan.staging, ignore_errors=True)
        raise _os_error(exc) from None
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


def _retrying(replace, retries, sleep, delay):
    """Windows 上杀毒软件扫描时会短暂占用文件，改名偶尔失败：多试几次再认输。"""
    def run(src, dst):
        for attempt in range(retries + 1):
            try:
                return replace(src, dst)
            except OSError:
                if attempt >= retries:
                    raise
                sleep(delay)
    return run


def swap_in(new_path, target, replace=os.replace, retries=0, sleep=time.sleep, delay=0.5):
    """把运行中的 target 改名为 *.old-update，再把新文件挪到原路径；失败回滚。

    Windows 允许给正在运行的 exe 改名；macOS 对运行中的 .app 目录同理。
    """
    target = Path(target)
    replace = _retrying(replace, retries, sleep, delay)
    old = target.with_name(target.name + OLD_SUFFIX)
    try:
        if old.exists() or old.is_symlink():
            _clear(old)
    except OSError:
        raise UpdateError('清理上一次更新的残留失败，请关闭占用它的程序后重试。', offer_download=True) from None
    try:
        replace(target, old)
    except OSError:
        raise UpdateError('无法替换当前程序，可能被安全软件占用。', offer_download=True) from None
    try:
        replace(new_path, target)
    except OSError:
        try:
            replace(old, target)
        except OSError:
            logger.error('更新失败且回滚原程序也失败：%s', target)
            raise UpdateError('更新失败，而且恢复原程序时出错。请重新下载安装包安装。', offer_download=True) from None
        raise UpdateError('更新失败，已恢复为原来的版本。', offer_download=True) from None
    return old


def rollback_swap(target, replace=os.replace):
    """新程序已就位却拉不起来：把新的挪开、把 .old-update 放回原路径。"""
    target = Path(target)
    old = target.with_name(target.name + OLD_SUFFIX)
    failed = target.with_name(target.name + '.failed-update')
    try:
        if failed.exists() or failed.is_symlink():
            _clear(failed)
        replace(target, failed)
    except OSError:
        logger.error('回滚到原程序失败：%s', target)
        return False
    try:
        replace(old, target)
    except OSError:
        # 原程序放不回来：至少把新版挪回去，保证有一个能用的程序
        logger.error('回滚到原程序失败，改为保留新版本：%s', target)
        try:
            replace(failed, target)
        except OSError:
            logger.error('连新版本也放不回原路径：%s', target)
        return False
    try:
        _clear(failed)
    except OSError:
        pass
    return True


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

def wait_pids_for_relaunch(platform, pid=None, ppid=None, frozen=None):
    """新进程要等的旧进程：自己；Windows 单文件程序还有父进程（bootloader，退得更晚、还占着旧 exe）。"""
    pids = [os.getpid() if pid is None else pid]
    frozen = getattr(sys, 'frozen', False) if frozen is None else frozen
    parent = os.getppid() if ppid is None else ppid
    if platform == 'win32' and frozen and parent and parent > 1 and parent not in pids:
        pids.append(parent)
    return pids


def relaunch_command(platform, target, pids):
    """返回 (命令行, Popen 额外参数)。pids 可以是单个 pid 或列表。"""
    target = str(target)
    pids = [pids] if isinstance(pids, int) else list(pids)
    flags = [arg for pid in pids for arg in (STARTUP_FLAG, str(pid))]
    if platform == 'darwin':
        return ['/usr/bin/open', '-n', target, '--args'] + flags, {}
    env = dict(os.environ)
    # PyInstaller 单文件程序的子进程会继承父进程的临时解包目录，老进程一退出就被删；
    # 要让新 exe 自己重新解包，必须清掉
    env[PYI_RESET_ENV] = '1'
    return [target] + flags, dict(
        creationflags=DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP, close_fds=True, env=env,
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        cwd=str(Path(target).parent))


def relaunch(platform, target, pid=None, popen=subprocess.Popen, ppid=None, frozen=None):
    command, kwargs = relaunch_command(platform, target, wait_pids_for_relaunch(platform, pid, ppid, frozen))
    popen(command, **kwargs)


def finish_update(platform, target, new_path, popen=subprocess.Popen, replace=os.replace, retries=0,
                  sleep=time.sleep, ppid=None, frozen=None):
    """应用清理完成、马上要退出时调用：换文件并拉起新程序，保证总有一个程序再起来。

    返回 (是否升级成功, 失败说明)：
      换文件失败      -> swap_in 已回滚，拉起原程序；
      拉起新程序失败  -> 回滚到原程序，再拉起原程序。
    （退出之前绝不动程序文件：PyInstaller 的延迟导入会按原路径读 exe / .app 里的模块。）
    """
    target = Path(target)
    try:
        swap_in(new_path, target, replace=replace, retries=retries, sleep=sleep)
    except UpdateError as exc:
        _relaunch_quietly(platform, target, popen, ppid, frozen)
        return False, str(exc)
    try:
        relaunch(platform, target, popen=popen, ppid=ppid, frozen=frozen)
        return True, ''
    except Exception:
        logger.exception('拉起新版本失败，回滚到原程序')
        rolled = rollback_swap(target, replace=replace)
        _relaunch_quietly(platform, target, popen, ppid, frozen)
        return False, '新版本没能启动，已恢复原来的版本。' if rolled else '新版本没能启动，请重新打开软件。'


def _relaunch_quietly(platform, target, popen, ppid, frozen):
    try:
        relaunch(platform, target, popen=popen, ppid=ppid, frozen=frozen)
    except Exception:
        logger.exception('重新打开原程序失败')


# ---------- 新进程启动最早阶段 ----------

def extract_wait_pid(argv):
    """从命令行里取出所有 --after-update-wait-pid（可重复），返回 (pid 列表, 其余参数)。

    不动其余参数，所以不影响已有的命令行解析。
    """
    rest, pids, i = [], [], 0
    argv = list(argv)
    while i < len(argv):
        arg = argv[i]
        if arg == STARTUP_FLAG:
            if i + 1 < len(argv) and argv[i + 1].isdigit():
                pids.append(int(argv[i + 1]))
                i += 2
                continue
            i += 1
            continue
        if arg.startswith(STARTUP_FLAG + '='):
            value = arg.split('=', 1)[1]
            if value.isdigit():
                pids.append(int(value))
            i += 1
            continue
        rest.append(arg)
        i += 1
    return pids, rest


def _pid_alive(pid):
    """拿不准就当还活着（例如无权限查询）：宁可多等，也不要两个实例同时跑。"""
    try:
        import psutil
    except ImportError:
        return False
    try:
        if not psutil.pid_exists(pid):
            return False
        return psutil.Process(pid).status() != psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return False
    except Exception:
        return True


def wait_for_pid_exit(pids, timeout=WAIT_PID_TIMEOUT, is_alive=_pid_alive, sleep=time.sleep,
                      clock=time.monotonic):
    """等所有旧进程退出，最长 timeout 秒（共用一个期限）。返回是否确认全部已退出。"""
    if isinstance(pids, int):
        pids = [pids]
    pids = [p for p in (pids or []) if p != os.getpid()]
    deadline = clock() + timeout
    for pid in pids:
        while is_alive(pid):
            if clock() >= deadline:
                return False
            sleep(0.2)
    return True


def acquire_lock_after_update(try_lock, pids, total=LOCK_RETRY_TOTAL, is_alive=_pid_alive, sleep=time.sleep,
                              clock=time.monotonic):
    """更新后启动，等 30 秒后单实例锁仍被占：继续等旧进程并重试拿锁（总计约 3 分钟），不弹「已运行」。"""
    deadline = clock() + total
    gone = 0
    while True:
        lock = try_lock()
        if lock is not None:
            return lock
        if clock() >= deadline:
            return None
        # 旧进程都已退出、锁却还被占：是真的有另一个实例在运行，别白等 3 分钟
        gone = 0 if any(is_alive(pid) for pid in pids) else gone + 1
        if gone >= 3:
            return None
        sleep(1.0)


def _targets(platform, executable):
    if platform == 'darwin':
        return bundle_path_from_executable(executable)
    return Path(executable)


def cleanup_old(platform, executable):
    """删上次更新留下的 .old-update；删不掉就算了。返回是否已经没有残留。"""
    try:
        target = _targets(platform, executable)
        if target is None:
            return True
        old = target.with_name(target.name + OLD_SUFFIX)
        if old.exists() or old.is_symlink():
            _clear(old)
        return True
    except Exception:
        return False


def cleanup_staging(platform, executable, spec):
    """删下载暂存目录。只能在确认没有别的实例可能正在下载时调用（带更新参数启动，或已拿到单实例锁）。"""
    try:
        target = _targets(platform, executable)
        if target is None:
            return
        staging = target.parent / f'.{spec.key}-update'
        if staging.exists():
            shutil.rmtree(staging, ignore_errors=True)
    except Exception:
        pass


def cleanup_leftovers(platform, executable, spec, staging=False):
    cleanup_old(platform, executable)
    if staging:
        cleanup_staging(platform, executable, spec)


def keep_cleaning_old(platform, executable, tries=OLD_CLEANUP_TRIES, interval=OLD_CLEANUP_INTERVAL,
                      sleep=time.sleep, cleanup=cleanup_old, background=True):
    """旧进程（含 Windows 的 bootloader 父进程）退得晚、还占着旧 exe：启动后每隔几秒重试，持续约 1 分钟。"""
    def run():
        for _ in range(tries):
            if cleanup(platform, executable):
                return
            sleep(interval)
    if not background:
        run()
        return None
    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread


def startup_housekeeping(argv, spec, platform=None, executable=None, frozen=None, wait=wait_for_pid_exit,
                         cleanup=cleanup_leftovers, keep_cleaning=keep_cleaning_old):
    """各应用 main() 的最早阶段调用：去掉更新参数、等旧进程退出、清理残留。返回 (其余参数, 旧进程 pid 列表)。

    暂存目录只在带更新参数时清（此时没有别的实例在下载）；没有单实例锁保护时不能无条件清，
    否则会删掉另一个正在运行的实例的下载。.old-update 随时可以清，删失败忽略。
    """
    pids, rest = extract_wait_pid(argv)
    frozen = getattr(sys, 'frozen', False) if frozen is None else frozen
    platform = platform or sys.platform
    executable = executable or sys.executable
    if pids and not wait(pids):
        logger.warning('更新后启动：等待旧进程退出超时，继续启动')
    if frozen:
        cleanup(platform, executable, spec, staging=bool(pids))
        if pids:
            keep_cleaning(platform, executable)
    return rest, pids


_hard_exit = os._exit   # 测试里替换；强制退出路径用


def close_other_windows(main_window):
    """更新退出前关掉主窗口以外所有可见的顶层窗口（独立播放器等），返回被关掉的列表，放弃更新时用来恢复。"""
    from PySide6.QtWidgets import QApplication
    closed = []
    for top in QApplication.topLevelWidgets():
        if top is not main_window and top.isVisible():
            top.close()
            closed.append(top)
    return closed


def restore_windows(main_window, closed):
    """放弃更新后尽量恢复：能恢复的重新显示，主窗口必须可用。返回没能恢复的窗口数。"""
    failed = 0
    for top in closed or []:
        try:
            top.show()
        except RuntimeError:   # 窗口对象已被销毁
            failed += 1
    try:
        main_window.show()
        main_window.raise_()
        main_window.activateWindow()
    except RuntimeError:
        failed += 1
    return failed


def describe_threads():
    return ', '.join(f'{t.name}{"(daemon)" if t.daemon else ""}' for t in threading.enumerate())


class WaitNotice:
    """更新后启动等旧进程退出/等单实例锁期间（最长约 3.5 分钟）的小提示窗，免得护士反复双击。"""

    def __init__(self, title, text='正在完成更新，请稍候…'):
        QtCore, QtGui, QtWidgets = _qt()
        self.app = QtWidgets.QApplication.instance()
        self.dialog = QtWidgets.QDialog()
        self.dialog.setWindowTitle(title)
        self.dialog.setWindowFlag(QtCore.Qt.WindowType.WindowStaysOnTopHint, True)
        layout = QtWidgets.QVBoxLayout(self.dialog)
        label = QtWidgets.QLabel(text)
        label.setContentsMargins(24, 16, 24, 16)
        layout.addWidget(label)
        self.dialog.show()
        self.pump(0)

    def pump(self, seconds):
        """等待期间保持界面响应，而不是冻住。"""
        end = time.monotonic() + seconds
        while True:
            if self.app is not None:
                self.app.processEvents()
            if time.monotonic() >= end:
                return
            time.sleep(min(0.05, max(0.0, end - time.monotonic())))

    def close(self):
        self.dialog.close()
        self.dialog.deleteLater()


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
        page_clicked = QtCore.Signal()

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
            self.page_button = QtWidgets.QPushButton('打开下载页')
            self.page_button.hide()
            self.page_button.clicked.connect(self.page_clicked)
            row.addWidget(self.page_button)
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

        def show_failure(self, message, offer_download=False):
            self.downloading = False
            self.bar.hide()
            self.bar.setRange(0, 100)
            self.cancel_button.hide()
            self.status.setText(message)
            self.status.show()
            self.later_button.show()
            self.update_button.setText('重试')
            self.update_button.show()
            self.page_button.setVisible(bool(offer_download))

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
        """串起「检查 → 提示 → 下载校验 → 退出 → 换文件 → 拉起」。

        host 由各应用提供：
          window()            父窗口（做对话框的父级）
          base_url()          服务器接口地址，只取 scheme+host
          blocked_reason()    返回非空字符串表示现在不能更新（全屏锁定、傻瓜模式等）
          quit_for_update()   走应用真正的退出路径（要关掉所有顶层窗口）
          quit_started()      应用的退出清理是否已经开始（开始后就不能再放弃更新）
          resume_after_abort() 放弃更新后恢复界面
        换文件发生在 aboutToQuit：退出之前绝不动程序文件，因为 PyInstaller 的延迟导入
        会按原路径读 exe / .app 里的模块，文件一换，退出清理里的首次导入就会失败。
        """
        _checked = QtCore.Signal(object, str, bool)      # (info 或 None, 错误, manual)
        _progress = QtCore.Signal(int, int)
        _prepared = QtCore.Signal(object, str, bool)     # (新文件路径 或 None, 错误, 是否给下载页)

        def __init__(self, spec, current_version, settings, host, platform=None, frozen=None,
                     executable=None, session=None, parent=None, quit_timeout_ms=UPDATE_QUIT_TIMEOUT_MS):
            super().__init__(parent)
            self.spec, self.current, self.host = spec, current_version, host
            self.settings = settings
            self.platform = platform or sys.platform
            self.frozen = getattr(sys, 'frozen', False) if frozen is None else frozen
            self.executable = executable or sys.executable
            self.session = session
            self.policy = UpdatePolicy(settings)
            self.dialog = None
            self.info = None
            self.plan = None
            self.payload = None
            self.checking = False
            self.cancel_event = None
            self.preparing = False
            self.cancelled = False
            self.relaunch_pending = False
            self.forced_exit = False
            self.quit_timeout_ms = quit_timeout_ms
            self.quit_timer = QtCore.QTimer(self)
            self.quit_timer.setSingleShot(True)
            self.quit_timer.timeout.connect(self._quit_timed_out)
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

        def ask_open_page(self, title, text):
            """告知失败，并问要不要打开下载页。返回 True 表示要打开。"""
            box = QtWidgets.QMessageBox(self.host.window())
            box.setWindowTitle(title)
            box.setText(text)
            page = box.addButton('打开下载页', QtWidgets.QMessageBox.ButtonRole.AcceptRole)
            box.addButton('知道了', QtWidgets.QMessageBox.ButtonRole.RejectRole)
            box.exec()
            return box.clickedButton() is page

        def open_download_page(self, url=None):
            url = url or (self.info.download_page if self.info is not None else '')
            if url:
                QtGui.QDesktopServices.openUrl(QtCore.QUrl(url))

        # --- 定时 ---
        def start(self):
            """启动后约 20 秒检查一次，之后每 12 小时一次。源码运行不启用。"""
            if not self.frozen:
                return
            QtCore.QTimer.singleShot(FIRST_CHECK_MS, lambda: self.check(manual=False))
            self.timer.start()
            if str(self.settings.value(FAILURE_KEY, '') or ''):
                QtCore.QTimer.singleShot(3000, self.report_last_failure)

        def record_failure(self, text):
            """换文件发生在退出时、用户看不到：把失败原因记下来，下次启动时告诉他。"""
            self.settings.setValue(FAILURE_KEY, text)
            self.settings.setValue(FAILURE_PAGE_KEY, self.info.download_page if self.info is not None else '')
            self.settings.sync()

        def report_last_failure(self):
            text = str(self.settings.value(FAILURE_KEY, '') or '')
            page = str(self.settings.value(FAILURE_PAGE_KEY, '') or '')
            self.settings.remove(FAILURE_KEY)
            self.settings.remove(FAILURE_PAGE_KEY)
            self.settings.sync()
            if not text:
                return
            body = f'上次更新没有完成：{text}\n软件仍可正常使用，可以稍后再试。'
            if page:
                if self.ask_open_page(f'{self.spec.title} · 更新', body + '\n也可以打开下载页手动安装。'):
                    self.open_download_page(page)
            else:
                self.message('info', f'{self.spec.title} · 更新', body)

        # --- 检查 ---
        def check(self, manual=True):
            title = f'{self.spec.title} · 检查更新'
            if not self.frozen:
                if manual:
                    self.message('info', title, '源码运行不支持自动更新。')
                return
            if self.preparing or self.relaunch_pending or (self.dialog is not None and self.dialog.downloading):
                if manual:
                    self.message('info', title, '正在处理更新，请稍候。')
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
            if self.dialog is not None:
                # 对话框开着（或正在下载）时不换掉 self.info：显示的版本必须和要下载的一致
                self.dialog.raise_()
                return
            if info.asset is None:
                if manual:
                    self.message('info', title, f'新版本 v{info.version} 已发布，但暂时没有适合本电脑的安装包。'
                                 '请联系管理员。')
                return
            if not self.policy.should_prompt(info.version, manual):
                return
            self.info = info
            self.dialog = UpdateDialog(self.spec, info, self.current, self.host.window())
            self.dialog.update_clicked.connect(self.start_update)
            self.dialog.later_clicked.connect(self._later)
            self.dialog.skip_clicked.connect(self._skip)
            self.dialog.cancel_clicked.connect(self._cancel)
            self.dialog.page_clicked.connect(self.open_download_page)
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
            if self.preparing:
                return
            reason = self.host.blocked_reason()
            if reason:
                self.message('info', title, reason)
                return
            try:
                self.plan = plan_install(self.spec, self.platform, self.executable)
            except UpdateError as exc:
                if exc.offer_download:
                    self.message('info', title, f'{exc}\n\n将为您打开下载页面，请手动下载安装。')
                    self.open_download_page()
                else:
                    self.message('info', title, str(exc))
                return
            self.preparing = True
            self.cancelled = False
            self.cancel_event = threading.Event()
            self.dialog.show_downloading()
            threading.Thread(target=self._prepare_worker, args=(self.info.asset, self.plan, self.cancel_event),
                             daemon=True).start()

        def _prepare_worker(self, asset, plan, cancel):
            try:
                payload = prepare_update(asset, plan, self.platform, self.session,
                                         lambda d, t: self._emit(self._progress, d, t), cancel)
                self._emit(self._prepared, str(payload), '', False)
            except UpdateCancelled:
                self._emit(self._prepared, '', 'cancelled', False)
            except UpdateError as exc:
                self._emit(self._prepared, '', str(exc), exc.offer_download)
            except Exception:
                logger.exception('下载更新出错')
                self._emit(self._prepared, '', '下载更新时出现意外错误，请稍后重试。', False)

        def _on_progress(self, done, total):
            if self.dialog is not None and not self.cancelled:
                self.dialog.show_progress(done, total)

        def _cancel(self):
            """取消在任何阶段都立即生效（界面马上收起）；后台线程随后清理暂存目录。"""
            if self.cancel_event is not None:
                self.cancel_event.set()
            if self.preparing:
                self.cancelled = True
            self._later()

        def _on_prepared(self, path, error, offer_download=False):
            self.preparing = False
            # 解压/校验期间点过取消或关过对话框：不管结果如何都放弃，清掉暂存目录
            if self.cancelled or error == 'cancelled' or (self.cancel_event is not None and self.cancel_event.is_set()):
                self.cancelled = False
                if self.plan is not None:
                    shutil.rmtree(self.plan.staging, ignore_errors=True)
                if self.dialog is not None:
                    self._later()
                return
            if error:
                if self.dialog is not None:
                    self.dialog.show_failure(error, offer_download)
                return
            # 下载期间用户可能进了全屏锁定：此时不能无密码退出
            reason = self.host.blocked_reason()
            if reason:
                shutil.rmtree(self.plan.staging, ignore_errors=True)
                if self.dialog is not None:
                    self.dialog.show_failure(reason)
                return
            self.payload = Path(path)
            if self.dialog is not None:
                self.dialog.show_installing()
            self._restart()

        def _restart(self):
            """新程序已在暂存目录备好（此时原程序文件一个字节没动）：先关掉本对话框，再走应用真正的退出路径。

            文件替换和拉起新程序放在 aboutToQuit：那时应用自己的清理（床位监护释放认领等）已经做完，
            新进程再用 --after-update-wait-pid 等本进程彻底退出，避免两个实例同时认领床位。
            """
            self._close_dialog()
            self.relaunch_pending = True
            app = QtWidgets.QApplication.instance()
            if app is not None:
                app.aboutToQuit.connect(self._finish)
            self.quit_timer.start(self.quit_timeout_ms)
            self.host.quit_for_update()

        def _quit_timed_out(self):
            """退出总超时兜底。

            退出清理还没开始：放弃更新，恢复界面（文件没动，安全）。
            已经开始（床位已在释放/画面已停）：不能把用户丢在没有程序的状态，强制走完退出，
            aboutToQuit 里照样换文件并拉起新程序（失败则拉起原程序）。
            """
            if not self.relaunch_pending:
                return
            if self.host.quit_started():
                try:
                    state = self.host.describe()
                except Exception:
                    state = '未知'
                logger.warning('更新退出超时，强制结束并重新打开。未结束的状态：%s；线程：%s', state, describe_threads())
                self.forced_exit = True
                app = QtWidgets.QApplication.instance()
                if app is not None:
                    # exit() 不经过 closeEvent，也不会被吞 Quit 事件的过滤器拦住；exec() 返回前会发 aboutToQuit
                    app.exit(0)
                else:
                    self._finish()
                return
            self._abort_update('更新未完成，请稍后再试。')

        def _abort_update(self, text):
            self.relaunch_pending = False
            app = QtWidgets.QApplication.instance()
            if app is not None:
                try:
                    app.aboutToQuit.disconnect(self._finish)
                except (RuntimeError, TypeError):
                    pass
            if self.plan is not None:
                shutil.rmtree(self.plan.staging, ignore_errors=True)
            failed = self.host.resume_after_abort()
            if failed:
                text += '\n有部分窗口没能恢复，请重新打开需要的画面。'
            self.message('warn', f'{self.spec.title} · 更新', text)

        def _finish(self):
            """aboutToQuit：换文件、拉起新程序；任何失败都保证拉起原程序，并记下原因下次告诉用户。"""
            if not self.relaunch_pending:
                return
            self.relaunch_pending = False
            self.quit_timer.stop()
            try:
                ok, error = finish_update(self.platform, self.plan.path, self.payload,
                                          retries=int(SWAP_RETRY_SECONDS / 0.5) if self.platform == 'win32' else 0)
            except Exception:
                logger.exception('更新收尾出错')
                ok, error = False, '更新收尾时出现意外错误。'
            if ok:
                shutil.rmtree(self.plan.staging, ignore_errors=True)
            else:
                logger.warning('更新未完成：%s', error)
                shutil.rmtree(self.plan.staging, ignore_errors=True)
                try:
                    self.record_failure(error)
                except Exception:
                    pass
            if self.forced_exit:
                # 强制退出时可能还有线程没结束，正常退出会崩溃：新程序拉起后直接结束进程
                logger.warning('强制退出：直接结束进程')
                logging.shutdown()
                _hard_exit(0)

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
