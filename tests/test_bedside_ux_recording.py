"""0.1.6：左侧卡片排版与“被他人调取”、报警结束保留提示、本机录像与录像历史。"""
import os
os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
import errno
import tempfile
import types
from fractions import Fraction
import threading
import time
import unittest
from datetime import datetime, date, timedelta
from pathlib import Path
from unittest.mock import patch
import av
from PySide6.QtCore import Qt, QObject, Signal
from PySide6.QtWidgets import QApplication
from bedside_monitor import history, recording
from bedside_monitor.api import ApiError
from bedside_monitor.app import card_title, place_label, KEEP_SECONDS
from bedside_monitor.history import HistoryDialog, filter_recordings, FilePlayer
from bedside_monitor.recording import (RecordingSpec, RecordingSession, RecordingSink, build_path, parse_name, cleanup_old,
                                       SPACE_TEXT, DiskGuard, ensure_space, default_directory, list_recordings)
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

    def test_whole_card_never_contains_occupant_name(self):
        item = self.item(13)
        whole = item.text() + '\n' + item.toolTip() + '\n' + str(item.data(int(Qt.ItemDataRole.UserRole) + 1)) + str(item.data(OCC))
        self.assertNotIn('三楼工作站', whole)
        self.assertNotIn('已认领', whole)
        self.assertIn('被他人调取', item.text())
        # 真正绘制一遍卡片，确认委托不会再把占用方名称画出来
        from PySide6.QtGui import QImage
        from PySide6.QtWidgets import QStyleOptionViewItem
        delegate, view = self.window.bed_list.itemDelegate(), self.window.bed_list
        index = view.model().index(view.row(item), 0)
        texts = []
        from PySide6.QtGui import QPainter
        original = QPainter.drawText
        image = QImage(320, 120, QImage.Format.Format_ARGB32); painter = QPainter(image)
        option = QStyleOptionViewItem(); option.rect = image.rect(); option.widget = view; option.font = view.font()
        with patch.object(QPainter, 'drawText', lambda self_, *a: texts.append([x for x in a if isinstance(x, str)]) or original(self_, *a)):
            delegate.paint(painter, option, index)
        painter.end()
        flat = ' '.join(t for row in texts for t in row)
        self.assertIn('被他人调取', flat); self.assertNotIn('三楼工作站', flat)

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

    def test_lost_claim_reclaim_blocked_by_other_keeps_top_bar_without_occupant(self):
        # 用户确认：本机失去了床、自动认回时被他人占用 -> 恢复顶部红条，但文案不含占用方信息；可关闭。
        w, c = self.window, self.controller
        c.lost_claims[7] = dict(bed_id=10, message='x', label='颐养楼 · 2层 · 201室 · 1床')
        c.reclaim[10] = dict(attempts=0, next_at=0, cid=7, bed=dict(bed_id=10))
        c.claim_origin[10] = 'auto'
        c._failure(self.tag(10), ApiError('BED_CLAIMED', 409, {'occupant': {'profile_name': '三楼-电脑'}}))
        APP.processEvents()
        message = c.lost_claims[7]['message']
        self.assertIn('床头屏已被他人调取，未能自动认回，画面和报警已停止', message)
        self.assertIn('201室', message)
        self.assertNotIn('三楼', message)
        self.assertFalse(w.claim_bar.isHidden())
        self.assertNotIn('三楼', w.claim_notice.text())
        w.claim_close.click()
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
        self.window.call_auto_action.trigger()
        self.send(snapshot(10, event()))                         # 已开启呼叫自动放大，下次呼叫恢复画面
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
        self.window.call_auto_action.trigger()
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

    def test_alarm_keeps_other_videos_visible_and_end_prompt_still_works(self):
        w = self.window; w.call_auto_action.trigger()
        self.send(snapshot(10, event()))
        self.assertEqual(w.focus_bed, 10); self.assertFalse(self.t8.isHidden())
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
            self.assertEqual(names, ['20261207-010203_甲_A.mp4', '20261207-010203_甲_A~1.mp4', '20261207-010203_甲_A~2.mp4'])
            self.assertEqual(parse_name(names[1])[1:], ('甲', 'A'))
            self.assertEqual(parse_name('20261207-010203_甲_A-1.mp4')[1:], ('甲', 'A'))   # 兼容旧的 -N 后缀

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
        pump(src, s, with_audio=False)     # 时间戳回退到开头：切到新文件（不是长时间丢包）
        with av.open(src) as source:
            for packet in source.demux(source.streams.video[0]):
                packet.dts = packet.pts = None   # 缺时间戳的包被丢弃
                s.video(packet)
        s.close()
        self.assertEqual(self.errors, [])
        files = self.files()
        self.assertEqual(len(files), 2)
        self.assertEqual([inspect(f)['frames'] for f in sorted(files)], [30, 30])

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
            expected = SPACE_TEXT if code == errno.ENOSPC else '录像失败：' + text
            self.assertEqual(self.errors, [expected])   # 只提示一次，之后不再尝试
            self.assertEqual(self.files(), [], '写入失败的残缺文件不保留')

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
        self.assertTrue(self.shots and self.shots[0] is not None)
        (row,) = recording.list_recordings(spec.directory)
        self.assertEqual(inspect(row['path'])['frames'], 30)
        self.assertEqual(states, [])
        self.assertEqual(recording.active_paths(), set())

    def test_disabled_recording_keeps_original_decode_path(self):
        decoder, _ = self.run_decoder(None)
        self.assertTrue(self.shots and self.shots[0] is not None)
        self.assertEqual(recording.list_recordings(self.tmp.name + '/rec'), [])

    def test_recording_failure_does_not_affect_video(self):
        blocker = Path(self.tmp.name) / 'blocked'; blocker.write_text('x')
        decoder, states = self.run_decoder(RecordingSpec(str(blocker / 'x'), '甲', 'A'))
        APP.processEvents()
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
        info = patch('bedside_monitor.app.QMessageBox.information'); self.info = info.start(); self.addCleanup(info.stop)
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

    def test_turning_recording_on_never_restarts_the_decoder(self):
        w = self.window; tile = w.tiles[7]; decoder = tile.decoder
        w.set_recording_dir(self.dir.name)
        w.record_action.setChecked(True)
        self.assertFalse(tile.restart_pending)
        for _ in range(3):
            APP.processEvents()
        self.assertIs(tile.decoder, decoder)
        self.assertEqual(decoder.specs[-1].directory, self.dir.name)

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
def settle(dlg, seconds=5):
    deadline = time.time() + seconds
    while dlg.scanning and time.time() < deadline:
        APP.processEvents(); time.sleep(0.005)
    APP.processEvents()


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
            dlg = HistoryDialog(d + '/missing'); self.addCleanup(dlg.deleteLater); settle(dlg)
            self.assertIn('不存在', dlg.empty.text()); self.assertEqual(dlg.table.rowCount(), 0)
            dlg.set_directory(d); settle(dlg)
            self.assertIn('还没有录像', dlg.empty.text())
            for stamp, name in (('20261205-090000', '李四'), ('20261207-080000', '张嘉骏')):
                folder = Path(d) / f'{stamp[:4]}-{stamp[4:6]}-{stamp[6:8]}'; folder.mkdir(exist_ok=True)
                (folder / f'{stamp}_{name}_2F-209-1床.mp4').write_bytes(b'x' * 2048)
            dlg.reload(); settle(dlg)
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
            dlg = HistoryDialog(d); self.addCleanup(dlg.deleteLater); settle(dlg)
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
            container.close()  # Windows 不能删除仍打开的文件，离开临时目录前先关闭输入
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
            container.close()  # Windows 不能删除仍打开的文件，离开临时目录前先关闭输入
            dlg = HistoryDialog(spec.directory); self.addCleanup(dlg.deleteLater); settle(dlg)
            dlg.table.selectRow(0); dlg.play_button.click()
            deadline = time.time() + 10
            while dlg.video.pixmap().isNull() and time.time() < deadline:
                APP.processEvents(); time.sleep(0.01)
            self.assertFalse(dlg.video.pixmap().isNull())
            dlg.pause_button.click(); self.assertEqual(dlg.pause_button.text(), '继续')
            dlg.pause_button.click(); self.assertEqual(dlg.pause_button.text(), '暂停')
            dlg.close()
            self.assertIsNone(dlg.player)
            history.stop_retired(3000)  # 等播放线程放开录像文件，再删除临时目录

