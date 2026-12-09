"""Adversarial review regressions for code switching and live-audio lifetime."""
import os
os.environ.setdefault('QT_QPA_PLATFORM','offscreen')
import unittest,tempfile
from unittest.mock import patch
from fractions import Fraction
import av
from PySide6.QtCore import QObject,Signal,QBuffer,QIODevice
from PySide6.QtWidgets import QMessageBox
from PySide6.QtMultimedia import QAudioFormat
from bedside_monitor.audio import QtAudio
from test_bedside_audit_fixes import ControllerFixture,UiFixture,APP
from test_bedside_ui import PreviewDecoder
from test_bedside_monitor import claim
from bedside_monitor.audio import PcmBuffer
from bedside_monitor.video import BedsideDecoder

class LogoutReviewTests(ControllerFixture):
    def test_switch_clears_previous_institution_beds_and_profile(self):
        self.login();self.c.beds=[{'bed_id':10,'elder_name':'OLD INSTITUTION'}]
        self.c.logout();self.complete('logout',{})
        self.assertEqual(self.c.beds,[]);self.assertEqual(self.c.profile,{})
        self.assertEqual(self.c.local_ip,'')
        self.c.login('code-B');self.complete('login',{'token':'B','profile':{'id':2}})
        self.assertEqual(self.c.beds,[])
    def test_pending_logout_blocks_new_claim_and_clears_local_restore_immediately(self):
        self.login();self.c.logout()
        self.assertIsNone(self.store.load_session())
        self.c.claim({'bed_id':11,'device_ip':'192.0.2.1'})
        self.assertIsNone(self.tag('claim:11'))
    def test_close_waits_for_logout_release_and_never_restores_old_code(self):
        self.login();self.c.logout();tag=self.tag('logout');ready=[];self.c.exit_ready.connect(lambda:ready.append(True))
        self.c.shutdown();self.assertFalse(ready)
        self.worker.result.emit(tag,{})
        self.assertTrue(ready);self.assertIsNone(self.store.load_session())

class Output(QObject):
    error=Signal(str)
    def __init__(self,*_):super().__init__();self.active=False
    def start(self):self.active=True;return True
    def stop(self):self.active=False
    def write_from(self,_):pass

class UiAudioReviewTests(UiFixture):
    def arm(self):
        self.login_and_play();self.window.toggle_listen(7)
        for _ in range(3):APP.processEvents()
        tile=self.window.tiles[7];tile.decoder.pcm=PcmBuffer();tile.decoder.pcm.push(b'\x34\x12'*320)
        return tile
    def test_mute_fences_late_pcm_and_release_stops_sound_before_http_ack(self):
        with patch('bedside_monitor.app.AudioOutput',Output):
            t=self.arm();old=t.decoder.pcm;t.set_listening(False);old.push(b'\x34\x12'*320)
            self.assertEqual(old.read(10000),b'')
            t=self.arm();t.release();self.assertFalse(t.want_audio);self.assertFalse(t.audio_output.active)
            self.assertFalse(t.want_video)
    def test_release_all_stops_sound_before_http_ack(self):
        with patch('bedside_monitor.app.AudioOutput',Output):
            t=self.arm()
            with patch('bedside_monitor.app.QMessageBox.question',return_value=QMessageBox.StandardButton.Yes):self.window.release_all()
            self.assertFalse(t.want_audio);self.assertFalse(t.audio_output.active)
    def test_synchronous_speaker_open_error_does_not_create_two_decoders(self):
        created=[]
        class Decoder(PreviewDecoder):
            def __init__(self,*a,**k):super().__init__(*a,**k);created.append(self)
        class Device:
            def isNull(self):return False
            def isFormatSupported(self,_):return True
        class BrokenSink(QObject):
            stateChanged=Signal(object)
            def __init__(self,*_):super().__init__();self.io=QBuffer();self.io.open(QIODevice.OpenModeFlag.WriteOnly)
            def setBufferSize(self,_):pass
            def start(self):self.stateChanged.emit(QtAudio.State.StoppedState);return self.io
            def error(self):return QtAudio.Error.OpenError
            def reset(self):pass
        self.login_and_play();self.window.tiles[7].decoder_factory=Decoder
        with patch('bedside_monitor.audio.QMediaDevices.defaultAudioOutput',return_value=Device()),patch('bedside_monitor.audio.QAudioSink',BrokenSink):
            self.window.toggle_listen(7)
            for _ in range(5):APP.processEvents()
        try:self.assertEqual(sum(d.running for d in created),1)
        finally:
            for d in created:d.cancel.set()
        self.assertFalse(self.window.tiles[7].want_audio)
    def test_auto_ties_choose_fewer_scrolling_rows(self):
        self.login_and_play();self.c._claims([claim(status=0,grant_state='released')])
        self.c._claims([claim(id=100+i,claim_id=100+i,bed_id=100+i) for i in range(12)])
        for tile in self.window.tiles.values(): tile.play_video()
        self.window.resize(1440,900)
        for _ in range(3):APP.processEvents()
        rows=max(self.window.grid.getItemPosition(i)[0] for i in range(self.window.grid.count()))+1
        self.assertLessEqual(rows,4);self.assertLess(self.window.scroll.verticalScrollBar().maximum(),1000)

class EofReviewTests(unittest.TestCase):
    def test_clean_av_eof_signals_video_only_fallback(self):
        with tempfile.TemporaryDirectory() as folder:
            path=folder+'/eof.mkv'
            with av.open(path,'w') as out:
                v=out.add_stream('libx264',rate=10);v.width=32;v.height=32;v.pix_fmt='yuv420p'
                a=out.add_stream('pcm_s16le',rate=16000);a.layout='mono'
                f=av.VideoFrame(32,32,'yuv420p')
                for p in f.planes:p.update(bytes([90])*p.buffer_size)
                for packet in v.encode(f):out.mux(packet)
                f=av.AudioFrame(format='s16',layout='mono',samples=320);f.sample_rate=16000;f.planes[0].update(b'\x34\x12'*320)
                for packet in a.encode(f):out.mux(packet)
                for stream in (v,a):
                    for packet in stream.encode():out.mux(packet)
            real=av.open;d=BedsideDecoder('rtsp://invalid/live',listen=True);states=[]
            def state(value):
                states.append(value)
                if value=='unavailable':d.cancel.set()
            d.audio_state.connect(state)
            with patch('bedside_monitor.video.av.open',side_effect=lambda *_a,**_k:real(path)),patch.object(d.cancel,'wait',return_value=True):d.run()
            self.assertIn('unavailable',states)
