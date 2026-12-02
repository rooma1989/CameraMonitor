"""只解视频，强制 RTSP/TCP，有限探测窗口（不代表端到端延迟）；复用原播放器的最新帧与追帧策略。"""
from __future__ import annotations

import time
import av
from PySide6.QtGui import QImage
from camera_monitor.playback import Decoder
from camera_monitor.live_edge import LiveEdge


def live_options():
    return {'rtsp_transport': 'tcp', 'allowed_media_types': 'video', 'rw_timeout': '2500000',
            'probesize': '500000', 'analyzeduration': '300000', 'max_delay': '200000',
            'reorder_queue_size': '0'}


class BedsideDecoder(Decoder):
    def run(self):
        edge = LiveEdge(enter=.5, leave=.2, resync_after=2.0)
        try:
            while not self.cancel.is_set():
                auth_failed = False
                edge.resynced()
                try:
                    with av.open(self._url, options=live_options(), timeout=(3.0, 2.5)) as source:
                        if not source.streams.video:
                            with self._lock:
                                self._frame = None
                            self.error.emit('床旁屏没有可用的视频画面。')
                            return
                        video = source.streams.video[0]
                        video.thread_type = 'SLICE'
                        video.codec_context.thread_count = 1
                        video.codec_context.flags |= av.codec.context.Flags.low_delay
                        session_ready = False
                        for frame in source.decode(video):
                            if self.cancel.is_set():
                                break
                            decision = edge.observe(time.monotonic(), frame.time)
                            video.codec_context.skip_frame = 'NONREF' if decision.skip_nonref else 'DEFAULT'
                            if decision.resync:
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
                                self.ready.emit('实时画面 · 无音频')
                except (av.error.HTTPUnauthorizedError, av.error.HTTPForbiddenError):
                    auth_failed = True
                    with self._lock:
                        self._frame = None
                    self.error.emit('视频授权正在更新，请稍候重试。')
                except Exception:
                    # FFmpeg 异常中可能含带密码URL，绝不向界面或日志透传。
                    pass
                if self.cancel.is_set() or auth_failed:
                    return
                with self._lock:
                    self._frame = None
                self.recovering.emit('画面暂时中断，正在重新连接…')
                if self.cancel.wait(3):
                    return
        finally:
            self._url = ''
