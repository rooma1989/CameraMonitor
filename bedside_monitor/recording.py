"""本机录像：在解码线程里把压缩视频包直接 remux 成 MP4（不重新编码视频），默认关闭。

约束：
- 文件读写只发生在解码线程；UI 线程只通过 BedsideDecoder.set_recording 传递“期望状态”。
- 任何写入异常只停止该路录像并通过 on_error 给出简短中文，绝不影响解码/报警。
- 日志与文件名不含带密码的 RTSP 地址，也不含异常原文。
"""
from __future__ import annotations

import errno
import logging
import os
import re
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from fractions import Fraction
from pathlib import Path

import av
from PySide6.QtCore import QStandardPaths

log = logging.getLogger('bedside.recording')
_open_output = av.open   # 固定引用：测试替换 av.open 时不影响录像输出

SEGMENT_SECONDS = 30 * 60
DEFAULT_RETENTION_DAYS = 90
FOLDER_NAME = '床位监护录像'
AUDIO_RATE = 16000
_ILLEGAL = re.compile(r'[\\/:*?"<>|_\x00-\x1f\x7f]')
_DATE_DIR = re.compile(r'\d{4}-\d{2}-\d{2}')
_NAME = re.compile(r'(\d{8}-\d{6})_([^_]*)_(.*?)(?:-(\d+))?\.mp4')


def default_directory():
    docs = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.DocumentsLocation) or str(Path.home())
    return str(Path(docs) / FOLDER_NAME)


def clean_part(text, fallback=''):
    """去掉文件名非法字符（含下划线，保证文件名可无歧义解析）与控制字符。"""
    value = _ILLEGAL.sub('', str(text or '')).strip().strip('.')
    return value or fallback


@dataclass(frozen=True)
class RecordingSpec:
    directory: str
    name: str = ''
    place: str = ''


def build_path(spec, started, exists=os.path.exists):
    """`目录/YYYY-MM-DD/YYYYMMDD-HHMMSS_姓名_位置.mp4`，同名追加 -1、-2。"""
    folder = Path(spec.directory) / started.strftime('%Y-%m-%d')
    stem = f"{started.strftime('%Y%m%d-%H%M%S')}_{clean_part(spec.name, '未知')}_{clean_part(spec.place, '未知位置')}"
    path, n = folder / (stem + '.mp4'), 0
    while exists(path):
        n += 1
        path = folder / f'{stem}-{n}.mp4'
    return path


def parse_name(filename):
    """从文件名解析 (开始时间, 姓名, 位置)；不符合命名规则返回 None。"""
    match = _NAME.fullmatch(filename)
    if not match:
        return None
    try:
        started = datetime.strptime(match.group(1), '%Y%m%d-%H%M%S')
    except ValueError:
        return None
    return started, match.group(2), match.group(3)


def describe_error(exc):
    code = getattr(exc, 'errno', None)
    if code in (errno.ENOSPC, errno.EDQUOT if hasattr(errno, 'EDQUOT') else -1):
        return '磁盘空间不足'
    if code in (errno.EACCES, errno.EPERM, errno.EROFS):
        return '没有写入权限'
    if code == errno.ENOENT:
        return '保存位置不存在'
    return '无法写入录像文件'


_active = set()
_active_lock = threading.Lock()


def active_paths():
    with _active_lock:
        return set(_active)


class RecordingSink:
    """一个 MP4 文件。只能在创建它的（解码）线程里使用。"""

    def __init__(self, path, video, audio=None):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with _active_lock:
            _active.add(self.path)
        self.container = None
        try:
            self.container = _open_output(str(self.path), 'w', format='mp4',
                                          options={'movflags': 'frag_keyframe+empty_moov'})
            self.video = self.container.add_stream_from_template(video)
            self.audio = self.resampler = None
            if audio is not None:
                self.audio = self.container.add_stream('aac', rate=AUDIO_RATE)
                self.audio.layout = 'mono'
                self.resampler = av.AudioResampler(format='fltp', layout='mono', rate=AUDIO_RATE, frame_size=1024)
        except BaseException:
            self.close()
            raise
        self.started = False
        self.offset = 0
        self.last_dts = None
        self.samples = 0

    def write_video(self, packet):
        """第一个写入的包必须是关键帧；时间戳缺失/回退时丢包而不是写坏文件。"""
        if packet.size == 0:
            return
        dts, pts = packet.dts, packet.pts
        if dts is None and pts is None:
            return
        dts = pts if dts is None else dts
        pts = dts if pts is None else pts
        if not self.started:
            if not packet.is_keyframe:
                return
            self.started, self.offset = True, dts
        dts, pts = dts - self.offset, pts - self.offset
        if self.last_dts is not None and dts <= self.last_dts:
            return
        self.last_dts = dts
        packet.dts, packet.pts = dts, max(pts, dts)
        packet.stream = self.video
        self.container.mux(packet)

    def write_audio(self, frame):
        if not self.started or self.audio is None:
            return
        for out in self.resampler.resample(frame):
            out.pts, out.time_base = self.samples, Fraction(1, AUDIO_RATE)
            self.samples += out.samples
            for packet in self.audio.encode(out):
                self.container.mux(packet)

    def close(self):
        try:
            if self.container is not None:
                try:
                    if self.audio is not None and self.started:
                        for packet in self.audio.encode(None):
                            self.container.mux(packet)
                finally:
                    self.container.close()
        except Exception as exc:
            log.warning('录像文件收尾失败：%s', type(exc).__name__)
        finally:
            self.container = None
            with _active_lock:
                _active.discard(self.path)


