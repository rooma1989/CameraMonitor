"""本机录像：在解码线程里把压缩视频包直接 remux 成 MP4（不重新编码视频），默认关闭。

约束：
- 解码线程只做轻量判断并把包放入有界队列；av 容器由单独的写盘线程独占。UI 线程只通过
  BedsideDecoder.set_recording 传递“期望状态”（带锁的计数）。
- 任何写入异常只停止该路录像并通过 on_error 给出简短中文，绝不影响解码/报警。
- 日志与文件名不含带密码的 RTSP 地址，也不含异常原文。
"""
from __future__ import annotations

import errno
import logging
import os
import queue
import re
import shutil
import sys
import threading
import time
from dataclasses import dataclass, field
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
MIN_FREE_BYTES = 20 * 1024 ** 3     # 保存目录所在磁盘剩余低于此值时，从最旧的录像开始删
QUEUE_MAX = 300                     # 写盘队列上限（约十几秒的包）；满了就丢弃并换新文件
JUMP_SECONDS = 2.0                  # 时间戳回跳或前跳超过此值：切新文件
KEYFRAME_WAIT = 30.0                # 超过此时间没等到关键帧：提示
SPACE_RETRY = 30.0                  # 空间不足暂停后每隔多久再尝试开始新文件
CLOSE_TIMEOUT = 3.0                 # 退出/停止时等待写盘线程收尾的上限
SPACE_TEXT = '录像已暂停：磁盘空间不足'
_ILLEGAL = re.compile(r'[\\/:*?"<>|_~\x00-\x1f\x7f]')
_DATE_DIR = re.compile(r'\d{4}-\d{2}-\d{2}')
_NAME = re.compile(r'(\d{8}-\d{6})_([^_]*)_(.*?)(?:[-~](\d+))?\.mp4')


def _fixed_drive(path):
    try:
        import ctypes
        return os.path.isdir(path) and ctypes.windll.kernel32.GetDriveTypeW(path) == 3   # DRIVE_FIXED
    except Exception:
        return False


def default_directory(platform=None, fixed_drive=_fixed_drive):
    """本机不同步目录：Windows 优先 D 盘（固定盘），否则 C 盘根目录；macOS 用“影片”目录。"""
    if (platform or sys.platform).startswith('win'):
        return ('D:\\' if fixed_drive('D:\\') else 'C:\\') + FOLDER_NAME
    movies = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.MoviesLocation) or str(Path.home() / 'Movies')
    return str(Path(movies) / FOLDER_NAME)


def clean_part(text, fallback=''):
    """去掉文件名非法字符（含下划线、波浪线，保证文件名可无歧义解析）与控制字符。"""
    value = _ILLEGAL.sub('', str(text or '')).strip().strip('.')
    return value or fallback


@dataclass(frozen=True)
class RecordingSpec:
    directory: str
    name: str = ''
    place: str = ''
    guard: object = field(default=None, compare=False)   # DiskGuard（不参与相等比较）


def build_path(spec, started, exists=os.path.exists):
    """`目录/YYYY-MM-DD/YYYYMMDD-HHMMSS_姓名_位置.mp4`，同名追加 ~1、~2。"""
    folder = Path(spec.directory) / started.strftime('%Y-%m-%d')
    stem = f"{started.strftime('%Y%m%d-%H%M%S')}_{clean_part(spec.name, '未知')}_{clean_part(spec.place, '未知位置')}"
    path, n = folder / (stem + '.mp4'), 0
    while exists(path):
        n += 1
        path = folder / f'{stem}~{n}.mp4'
    return path


def parse_name(filename):
    """从文件名解析 (开始时间, 姓名, 位置)；不符合命名规则返回 None（兼容旧的 -N 重名后缀）。"""
    match = _NAME.fullmatch(filename)
    if not match:
        return None
    try:
        started = datetime.strptime(match.group(1), '%Y%m%d-%H%M%S')
    except ValueError:
        return None
    return started, match.group(2), match.group(3)


class SpaceError(Exception):
    pass