# ---------- 评审后补充 ----------
def make_ts_source(folder, frames=30, gop=10, name='src.ts'):
    """MPEG-TS（Annex-B）输入，更接近真实 RTSP 的码流形态。"""
    path = str(Path(folder) / name)
    with av.open(path, 'w', format='mpegts') as out:
        video = out.add_stream('libx264', rate=10)
        video.width, video.height, video.pix_fmt = 160, 90, 'yuv420p'
        video.options = {'g': str(gop), 'bf': '0'}
        for n in range(frames):
            frame = av.VideoFrame(160, 90, 'yuv420p')
            for plane in frame.planes:
                plane.update(bytes([40 + n * 4 % 180]) * plane.buffer_size)
            frame.pts = n
            for packet in video.encode(frame):
                out.mux(packet)
        for packet in video.encode():
            out.mux(packet)
    return path


def make_cut_ts(folder):
    """90 帧、GOP=40 的 TS，从第 5 个包（GOP 中间）截开：开头约 36 帧都不是关键帧。"""
    src = make_ts_source(folder, frames=90, gop=40, name='full.ts')
    path = str(Path(folder) / 'cut.ts')
    with av.open(src) as source:
        template = source.streams.video[0]
        packets = [p for p in source.demux(template) if p.size]
        out = av.open(path, 'w', format='mpegts')
        stream = out.add_stream_from_template(template)
        for packet in packets[4:]:
            packet.stream = stream
            out.mux(packet)
        out.close()
    return path


def wait_for(predicate, seconds=5):
    deadline = time.time() + seconds
    while not predicate() and time.time() < deadline:
        APP.processEvents(); time.sleep(0.01)
    return predicate()


class ReviewFixTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.dir = self.tmp.name
        self.spec = RecordingSpec(self.dir + '/rec', '张嘉骏', '2F-209-1床')
        self.errors = []

    def session(self, path, audio=False, spec=None, **kw):
        container, video, sound = open_streams(path)
        self.addCleanup(container.close)
        spec = spec or self.spec
        return RecordingSession(video, sound if audio else None, lambda: (1, spec), self.errors.append, **kw), video

    def files(self):
        return [r['path'] for r in list_recordings(self.spec.directory)]

    def all_files(self):
        return [str(p) for p in Path(self.spec.directory).rglob('*') if p.is_file()]

    # -- TS / Annex-B 与缺参数 --
    def test_ts_annexb_input_remuxes_to_playable_mp4(self):
        src = make_ts_source(self.dir)
        s, _ = self.session(src); pump(src, s, with_audio=False); s.close()
        self.assertEqual(self.errors, [])
        (path,) = self.files()
        info = inspect(path)
        self.assertEqual(info['frames'], 30)
        self.assertAlmostEqual(info['duration'], 3.0, delta=0.4)

    def test_no_sprop_stream_cut_mid_gop_records_from_next_keyframe(self):
        """床旁屏 SDP 没有 sprop-parameter-sets：SPS/PPS 只在关键帧里，探测窗口内拿不到。"""
        src = make_cut_ts(self.dir)
        container = av.open(src, options={'probesize': '2000', 'analyzeduration': '1000'})
        self.addCleanup(container.close)
        video = container.streams.video[0]
        self.assertFalse(video.codec_context.extradata, '前提：输入流参数里确实没有 extradata')
        self.assertEqual((video.codec_context.width, video.codec_context.height), (0, 0))
        spec = self.spec
        s = RecordingSession(video, None, lambda: (1, spec), self.errors.append)
        index = 0
        for packet in container.demux(video):
            if not packet.size:
                continue
            index += 1
            try:
                packet.decode()
            except av.error.InvalidDataError:
                pass             # 到第一个关键帧前解不出来
            s.video(packet)
            if index <= 20:
                self.assertEqual(self.all_files(), [], '没有可用参数前不建文件')
        s.close()
        self.assertEqual(self.errors, [])
        (path,) = self.files()
        info = inspect(path)
        self.assertEqual(info['frames'], 50)            # 从第 40 帧关键帧到结尾
        self.assertAlmostEqual(info['duration'], 5.0, delta=0.3)
        with av.open(path) as out:
            self.assertEqual((out.streams.video[0].codec_context.width, out.streams.video[0].codec_context.height), (160, 90))

    def test_avcc_packets_are_converted_to_annexb_before_writing(self):
        src = make_source(self.dir, frames=30, gop=10, audio=False)
        s, _ = self.session(src); pump(src, s, with_audio=False); s.close()
        self.assertEqual(self.errors, [])
        (path,) = self.files()
        self.assertEqual(inspect(path)['frames'], 30)

    def test_writer_never_touches_input_stream_after_close(self):
        """评审复现的段错误：写盘线程限时收尾后，输入容器被关闭，线程仍去读输入流。现在只用拷贝的纯 Python 参数。"""
        src = make_ts_source(self.dir)
        entered, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        class Guard:
            def ensure(self_, directory):
                entered.set(); release.wait(10); return True
        class Stub:
            closed = False; touched = []
            def _hit(self_, name):
                if self_.closed: self_.touched.append(name)
            @property
            def codec_context(self_):
                self_._hit('codec_context')
                return types.SimpleNamespace(name='h264', width=160, height=90, extradata=b'', pix_fmt='yuv420p')
            @property
            def average_rate(self_): self_._hit('average_rate'); return Fraction(10)
            @property
            def time_base(self_): self_._hit('time_base'); return Fraction(1, 90000)
        stub = Stub()
        spec = RecordingSpec(self.dir + '/stuck', '甲', 'A', Guard())
        s = RecordingSession(stub, None, lambda: (1, spec), self.errors.append)
        with av.open(src) as source:
            packet = next(p for p in source.demux(source.streams.video[0]) if p.size and p.is_keyframe)
            s.video(packet)
        self.assertTrue(entered.wait(5))
        writer = s.writer
        with patch('bedside_monitor.recording.CLOSE_TIMEOUT', 0.2):
            s.close()                                   # 写盘线程卡在 ensure：限时返回
        self.assertTrue(writer.is_alive())
        stub.closed = True                              # 模拟解码线程随后关闭了输入容器
        release.set()
        writer.join(5)
        self.assertFalse(writer.is_alive())
        self.assertEqual(Stub.touched, [])

    def test_zero_byte_files_are_not_listed_and_failures_leave_nothing(self):
        day = Path(self.spec.directory) / '2026-12-07'; day.mkdir(parents=True)
        (day / '20261207-010203_甲_A.mp4').write_bytes(b'')
        self.assertEqual(list_recordings(self.spec.directory), [])
        src = make_source(self.dir, audio=False)
        s, _ = self.session(src)
        with patch.object(RecordingSink, 'write_video', side_effect=OSError(errno.EIO, 'x')):
            pump(src, s, with_audio=False); s.close()
        self.assertEqual([f for f in self.all_files() if not f.endswith('_甲_A.mp4')], [])

    # -- 清理 --
    def test_cleanup_never_removes_today_or_in_retention_or_active_directories(self):
        root = Path(self.dir) / 'keep'
        now = datetime(2026, 12, 7, 12, 0, 0)
        today, recent, old_empty, busy = (root / '2026-12-07', root / '2026-12-01', root / '2026-01-01', root / '2026-01-02')
        for folder in (today, recent, old_empty, busy):
            folder.mkdir(parents=True)
        active = busy / '20260102-000000_甲_A.mp4'; active.write_bytes(b'x')
        cleanup_old(str(root), 30, now=now, protected={active})
        self.assertTrue(today.is_dir() and recent.is_dir(), '今天/保留期内的空目录必须保留')
        self.assertFalse(old_empty.exists(), '早于保留期限且已空的目录才删除')
        self.assertTrue(busy.is_dir() and active.exists(), '正在写入文件所在目录不动')
        # 已删目录后立刻开始录像也不会因目录消失而失败
        s, _ = self.session(make_source(self.dir, audio=False), spec=RecordingSpec(str(root), '甲', 'A'))
        cleanup_old(str(root), 30, now=now)
        pump(str(Path(self.dir) / 'src.mkv'), s, with_audio=False); s.close()
        self.assertEqual(self.errors, [])

    def test_dry_run_counts_without_deleting(self):
        root = Path(self.dir) / 'dry'; day = root / '2026-01-01'; day.mkdir(parents=True)
        (day / '20260101-000000_甲_A.mp4').write_bytes(b'x')
        self.assertEqual(cleanup_old(str(root), 30, now=datetime(2026, 12, 7), dry_run=True), 1)
        self.assertTrue((day / '20260101-000000_甲_A.mp4').exists())

    # -- 分段/跳变 --
    def test_segment_rotation_waits_for_keyframe_and_loses_no_frames(self):
        src = make_source(self.dir, frames=30, gop=5, audio=False)
        clock = {'t': 0.0}
        stamps = iter(datetime(2026, 12, 7, 10, 0, n) for n in range(100))
        s, _ = self.session(src, max_seconds=1800, clock=lambda: clock['t'], now=lambda: next(stamps))
        with av.open(src) as source:
            for index, packet in enumerate(source.demux(source.streams.video[0])):
                if index == 12:
                    clock['t'] = 1800.0          # 时间到了，但 12 号不是关键帧：继续写旧文件
                s.video(packet)
        s.close()
        files = sorted(self.files())
        self.assertEqual([inspect(f)['frames'] for f in files], [15, 15], '在 15 号关键帧处切，且它是新文件首包')
        for f in files:
            with av.open(f) as out:
                self.assertTrue(next(out.demux(out.streams.video[0])).is_keyframe)

    def test_timestamp_jump_forward_or_back_cuts_new_file(self):
        for shift in (+10 * 90000, -5 * 90000):
            self.errors.clear()
            spec = RecordingSpec(self.dir + f'/rec{shift}', '甲', 'A')
            src = make_source(self.dir, frames=30, gop=5, audio=False)
            s, _ = self.session(src, spec=spec)
            with av.open(src) as source:
                for index, packet in enumerate(source.demux(source.streams.video[0])):
                    if index >= 14 and packet.pts is not None:
                        packet.dts = packet.dts + shift
                        packet.pts = packet.pts + shift if packet.pts is not None else None
                    s.video(packet)
            s.close()
            files = list_recordings(spec.directory)
            self.assertEqual(len(files), 2, shift)
            self.assertGreaterEqual(sum(inspect(r['path'])['frames'] for r in files), 25, '没有长时间丢包')

    def test_waiting_for_keyframe_is_reported_then_cleared(self):
        src = make_source(self.dir, frames=30, gop=10, audio=False)
        clock = {'t': 0.0}
        s, _ = self.session(src, clock=lambda: clock['t'])
        with av.open(src) as source:
            packets = [p for p in source.demux(source.streams.video[0]) if p.size]
            s.video(packets[0]) if False else None
            for index, packet in enumerate(packets[1:9], 1):   # 从非关键帧开始
                clock['t'] = index * 5.0
                s.video(packet)
            self.assertEqual(self.errors, ['录像等待关键帧'])
            for packet in packets[10:]:
                s.video(packet); time.sleep(0.01)
        wait_for(lambda: self.errors[-1:] == [''])
        s.close()
        self.assertEqual(self.errors[-1], '')

    # -- 写盘队列 --
    def test_full_queue_drops_and_ends_file_with_notice_and_never_blocks_decoder(self):
        src = make_source(self.dir, frames=30, gop=5, audio=False)
        gate = threading.Event()
        def slow(self_, packet):
            gate.wait(5)
        s, _ = self.session(src, queue_max=3)
        with patch.object(RecordingSink, 'write_video', slow):
            started = time.time()
            pump(src, s, with_audio=False)
            self.assertLess(time.time() - started, 3, '解码线程不能被写盘阻塞')
            self.assertIn('录像写入过慢，已跳过一段', self.errors)
            gate.set()
            s.close()

    def test_close_returns_even_if_writer_is_stuck(self):
        src = make_source(self.dir, frames=10, gop=5, audio=False)
        gate = threading.Event(); self.addCleanup(gate.set)
        s, _ = self.session(src)
        with patch.object(RecordingSink, 'write_video', lambda self_, packet: gate.wait(30)), \
                patch('bedside_monitor.recording.CLOSE_TIMEOUT', 0.3):
            pump(src, s, with_audio=False)
            started = time.time(); s.close()
            self.assertLess(time.time() - started, 4)
        gate.set()

    # -- 空间 --
    def _space_fixture(self):
        root = Path(self.dir) / 'space'
        names = ['20261201-000000_甲_A.mp4', '20261202-000000_甲_A.mp4', '20261203-000000_甲_A.mp4', '20261204-000000_甲_A.mp4']
        for name in names:
            folder = root / f'{name[:4]}-{name[4:6]}-{name[6:8]}'; folder.mkdir(parents=True, exist_ok=True)
            (folder / name).write_bytes(b'x' * 4096)
        total = lambda: sum(r['size'] for r in list_recordings(str(root)))
        free = lambda _p: 4096 + (4 * 4096 - total())          # 每删一个多 4KB
        return root, names, free

    def test_low_space_deletes_oldest_first_and_never_active_files(self):
        root, names, free = self._space_fixture()
        active = root / '2026-12-01' / names[0]
        self.assertTrue(ensure_space(str(root), 10 * 1024, free, protected={active}))
        left = sorted(Path(r['path']).name for r in list_recordings(str(root)))
        self.assertEqual(left, [names[0], names[3]], '最旧的受保护文件跳过，其次最旧的先删，恢复后立即停止')

    def test_unreachable_target_deletes_nothing_and_pauses(self):
        root, names, free = self._space_fixture()
        # 剩余 4KB + 全部可删 16KB = 20KB < 30KB：即使全删也不够，则一个都不删
        self.assertFalse(ensure_space(str(root), 30 * 1024, free))
        self.assertEqual(len(list_recordings(str(root))), 4)
        # 受保护文件不计入可删总量
        active = root / '2026-12-01' / names[0]
        self.assertFalse(ensure_space(str(root), 18 * 1024, free, protected={active}))
        self.assertEqual(len(list_recordings(str(root))), 4)
        changes = []
        guard = DiskGuard(min_free=30 * 1024, free_func=free, on_change=changes.append)
        self.assertFalse(guard.ensure(str(root))); self.assertTrue(guard.paused); self.assertEqual(changes, [True])

    def test_abort_marker_is_updated_under_a_lock_from_two_threads(self):
        from bedside_monitor.recording import RecordingWriter
        w = RecordingWriter(lambda t: None, lambda v: None)
        def hammer(start):
            for i in range(start, start + 3000, 2):
                w.abort(i)
        threads = [threading.Thread(target=hammer, args=(0,)), threading.Thread(target=hammer, args=(1,))]
        for t in threads: t.start()
        for t in threads: t.join()
        self.assertEqual(w.abort_upto, 2999)

    def test_unrecoverable_space_pauses_and_resumes_automatically(self):
        src = make_source(self.dir, frames=30, gop=5, audio=False)
        state = {'free': 5 * 1024 ** 3}
        changes = []
        guard = DiskGuard(min_free=20 * 1024 ** 3, free_func=lambda _p: state['free'], on_change=changes.append)
        spec = RecordingSpec(self.dir + '/low', '甲', 'A', guard)
        clock = {'t': 0.0}
        stamps = iter(datetime(2026, 12, 7, 10, 0, n) for n in range(100))
        s, _ = self.session(src, spec=spec, clock=lambda: clock['t'], now=lambda: next(stamps))
        with av.open(src) as source:
            packets = [p for p in source.demux(source.streams.video[0]) if p.size]
            s.video(packets[0])
            wait_for(lambda: guard.paused)
            for packet in packets[1:11]:
                s.video(packet)
            self.assertEqual(list_recordings(spec.directory), [])
            self.assertEqual(self.errors[:1], [SPACE_TEXT]); self.assertEqual(changes, [True])
            state['free'] = 50 * 1024 ** 3                  # 空间恢复
            clock['t'] = 100.0                              # 过了重试间隔
            for packet in packets[11:]:
                s.video(packet); time.sleep(0.005)
        s.close()
        self.assertTrue(list_recordings(spec.directory))
        self.assertEqual(changes, [True, False])
        self.assertEqual(self.errors[-1], '', '恢复后提示自动清除')

    def test_default_directory_per_platform(self):
        self.assertEqual(default_directory('win32', lambda p: p == 'D:\\'), 'D:\\床位监护录像')
        self.assertEqual(default_directory('win32', lambda p: False), 'C:\\床位监护录像')
        mac = default_directory('darwin')
        self.assertTrue(mac.endswith('床位监护录像')); self.assertNotIn('Documents', mac)

    # -- 开关无竞态 --
    def test_recording_toggled_mid_stream_needs_no_reconnect(self):
        src = make_source(self.dir, audio=False)
        actual = av.open
        opened = []
        decoder = BedsideDecoder('rtsp://carepad:Test1234Test5678@192.168.1.46:8554/live')
        decoder.recovering.connect(lambda _t: decoder.cancel.set())
        decoder.ready.connect(lambda _t: decoder.set_recording(self.spec))   # 第一帧出来后才开启录像
        def local(url, **kw):
            opened.append(url); return actual(src)
        with patch('bedside_monitor.video.av.open', side_effect=local):
            decoder.run()
        self.assertEqual(len(opened), 1)
        (row,) = list_recordings(self.spec.directory)
        self.assertEqual(inspect(row['path'])['frames'], 20)       # 从下一个关键帧（第 10 帧）开始

    def test_decoder_without_recording_still_decodes_every_frame(self):
        src = make_source(self.dir, audio=False)
        actual = av.open
        decoder = BedsideDecoder('rtsp://x')
        decoder.recovering.connect(lambda _t: decoder.cancel.set())
        count = []
        decoder.ready.connect(lambda _t: count.append(1))
        with patch('bedside_monitor.video.av.open', side_effect=lambda url, **kw: actual(src)):
            decoder.run()
        self.assertTrue(count)
        self.assertEqual(list_recordings(self.spec.directory), [])


