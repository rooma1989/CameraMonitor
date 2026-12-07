"""0.1.6：左侧卡片排版与“被他人调取”、报警结束保留提示、本机录像与录像历史。"""
import os
os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
import errno
import tempfile
import time
import unittest
from datetime import datetime, date, timedelta
from pathlib import Path
from unittest.mock import patch
import av
from PySide6.QtCore import Qt, QObject, Signal
from PySide6.QtWidgets import QApplication
from bedside_monitor import recording
from bedside_monitor.api import ApiError
from bedside_monitor.app import card_title, place_label, KEEP_SECONDS
from bedside_monitor.history import HistoryDialog, filter_recordings, FilePlayer
from bedside_monitor.recording import RecordingSpec, RecordingSession, RecordingSink, build_path, parse_name, cleanup_old
from bedside_monitor.residents import identity_line, occupied_text
from bedside_monitor.video import BedsideDecoder
import test_bedside_ui as fixtures
from test_bedside_attention import snapshot, event, TestAudioOutput
from test_bedside_monitor import claim

APP = QApplication.instance() or QApplication([])
OCC = int(Qt.ItemDataRole.UserRole) + 4


# ---------- 需求1：左侧卡片 ----------
class CardTextTests(unittest.TestCase):
    bed = {'bed_id': 1, 'build_name': '养老实验室', 'floor_name': '2层', 'room_name': '209', 'bed_name': '1床',
           'resident': {'name': '张嘉骏', 'gender_text': '男', 'age': 24}}

    def test_first_line_drops_building_and_keeps_floor_rule(self):
        self.assertEqual(card_title(self.bed), '2F · 209 · 1床')
        self.assertEqual(card_title(dict(self.bed, floor_name='3')), '3F · 209 · 1床')
        self.assertEqual(card_title(dict(self.bed, floor_name='B1')), 'B1 · 209 · 1床')
        self.assertNotIn('养老实验室', card_title(self.bed))

    def test_name_gender_age_on_one_line_and_missing_parts_are_omitted(self):
        self.assertEqual(identity_line(self.bed), '张嘉骏 · 男 · 24岁')
        self.assertEqual(identity_line({'resident': {'name': '张嘉骏', 'age': 24}}), '张嘉骏 · 24岁')
        self.assertEqual(identity_line({'resident': {'name': '张嘉骏', 'gender_text': '男'}}), '张嘉骏 · 男')
        self.assertEqual(identity_line({'resident': {'gender_text': '女', 'age': 80}}), '女 · 80岁')
        self.assertEqual(identity_line({'elder_name': '旧接口'}), '旧接口')
        self.assertEqual(identity_line({}), '未填写')

    def test_occupied_text_has_no_workstation_or_device_name(self):
        bed = dict(self.bed, claim={'state': 'other', 'profile_name': '三楼-护士电脑', 'device_name': 'SN-123'})
        self.assertEqual(occupied_text(bed), '张嘉骏老人床头屏被他人调取')
        self.assertEqual(occupied_text({'resident': {}}), '床头屏被他人调取')
        for secret in ('三楼', '电脑', 'SN-123'):
            self.assertNotIn(secret, occupied_text(bed))

    def test_place_label_for_file_names(self):
        self.assertEqual(place_label(self.bed), '2F-209-1床')