def describe_error(exc):
    if isinstance(exc, SpaceError):
        return '磁盘空间不足'
    code = getattr(exc, 'errno', None)
    if code in (errno.ENOSPC, getattr(errno, 'EDQUOT', -1)):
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


@dataclass(frozen=True)
class VideoParams:
    """输入视频流参数的纯 Python 拷贝：在解码线程里（输入仍有效时）读取，写盘线程只用拷贝建流，
    之后绝不再触碰输入流对象。"""
    codec: str
    width: int
    height: int
    time_base: Fraction
    rate: Fraction
    pix_fmt: str = 'yuv420p'
    extradata: bytes = b''


def annexb_parameter_sets(data):
    """从 Annex-B 的 H.264 关键帧包里取出 SPS(7)/PPS(8)，以 Annex-B 形式拼成 extradata；没有则返回空。"""
    starts = [m.start() for m in re.finditer(b'\x00\x00\x01', data)]
    out = []
    for i, start in enumerate(starts):
        nal = data[start + 3:(starts[i + 1] if i + 1 < len(starts) else len(data))].rstrip(b'\x00')
        if nal and nal[0] & 0x1f in (7, 8):
            out.append(b'\x00\x00\x00\x01' + nal)
    return b''.join(out)


class RecordingSink:
    """一个 MP4 文件。只能在写盘线程里使用；文件头在收到第一个包（关键帧）时才写。"""

    def __init__(self, path, params, has_audio=False):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with _active_lock:
            _active.add(self.path)
        self.container = None
        self.muxed = 0
        try:
            self.container = _open_output(str(self.path), 'w', format='mp4',
                                          options={'movflags': 'frag_keyframe+empty_moov'})
            self.video = self.container.add_stream(params.codec, rate=params.rate)
            context = self.video.codec_context
            context.width, context.height, context.pix_fmt = params.width, params.height, params.pix_fmt
            context.time_base = params.time_base
            if params.extradata:
                context.extradata = params.extradata
            self.audio = self.resampler = None
            if has_audio:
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
        self.muxed += 1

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
            if self.muxed == 0:
                try:
                    self.path.unlink()   # 没写进任何画面的空文件/残缺文件不保留
                except OSError:
                    pass


def _nearest_existing(path):
    path = Path(path)
    while not path.exists() and path.parent != path:
        path = path.parent
    return path


def default_free(path):
    return shutil.disk_usage(_nearest_existing(path)).free


def ensure_space(directory, min_free=MIN_FREE_BYTES, free_func=default_free, protected=()):
    """剩余空间不足 min_free 时从最旧的录像开始删，直到恢复；只删符合命名规则的文件，不删正在写入的。

    先算“当前剩余 + 可删录像总大小”：即使全删也不够就一个都不删（避免白白删光历史录像），直接返回 False。"""
    protected = {Path(p) for p in protected} | active_paths()
    try:
        free = free_func(directory)
    except OSError:
        return True   # 查询不到剩余空间时不阻止录像
    if free >= min_free:
        return True
    rows = [r for r in sorted(list_recordings(directory), key=lambda r: (r['started'], r['path']))
            if Path(r['path']) not in protected]
    if free + sum(r['size'] for r in rows) < min_free:
        return False
    for row in rows:
        try:
            os.remove(row['path'])
        except OSError as exc:
            log.warning('清理最旧录像失败：%s', type(exc).__name__)
            continue
        free = free_func(directory)
        if free >= min_free:
            return True
    return free >= min_free


class DiskGuard:
    """空间策略的共享状态：开始新文件前与定时调用 ensure；状态变化时通知界面。"""

    def __init__(self, min_free=MIN_FREE_BYTES, free_func=default_free, on_change=None):
        self.min_free, self.free_func, self.on_change = min_free, free_func, on_change
        self.paused = False
        self._lock = threading.Lock()

    def ensure(self, directory):
        with self._lock:
            ok = ensure_space(directory, self.min_free, self.free_func)
            changed = (not ok) != self.paused
            self.paused = not ok
        if changed and self.on_change is not None:
            try:
                self.on_change(self.paused)
            except Exception:
                pass
        return ok


