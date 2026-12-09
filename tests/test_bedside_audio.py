"""Real PCM bounds and decoding; the network and speaker device are isolated."""
import os
os.environ.setdefault('QT_QPA_PLATFORM','offscreen')
import unittest,tempfile
from fractions import Fraction
from unittest.mock import patch
import av
from bedside_monitor.audio import PcmBuffer
from bedside_monitor.video import BedsideDecoder, live_options
from PySide6.QtCore import QObject,Signal
from test_bedside_ui import APP
from test_bedside_audit_fixes import UiFixture
from test_bedside_monitor import claim

class PcmBufferTests(unittest.TestCase):
    def test_backpressure_keeps_recent_complete_samples_and_clear_removes_audio(self):
        q=PcmBuffer(capacity=8);q.push(bytes(range(6)));q.push(bytes(range(6,12)))
        self.assertEqual(q.read(6),bytes(range(4,10)))
        self.assertEqual(q.read(8),bytes(range(10,12)))
        q.push(b'\x01\x00'*8);self.assertEqual(q.read(100),b'\x01\x00'*4)
        q.push(b'\x01\x00');q.clear();self.assertEqual(q.read(100),b'')
    def test_odd_chunks_do_not_split_pcm_samples(self):
        q=PcmBuffer(capacity=8)
        with self.assertRaises(ValueError):q.push(b'x')
        q.push(b'abcd');self.assertEqual(q.read(3),b'ab');self.assertEqual(q.read(8),b'cd')

class AudioDecodeTests(unittest.TestCase):
    def test_audio_requires_explicit_listen_and_decodes_real_pcm(self):
        self.assertEqual(live_options()['allowed_media_types'],'video')
        self.assertEqual(live_options(True)['allowed_media_types'],'video+audio')
        with tempfile.TemporaryDirectory() as d:
            path=d+'/av.mkv'
            with av.open(path,'w') as out:
                v=out.add_stream('libx264',rate=10);v.width=160;v.height=90;v.pix_fmt='yuv420p';v.options={'tune':'zerolatency','bf':'0'}
                a=out.add_stream('pcm_s16le',rate=16000);a.layout='mono'
                for i in range(10):
                    f=av.VideoFrame(160,90,'yuv420p');f.pts=i
                    for p in f.planes:p.update(bytes([90])*p.buffer_size)
                    for packet in v.encode(f):out.mux(packet)
                    for j in range(5):
                        f=av.AudioFrame(format='s16',layout='mono',samples=320);f.sample_rate=16000;f.time_base=Fraction(1,16000);f.pts=(i*5+j)*320
                        f.planes[0].update(b'\x34\x12'*320)
                        for packet in a.encode(f):out.mux(packet)
                for stream in (v,a):
                    for packet in stream.encode():out.mux(packet)
            real_open=av.open;options=[];received=[]
            def local(_url,**kwargs):options.append(kwargs['options']);return real_open(path)
            decoder=BedsideDecoder('rtsp://user:DoNotLog@192.0.2.1/live',listen=True)
            def audio(state):
                if state=='playing':received.append(decoder.pcm.read(640));decoder.cancel.set()
            decoder.audio_state.connect(audio)
            with patch('bedside_monitor.video.av.open',side_effect=local):decoder.run()
            self.assertTrue(received);self.assertEqual(received[0],b'\x34\x12'*320)
            self.assertEqual(options[0]['allowed_media_types'],'video+audio')
            self.assertEqual(decoder._url,'');self.assertEqual(decoder.pcm.read(10000),b'')

class SingleListenerTests(UiFixture):
    def test_selecting_another_bed_mutes_first_and_stop_video_cancels_listening(self):
        class Output(QObject):
            error=Signal(str)
            def __init__(self,*_):super().__init__()
            def start(self):return True
            def stop(self):pass
            def write_from(self,_):pass
        with patch('bedside_monitor.app.AudioOutput',Output):
            self.login_and_play();self.c._claims([claim(),claim(id=8,claim_id=8,bed_id=11)])
            self.window.open_alarm_bed(11)
            self.window.toggle_listen(7);APP.processEvents();self.assertTrue(self.window.tiles[7].want_audio)
            self.window.toggle_listen(8);APP.processEvents()
            self.assertFalse(self.window.tiles[7].want_audio);self.assertTrue(self.window.tiles[8].want_audio)
            self.window.tiles[8].toggle_video();APP.processEvents();self.assertFalse(self.window.tiles[8].want_audio)

class AudioOutputFormatTests(unittest.TestCase):
    def test_real_resampling_supports_default_stereo_float_speaker(self):
        from PySide6.QtCore import QBuffer,QIODevice
        from PySide6.QtMultimedia import QAudioFormat
        from bedside_monitor.audio import QtAudio
        from bedside_monitor.audio import AudioOutput
        import array
        fmt=QAudioFormat();fmt.setSampleRate(48000);fmt.setChannelCount(2);fmt.setSampleFormat(QAudioFormat.SampleFormat.Float)
        class Device:
            def isNull(self):return False
            def isFormatSupported(self,_):return False
            def preferredFormat(self):return fmt
        class Sink(QObject):
            stateChanged=Signal(object)
            def __init__(self,*_):
                super().__init__();self.io=QBuffer();self.io.open(QIODevice.OpenModeFlag.WriteOnly)
            def setBufferSize(self,_):pass
            def start(self):return self.io
            def error(self):return QtAudio.Error.NoError
            def bytesFree(self):return 38400
            def reset(self):self.io.buffer().clear()
        with patch('bedside_monitor.audio.QMediaDevices.defaultAudioOutput',return_value=Device()),patch('bedside_monitor.audio.QAudioSink',Sink):
            output=AudioOutput();self.assertTrue(output.start());q=PcmBuffer();q.push(b'\x34\x12'*320)
            output.write_from(q);values=array.array('f',bytes(output.device.data()))
            self.assertGreater(len(values),1000)
            self.assertTrue(all(.05 < x < .2 for x in values[100:]))
            self.assertTrue(all(abs(values[i]-values[i+1])<.0001 for i in range(100,len(values)-1,2)))
            output.stop();self.assertIsNone(output.sink);self.assertIsNone(output.device)