class CardWindowTests(unittest.TestCase):
    def setUp(self):
        fixtures.UiContracts.setUp(self)
    cleanup = fixtures.UiContracts.cleanup

    def item(self, bed_id):
        w = self.window
        return next(w.bed_list.item(i) for i in range(w.bed_list.count())
                    if (w.bed_list.item(i).data(Qt.ItemDataRole.UserRole) or {}).get('bed_id') == bed_id)

    def test_card_lines_and_tooltip_keep_full_location(self):
        item = self.item(10)
        lines = item.text().split('\n')
        self.assertEqual(lines[0], '2F · 201室 · 1床')
        self.assertNotIn('颐养楼', item.text())
        self.assertIn('颐养楼', item.toolTip())
        self.assertEqual(lines[1], '示例长者甲')
        self.assertTrue(lines[2].startswith('护理：'))
        # 右侧视频格子标题保持原样
        self.assertEqual(self.window.tiles[7].heading.text(), '201-1')
        self.assertIn('颐养楼', self.window.tiles[7].heading.toolTip())

    def test_occupied_line_shows_until_released_and_hides_workstation(self):
        w, c = self.window, self.controller
        item = self.item(13)
        self.assertEqual(item.data(OCC), '示例长者丁老人床头屏被他人调取')
        self.assertNotIn('三楼工作站', item.data(OCC))
        self.assertIsNone(self.item(10).data(OCC) or None)
        # 仍被占用：重绘多次一直在
        for _ in range(3):
            w.render_beds()
        self.assertTrue(self.item(13).data(OCC))
        # 占用解除：消失
        c.beds[3] = dict(c.beds[3], claim={'state': 'free'})
        w.render_beds()
        self.assertFalse(self.item(13).data(OCC))

    def test_occupied_without_resident_name(self):
        c = self.controller
        c.beds[3] = dict(c.beds[3], elder_name='')
        self.window.render_beds()
        self.assertEqual(self.item(13).data(OCC), '床头屏被他人调取')

    def test_failed_claim_marks_card_but_not_top_bars(self):
        w, c = self.window, self.controller
        free = self.item(12)
        self.assertFalse(free.data(OCC))
        c.claim_origin[12] = 'user'
        c._failure(self.tag(12), ApiError('BED_CLAIMED', 409, {'occupant': {'profile_name': '三楼-电脑'}}))
        APP.processEvents(); APP.processEvents()
        self.assertEqual(self.item(12).data(OCC), '示例长者丙老人床头屏被他人调取')
        self.assertTrue(w.notice.isHidden() and w.claim_bar.isHidden())
        self.assertNotIn('三楼', w.notice.text() + w.claim_notice.text())

    def tag(self, bed_id):
        tag = 'test-claim'
        self.controller.pending[tag] = dict(kind=f'claim:{bed_id}', epoch=self.controller.epoch)
        return tag

    def test_lost_claim_reclaim_blocked_by_other_shows_no_top_bar(self):
        w, c = self.window, self.controller
        c.lost_claims[7] = dict(bed_id=10, message='x', label='x')
        c.reclaim[10] = dict(attempts=0, next_at=0, cid=7, bed=dict(bed_id=10))
        c.claim_origin[10] = 'auto'
        c._failure(self.tag(10), ApiError('BED_CLAIMED', 409, {'occupant': {'profile_name': '三楼-电脑'}}))
        APP.processEvents()
        self.assertNotIn(7, c.lost_claims)
        self.assertTrue(w.claim_bar.isHidden())
        self.assertIn(10, c.occupied)