class RecordingWriter(threading.Thread):
    """写盘线程：独占 av 容器；解码线程只往有界队列放包。

    队列条目 (kind, segment, payload)；segment <= abort_upto 的条目直接丢弃。"""

    def __init__(self, notify, active, maxsize=QUEUE_MAX):
        super().__init__(daemon=True, name='bedside-recording')
        self.q = queue.Queue(maxsize)
        self.notify, self.active = notify, active
        self._abort_upto = 0
        self.halt = False
        self.muxed_segment = 0
        self._failure = None
        self._lock = threading.Lock()
        self.sink = None
        self.sink_segment = 0

    def submit(self, item):
        try:
            self.q.put_nowait(item)
            return True
        except queue.Full:
            return False

    @property
    def abort_upto(self):
        with self._lock:
            return self._abort_upto

    def abort(self, segment):
        with self._lock:   # 解码线程与写盘线程都会改：读-改-写必须在锁内
            self._abort_upto = max(self._abort_upto, segment)

    def take_failure(self):
        with self._lock:
            failure, self._failure = self._failure, None
        return failure

    def stop(self, timeout=CLOSE_TIMEOUT):
        """请求收尾并限时等待；超时后线程（daemon）自行继续，不阻塞退出。"""
        try:
            self.q.put(('stop', 0, None), timeout=1.0)
        except queue.Full:
            self.halt = True
        if self.is_alive():
            self.join(timeout)
            if self.is_alive():
                self.halt = True

    def _emit_active(self, value):
        try:
            self.active(value)
        except Exception:
            pass

    def _close_sink(self):
        sink, self.sink = self.sink, None
        if sink is not None:
            sink.close()
            self._emit_active(False)

    def _close_if_aborted(self):
        if self.sink is not None and self.sink_segment <= self.abort_upto:
            self._close_sink()

    def _fail(self, segment, exc):
        self.abort(segment)
        space = isinstance(exc, SpaceError) or describe_error(exc) == '磁盘空间不足'
        text = SPACE_TEXT if space else '录像失败：' + describe_error(exc)
        log.warning('录像已停止：%s（%s）', text, type(exc).__name__)
        try:
            self._close_sink()
        except Exception:
            self.sink = None
        with self._lock:
            self._failure = ('space' if space else 'fatal', text, segment)
        try:
            self.notify(text)
        except Exception:
            pass

    def run(self):
        while True:
            try:
                kind, segment, payload = self.q.get(timeout=0.5)
            except queue.Empty:
                if self.halt:
                    break
                self._close_if_aborted()
                continue
            if kind == 'stop' or self.halt:
                break
            self._close_if_aborted()
            if segment <= self.abort_upto:
                continue
            try:
                if kind == 'open':
                    spec, started, params, has_audio = payload
                    self._close_sink()   # 新文件前先收尾上一个，避免句柄泄漏/写入中集合残留
                    if spec.guard is not None and not spec.guard.ensure(spec.directory):
                        raise SpaceError()
                    self.sink = RecordingSink(build_path(spec, started), params, has_audio)
                    self.sink_segment = segment
                elif kind == 'video' and self.sink is not None:
                    self.sink.write_video(payload)
                    if self.sink.muxed == 1 and self.muxed_segment != segment:
                        self.muxed_segment = segment
                        self._emit_active(True)
                elif kind == 'audio' and self.sink is not None:
                    self.sink.write_audio(payload)
                elif kind == 'end':
                    self._close_sink()
            except Exception as exc:
                self._fail(segment, exc)
        try:
            self._close_sink()
        except Exception:
            pass