class ReviewWindowTests(unittest.TestCase):
    def setUp(self):
        info = patch('bedside_monitor.app.QMessageBox.information'); self.info = info.start(); self.addCleanup(info.stop)
        fixtures.UiContracts.setUp(self)
        self.dir = tempfile.TemporaryDirectory(); self.addCleanup(self.dir.cleanup)
        self.controller._claims([claim(), claim(id=8, claim_id=8, bed_id=11)], replace=True); APP.processEvents()
        self.controller._alerts([], replace=True); APP.processEvents()
        self.t7 = self.window.tiles[7]; self.t7.cancel_keep_prompt()
    cleanup = fixtures.UiContracts.cleanup

    def test_countdown_pauses_while_tile_is_hidden_and_restarts_when_visible(self):
        w, t = self.window, self.t7
        w.call_auto_action.trigger()
        self.controller._alerts([snapshot(10, event())], replace=True); APP.processEvents()
        self.controller._alerts([snapshot(10), snapshot(11, event('call', 2, 200))], replace=True); APP.processEvents()
        self.assertEqual(w.focus_bed, 11); self.assertFalse(t.isHidden())
        self.assertFalse(t.keep_bar.isHidden())
        t.hide()   # 仅显式隐藏时暂停；报警本身不会再隐藏其他画面
        self.assertTrue(t.keep_timer.isActive())
        for _ in range(30):
            t.keep_tick()
        self.assertTrue(t.want_video, '不可见期间不能超时停止')
        self.assertEqual(t.keep_remaining, KEEP_SECONDS)
        self.controller._alerts([snapshot(10), snapshot(11)], replace=True); self.window.relayout(); APP.processEvents()
        self.assertFalse(t.isHidden())
        for _ in range(KEEP_SECONDS - 1):
            t.keep_tick()
        self.assertTrue(t.want_video)
        t.keep_tick()
        self.assertFalse(t.want_video)

    def test_first_enable_shows_intro_once_and_default_dir_is_documented(self):
        w = self.window
        w.set_recording_dir(self.dir.name)
        w.record_action.setChecked(True)
        self.info.assert_called_once()
        text = self.info.call_args.args[2]
        for part in (self.dir.name, '90 天', '20GB', '最旧', '设置', '改到其他磁盘'):
            self.assertIn(part, text)
        w.record_action.setChecked(False); w.record_action.setChecked(True)
        self.info.assert_called_once()

    def test_space_pause_shows_top_notice_and_clears_on_recovery(self):
        w = self.window
        w.disk_guard.on_change(True); APP.processEvents()
        self.assertFalse(w.notice.isHidden()); self.assertEqual(w.notice.text(), SPACE_TEXT)
        w.disk_guard.on_change(False); APP.processEvents()
        self.assertTrue(w.notice.isHidden())

    def test_space_check_runs_every_five_minutes_only_when_enabled(self):
        w = self.window
        self.assertEqual(w.space_timer.interval(), 5 * 60 * 1000)
        self.assertIsNone(w.run_space_check())
        w.recording_enabled = True
        calls = []
        w.disk_guard.free_func = lambda p: calls.append(p) or 10 ** 15
        w.run_space_check().join(3)
        self.assertEqual(calls, [w.recording_dir])

    def test_shortening_retention_asks_with_file_count_without_blocking_ui(self):
        from PySide6.QtWidgets import QMessageBox
        w = self.window
        w.set_recording_dir(self.dir.name)
        day = Path(self.dir.name) / '2020-01-01'; day.mkdir()
        (day / '20200101-000000_甲_A.mp4').write_bytes(b'x')
        with patch('bedside_monitor.app.QInputDialog.getInt', return_value=(30, True)), \
                patch('bedside_monitor.app.QMessageBox.question', return_value=QMessageBox.StandardButton.No) as ask:
            w.choose_retention_days()               # 预演计数在后台线程
            self.assertTrue(wait_for(lambda: ask.called))
        self.assertIn('1 个', ask.call_args.args[2])
        self.assertEqual(w.recording_days, 90)

    def test_recording_badge_and_note_clear_on_tile(self):
        t = self.t7
        t.recording_active(True); self.assertFalse(t.rec_badge.isHidden())
        t.recording_active(False); self.assertTrue(t.rec_badge.isHidden())
        t.recording_failed('录像失败：磁盘空间不足'); self.assertIn('录像失败', t.status.text())
        t.recording_failed(''); self.assertNotIn('录像失败', t.status.text())


