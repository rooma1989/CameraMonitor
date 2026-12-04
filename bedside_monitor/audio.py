"""Transient bounded PCM and GUI-thread output to the computer's default speaker."""
from __future__ import annotations
import threading
from fractions import Fraction
import av
from PySide6.QtCore import QObject, Signal
from PySide6.QtMultimedia import QAudioFormat, QAudioSink, QMediaDevices
try:
    from PySide6.QtMultimedia import QtAudio
except ImportError:  # The shipped Windows runtime is Qt 6.8.
    from PySide6.QtMultimedia import QAudio as QtAudio


class PcmBuffer:
    def __init__(self, capacity=6400):
        if capacity < 2 or capacity % 2:
            raise ValueError('PCM capacity must hold complete samples')
        self.capacity = capacity
        self._data = bytearray()
        self._closed = False
        self._lock = threading.Lock()

    def push(self, data):
        if len(data) % 2:
            raise ValueError('PCM input must contain complete samples')
        with self._lock:
            if self._closed:
                return False
            self._data.extend(data[-self.capacity:])
            if len(self._data) > self.capacity:
                del self._data[:-self.capacity]
            return True

    def read(self, maximum):
        with self._lock:
            size = min(len(self._data), max(0, int(maximum)) // 2 * 2)
            result = bytes(self._data[:size])
            del self._data[:size]
            return result

    def clear(self):
        with self._lock:
            self._data.clear()

    def close(self):
        with self._lock:
            self._closed = True
            self._data.clear()


class AudioOutput(QObject):
    error = Signal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.sink = self.device = self.resampler = None
        self.format = None
        self.samples = 0
        self.last_error = ''
        self._starting = False

    def start(self):
        if self.sink is not None:
            return True
        self.last_error = ''
        self._starting = True
        try:
            device = QMediaDevices.defaultAudioOutput()
            if device.isNull():
                self.last_error = '电脑没有可用的声音输出设备，画面继续显示。'
                return False
            fmt = QAudioFormat()
            fmt.setSampleRate(16000); fmt.setChannelCount(1)
            fmt.setSampleFormat(QAudioFormat.SampleFormat.Int16)
            if not device.isFormatSupported(fmt):
                fmt = device.preferredFormat()
            names = {QAudioFormat.SampleFormat.UInt8: 'u8', QAudioFormat.SampleFormat.Int16: 's16',
                     QAudioFormat.SampleFormat.Int32: 's32', QAudioFormat.SampleFormat.Float: 'flt'}
            if fmt.sampleFormat() not in names or not fmt.isValid():
                raise ValueError('Unsupported speaker format')
            channels = fmt.channelCount()
            layout = 'mono' if channels == 1 else 'stereo' if channels == 2 else f'{channels}c'
            self.resampler = av.AudioResampler(format=names[fmt.sampleFormat()], layout=layout, rate=fmt.sampleRate())
            self.samples = 0
            self.format = fmt
            sink = QAudioSink(device, fmt, self)
            self.sink = sink
            sink.setBufferSize(max(1024, fmt.bytesForDuration(100000)))
            sink.stateChanged.connect(lambda state: self._state(sink, state))
            self.device = sink.start()
            if self.device is None or sink.error() != QtAudio.Error.NoError:
                raise RuntimeError('Speaker unavailable')
            return True
        except Exception:
            self.last_error = '无法打开电脑扬声器，请检查系统声音设置；画面继续显示。'
            self.stop()
            return False
        finally:
            self._starting = False

    def _state(self, sink, state):
        if self._starting:
            return  # start() reports synchronous failures through its return value.
        if self.sink is sink and state == QtAudio.State.StoppedState and sink.error() != QtAudio.Error.NoError:
            self.stop()
            self.error.emit('声音输出已中断，请检查电脑扬声器；画面继续显示。')

    def stop(self):
        sink, self.sink = self.sink, None
        self.device = self.resampler = self.format = None
        if sink is not None:
            sink.reset()  # Discard pending sound, never drain old bedside audio on mute.
            sink.deleteLater()

    def write_from(self, source):
        if self.sink is None or self.device is None:
            return
        try:
            fmt = self.format
            samples = self.sink.bytesFree() // fmt.bytesPerFrame() * 16000 // fmt.sampleRate()
            pcm = source.read(min(6400, samples * 2))
            if not pcm:
                return
            frame = av.AudioFrame(format='s16', layout='mono', samples=len(pcm) // 2)
            frame.sample_rate = 16000; frame.time_base = Fraction(1, 16000); frame.pts = self.samples
            self.samples += frame.samples
            plane = frame.planes[0]
            plane.update(pcm + bytes(plane.buffer_size - len(pcm)))
            for output in self.resampler.resample(frame):
                data = bytes(output.planes[0])[:output.samples * fmt.bytesPerFrame()]
                if self.device.write(data) < 0:
                    raise RuntimeError('Speaker write failed')
        except Exception:
            self.stop()
            self.error.emit('声音输出暂不可用，画面继续显示。')