class RecordingSession:
    """解码线程内的录像调度：期望状态、关键帧起点、分段/时间戳跳变切文件、异常隔离。

    只做轻量判断并把包交给写盘线程，磁盘 I/O 不在解码线程里发生。"""

    def __init__(self, video, audio, get_spec, on_error, max_seconds=SEGMENT_SECONDS,
                 clock=time.monotonic, now=datetime.now, on_active=None, queue_max=QUEUE_MAX):
        self.video_stream, self.audio_stream = video, audio
        self.get_spec, self.on_error = get_spec, on_error
        self.on_active = on_active or (lambda _v: None)
        self.max_seconds, self.clock, self.now, self.queue_max = max_seconds, clock, now, queue_max
        self.writer = None
        self._annexb, self._bsf = None, None
        self.segment = self.active_segment = 0
        self.opened_at = 0.0
        self.last_t = None
        self.generation = None
        self.failed = False
        self.retry_at = 0.0
        self.wait_since = None
        self.noted = False

    # ---- 内部 ----
    def _note(self, text):
        self.noted = True
        try:
            self.on_error(text)
        except Exception:
            pass

    def _clear_note(self):
        if self.noted:
            self.noted = False
            try:
                self.on_error('')
            except Exception:
                pass

    def _ensure_writer(self):
        if self.writer is None:
            self.writer = RecordingWriter(self.on_error, self.on_active, self.queue_max)
            self.writer.start()
        return self.writer

    def _end_segment(self):
        segment, self.active_segment, self.last_t = self.active_segment, 0, None
        if segment and self.writer is not None and not self.writer.submit(('end', segment, None)):
            self.writer.abort(segment)

    def _send(self, kind, payload):
        if not self.active_segment:
            return
        if not self.writer.submit((kind, self.active_segment, payload)):
            self.writer.abort(self.active_segment)
            self.active_segment = 0
            self.last_t = None
            self._note('录像写入过慢，已跳过一段')

    def _poll_writer(self):
        if self.writer is None:
            return
        failure = self.writer.take_failure()
        if failure:
            kind, _text, segment = failure
            self.noted = True
            if segment == self.active_segment:
                self.active_segment, self.last_t = 0, None
            if kind == 'space':
                self.retry_at = self.clock() + SPACE_RETRY
            else:
                self.failed = True
        elif self.noted and self.active_segment and self.writer.muxed_segment == self.active_segment:
            self._clear_note()

    @staticmethod
    def _time(packet):
        stamp = packet.dts if packet.dts is not None else packet.pts
        if stamp is None or packet.time_base is None:
            return None
        return float(stamp * packet.time_base)

    # ---- 对外 ----
    def _capture(self, packet, size):
        """在解码线程里（输入流仍有效）拷贝建流所需参数；缺 extradata/宽高时返回 None，等下一个关键帧。

        床旁屏的 SDP 没有 sprop-parameter-sets，SPS/PPS 只在关键帧里，探测窗口内常拿不到。"""
        context = self.video_stream.codec_context
        width, height = size if size else (context.width or 0, context.height or 0)
        if not width or not height:
            return None
        name = context.name
        extradata = bytes(context.extradata) if context.extradata else b''
        if name == 'h264':
            # 写盘端只认 Annex-B 形式的 SPS/PPS：优先取关键帧包里带的，其次取同为 Annex-B 形式的流参数。
            keyed = annexb_parameter_sets(bytes(packet))
            extradata = keyed or (extradata if extradata.startswith((b'\x00\x00\x01', b'\x00\x00\x00\x01')) else b'')
            if not extradata:
                return None
        stream = self.video_stream
        rate = stream.average_rate or getattr(stream, 'guessed_rate', None) or Fraction(25)
        return VideoParams(name, int(width), int(height), Fraction(1, 90000),
                           Fraction(rate), str(context.pix_fmt or 'yuv420p'), extradata)

    def _waiting(self):
        now = self.clock()
        if self.wait_since is None:
            self.wait_since = now
        elif now - self.wait_since >= KEYFRAME_WAIT and not self.noted:
            self._note('录像等待关键帧')

    def _to_annexb(self, packet):
        """H.264 统一成 Annex-B 再交给写盘线程（AVCC 形式的包在解码线程里用 bsf 转换；RTSP 本来就是 Annex-B）。"""
        if self.video_stream.codec_context.name != 'h264':
            return [packet]
        if self._annexb is None:
            head = bytes(packet)[:4]
            self._annexb = head.startswith(b'\x00\x00\x01') or head == b'\x00\x00\x00\x01'
        if self._annexb:
            return [packet]
        if self._bsf is None:
            from av.bitstream import BitStreamFilterContext
            self._bsf = BitStreamFilterContext('h264_mp4toannexb', self.video_stream)
        return self._bsf.filter(packet)

    def video(self, packet, size=None):
        generation, spec = self.get_spec()
        if generation != self.generation:
            self.generation, self.failed, self.retry_at, self.wait_since = generation, False, 0.0, None
            self._end_segment()
        self._poll_writer()
        if spec is None or self.failed or packet.size == 0:
            return
        try:
            converted = self._to_annexb(packet)
        except Exception as exc:
            self.failed = True
            self._note('录像失败：' + describe_error(exc))
            return
        for item in converted:
            self._video(item, spec, size)

    def _video(self, packet, spec, size):
        t = self._time(packet)
        if t is None:
            return
        if self.active_segment:
            if self.last_t is not None and (t < self.last_t - 1e-6 or t - self.last_t > JUMP_SECONDS):
                self._end_segment()          # 时间戳跳变：切新文件，从下一个（或本次的）关键帧开始
            elif packet.is_keyframe and self.clock() - self.opened_at >= self.max_seconds:
                self._end_segment()          # 满 30 分钟：等到关键帧再切，并以它作为新文件首包
        if not self.active_segment:
            if not packet.is_keyframe:
                self._waiting()
                return
            if self.clock() < self.retry_at:
                return
            params = self._capture(packet, size)
            if params is None:
                self._waiting()   # 关键帧里还没有可用的参数集/宽高
                return
            self.wait_since = None
            self.segment += 1
            self.active_segment, self.opened_at = self.segment, self.clock()
            self._ensure_writer()
            self._send('open', (spec, self.now(), params, self.audio_stream is not None))
            if not self.active_segment:
                return
        self.last_t = t
        self._send('video', packet)

    def audio(self, frame):
        if self.active_segment and not self.failed:
            self._send('audio', frame)

    def close(self):
        self._end_segment()
        if self.writer is not None:
            self.writer.stop()
            self.writer = None