class HistoryReviewTests(unittest.TestCase):
    def test_slow_player_is_retired_not_destroyed_or_waited_forever(self):
        from PySide6.QtCore import QObject, Signal as Sig
        import bedside_monitor.history as history
        class Slow(QObject):
            opened = Sig(float); frame = Sig(object, float); failed = Sig(str); ended = Sig(); finished = Sig()
            stopped = False; deleted = False
            def stop(self_): self_.stopped = True
            def wait(self_, ms=None): return False          # 线程没来得及结束
            def isFinished(self_): return False
            def deleteLater(self_): self_.deleted = True
        with tempfile.TemporaryDirectory() as d:
            dlg = HistoryDialog(d); self.addCleanup(dlg.deleteLater); settle(dlg)
            player = Slow(); dlg.player = player
            started = time.time(); dlg.stop_player()
            self.assertLess(time.time() - started, 2)
            self.assertTrue(player.stopped and not player.deleted)
            self.assertIn(player, history._RETIRED)
            player.finished.emit()
            self.assertTrue(player.deleted); self.assertNotIn(player, history._RETIRED)


    def test_typing_filters_in_memory_without_rescanning_and_caps_rows(self):
        rows = [dict(path=f'/x/{i}.mp4', started=datetime(2026, 12, 7) - timedelta(minutes=i), name='甲' if i % 2 else '乙',
                     place='A', size=1) for i in range(2005)]
        calls = []
        with patch('bedside_monitor.history.list_recordings', side_effect=lambda d: calls.append(d) or rows):
            dlg = HistoryDialog('/nowhere'); settle(dlg)
            self.addCleanup(dlg.deleteLater)
            self.assertEqual(len(calls), 1)
            self.assertEqual(dlg.table.rowCount(), 2000)
            self.assertIn('2000', dlg.where.text())
            for text in ('甲', '甲乙', ''):
                dlg.search.setText(text)
            self.assertEqual(len(calls), 1, '输入过程中不重扫目录')
            dlg.search.setText('甲')
            self.assertLessEqual(dlg.table.rowCount(), 2000)

    def test_scan_runs_off_the_ui_thread(self):
        main = threading.current_thread()
        seen = []
        def scan(directory):
            seen.append(threading.current_thread()); return []
        with patch('bedside_monitor.history.list_recordings', side_effect=scan):
            dlg = HistoryDialog('/nowhere'); self.addCleanup(dlg.deleteLater); settle(dlg)
        self.assertTrue(seen and seen[0] is not main)

