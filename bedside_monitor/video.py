"""授权RTSP/TCP画面及可选声音；默认不请求音轨，所有媒体仅保留有界内存。"""
from __future__ import annotations

import threading
import time
import logging
import av
from PySide6.QtGui import QImage
from PySide6.QtCore import Signal
from .audio import PcmBuffer
from .recording import RecordingSession
from camera_monitor.playback import Decoder
from camera_monitor.live_edge import LiveEdge


KEYFRAME_WAIT = 8.0    # 首帧出来之前，最多容忍多久的解码错误（从 GOP 中间接入）
STALL_SECONDS = 3.0    # 出过帧之后，持续解码错误超过这么久就重连
logger = logging.getLogger(__name__)


def live_options(listen=False):
    return {'rtsp_transport': 'tcp', 'allowed_media_types': 'video+audio' if listen else 'video', 'rw_timeout': '2500000',
            'probesize': '500000', 'analyzeduration': '300000', 'max_delay': '200000',
            'reorder_queue_size': '0'}


class BedsideDecoder(Decoder):
    audio_state = Signal(str)
    recording_state = Signal(str)   # 录像状态提示（失败/暂停等简短中文），空串表示已恢复
    recording_active = Signal(bool)  # 当前是否正在写录像文件

    def __init__(self, *args, listen=False, **kwargs):
        super().__init__(*args, **kwargs)
        self.listen = listen
        self._rec_lock = threading.Lock()
        self._rec_spec, self._rec_gen = None, 0
        self.pcm = PcmBuffer()

    def set_recording(self, spec):
        """UI 线程调用：只登记期望的录像状态（RecordingSpec 或 None），文件操作都在解码线程里做。"""
        with self._rec_lock:
            if spec != self._rec_spec:
                self._rec_spec = spec
                self._rec_gen += 1

    def _recording_state(self):
        with self._rec_lock:
            return self._rec_gen, self._rec_spec

    def _recording_failed(self, text):
        self.recording_state.emit(text)

    def _frames(self, source, video, audio):
        # 始终按包读取再解码：录像开关随时生效，无需为开启录像而重连。
        session = RecordingSession(video, audio, self._recording_state, self._recording_failed,
                                   on_active=self.recording_active.emit)
        resampler = av.AudioResampler(format='s16', layout='mono', rate=16000) if audio is not None else None
        audio_ready = False
        bad_since, got_frame = None, False
        try:
            for packet in source.demux(*((video, audio) if audio is not None else (video,))):
                if self.cancel.is_set():
                    return
                if packet.stream.type == 'video':
                    try:
                        frames = packet.decode()
                    except av.error.InvalidDataError:
                        # 从 GOP 中间接入时到关键帧前的包解不出来：有限时间内跳过，不重连；
                        # 首帧前最多 KEYFRAME_WAIT 秒，出过帧后持续坏包超过 STALL_SECONDS 就抛出，走断开+重连。
                        frames = []
                        now = time.monotonic()
                        bad_since = now if bad_since is None else bad_since
                        if now - bad_since > (STALL_SECONDS if got_frame else KEYFRAME_WAIT):
                            raise
                    else:
                        if frames:
                            bad_since, got_frame = None, True
                    session.video(packet)   # 先解码再交给录像：写盘线程会改写包的时间戳
                    yield from frames
                elif resampler is not None:
                    try:
                        for sample in packet.decode():
                            for pcm in resampler.resample(sample):
                                self.pcm.push(bytes(pcm.planes[0])[:pcm.samples * 2])
                                if not audio_ready:
                                    audio_ready = True
                                    self.audio_state.emit('playing')
                            session.audio(sample)
                    except Exception:
                        self.pcm.clear()
                        self.audio_state.emit('unavailable')
                        resampler = None
        finally:
            session.close()

    def run(self):
        edge = LiveEdge(enter=.5, leave=.2, resync_after=2.0)
        try:
            while not self.cancel.is_set():
                auth_failed = False
                resync = opened = False
                recovery_text = '画面暂时中断，正在重新连接…'
                edge.resynced()
                try:
                    self.pcm.clear()
                    with av.open(self._url, options=live_options(self.listen), timeout=(3.0, 2.5)) as source:
                        opened = True
                        if not source.streams.video:
                            with self._lock:
                                self._frame = None
                            self.error.emit('床旁屏没有可用的视频画面。')
                            return
                        video = source.streams.video[0]
                        video.thread_type = 'SLICE'
                        video.codec_context.thread_count = 1
                        video.codec_context.flags |= av.codec.context.Flags.low_delay
                        audio = source.streams.audio[0] if self.listen and source.streams.audio else None
                        if self.listen and audio is None:
                            self.audio_state.emit('unavailable')
                        session_ready = resync = False
                        frames = self._frames(source, video, audio)
                        try:
                            for frame in frames:
                                if self.cancel.is_set():
                                    break
                                decision = edge.observe(time.monotonic(), frame.time)
                                video.codec_context.skip_frame = 'NONREF' if decision.skip_nonref else 'DEFAULT'
                                if decision.resync:
                                    resync = True
                                    break
                                if not decision.publish:
                                    continue
                                width = min(frame.width, self.max_width)
                                rgb = frame.reformat(width=width, height=max(1, round(frame.height * width / frame.width)), format='rgb24')
                                plane = rgb.planes[0]
                                image = QImage(bytes(plane), width, rgb.height, plane.line_size, QImage.Format.Format_RGB888).copy()
                                with self._lock:
                                    self._frame = image
                                if not session_ready:
                                    self.received = session_ready = True
                                    self.ready.emit('实时画面')
                        finally:
                            frames.close()   # 保证录像文件在断流/停止时被收尾
                except (av.error.HTTPUnauthorizedError, av.error.HTTPForbiddenError):
                    auth_failed = True
                    with self._lock:
                        self._frame = None
                    self.error.emit('视频授权正在更新，请稍候重试。')
                except Exception as failure:
                    # FFmpeg 异常中可能含带密码URL，绝不向界面或日志透传。
                    code = getattr(failure, 'errno', None)
                    logger.warning('视频连接异常：type=%s errno=%s opened=%s listen=%s',
                                   type(failure).__name__, code if isinstance(code, int) else None, opened, self.listen)
                    if not opened:
                        recovery_text = '无法连接床旁屏视频服务，请检查局域网与设备视频状态，正在重试…'
                    if self.listen:
                        self.audio_state.emit('unavailable')
                if self.cancel.is_set() or auth_failed:
                    return
                if self.listen and not resync:
                    self.listen = False
                    self.audio_state.emit('unavailable')
                self.pcm.clear()
                self.audio_state.emit('interrupted')
                with self._lock:
                    self._frame = None
                self.recovering.emit(recovery_text)
                if self.cancel.wait(3):
                    return
        finally:
            self.pcm.close()
            self._url = ''