def _date_folders(root):
    try:
        entries = [e for e in os.scandir(root) if _DATE_DIR.fullmatch(e.name) and e.is_dir(follow_symlinks=False)]
    except OSError:
        return []
    result = []
    for entry in entries:
        try:
            result.append((datetime.strptime(entry.name, '%Y-%m-%d').date(), entry))
        except ValueError:
            continue
    return result


def cleanup_old(directory, retention_days, now=None, protected=(), dry_run=False):
    """删除保存目录里超过保留天数、且文件名符合命名规则的 .mp4；返回（将）删除的文件数。

    只删日期早于保留期限的日期子目录，且仅在其中已无文件时；今天和保留期内的目录、正在写入的文件
    所在目录都不会被删。不跟随符号链接，不动其他任何文件。"""
    now = now or datetime.now()
    cutoff = now - timedelta(days=max(1, int(retention_days)))
    protected = {Path(p) for p in protected} | active_paths()
    busy = {p.parent for p in protected}
    removed = 0
    for day, folder in _date_folders(directory):
        try:
            entries = list(os.scandir(folder.path))
        except OSError:
            continue
        for entry in entries:
            parsed = parse_name(entry.name)
            if parsed is None or not entry.is_file(follow_symlinks=False) or Path(entry.path) in protected:
                continue
            if parsed[0] < cutoff:
                if dry_run:
                    removed += 1
                    continue
                try:
                    os.remove(entry.path)
                    removed += 1
                except OSError as exc:
                    log.warning('清理旧录像失败：%s', type(exc).__name__)
        if not dry_run and day < cutoff.date() and Path(folder.path) not in busy:
            try:
                os.rmdir(folder.path)   # 仅当目录已空才会成功
            except OSError:
                pass
    return removed


def list_recordings(directory):
    """列出保存目录中符合命名规则的非空录像：[dict(path, started, name, place, size)]，按时间倒序。"""
    rows = []
    for _day, folder in _date_folders(directory):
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
            if size <= 0:
                continue
            rows.append(dict(path=entry.path, started=parsed[0], name=parsed[1], place=parsed[2], size=size))
    rows.sort(key=lambda r: (r['started'], r['path']), reverse=True)
    return rows