# ---------- 需求2：报警结束后保留提示 ----------
class KeepPromptTests(unittest.TestCase):
    def setUp(self):
        self.audio_patch = patch('bedside_monitor.app.AudioOutput', TestAudioOutput)
        self.audio_patch.start(); self.addCleanup(self.audio_patch.stop)
        fixtures.UiContracts.setUp(self)
        self.controller._claims([claim(), claim(id=8, claim_id=8, bed_id=11)], replace=True)
        APP.processEvents()
        self.t7, self.t8 = self.window.tiles[7], self.window.tiles[8]
        self.controller._alerts([], replace=True); APP.processEvents()   # 去掉预览夹具自带的报警
        for tile in (self.t7, self.t8):
            tile.cancel_keep_prompt()
    cleanup = fixtures.UiContracts.cleanup

    def send(self, *rows):
        self.controller._alerts(list(rows), replace=True); APP.processEvents()

    def end_alarm(self):
        self.send(snapshot(10, event()))
        self.assertTrue(self.t7.property('alarm'))
        self.send(snapshot(10))
        self.assertFalse(self.t7.property('alarm'))

    def test_prompt_text_countdown_and_keep(self):
        self.assertTrue(self.t7.want_video)
        self.end_alarm()
        self.assertFalse(self.t7.keep_bar.isHidden())
        self.assertEqual(self.t7.keep_label.text(), '报警已结束，是否保留该视频？15 秒后停止画面')
        self.assertEqual(KEEP_SECONDS, 15)
        for _ in range(5):
            self.t7.keep_tick()
        self.assertEqual(self.t7.keep_label.text(), '报警已结束，是否保留该视频？10 秒后停止画面')
        self.assertTrue(self.t7.want_video)
        self.t7.keep_button.click()
        self.assertTrue(self.t7.keep_bar.isHidden())
        self.assertFalse(self.t7.keep_timer.isActive())
        for _ in range(20):
            self.t7.keep_tick()
        self.assertTrue(self.t7.want_video)

    def test_timeout_stops_only_that_tile_and_keeps_claim_and_alarms(self):
        self.end_alarm()
        for _ in range(KEEP_SECONDS - 1):
            self.t7.keep_tick()
        self.assertTrue(self.t7.want_video)
        self.t7.keep_tick()
        self.assertFalse(self.t7.want_video)
        self.assertTrue(self.t7.keep_bar.isHidden())
        self.assertTrue(self.t8.want_video and self.t8.keep_bar.isHidden())
        self.assertIn(7, self.window.tiles)                       # 认领仍在
        self.assertEqual(self.t7.toggle.text(), '播放')
        self.send(snapshot(10, event()))                         # 下次报警自动恢复画面
        self.assertTrue(self.t7.want_video)

    def test_real_timer_drives_countdown(self):
        self.end_alarm()
        self.assertTrue(self.t7.keep_timer.isActive())
        self.assertEqual(self.t7.keep_timer.interval(), 1000)

    def test_new_alarm_cancels_prompt_without_stopping_video(self):
        self.end_alarm()
        self.send(snapshot(10, event('call', 2, 200)))
        self.assertTrue(self.t7.keep_bar.isHidden())
        self.assertFalse(self.t7.keep_timer.isActive())
        self.assertTrue(self.t7.want_video)

    def test_prompts_are_per_tile(self):
        self.send(snapshot(10, event()), snapshot(11, event('call', 2, 200)))
        self.send(snapshot(10), snapshot(11))
        self.assertFalse(self.t7.keep_bar.isHidden() or self.t8.keep_bar.isHidden())
        self.t7.keep_button.click()
        self.assertTrue(self.t7.keep_bar.isHidden()); self.assertFalse(self.t8.keep_bar.isHidden())

    def test_no_prompt_for_other_beds_or_when_video_already_stopped(self):
        self.send(snapshot(10, event()))
        self.t7.toggle_video()                                    # 报警期间护士自己停了画面
        self.assertFalse(self.t7.want_video)
        self.send(snapshot(10))
        self.assertTrue(self.t7.keep_bar.isHidden())
        self.assertTrue(self.t8.keep_bar.isHidden())

    def test_alarm_resumes_stopped_video(self):
        self.t7.toggle_video(); self.assertFalse(self.t7.want_video)
        self.send(snapshot(10, event()))
        self.assertTrue(self.t7.want_video)

    def test_release_retire_and_manual_toggle_clear_timer(self):
        self.end_alarm()
        self.t7.toggle_video()
        self.assertFalse(self.t7.keep_timer.isActive()); self.assertTrue(self.t7.keep_bar.isHidden())
        self.t7.toggle_video()
        self.end_alarm_again()
        self.controller._claims([claim(id=8, claim_id=8, bed_id=11)], replace=True); APP.processEvents()
        self.assertFalse(self.t7.keep_timer.isActive())

    def end_alarm_again(self):
        self.send(snapshot(10, event('call', 5, 500)))
        self.send(snapshot(10))
        self.assertTrue(self.t7.keep_timer.isActive())

    def test_focus_layout_still_restores(self):
        w = self.window; w.call_auto_action.trigger()
        self.send(snapshot(10, event()))
        self.assertEqual(w.focus_bed, 10); self.assertTrue(self.t8.isHidden())
        self.send(snapshot(10))
        self.assertIsNone(w.focus_bed); self.assertFalse(self.t8.isHidden())
        self.assertFalse(self.t7.keep_bar.isHidden())


# ---------- 需求3：录像 ----------
def make_source(folder, frames=30, gop=10, audio=True, name='src.mkv'):
    path = str(Path(folder) / name)
    with av.open(path, 'w') as out:
        video = out.add_stream('libx264', rate=10)
        video.width, video.height, video.pix_fmt = 160, 90, 'yuv420p'
        video.options = {'g': str(gop), 'bf': '0'}
        sound = None
        if audio:
            sound = out.add_stream('pcm_s16le', rate=8000)
            sound.layout = 'mono'
        for n in range(frames):
            frame = av.VideoFrame(160, 90, 'yuv420p')
            for plane in frame.planes:
                plane.update(bytes([40 + n * 4 % 180]) * plane.buffer_size)
            frame.pts = n
            for packet in video.encode(frame):
                out.mux(packet)
        for packet in video.encode():
            out.mux(packet)
        if audio:
            for k in range(frames):
                chunk = av.AudioFrame(format='s16', layout='mono', samples=800)
                chunk.sample_rate, chunk.pts = 8000, k * 800
                chunk.planes[0].update(bytes(1600))
                for packet in sound.encode(chunk):
                    out.mux(packet)
            for packet in sound.encode():
                out.mux(packet)
    return path


def pump(path, session, skip=0, with_audio=True):
    with av.open(path) as source:
        video = source.streams.video[0]
        sound = source.streams.audio[0] if with_audio and source.streams.audio else None
        index = 0
        streams = (video, sound) if sound else (video,)
        for packet in source.demux(*streams):
            if packet.stream.type == 'video':
                index += 1
                if index <= skip:
                    continue
                session.video(packet)
            else:
                for frame in packet.decode():
                    session.audio(frame)