class RecordingSession:
    """解码线程内的录像调度：按期望状态开关文件、30 分钟分段、异常隔离。"""

    def __init__(self, video, audio, get_spec, on_error, max_seconds=SEGMENT_SECONDS,
                 clock=time.monotonic, now=datetime.now):
        self.video_stream, self.audio_stream = video, audio
        self.get_spec, self.on_error = get_spec, on_error
        self.max_seconds, self.clock, self.now = max_seconds, clock, now
        self.sink = None
        self.opened_at = 0.0
        self.generation = None
        self.failed = False

    def _sink(self):
        generation, spec = self.get_spec()
        if generation != self.generation:
            self.generation, self.failed = generation, False
            self._close_sink()
        if self.failed or spec is None:
            return None
        if self.sink is not None and self.clock() - self.opened_at >= self.max_seconds:
            self._close_sink()
        if self.sink is None:
            try:
                path = build_path(spec, self.now())
                self.sink = RecordingSink(path, self.video_stream, self.audio_stream)
                self.opened_at = self.clock()
            except Exception as exc:
                self._fail(exc)
                return None
        return self.sink

    def _fail(self, exc):
        self.failed = True
        self._close_sink()
        text = describe_error(exc)
        log.warning('录像已停止：%s（%s）', text, type(exc).__name__)
        try:
            self.on_error('录像失败：' + text)
        except Exception:
            pass

    def _close_sink(self):
        sink, self.sink = self.sink, None
        if sink is not None:
            sink.close()

    def video(self, packet):
        sink = self._sink()
        if sink is None:
            return
        try:
            sink.write_video(packet)
        except Exception as exc:
            self._fail(exc)

    def audio(self, frame):
        sink = self.sink
        if sink is None or self.failed:
            return
        try:
            sink.write_audio(frame)
        except Exception as exc:
            self._fail(exc)

    def close(self):
        self._close_sink()


def cleanup_old(directory, retention_days, now=None, protected=()):
    """删除保存目录里超过保留天数、且文件名符合命名规则的 .mp4，并清掉随后变空的日期子目录。

    只看 `目录/YYYY-MM-DD/` 下的普通文件；不跟随符号链接，不动其他任何文件。返回删除的文件数。
    """
    root = Path(directory)
    now = now or datetime.now()
    cutoff = now - timedelta(days=max(1, int(retention_days)))
    protected = {Path(p) for p in protected} | active_paths()
    removed = 0
    try:
        folders = [e for e in os.scandir(root) if _DATE_DIR.fullmatch(e.name) and e.is_dir(follow_symlinks=False)]
    except OSError:
        return 0
    for folder in folders:
        try:
            entries = list(os.scandir(folder.path))
        except OSError:
            continue
        for entry in entries:
            parsed = parse_name(entry.name)
            if parsed is None or not entry.is_file(follow_symlinks=False) or Path(entry.path) in protected:
                continue
            if parsed[0] < cutoff:
                try:
                    os.remove(entry.path)
                    removed += 1
                except OSError as exc:
                    log.warning('清理旧录像失败：%s', type(exc).__name__)
        try:
            os.rmdir(folder.path)   # 仅当目录已空才会成功
        except OSError:
            pass
    return removed


def list_recordings(directory):
    """列出保存目录中符合命名规则的录像：[dict(path, started, name, place, size)]，按时间倒序。"""
    rows = []
    root = Path(directory)
    try:
        folders = [e for e in os.scandir(root) if _DATE_DIR.fullmatch(e.name) and e.is_dir(follow_symlinks=False)]
    except OSError:
        return rows
    for folder in folders:
        try:
            entries = list(os.scandir(folder.path))
        except OSError:
            continue
        for entry in entries:
            parsed = parse_name(entry.name)
            if parsed is None or not entry.is_file(follow_symlinks=False):
                continue
            try:
                size = entry.stat().st_size
            except OSError:
                continue
            rows.append(dict(path=entry.path, started=parsed[0], name=parsed[1], place=parsed[2], size=size))
    rows.sort(key=lambda r: (r['started'], r['path']), reverse=True)
    return rows