# ---------- 终审补充 ----------
def parse_avcc(extradata):
    """从 avcC 里取出 (SPS 列表, PPS 列表)。"""
    data, pos = bytes(extradata), 5
    count, pos = data[pos] & 0x1f, pos + 1
    sps, pps = [], []
    for _ in range(count):
        n = int.from_bytes(data[pos:pos + 2], 'big'); sps.append(data[pos + 2:pos + 2 + n]); pos += 2 + n
    count, pos = data[pos], pos + 1
    for _ in range(count):
        n = int.from_bytes(data[pos:pos + 2], 'big'); pps.append(data[pos + 2:pos + 2 + n]); pos += 2 + n
    return sps, pps


def split_annexb(blob):
    import re
    starts = [m.start() for m in re.finditer(b'\x00\x00\x01', blob)]
    return [blob[st + 3:(starts[i + 1] if i + 1 < len(starts) else len(blob))].rstrip(b'\x00') for i, st in enumerate(starts)]


class NoEncoderContainer:
    """包住真实输出容器：只要有人为视频建编码器流就失败。"""
    def __init__(self, real):
        self._real, self.added = real, []
    def add_stream(self, name, *args, **kwargs):
        self.added.append(name)
        if name in ('h264', 'libx264', 'hevc', 'libx265'):
            raise AssertionError('录像不应创建视频编码器')
        return self._real.add_stream(name, *args, **kwargs)
    def __getattr__(self, name):
        return getattr(self._real, name)


class TemplateHeaderTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.dir = self.tmp.name
        self.errors = []

    def record(self, src, spec, **kw):
        container = av.open(src, options=kw.get('options') or {})
        self.addCleanup(container.close)
        video = container.streams.video[0]
        real = recording._open_output
        made = []
        def wrapped(*a, **k):
            made.append(NoEncoderContainer(real(*a, **k))); return made[-1]
        s = RecordingSession(video, None, lambda: (1, spec), self.errors.append)
        with patch('bedside_monitor.recording._open_output', wrapped):
            keyframe = None
            for packet in container.demux(video):
                if packet.size and packet.is_keyframe and keyframe is None:
                    keyframe = bytes(packet)
                if packet.size:
                    s.video(packet)
            s.close()
        return keyframe, made

    def test_header_has_the_original_sps_pps_and_no_video_encoder_is_created(self):
        src = make_ts_source(self.dir, frames=30, gop=10)
        spec = RecordingSpec(self.dir + '/rec', '甲', 'A')
        keyframe, made = self.record(src, spec)
        self.assertEqual(self.errors, [])
        (row,) = list_recordings(spec.directory)
        self.assertEqual(inspect(row['path'])['frames'], 30)
        self.assertEqual([m.added for m in made], [[]], '只有视频模板建流，没有 add_stream(视频编码器)')
        original = split_annexb(keyframe)
        want_sps = [n for n in original if n[0] & 0x1f == 7]; want_pps = [n for n in original if n[0] & 0x1f == 8]
        with av.open(row['path']) as out:
            sps, pps = parse_avcc(out.streams.video[0].codec_context.extradata)
            self.assertEqual((out.streams.video[0].codec_context.width, out.streams.video[0].codec_context.height), (160, 90))
        self.assertEqual(sps, want_sps); self.assertEqual(pps, want_pps)

    def test_stream_without_extradata_still_gets_original_sps_from_keyframe(self):
        src = make_cut_ts(self.dir)
        spec = RecordingSpec(self.dir + '/rec2', '甲', 'A')
        keyframe, made = self.record(src, spec, options={'probesize': '2000', 'analyzeduration': '1000'})
        self.assertEqual(self.errors, [])
        (row,) = list_recordings(spec.directory)
        self.assertEqual(inspect(row['path'])['frames'], 50)
        with av.open(row['path']) as out:
            sps, _pps = parse_avcc(out.streams.video[0].codec_context.extradata)
        self.assertEqual(sps, [n for n in split_annexb(keyframe) if n[0] & 0x1f == 7])


