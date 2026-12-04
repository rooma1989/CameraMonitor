"""授权RTSP/TCP画面及可选声音；默认不请求音轨，所有媒体仅保留有界内存。"""
from __future__ import annotations

import time
import av
from PySide6.QtGui import QImage
from PySide6.QtCore import Signal
from .audio import PcmBuffer
from camera_monitor.playback import Decoder
from camera_monitor.live_edge import LiveEdge


def live_options(listen=False):
    return {'rtsp_transport': 'tcp', 'allowed_media_types': 'video+audio' if listen else 'video', 'rw_timeout': '2500000',
            'probesize': '500000', 'analyzeduration': '300000', 'max_delay': '200000',
            'reorder_queue_size': '0'}


class BedsideDecoder(Decoder):
    audio_state = Signal(str)

    def __init__(self, *args, listen=False, **kwargs):
        super().__init__(*args, **kwargs)
        self.listen = listen
        self.pcm = PcmBuffer()

    def _frames(self, source, video, audio):
        if audio is None:
            # Preserve the verified video-only decode path for muted/old devices.
            yield from source.decode(video)
            return
        resampler = av.AudioResampler(format='s16', layout='mono', rate=16000)
        audio_ready = False
        for packet in source.demux(video, audio):
            if self.cancel.is_set():
                return
            if packet.stream.type == 'video':
                yield from packet.decode()
            elif resampler is not None:
                try:
                    for sample in packet.decode():
                        for pcm in resampler.resample(sample):
                            self.pcm.push(bytes(pcm.planes[0])[:pcm.samples * 2])
                            if not audio_ready:
                                audio_ready = True
                                self.audio_state.emit('playing')
                except Exception:
                    self.pcm.clear()
                    self.audio_state.emit('unavailable')
                    resampler = None

    def run(self):
        edge = LiveEdge(enter=.5, leave=.2, resync_after=2.0)
        try:
            while not self.cancel.is_set():
                auth_failed = False
                edge.resynced()
                try:
                    self.pcm.clear()
                    with av.open(self._url, options=live_options(self.listen), timeout=(3.0, 2.5)) as source:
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
                        for frame in self._frames(source, video, audio):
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
                except (av.error.HTTPUnauthorizedError, av.error.HTTPForbiddenError):
                    auth_failed = True
                    with self._lock:
                        self._frame = None
                    self.error.emit('视频授权正在更新，请稍候重试。')
                except Exception:
                    # FFmpeg 异常中可能含带密码URL，绝不向界面或日志透传。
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
                self.recovering.emit('画面暂时中断，正在重新连接…')
                if self.cancel.wait(3):
                    return
        finally:
            self.pcm.close()
            self._url = ''