def inspect(path):
    with av.open(str(path)) as out:
        info = dict(duration=(out.duration or 0) / 1e6, kinds=[s.type for s in out.streams],
                    frames=sum(1 for _ in out.decode(video=0)) if out.streams.video else 0)
    return info


def open_streams(path):
    container = av.open(path)
    return container, container.streams.video[0], (container.streams.audio[0] if container.streams.audio else None)


class RecordingNameTests(unittest.TestCase):
    def test_name_format_date_folder_and_illegal_characters(self):
        with tempfile.TemporaryDirectory() as d:
            spec = RecordingSpec(d, '张/嘉:骏*?"<>|\\\x07', '2F-209-1床')
            path = build_path(spec, datetime(2026, 12, 7, 9, 5, 3))
            self.assertEqual(path.parent, Path(d) / '2026-12-07')
            self.assertEqual(path.name, '20261207-090503_张嘉骏_2F-209-1床.mp4')
            self.assertEqual(build_path(RecordingSpec(d, '', '2F-1'), datetime(2026, 1, 2, 3, 4, 5)).name,
                             '20260102-030405_未知_2F-1.mp4')

    def test_duplicate_names_get_suffix(self):
        with tempfile.TemporaryDirectory() as d:
            spec, when = RecordingSpec(d, '甲', 'A'), datetime(2026, 12, 7, 1, 2, 3)
            names = []
            for _ in range(3):
                path = build_path(spec, when)
                path.parent.mkdir(parents=True, exist_ok=True); path.touch()
                names.append(path.name)
            self.assertEqual(names, ['20261207-010203_甲_A.mp4', '20261207-010203_甲_A-1.mp4', '20261207-010203_甲_A-2.mp4'])
            self.assertEqual(parse_name(names[1])[1:], ('甲', 'A'))

    def test_no_password_url_can_reach_file_names(self):
        spec = RecordingSpec('/x', '甲', 'A')
        self.assertNotIn('carepad', build_path(spec, datetime(2026, 1, 1)).name)

    def test_parse_rejects_foreign_names(self):
        for name in ('notes.mp4', '20261207-010203_甲_A.mov', '20261301-010203_甲_A.mp4', 'a_b_c.mp4'):
            self.assertIsNone(parse_name(name))


class RemuxTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.dir = self.tmp.name
        self.spec = RecordingSpec(self.dir + '/rec', '张嘉骏', '2F-209-1床')
        self.errors = []

    def session(self, path, audio=True, **kw):
        container, video, sound = open_streams(path)
        self.addCleanup(container.close)
        return RecordingSession(video, sound if audio else None, lambda: (1, self.spec), self.errors.append, **kw)

    def files(self):
        return [r['path'] for r in recording.list_recordings(self.spec.directory)]

    def test_remux_is_readable_with_expected_duration_and_aac_audio(self):
        src = make_source(self.dir)
        s = self.session(src); pump(src, s); s.close()
        self.assertEqual(self.errors, [])
        (path,) = self.files()
        info = inspect(path)
        self.assertAlmostEqual(info['duration'], 3.0, delta=0.3)
        self.assertEqual(info['kinds'], ['video', 'audio'])
        self.assertEqual(info['frames'], 30)
        with av.open(path) as out:
            self.assertEqual(out.streams.audio[0].codec_context.name, 'aac')
            self.assertEqual(out.streams.audio[0].codec_context.sample_rate, 16000)
            self.assertEqual(out.streams.audio[0].codec_context.layout.name, 'mono')
            self.assertEqual(out.streams.video[0].codec_context.name, 'h264')   # 未重新编码

    def test_video_only_when_not_listening(self):
        src = make_source(self.dir)
        s = self.session(src, audio=False); pump(src, s, with_audio=False); s.close()
        (path,) = self.files()
        self.assertEqual(inspect(path)['kinds'], ['video'])

    def test_first_written_packet_is_a_keyframe(self):
        src = make_source(self.dir, frames=30, gop=10, audio=False)
        s = self.session(src, audio=False); pump(src, s, skip=3, with_audio=False); s.close()
        (path,) = self.files()
        info = inspect(path)
        self.assertEqual(info['frames'], 20)   # 3..9 号非关键帧被丢弃，从第 10 帧关键帧开始
        with av.open(path) as out:
            first = next(out.demux(out.streams.video[0]))
            self.assertTrue(first.is_keyframe)

    def test_non_monotonic_or_missing_timestamps_drop_packets_not_crash(self):
        src = make_source(self.dir, audio=False)
        s = self.session(src, audio=False)
        pump(src, s, with_audio=False)
        pump(src, s, with_audio=False)     # 时间戳回退到开头：全部丢弃
        with av.open(src) as source:
            for packet in source.demux(source.streams.video[0]):
                packet.dts = packet.pts = None
                s.video(packet)
        s.close()
        self.assertEqual(self.errors, [])
        (path,) = self.files()
        self.assertEqual(inspect(path)['frames'], 30)

    def test_segments_rotate_after_max_seconds(self):
        src = make_source(self.dir, frames=30, gop=5, audio=False)
        clock = {'t': 0.0}
        stamps = iter(datetime(2026, 12, 7, 10, 0, n) for n in range(100))
        s = self.session(src, audio=False, max_seconds=1800, clock=lambda: clock['t'], now=lambda: next(stamps))
        with av.open(src) as source:
            for index, packet in enumerate(source.demux(source.streams.video[0])):
                if index == 12:
                    clock['t'] = 1800.0
                s.video(packet)
        s.close()
        files = self.files()
        self.assertGreaterEqual(len(files), 2)
        for path in files:
            self.assertGreater(inspect(path)['frames'], 0)

    def test_disable_closes_file_and_reenable_starts_new_one(self):
        src = make_source(self.dir, frames=20, gop=5, audio=False)
        state = {'gen': 1, 'spec': self.spec}
        container, video, _ = open_streams(src); self.addCleanup(container.close)
        stamps = iter(datetime(2026, 12, 7, 10, 0, n) for n in range(100))
        s = RecordingSession(video, None, lambda: (state['gen'], state['spec']), self.errors.append, now=lambda: next(stamps))
        packets = list(container.demux(video))
        for index, packet in enumerate(packets):
            if index == 6:
                state.update(gen=2, spec=None)
            if index == 12:
                state.update(gen=3, spec=self.spec)
            s.video(packet)
        s.close()
        self.assertEqual(len(self.files()), 2)
        self.assertEqual(recording.active_paths(), set())

    def test_disk_errors_stop_recording_and_report_chinese(self):
        src = make_source(self.dir, audio=False)
        for code, text in ((errno.ENOSPC, '磁盘空间不足'), (errno.EACCES, '没有写入权限'), (errno.ENOENT, '保存位置不存在')):
            self.errors.clear()
            s = self.session(src, audio=False)
            with patch.object(RecordingSink, 'write_video', side_effect=OSError(code, 'x')):
                pump(src, s, with_audio=False)       # 不抛异常
            s.close()
            self.assertEqual(self.errors, ['录像失败：' + text])   # 只提示一次，之后不再尝试

    def test_unwritable_directory_does_not_raise(self):
        src = make_source(self.dir, audio=False)
        blocker = Path(self.dir) / 'file'; blocker.write_text('x')
        self.spec = RecordingSpec(str(blocker / 'sub'), '甲', 'A')
        s = self.session(src, audio=False); pump(src, s, with_audio=False); s.close()
        self.assertEqual(len(self.errors), 1)
        self.assertTrue(self.errors[0].startswith('录像失败：'))

    def test_log_never_contains_rtsp_secret(self):
        src = make_source(self.dir, audio=False)
        s = self.session(src, audio=False)
        with self.assertLogs('bedside.recording', 'WARNING') as logs, \
                patch.object(RecordingSink, 'write_video', side_effect=OSError(errno.ENOSPC, 'rtsp://carepad:Secret1234@1.2.3.4/live')):
            pump(src, s, with_audio=False)
        s.close()
        self.assertNotIn('Secret1234', '\n'.join(logs.output))


class DecoderRecordingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.src = make_source(self.tmp.name, audio=False)

    def run_decoder(self, spec):
        actual = av.open
        decoder = BedsideDecoder('rtsp://carepad:Test1234Test5678@192.168.1.46:8554/live')
        decoder.recovering.connect(lambda _text: decoder.cancel.set())   # 文件读完即结束
        self.shots = []
        decoder.ready.connect(lambda _text: self.shots.append(decoder.take_frame()))
        states = []
        decoder.recording_state.connect(states.append)
        decoder.set_recording(spec)
        with patch('bedside_monitor.video.av.open', side_effect=lambda url, **kw: actual(self.src)):
            decoder.run()
        return decoder, states

    def test_enabled_recording_writes_file_while_still_decoding(self):
        spec = RecordingSpec(self.tmp.name + '/rec', '甲', 'A')
        decoder, states = self.run_decoder(spec)
        self.assertFalse(decoder.legacy_path)
        self.assertTrue(self.shots and self.shots[0] is not None)
        (row,) = recording.list_recordings(spec.directory)
        self.assertEqual(inspect(row['path'])['frames'], 30)
        self.assertEqual(states, [])
        self.assertEqual(recording.active_paths(), set())

    def test_disabled_recording_keeps_original_decode_path(self):
        decoder, _ = self.run_decoder(None)
        self.assertTrue(decoder.legacy_path)
        self.assertTrue(self.shots and self.shots[0] is not None)
        self.assertEqual(recording.list_recordings(self.tmp.name + '/rec'), [])

    def test_recording_failure_does_not_affect_video(self):
        blocker = Path(self.tmp.name) / 'blocked'; blocker.write_text('x')
        decoder, states = self.run_decoder(RecordingSpec(str(blocker / 'x'), '甲', 'A'))
        self.assertTrue(self.shots and self.shots[0] is not None)
        self.assertTrue(states and states[0].startswith('录像失败：'))
        self.assertTrue(decoder.received)

    def test_toggle_requests_are_thread_safe_generation_counter(self):
        decoder = BedsideDecoder('rtsp://x')
        g0 = decoder._recording_state()[0]
        spec = RecordingSpec('/a')
        decoder.set_recording(spec); decoder.set_recording(spec)
        self.assertEqual(decoder._recording_state(), (g0 + 1, spec))
        decoder.set_recording(None)
        self.assertEqual(decoder._recording_state(), (g0 + 2, None))