# ---------- 解码错误上限 ----------
def fake_packet(decode):
    return types.SimpleNamespace(stream=types.SimpleNamespace(type='video'), decode=decode, size=1, dts=None, pts=None,
                                 time_base=None, is_keyframe=False)


def bad_decode():
    raise av.error.InvalidDataError(1094995529, 'bad')


class DecodeErrorLimitTests(unittest.TestCase):
    def frames(self, packets, step=1.0):
        decoder = BedsideDecoder('rtsp://x')
        video = types.SimpleNamespace(codec_context=types.SimpleNamespace(name='h264', extradata=None))
        source = types.SimpleNamespace(demux=lambda *a: iter(packets))
        clock = {'t': 0.0}
        def now():
            clock['t'] += step; return clock['t']
        with patch('bedside_monitor.video.time.monotonic', now):
            return list(decoder._frames(source, video, None))

    def test_persistent_bad_packets_before_first_frame_raise_after_keyframe_wait(self):
        with self.assertRaises(av.error.InvalidDataError):
            self.frames([fake_packet(bad_decode) for _ in range(12)])

    def test_few_bad_packets_before_first_frame_are_skipped(self):
        good = fake_packet(lambda: ['frame-a'])
        out = self.frames([fake_packet(bad_decode) for _ in range(3)] + [good, fake_packet(bad_decode), good])
        self.assertEqual(out, ['frame-a', 'frame-a'])

    def test_after_a_frame_three_seconds_of_bad_packets_raise(self):
        good = fake_packet(lambda: ['frame-a'])
        with self.assertRaises(av.error.InvalidDataError):
            self.frames([good] + [fake_packet(bad_decode) for _ in range(6)])
        # 出帧后短暂坏包（不到 3 秒）不重连
        self.assertEqual(self.frames([good, fake_packet(bad_decode), fake_packet(bad_decode), good]), ['frame-a', 'frame-a'])

    def test_run_reconnects_on_persistent_bad_stream_instead_of_freezing(self):
        decoder = BedsideDecoder('rtsp://x')
        codec = types.SimpleNamespace(thread_count=0, skip_frame='DEFAULT', flags=0, name='h264', extradata=None)
        source = types.SimpleNamespace(streams=types.SimpleNamespace(video=[types.SimpleNamespace(thread_type='', codec_context=codec)], audio=[]),
                                       demux=lambda *a: iter([fake_packet(bad_decode) for _ in range(20)]),
                                       __enter__=None)
        class Ctx:
            def __enter__(self_): return source
            def __exit__(self_, *a): return False
        recovered = []
        decoder.recovering.connect(lambda text: (recovered.append(text), decoder.cancel.set()))
        clock = {'t': 0.0}
        def now():
            clock['t'] += 1.0; return clock['t']
        with patch('bedside_monitor.video.av.open', return_value=Ctx()), patch('bedside_monitor.video.time.monotonic', now):
            decoder.run()
        self.assertTrue(recovered, '持续坏流必须进入断开+重连，而不是定格')


class HistoryRetireTests(unittest.TestCase):
    def fake(self, finished):
        from PySide6.QtCore import QObject, Signal as Sig
        class P(QObject):
            opened = Sig(float); frame = Sig(object, float); failed = Sig(str); ended = Sig(); finished = Sig()
            stopped = 0; deleted = False
            def stop(self_): self_.stopped += 1
            def wait(self_, ms=None): return False
            def isFinished(self_): return finished
            def deleteLater(self_): self_.deleted = True
        return P()

    def test_already_finished_player_is_released_immediately(self):
        import bedside_monitor.history as history
        with tempfile.TemporaryDirectory() as d:
            dlg = HistoryDialog(d); self.addCleanup(dlg.deleteLater); settle(dlg)
            player = self.fake(True); dlg.player = player
            dlg.stop_player()
            self.assertTrue(player.deleted); self.assertNotIn(player, history._RETIRED)

    def test_stop_retired_stops_every_pending_player_on_quit(self):
        import bedside_monitor.history as history
        a, b = self.fake(False), self.fake(False)
        history._RETIRED.update({a, b})
        self.addCleanup(history._RETIRED.clear)
        history.stop_retired(10)
        self.assertEqual((a.stopped, b.stopped), (1, 1))



if __name__ == '__main__':
    unittest.main()