class CleanupTests(unittest.TestCase):
    def test_only_expired_named_mp4_files_and_empty_date_dirs_are_removed(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            now = datetime(2026, 12, 7, 12, 0, 0)
            old = root / '2026-08-01'; old.mkdir()
            fresh = root / '2026-12-06'; fresh.mkdir()
            (old / '20260801-100000_甲_A.mp4').write_bytes(b'x')
            (old / '20260801-100000_甲_A-1.mp4').write_bytes(b'x')
            (old / '备注.txt').write_text('keep')                    # 非录像文件
            (old / 'movie.mp4').write_bytes(b'x')                    # 不符合命名规则
            (fresh / '20261206-100000_乙_B.mp4').write_bytes(b'x')
            emptied = root / '2026-07-01'; emptied.mkdir()
            (emptied / '20260701-000000_丙_C.mp4').write_bytes(b'x')
            other = root / 'other'; other.mkdir(); (other / '20200101-000000_甲_A.mp4').write_bytes(b'x')
            (root / '20200101-000000_甲_A.mp4').write_bytes(b'x')   # 根目录下的不碰
            removed = cleanup_old(d, 90, now=now)
            self.assertEqual(removed, 3)
            self.assertTrue((old / '备注.txt').exists() and (old / 'movie.mp4').exists())
            self.assertTrue(old.exists())                           # 还有别的文件，目录保留
            self.assertFalse(emptied.exists())                      # 变空的日期目录被删
            self.assertTrue((fresh / '20261206-100000_乙_B.mp4').exists())
            self.assertTrue((other / '20200101-000000_甲_A.mp4').exists())
            self.assertTrue((root / '20200101-000000_甲_A.mp4').exists())

    def test_active_file_and_symlink_are_never_deleted_and_missing_dir_is_ok(self):
        with tempfile.TemporaryDirectory() as d, tempfile.TemporaryDirectory() as outside:
            root = Path(d); day = root / '2026-01-01'; day.mkdir()
            active = day / '20260101-000000_甲_A.mp4'; active.write_bytes(b'x')
            target = Path(outside) / 'precious.mp4'; target.write_bytes(b'x')
            link = day / '20260101-000001_乙_B.mp4'; link.symlink_to(target)
            self.assertEqual(cleanup_old(d, 1, now=datetime(2026, 12, 7), protected={active}), 0)
            self.assertTrue(active.exists() and target.exists() and link.is_symlink())
            self.assertEqual(cleanup_old(d + '/nope', 1), 0)

    def test_retention_boundary(self):
        with tempfile.TemporaryDirectory() as d:
            day = Path(d) / '2026-12-01'; day.mkdir()
            keep = day / '20261201-120001_甲_A.mp4'; keep.write_bytes(b'x')
            drop = day / '20261201-115959_甲_A.mp4'; drop.write_bytes(b'x')
            cleanup_old(d, 7, now=datetime(2026, 12, 8, 12, 0, 0))
            self.assertTrue(keep.exists()); self.assertFalse(drop.exists())


# ---------- 设置与窗口接线 ----------
class RecDecoder(fixtures.PreviewDecoder):
    recording_state = Signal(str)
    def __init__(self, *a, **kw):
        super().__init__(*a, **kw); self.specs = []; self.legacy_path = False
    def set_recording(self, spec): self.specs.append(spec)


class WindowRecordingTests(unittest.TestCase):
    def setUp(self):
        fixtures.UiContracts.setUp(self)
        self.dir = tempfile.TemporaryDirectory(); self.addCleanup(self.dir.cleanup)
        for tile in self.window.tiles.values():
            tile.decoder_factory = RecDecoder
            tile.restart_pending = True; tile.stop_decoder()
        for _ in range(8):
            APP.processEvents()
        self.assertIsInstance(self.window.tiles[7].decoder, RecDecoder)   # 8 号床不支持视频，没有解码线程
    cleanup = fixtures.UiContracts.cleanup

    def test_defaults_and_menu_entries(self):
        w = self.window
        self.assertFalse(w.record_action.isChecked()); self.assertFalse(w.recording_enabled)
        self.assertTrue(w.recording_dir.endswith('床位监护录像'))
        self.assertEqual(w.recording_days, 90)
        texts = [a.text() for a in w.settings_menu.actions()]
        for text in ('录制视频', '录像保存位置…', '录像保留天数…', '录像历史…'):
            self.assertIn(text, texts)
        for tile in w.tiles.values():
            self.assertIsNone(tile.recording_spec())

    def test_toggle_applies_to_all_playing_tiles_and_persists(self):
        w = self.window
        w.set_recording_dir(self.dir.name)
        w.record_action.setChecked(True)
        self.assertEqual(w.settings.value('recording/enabled'), True)
        self.assertEqual(w.tiles[7].decoder.specs[-1].directory, self.dir.name)
        self.assertEqual(w.tiles[7].decoder.specs[-1].name, '示例长者甲')
        self.assertEqual(w.tiles[7].decoder.specs[-1].place, '2F-201室-1床')
        w.tiles[7].toggle_video()                                  # 画面停止：该格不再录
        self.assertIsNone(w.tiles[7].recording_spec())
        w.record_action.setChecked(False)
        self.assertIsNone(w.tiles[7].decoder.specs[-1])

    def test_settings_survive_restart_and_days_are_clamped(self):
        w = self.window
        w.set_retention_days(99999); self.assertEqual(w.recording_days, 3650)
        w.set_retention_days(0); self.assertEqual(w.recording_days, 1)
        w.set_retention_days(30)
        self.assertEqual(int(w.settings.value('recording/days')), 30)

    def test_legacy_decoder_is_restarted_once_when_recording_turns_on(self):
        w = self.window; tile = w.tiles[7]
        tile.decoder.legacy_path = True; tile.decoder.running = True
        w.set_recording_dir(self.dir.name)
        w.record_action.setChecked(True)
        self.assertTrue(tile.restart_pending)
        for _ in range(5):
            APP.processEvents()
        self.assertIsNotNone(tile.decoder)
        self.assertEqual(tile.decoder.specs[0].directory, self.dir.name)   # 新解码线程一启动就带着录像状态

    def test_recording_failure_is_shown_on_tile_status(self):
        w = self.window; tile = w.tiles[7]
        tile.decoder.recording_state.emit('录像失败：磁盘空间不足'); APP.processEvents()
        self.assertIn('录像失败：磁盘空间不足', tile.status.text())

    def test_cleanup_runs_in_background_and_respects_rules(self):
        w = self.window
        w.set_recording_dir(self.dir.name)
        day = Path(self.dir.name) / '2020-01-01'; day.mkdir()
        old = day / '20200101-000000_甲_A.mp4'; old.write_bytes(b'x')
        stray = day / 'keep.txt'; stray.write_text('x')
        deadline = time.time() + 5
        while w.cleanup_running and time.time() < deadline:
            APP.processEvents()
        thread = w.run_cleanup(wait=True)
        self.assertIsNotNone(thread)
        self.assertFalse(old.exists()); self.assertTrue(stray.exists())


# ---------- 录像历史 ----------
class HistoryTests(unittest.TestCase):
    def rows(self):
        mk = lambda y, m, d, name, place: dict(path=f'/x/{name}{d}.mp4', started=datetime(y, m, d, 8, 0, 0),
                                               name=name, place=place, size=1)
        return [mk(2026, 12, 7, '张嘉骏', '2F-209-1床'), mk(2026, 12, 5, '李四', '3F-301-2床'), mk(2026, 11, 30, '张三', '2F-209-2床')]

    def test_filter_by_keyword_and_date_range(self):
        rows = self.rows()
        self.assertEqual(len(filter_recordings(rows)), 3)
        self.assertEqual([r['name'] for r in filter_recordings(rows, '张')], ['张嘉骏', '张三'])
        self.assertEqual([r['name'] for r in filter_recordings(rows, '301')], ['李四'])
        self.assertEqual([r['name'] for r in filter_recordings(rows, '', date(2026, 12, 5), date(2026, 12, 5))], ['李四'])
        self.assertEqual(len(filter_recordings(rows, '', date(2026, 12, 1), None)), 2)
        self.assertEqual(len(filter_recordings(rows, '', None, date(2026, 11, 30))), 1)
        self.assertEqual(filter_recordings(rows, '王五'), [])

    def test_dialog_lists_newest_first_filters_and_shows_empty_states(self):
        with tempfile.TemporaryDirectory() as d:
            dlg = HistoryDialog(d + '/missing'); self.addCleanup(dlg.deleteLater)
            self.assertIn('不存在', dlg.empty.text()); self.assertEqual(dlg.table.rowCount(), 0)
            dlg.set_directory(d)
            self.assertIn('还没有录像', dlg.empty.text())
            for stamp, name in (('20261205-090000', '李四'), ('20261207-080000', '张嘉骏')):
                folder = Path(d) / f'{stamp[:4]}-{stamp[4:6]}-{stamp[6:8]}'; folder.mkdir(exist_ok=True)
                (folder / f'{stamp}_{name}_2F-209-1床.mp4').write_bytes(b'x' * 2048)
            dlg.reload()
            self.assertEqual(dlg.table.rowCount(), 2)
            self.assertEqual(dlg.table.item(0, 1).text(), '张嘉骏')      # 时间倒序
            self.assertEqual(dlg.table.item(1, 3).text(), '2.0 KB')
            dlg.search.setText('李')
            self.assertEqual(dlg.table.rowCount(), 1)
            dlg.search.setText('不存在的人')
            self.assertEqual(dlg.table.rowCount(), 0); self.assertIn('没有符合条件', dlg.empty.text())
            dlg.search.setText('')
            dlg.use_dates.setChecked(True)
            from PySide6.QtCore import QDate
            dlg.start_date.setDate(QDate(2026, 12, 7)); dlg.end_date.setDate(QDate(2026, 12, 7))
            self.assertEqual([dlg.table.item(i, 1).text() for i in range(dlg.table.rowCount())], ['张嘉骏'])

    def test_reveal_button_uses_selected_file(self):
        with tempfile.TemporaryDirectory() as d:
            folder = Path(d) / '2026-12-07'; folder.mkdir()
            file = folder / '20261207-080000_张嘉骏_A.mp4'; file.write_bytes(b'x')
            dlg = HistoryDialog(d); self.addCleanup(dlg.deleteLater)
            with patch('bedside_monitor.history.reveal') as reveal:
                dlg.reveal_button.click()
            reveal.assert_called_once_with(str(file))

    def test_player_plays_recorded_file_and_seeks(self):
        with tempfile.TemporaryDirectory() as d:
            src = make_source(d, frames=30, gop=5, audio=False)
            spec = RecordingSpec(d + '/rec', '甲', 'A')
            container, video, _ = open_streams(src); self.addCleanup(container.close)
            s = RecordingSession(video, None, lambda: (1, spec), print)
            for packet in container.demux(video):
                s.video(packet)
            s.close()
            (row,) = recording.list_recordings(spec.directory)
            player = FilePlayer(row['path'])
            frames, opened = [], []
            player.frame.connect(lambda img, t: frames.append(t)); player.opened.connect(opened.append)
            player.start()
            deadline = time.time() + 10
            while len(frames) < 3 and time.time() < deadline:
                APP.processEvents(); time.sleep(0.01)
            self.assertGreaterEqual(len(frames), 3)
            self.assertAlmostEqual(opened[0], 3.0, delta=0.3)
            frames.clear(); player.seek(2.0)
            deadline = time.time() + 10
            while not any(t >= 1.9 for t in frames) and time.time() < deadline:
                APP.processEvents(); time.sleep(0.01)
            self.assertTrue(any(t >= 1.9 for t in frames))
            player.stop(); player.wait(3000)

    def test_dialog_play_and_pause_controls(self):
        with tempfile.TemporaryDirectory() as d:
            src = make_source(d, frames=20, gop=5, audio=False)
            spec = RecordingSpec(d + '/rec', '甲', 'A')
            container, video, _ = open_streams(src); self.addCleanup(container.close)
            s = RecordingSession(video, None, lambda: (1, spec), print)
            for packet in container.demux(video):
                s.video(packet)
            s.close()
            dlg = HistoryDialog(spec.directory); self.addCleanup(dlg.deleteLater)
            dlg.table.selectRow(0); dlg.play_button.click()
            deadline = time.time() + 10
            while dlg.video.pixmap().isNull() and time.time() < deadline:
                APP.processEvents(); time.sleep(0.01)
            self.assertFalse(dlg.video.pixmap().isNull())
            dlg.pause_button.click(); self.assertEqual(dlg.pause_button.text(), '继续')
            dlg.pause_button.click(); self.assertEqual(dlg.pause_button.text(), '暂停')
            dlg.close()
            self.assertIsNone(dlg.player)


if __name__ == '__main__':
    unittest.main()
