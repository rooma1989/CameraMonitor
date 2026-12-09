"""独立床位监护桌面程序入口。"""
from __future__ import annotations

import argparse
import logging
import logging.handlers
import os
import sys
import threading
import time
import re
from pathlib import Path
from PySide6.QtCore import QCoreApplication, QSettings, Qt, QTimer, QEvent, QObject, Signal, QLockFile, QStandardPaths, QSize, QTime
from PySide6.QtGui import QIcon, QKeySequence, QShortcut, QPalette, QColor, QActionGroup
from PySide6.QtWidgets import (QApplication, QMainWindow, QWidget, QVBoxLayout, QHBoxLayout,
    QLabel, QPushButton, QLineEdit, QListWidget, QListWidgetItem, QSplitter, QScrollArea,
    QGridLayout, QCheckBox, QFrame, QStackedWidget, QMessageBox, QDialog, QMenu, QToolButton, QWidgetAction, QFileDialog, QInputDialog)
from camera_monitor.playback import VideoSurface
from camera_monitor.screen_lock import ScreenLock, request_unlock, PasswordSettingsDialog
from camera_monitor.autostart import failure_message
from camera_monitor.choices import ChoiceButton
from camera_monitor.fullscreen_guard import FullscreenGuard, FULLSCREEN_CHECKS_MS, FULLSCREEN_GUARD_SECONDS
from .api import BedsideClient, DEFAULT_BASE_URL
from .autostart import BedsideAutoStart
from .state import title as original_title, resident, alert_entries, claim_id, playback_url, unavailable, bed_claim_state
from .sync import Controller
from .video import BedsideDecoder
from .audio import AudioOutput
from .design import colors, stylesheet, icon
from .widgets import AlarmCard, AlarmList
from .residents import AvatarCache, BedListDelegate, resident_summary, identity_line, occupied_text, resident_name
from .attention import AttentionPolicy, ALARM_TYPES
from .history import stop_retired
from .recording import (RecordingSpec, default_directory, cleanup_old, DEFAULT_RETENTION_DAYS, DiskGuard,
                        SPACE_TEXT, MIN_FREE_BYTES)

logger = logging.getLogger(__name__)
LOG_FILE = 'bedside_monitor.log'
REASSERT_MIN_INTERVAL = 1.0




KEEP_SECONDS = 15


def label(text='', name=''):
    widget = QLabel(text)
    widget.setTextFormat(Qt.TextFormat.PlainText)
    if name:
        widget.setObjectName(name)
    return widget


def title(bed):
    building = str(bed.get('build_name') or bed.get('building_name') or '')
    floor = str(bed.get('floor_name') or '')
    match = re.fullmatch(r'(\d+)\s*(?:层|楼|[Ff])?', floor)
    if match:
        floor = match.group(1) + 'F'
    number = short_title(bed)
    if bed.get('room_name') or bed.get('bed_name'):
        return ' · '.join(v for v in (building, floor, number) if v)
    return original_title(bed)


def floor_label(bed):
    floor = str(bed.get('floor_name') or '')
    match = re.fullmatch(r'(\d+)\s*(?:层|楼|[Ff])?', floor)
    return match.group(1) + 'F' if match else floor


def card_title(bed):
    """左侧床位卡片第一行：楼层 · 房间 · 床号（不含楼栋；楼栋放在 tooltip 里）。"""
    floor = floor_label(bed)
    parts = [floor, str(bed.get('room_name') or ''), str(bed.get('bed_name') or '')]
    if bed.get('room_name') or bed.get('bed_name'):
        return ' · '.join(v for v in parts if v)
    return original_title(bed)


def place_label(bed):
    """录像文件名里的位置：楼层-房间-床号，如 2F-209-1床。"""
    parts = [floor_label(bed), str(bed.get('room_name') or ''), str(bed.get('bed_name') or '')]
    return '-'.join(v for v in parts if v) or original_title(bed)


def short_title(bed):
    room = str(bed.get('room_name') or '').removesuffix('室')
    number = str(bed.get('bed_name') or '').removesuffix('床')
    return '-'.join(v for v in (room, number) if v) or original_title(bed)


class BedsideSurface(VideoSurface):
    """Scope the shared video palette so it cannot recolor overlay controls."""
    selected = Signal()
    def __init__(self):
        super().__init__()
        self.setObjectName('bedsideVideo')

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.selected.emit()
        super().mousePressEvent(event)

    def setStyleSheet(self, _style):
        c = colors('dark')
        super().setStyleSheet('QLabel#bedsideVideo { background: ' + c['video-black']
                             + '; color: ' + c['on-video-muted'] + '; border-radius: 10px; }')


class Tile(QFrame):
    listen_requested = Signal(int)
    selected = Signal(int)
    playback_changed = Signal()
    def __init__(self, controller, cid, parent=None, decoder_factory=BedsideDecoder):
        super().__init__(parent)
        self.setObjectName('card')
        self.controller, self.cid, self.decoder_factory = controller, cid, decoder_factory
        self.decoder = None
        self.claim = {}
        self.active_url = ''
        self.restart_pending = False
        self.want_video = False
        self.playback_source = ''
        self.want_audio = False
        self.audio_live = False
        self.audio_notice = ''
        self.alarm_label = ''
        self.audio_output = None
        self.retiring = False
        self.decoder_live = False
        self.decoder_status = '正在连接床旁屏…'
        self.recording_dir = None     # 非空=开启本机录像
        self.disk_guard = None
        self.record_name = self.record_place = self.record_note = ''
        self.setProperty('alarm', False)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(1, 1, 1, 1)
        layout.setSpacing(0)
        self.surface = BedsideSurface()
        self.surface.selected.connect(lambda: self.selected.emit(int(self.claim.get('bed_id') or 0)))
        self.surface.setMinimumSize(0, 0)
        self.surface.reset('正在准备视频…')
        layout.addWidget(self.surface, 1)
        overlay = QVBoxLayout(self.surface)
        overlay.setContentsMargins(0, 0, 0, 0)
        overlay.setSpacing(0)
        self.header_strip = QFrame()
        self.header_strip.setObjectName('videoStrip')
        header = QHBoxLayout(self.header_strip)
        header.setContentsMargins(12, 8, 12, 8)
        self.heading = label('床位')
        self.heading.setStyleSheet('font-weight: 600; font-size: 14px;')
        self.person = label('', 'muted')
        self.live = label('连接中…', 'live')
        self.rec_badge = label('● 录像中', 'recBadge')
        self.rec_badge.setStyleSheet('color: #ef4444; font-size: 12px; font-weight: 600;')
        self.rec_badge.hide()
        header.addWidget(self.heading)
        header.addWidget(self.person, 1)
        header.addWidget(self.rec_badge)
        header.addWidget(self.live)
        overlay.addWidget(self.header_strip)
        overlay.addStretch(1)
        # 报警/呼叫结束后的“是否保留该视频”提示条：每个格子各自显示，非模态。
        self.keep_bar = QFrame()
        self.keep_bar.setObjectName('videoStrip')
        keep_row = QHBoxLayout(self.keep_bar)
        keep_row.setContentsMargins(12, 6, 12, 6)
        keep_row.setSpacing(8)
        self.keep_label = label('', 'live')
        self.keep_label.setWordWrap(True)
        self.keep_button = QPushButton('保留')
        self.keep_button.setToolTip('保留该视频，继续播放')
        self.keep_button.clicked.connect(self.keep_video)
        keep_row.addWidget(self.keep_label, 1)
        keep_row.addWidget(self.keep_button)
        self.keep_bar.hide()
        overlay.addWidget(self.keep_bar)
        self.keep_remaining = 0
        self.keep_timer = QTimer(self)
        self.keep_timer.setInterval(1000)
        self.keep_timer.timeout.connect(self.keep_tick)
        footer = QFrame()
        footer.setObjectName('videoStrip')
        foot = QVBoxLayout(footer)
        foot.setContentsMargins(12, 6, 12, 8)
        foot.setSpacing(4)
        self.status = label('等待授权', 'muted')
        self.status.setWordWrap(True)
        self.status.setStyleSheet('font-size: 12px;')
        self.source_label = label('', 'muted')
        self.source_label.setWordWrap(True)
        self.source_label.setStyleSheet('font-size: 12px;')
        foot.addWidget(self.source_label)
        foot.addWidget(self.status)
        controls = QHBoxLayout()
        controls.setSpacing(8)
        self.toggle = QPushButton('停止')
        self.toggle.setToolTip('停止画面，继续接收报警')
        self.toggle.clicked.connect(self.toggle_video)
        self.release_button = QPushButton('释放')
        self.release_button.setToolTip('释放床位（与取消左侧勾选等效）')
        self.release_button.clicked.connect(self.release)
        self.listen_button = QPushButton('收听')
        self.listen_button.setToolTip('收听这张床的实时声音；一次只收听一张床')
        self.listen_button.clicked.connect(lambda: self.listen_requested.emit(self.cid))
        controls.addWidget(self.listen_button)
        controls.addStretch()
        controls.addWidget(self.toggle)
        controls.addWidget(self.release_button)
        foot.addLayout(controls)
        overlay.addWidget(footer)
        self.render_timer = QTimer(self)
        self.render_timer.setInterval(33)
        self.render_timer.timeout.connect(self.render)
        self.render_timer.start()
        self.retry_timer = QTimer(self)
        self.retry_timer.setSingleShot(True)
        self.retry_timer.setInterval(3000)
        self.retry_timer.timeout.connect(self.retry)
        self.highlight_timer = QTimer(self)
        self.highlight_timer.setSingleShot(True)
        self.highlight_timer.setInterval(5000)
        self.highlight_timer.timeout.connect(lambda: self.setStyleSheet(''))

    def set_claim(self, claim, bed):
        self.claim = dict(claim)
        self.heading.setText(short_title(bed or claim))
        self.heading.setToolTip(title(bed or claim))
        self.person.setText(resident(bed or claim))
        self.record_name, self.record_place = resident_name(bed or claim), place_label(bed or claim)
        message = unavailable(claim)
        url = playback_url(claim) if self.want_video else ''
        if url != self.active_url:
            self.active_url = url
            self.decoder_live = False
            self.decoder_status = '正在连接床旁屏…'
            self.surface.reset(self.decoder_status)
            self.restart_pending = bool(url)
            self.stop_decoder()
            if self.decoder is None:
                self.start_decoder()
        if not self.want_video:
            self.status.setText('画面已停止，报警仍会显示')
            self.surface.reset('点击“打开画面”查看实时视频')
        elif not url:
            self.status.setText(message or '视频暂不可用，报警仍会显示')
            self.surface.reset(message or '视频暂不可用，报警仍会显示')
        else:
            self.update_status()
        if not url:
            self.live.setText('已停止' if not self.want_video else '离线')
        self.update_badge()
        self.listen_button.setEnabled(bool(url) and self.want_video)
        self.toggle.setText('停止' if self.want_video else '播放')
        self.apply_recording()

    def recording_spec(self):
        if not self.recording_dir or not self.want_video or not self.active_url or self.retiring:
            return None
        return RecordingSpec(self.recording_dir, self.record_name, self.record_place, self.disk_guard)

    def set_recording_dir(self, directory):
        self.recording_dir = directory or None
        self.record_note = ''
        self.apply_recording()

    def apply_recording(self):
        """把期望的录像状态交给解码线程（解码线程始终按包读取，开关随时生效，无需重连）。"""
        decoder = self.decoder
        if decoder is None or not hasattr(decoder, 'set_recording'):
            return
        spec = self.recording_spec()
        if spec is None:
            self.record_note = ''
            self.rec_badge.hide()
        decoder.set_recording(spec)

    def recording_failed(self, text):
        self.record_note = text   # 空串=已恢复，提示自动清除
        self.update_status()

    def recording_active(self, active):
        self.rec_badge.setVisible(bool(active) and not self.retiring)

    def start_decoder(self):
        if not self.active_url or self.retiring or self.decoder is not None:
            return
        self.decoder_live = False
        self.decoder_status = '正在连接床旁屏…'
        self.status.setText(self.decoder_status)
        self.surface.reset(self.decoder_status)
        self.restart_pending = False
        self.audio_live = False
        if self.want_audio and not self.start_audio_output():
            self.want_audio = False
        self.listen_button.setText('静音' if self.want_audio else '收听')
        self.decoder = self.decoder_factory(self.active_url, self, max_width=1280, transport='tcp', listen=self.want_audio)
        decoder, url = self.decoder, self.active_url
        self.record_note = ''
        if hasattr(decoder, 'set_recording'):
            decoder.set_recording(self.recording_spec())
        def current(callback, text):
            if self.decoder is decoder and self.active_url == url and not self.retiring and not self.restart_pending:
                callback(text)
        decoder.ready.connect(lambda text: current(self.ready, text))
        decoder.recovering.connect(lambda text: current(self.recovering, text))
        decoder.error.connect(lambda text: current(self.failed, text))
        if hasattr(decoder, 'audio_state'):
            decoder.audio_state.connect(lambda state: current(self.audio_state, state))
        if hasattr(decoder, 'recording_state'):
            decoder.recording_state.connect(lambda text: current(self.recording_failed, text))
        if hasattr(decoder, 'recording_active'):
            decoder.recording_active.connect(lambda on: current(self.recording_active, on))
        self.decoder.finished.connect(self.decoder_finished)
        self.decoder.start()

    def stop_decoder(self):
        self.retry_timer.stop()
        self.audio_live = False
        if self.audio_output is not None:
            self.audio_output.stop()
        if self.decoder:
            self.decoder.cancel.set()
            pcm = getattr(self.decoder, 'pcm', None)
            if pcm is not None:
                pcm.close()

    def decoder_finished(self):
        finished = self.decoder
        self.decoder = None
        self.rec_badge.hide()
        if finished:
            finished.deleteLater()
        if self.retiring:
            self.deleteLater()
        elif self.active_url and self.want_video:
            if self.restart_pending:
                QTimer.singleShot(0, self.start_decoder)
            else:
                self.retry_timer.start()

    def ready(self, text):
        if not self.active_url or self.retiring:
            return
        self.decoder_live = True
        self.update_badge()
        self.decoder_status = text
        self.update_status()

    def recovering(self, text):
        if not self.active_url or self.retiring:
            return
        self.decoder_live = False
        self.update_badge()
        self.decoder_status = text
        self.status.setText(text)
        self.audio_live = False
        if self.audio_output is not None:
            self.audio_output.stop()
        self.surface.reset(text)

    def failed(self, text):
        if not self.active_url or self.retiring:
            return
        self.decoder_live = False
        self.update_badge()
        self.decoder_status = text
        self.status.setText(text)
        self.surface.reset(text)
        self.audio_live = False
        if self.audio_output is not None:
            self.audio_output.stop()
        self.controller.refresh_claim(self.cid)

    def retry(self):
        if not self.retiring:
            self.controller.refresh_claim(self.cid)
            self.start_decoder()

    def render(self):
        if self.decoder and self.decoder_live and self.active_url and self.want_video and not self.restart_pending:
            image = self.decoder.take_frame()
            if image is not None:
                self.surface.show_frame(image)
            if self.want_audio and self.audio_output is not None and hasattr(self.decoder, 'pcm'):
                self.audio_output.write_from(self.decoder.pcm)

    def update_status(self):
        sound = '收听中' if self.audio_live else '声音连接中' if self.want_audio else '静音'
        self.status.setText(self.decoder_status + ' · ' + (self.audio_notice or sound)
                            + (' · ' + self.record_note if self.record_note else ''))

    def start_audio_output(self):
        if self.audio_output is None:
            self.audio_output = AudioOutput(self)
            self.audio_output.error.connect(self.audio_failed)
        if not self.audio_output.start():
            self.audio_notice = self.audio_output.last_error
            return False
        return True

    def audio_failed(self, message):
        self.audio_notice = message
        self.set_listening(False)

    def audio_state(self, state):
        if not self.want_audio:
            return
        if state == 'playing':
            if not self.start_audio_output():
                self.set_listening(False)
                return
            self.audio_live = True
        elif state == 'unavailable':
            self.audio_notice = '此床声音暂不可用，画面继续显示'
            self.set_listening(False)
            return
        else:
            self.audio_live = False
            if self.audio_output is not None:
                self.audio_output.stop()
        self.update_status()

    def set_listening(self, enabled):
        enabled = bool(enabled and self.want_video and self.active_url and not self.retiring)
        if enabled == self.want_audio:
            return
        self.want_audio = enabled
        self.audio_live = False
        if enabled:
            self.audio_notice = ''
        self.listen_button.setText('静音' if enabled else '收听')
        self.restart_pending = bool(self.active_url)
        self.stop_decoder()
        if self.decoder is None:
            self.start_decoder()
        self.update_status()

    def start_keep_prompt(self, seconds=KEEP_SECONDS):
        """报警/呼叫结束：仅当本格正在播放画面时提示；倒计时结束后停止画面（保留认领与报警）。"""
        if self.retiring or not self.want_video or not self.active_url:
            return
        self.keep_remaining = int(seconds)
        self.keep_label.setText(self.keep_text())
        self.keep_bar.show()
        self.keep_timer.start()

    def keep_text(self):
        return f'报警已结束，是否保留该视频？{self.keep_remaining} 秒后停止画面'

    def keep_tick(self):
        if self.keep_remaining <= 0:
            return   # 没有进行中的提示（已点“保留”或已取消）
        if self.retiring or not self.want_video:
            self.cancel_keep_prompt()
            return
        if self.isHidden():
            # 卡片被显式隐藏时暂停倒计时，重新可见后再从头开始。
            self.keep_remaining = KEEP_SECONDS
            self.keep_label.setText(self.keep_text())
            return
        self.keep_remaining -= 1
        if self.keep_remaining <= 0:
            self.cancel_keep_prompt()
            self.stop_video()
        else:
            self.keep_label.setText(self.keep_text())

    def keep_video(self):
        self.cancel_keep_prompt()

    def cancel_keep_prompt(self):
        self.keep_timer.stop()
        self.keep_remaining = 0
        self.keep_bar.hide()

    def toggle_video(self):
        if self.want_video:
            self.stop_video()
        else:
            self.play_video()

    def play_video(self, source='manual', reason=''):
        if self.retiring:
            return
        was_playing = self.want_video
        self.cancel_keep_prompt()
        if source == 'manual' or not was_playing or self.playback_source == 'alarm':
            self.playback_source = source
            self.source_label.setText('手动播放' if source == 'manual' else '报警自动播放 · ' + reason)
        self.want_video = True
        self.set_claim(self.claim, next((b for b in self.controller.beds if int(b['bed_id']) == int(self.claim['bed_id'])), {}))
        self.playback_changed.emit()

    def stop_video(self):
        self.cancel_keep_prompt()
        if self.want_video:
            self.want_video = self.want_audio = False
            self.playback_source = ''
            self.source_label.clear()
            self.listen_button.setText('收听')
            self.set_claim(self.claim, next((b for b in self.controller.beds if int(b['bed_id']) == int(self.claim['bed_id'])), {}))
            self.playback_changed.emit()
        else:
            self.stop_decoder()

    def update_badge(self):
        self.live.setProperty('offline', not self.decoder_live)
        self.live.setProperty('alarm', bool(self.property('alarm')))
        if self.property('alarm'):
            text = self.alarm_label or '报警中'
        elif self.decoder_live:
            text = '● LIVE'
        else:
            text = '已停止' if not self.want_video else '连接中…' if self.active_url else '离线'
        self.live.setText(text)
        self.live.style().unpolish(self.live)
        self.live.style().polish(self.live)

    def set_alarm(self, enabled, text=None):
        was = bool(self.property('alarm'))
        if enabled:
            self.cancel_keep_prompt()   # 倒计时期间又来新报警：取消提示，画面不停
        elif was:
            self.start_keep_prompt()
        if text is not None:
            self.alarm_label = text
        self.setProperty('alarm', bool(enabled))
        self.header_strip.setProperty('alarm', bool(enabled))
        for widget in (self, self.header_strip):
            widget.style().unpolish(widget)
            widget.style().polish(widget)
            widget.update()
        self.update_badge()

    def release(self):
        self.cancel_keep_prompt()
        self.stop_video()
        self.controller.release(self.cid)

    def retire(self):
        self.retiring = True
        self.cancel_keep_prompt()
        self.want_audio = False
        self.active_url = ''
        self.render_timer.stop()
        self.stop_decoder()
        self.hide()
        if self.decoder is None:
            self.deleteLater()


class BedsideWindow(QMainWindow):
    alarm_signature = None
    network_notice_text = ''   # 当前黄条若是网络失败提示，记下其文字，网络恢复时才收起
    shutdown_complete = Signal()
    space_paused_changed = Signal(bool)
    retention_counted = Signal(int, int)
    def __init__(self, controller, settings, autostart=None, decoder_factory=BedsideDecoder):
        super().__init__()
        self.controller, self.settings = controller, settings
        self.autostart = autostart or BedsideAutoStart()
        self.decoder_factory = decoder_factory
        self.tiles, self.retired_tiles = {}, []
        self.attention = AttentionPolicy(settings)
        # 这些旧字段只保留自动收听目标，不再决定网格的可见性或列数。
        self.focus_bed = None
        self.focus_event_key = None
        self.manual_focus_bed = None
        self.seen_auto_events = {}
        self.applying_alarm_batch = False
        self.selected_bed = None
        self.audio_policy_key = None
        # 手动静音按床（cid）记住：只在用户对该床点“收听”或该床被释放时清除
        self.manually_muted_cids = set()
        self.saved_scroll = 0
        self.avatar_cache = AvatarCache(self)
        self.avatar_cache.updated.connect(self.repaint_beds)
        self.alert_keys = set()
        self.close_allowed = False
        self.quitting = False
        self.session_ending = False
        # 启动自动全屏后的保护期：被系统挤出全屏时悄悄拉回去（见 camera_monitor/fullscreen_guard.py）
        self.fullscreen_guard = FullscreenGuard()
        self.last_reassert = None
        self.lock = ScreenLock(settings)
        self.setWindowTitle('床位监护 · 护理工作站')
        self.resize(1440, 900)
        self.setMinimumSize(950, 650)
        self.theme = str(settings.value('theme', 'dark'))
        if self.theme not in ('dark', 'light'):
            self.theme = 'dark'
        self.bed_filter = 'all'
        self.rendering_beds = False
        self.render_pending = False
        self.dismissed_losses = set()
        self.current_losses = {}
        self.drawer_open = False
        self.setStyleSheet(stylesheet(self.theme))
        root = QWidget()
        root.setObjectName('workspace')
        outer = QVBoxLayout(root)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        self.top = QFrame()
        self.top.setObjectName('top')
        self.top.setFixedHeight(56)
        bar = QHBoxLayout(self.top)
        bar.setContentsMargins(16, 0, 16, 0)
        bar.setSpacing(12)
        self.brand_mark = label('', 'brandMark')
        self.brand_mark.setFixedSize(28, 28)
        bar.addWidget(self.brand_mark)
        bar.addWidget(label('床位监护', 'brand'))
        self.institution = label('护理工作站', 'muted')
        self.institution.setMinimumWidth(0)
        bar.addWidget(self.institution, 1)
        self.clock_label = label('', 'clock')
        bar.addWidget(self.clock_label)
        bar.addStretch()
        self.connection = label('请登录', 'connection')
        self.connection.setFixedHeight(24)
        self.connection.setToolTip('实时通道断开时使用网络轮询继续接收报警及续租')
        bar.addWidget(self.connection)
        self.fullscreen = QPushButton('全屏')
        self.fullscreen.setObjectName('ghost')
        self.fullscreen.clicked.connect(self.toggle_fullscreen)
        bar.addWidget(self.fullscreen)
        self.settings_button = QToolButton()
        self.settings_button.setObjectName('ghost')
        self.settings_button.setProperty('menuRole', 'settings')
        self.settings_button.setFixedSize(36, 36)
        self.settings_button.setToolTip('设置')
        self.settings_button.setAccessibleName('设置')
        self.settings_menu = QMenu(self)
        self.settings_button.setMenu(self.settings_menu)
        self.settings_button.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        bar.addWidget(self.settings_button)
        # Retain the established checkbox methods as the settings model, with menu actions as UI.
        self.auto = QCheckBox('开机启动', self)
        self.auto.hide()
        self.auto.setChecked(str(settings.value('autostart', False)).lower() in ('1', 'true'))
        self.auto.toggled.connect(self.set_autostart)
        self.auto_action = self.settings_menu.addAction('开机启动')
        self.auto_action.setCheckable(True)
        self.auto_action.setChecked(self.auto.isChecked())
        # PySide6 会把 triggered 接到无参重载，直接连 setChecked 会报错且不保存：必须用 lambda 显式传 checked
        self.auto_action.triggered.connect(lambda checked=False: self.auto.setChecked(bool(checked)))
        self.auto.toggled.connect(self.auto_action.setChecked)
        self.auto_fullscreen = QCheckBox('启动全屏', self)
        self.auto_fullscreen.hide()
        self.auto_fullscreen.setChecked(str(settings.value('start_fullscreen', False)).lower() in ('1', 'true'))
        self.auto_fullscreen.toggled.connect(self.save_start_fullscreen)
        self.fullscreen_action = self.settings_menu.addAction('启动时全屏')
        self.fullscreen_action.setCheckable(True)
        self.fullscreen_action.setChecked(self.auto_fullscreen.isChecked())
        self.fullscreen_action.triggered.connect(lambda checked=False: self.auto_fullscreen.setChecked(bool(checked)))
        self.auto_fullscreen.toggled.connect(self.fullscreen_action.setChecked)
        self.settings_menu.addAction('全屏密码…', self.password_settings)
        self.settings_menu.addSeparator()
        self.call_auto_action = self.attention_action('呼叫时自动播放视频', 'call_auto')
        self.sleep_auto_action = self.attention_action('床带报警时自动播放视频', 'sleep_auto')
        alarm_types = self.settings_menu.addMenu('自动播放视频的床带报警类型')
        self.alarm_type_actions = {}
        for key, text in ALARM_TYPES.items():
            action = alarm_types.addAction(text)
            action.setCheckable(True)
            action.setChecked(key in self.attention.types)
            action.toggled.connect(lambda checked, k=key: self.set_alarm_type(k, checked))
            self.alarm_type_actions[key] = action
        self.default_audio_action = self.attention_action('连上画面自动收听', 'default_audio')
        self.settings_menu.addSeparator()
        self.recording_enabled = str(settings.value('recording/enabled', False)).lower() in ('1', 'true')
        self.recording_dir = str(settings.value('recording/dir', '') or '') or default_directory()
        try:
            days = int(settings.value('recording/days', DEFAULT_RETENTION_DAYS))
        except (TypeError, ValueError):
            days = DEFAULT_RETENTION_DAYS
        self.recording_days = min(3650, max(1, days))
        self.history_dialog = None
        self.cleanup_running = False
        self.disk_guard = DiskGuard(on_change=self.space_paused_changed.emit)
        self.space_paused_changed.connect(self.show_space_paused)
        self.retention_counted.connect(self.confirm_retention)
        self.record_action = self.settings_menu.addAction('录制视频')
        self.record_action.setCheckable(True)
        self.record_action.setChecked(self.recording_enabled)
        self.record_action.setToolTip('开启后，所有正在播放画面的床位都会录像保存到本机（默认关闭）')
        self.record_action.toggled.connect(self.set_recording_enabled)
        self.record_dir_action = self.settings_menu.addAction('录像保存位置…', self.choose_recording_dir)
        self.record_dir_action.setToolTip(self.recording_dir)
        self.record_days_action = self.settings_menu.addAction('录像保留天数…', self.choose_retention_days)
        self.record_history_action = self.settings_menu.addAction('录像历史…', self.open_history)
        self.settings_menu.addSeparator()
        theme_menu = self.settings_menu.addMenu('主题')
        self.theme_group = QActionGroup(self)
        self.theme_actions = {}
        for value, name in (('dark', '深色'), ('light', '浅色')):
            action = theme_menu.addAction(name)
            action.setCheckable(True)
            action.setChecked(value == self.theme)
            action.triggered.connect(lambda _checked=False, v=value: self.apply_theme(v))
            self.theme_group.addAction(action)
            self.theme_actions[value] = action
        self.settings_menu.addSeparator()
        # 检查更新：只提示、不强制；自动检查由 main() 在启动后调用 updates.start()
        from camera_monitor import updater
        from . import __version__
        self.updates = updater.UpdateController(updater.BEDSIDE_MONITOR, __version__, settings,
                                                _UpdateHost(self), parent=self)
        self.update_action = self.settings_menu.addAction(f'检查更新（当前 v{__version__}）',
                                                          lambda: self.updates.check(manual=True))
        self.account_button = QToolButton()
        self.account_button.setText('工作站')
        self.account_button.setObjectName('ghost')
        self.account_button.setProperty('menuRole', 'account')
        self.account_button.setFixedHeight(32)
        self.account_button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.account_button.setToolTip('工作站与授权码')
        self.account_menu = QMenu(self)
        self.account_info = self.account_menu.addAction('护理工作站')
        self.account_info.setEnabled(False)
        self.account_menu.addSeparator()
        self.change_code = QPushButton('更换授权码')
        self.change_code.setObjectName('danger')
        self.change_code.setToolTip('释放当前床位、清除本机登录，再输入新的授权码')
        self.change_code.clicked.connect(self.logout)
        change_action = QWidgetAction(self.account_menu)
        change_action.setDefaultWidget(self.change_code)
        self.account_menu.addAction(change_action)
        self.account_menu.addAction('退出登录', self.logout)
        self.account_button.setMenu(self.account_menu)
        self.account_button.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        bar.addWidget(self.account_button)
        self.clock_timer = QTimer(self)
        self.clock_timer.setInterval(1000)
        self.clock_timer.timeout.connect(lambda: self.clock_label.setText(QTime.currentTime().toString('HH:mm:ss')))
        self.clock_timer.start()
        self.clock_timer.timeout.emit()
        outer.addWidget(self.top)
        self.notice = label('', 'notice')
        self.notice.setWordWrap(True)
        self.notice.hide()
        outer.addWidget(self.notice)
        self.claim_bar = QFrame()
        self.claim_bar.setObjectName('claimBar')
        claim_row = QHBoxLayout(self.claim_bar)
        claim_row.setContentsMargins(0, 0, 0, 0)
        claim_row.setSpacing(0)
        self.claim_notice = label('', 'claimNotice')
        self.claim_notice.setWordWrap(True)
        claim_row.addWidget(self.claim_notice, 1)
        self.claim_close = QPushButton('关闭')
        self.claim_close.setObjectName('claimClose')
        self.claim_close.setToolTip('关闭这条提示（不影响认领）')
        self.claim_close.clicked.connect(self.dismiss_claim_notice)
        claim_row.addWidget(self.claim_close)
        self.claim_bar.hide()
        outer.addWidget(self.claim_bar)
        self.pages = QStackedWidget()
        outer.addWidget(self.pages, 1)
        self.build_login()
        self.build_workspace()
        self.setCentralWidget(root)
        self.apply_theme(self.theme)
        controller.beds_changed.connect(self.beds_changed)
        controller.claims_changed.connect(self.claims_changed)
        controller.alerts_changed.connect(self.alerts_changed)
        controller.notice.connect(self.show_notice)
        controller.network_notice.connect(self.show_network_notice)
        controller.network_restored.connect(self.hide_network_notice)
        controller.lost_claims_changed.connect(self.lost_claims_changed)
        controller.pending_changed.connect(self.schedule_render_beds)
        controller.session_changed.connect(self.session_changed)
        controller.connection_changed.connect(self.connection_changed)
        controller.busy_changed.connect(self.login_busy)
        controller.exit_ready.connect(self.released_for_quit)
        self.cleanup_timer = QTimer(self)
        self.cleanup_timer.setInterval(3600 * 1000)
        self.cleanup_timer.timeout.connect(self.run_cleanup)
        self.cleanup_timer.start()
        QTimer.singleShot(0, self.run_cleanup)
        self.space_timer = QTimer(self)
        self.space_timer.setInterval(5 * 60 * 1000)
        self.space_timer.timeout.connect(self.run_space_check)
        self.space_timer.start()
        self.close_timer = QTimer(self)
        self.close_timer.setInterval(100)
        self.close_timer.timeout.connect(self.finish_close)
        QShortcut(QKeySequence('F11'), self, activated=self.toggle_fullscreen)
        QShortcut(QKeySequence('Escape'), self, activated=self.exit_fullscreen)

    def build_login(self):
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.addStretch()
        card = QFrame()
        card.setObjectName('card')
        card.setMaximumWidth(520)
        form = QVBoxLayout(card)
        form.setContentsMargins(34, 30, 34, 30)
        form.setSpacing(18)
        form.addWidget(label('登录床位监护工作站', 'brand'))
        note = label('输入管理员提供的床位监护授权码。电脑需与床旁屏连接同一局域网。', 'muted')
        note.setWordWrap(True)
        form.addWidget(note)
        self.code = QLineEdit()
        self.code.setEchoMode(QLineEdit.EchoMode.Password)
        self.code.setMaxLength(64)
        self.code.setPlaceholderText('床位监护授权码')
        self.code.returnPressed.connect(self.login)
        form.addWidget(self.code)
        self.login_button = QPushButton('登录工作站')
        self.login_button.setObjectName('primary')
        self.login_button.clicked.connect(self.login)
        form.addWidget(self.login_button)
        form.addWidget(label('授权码仅保存在系统安全存储中', 'muted'))
        row = QHBoxLayout()
        row.addStretch()
        row.addWidget(card)
        row.addStretch()
        layout.addLayout(row)
        layout.addStretch()
        self.pages.addWidget(page)

    def build_workspace(self):
        self.workspace_page = page = QWidget()
        self.body = layout = QHBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        self.bed_panel = sidebar = QFrame()
        sidebar.setObjectName('rail')
        side = QVBoxLayout(sidebar)
        side.setContentsMargins(12, 16, 12, 12)
        side.setSpacing(12)
        header = QHBoxLayout()
        header.addWidget(label('机构床位', 'section'), 1)
        self.bed_count = label('0', 'badge')
        header.addWidget(self.bed_count)
        side.addLayout(header)
        self.search = QLineEdit()
        self.search.setObjectName('bedSearch')
        self.search.setPlaceholderText('搜索房间、床号或姓名')
        self.search.setClearButtonEnabled(True)
        self.search_action = self.search.addAction(QIcon(), QLineEdit.ActionPosition.LeadingPosition)
        self.search.textChanged.connect(self.render_beds)
        side.addWidget(self.search)
        chips = QHBoxLayout()
        chips.setSpacing(6)
        self.filter_buttons = {}
        for key, text in (('all', '全部'), ('mine', '本站 0'), ('free', '未认领 0')):
            button = QPushButton(text)
            button.setObjectName('chip')
            button.setCheckable(True)
            button.setChecked(key == 'all')
            button.clicked.connect(lambda _checked=False, k=key: self.set_bed_filter(k))
            chips.addWidget(button)
            self.filter_buttons[key] = button
        side.addLayout(chips)
        bulk = QHBoxLayout()
        bulk.setSpacing(6)
        self.claim_all_button = QPushButton('全部认领')
        self.claim_all_button.setToolTip('认领所有无人占用的床位')
        self.claim_all_button.clicked.connect(self.claim_all)
        self.cancel_all_button = QPushButton('全部取消')
        self.cancel_all_button.setToolTip('释放本站全部已认领床位')
        self.cancel_all_button.clicked.connect(self.release_all)
        bulk.addWidget(self.claim_all_button)
        bulk.addWidget(self.cancel_all_button)
        side.addLayout(bulk)
        self.play_selected_button = QPushButton('播放选中床位')
        self.play_selected_button.setToolTip('选择本站已认领床位后播放；也可双击床位。勾选认领不会播放。')
        self.play_selected_button.setEnabled(False)
        self.play_selected_button.clicked.connect(self.play_selected_bed)
        side.addWidget(self.play_selected_button)
        self.bed_list = QListWidget()
        self.bed_list.setItemDelegate(BedListDelegate(self.avatar_cache, lambda: self.theme, self.bed_list))
        self.bed_list.currentItemChanged.connect(self.selection_changed)
        self.bed_list.itemDoubleClicked.connect(self.play_bed_item)
        self.bed_list.itemChanged.connect(self.bed_checked)
        side.addWidget(self.bed_list, 1)
        layout.addWidget(sidebar)
        self.center = center = QWidget()
        center.setMinimumWidth(0)
        middle = QVBoxLayout(center)
        middle.setContentsMargins(0, 0, 0, 0)
        middle.setSpacing(0)
        toolbar = QFrame()
        toolbar.setObjectName('toolbar')
        controls = QHBoxLayout(toolbar)
        controls.setContentsMargins(16, 12, 16, 12)
        controls.setSpacing(8)
        self.summary = label('我的监护 · 0', 'section')
        controls.addWidget(self.summary, 1)
        controls.addWidget(label('每行', 'subtle'))
        # The shared choice model also exposes automatic layout in Settings.
        self.columns = ChoiceButton()
        self.columns.setParent(self)
        choices = ['自动', '1', '2', '3', '4']
        self.columns.addItems(choices)
        saved = str(self.settings.value('columns', '自动'))
        self.columns.setCurrentIndex(choices.index(saved) if saved in choices else 0)
        self.columns.hide()
        self.columns.menu().setStyleSheet('QMenu { background: white; color: #172b45; border: 1px solid #cbd5e1; } QMenu::item { padding: 7px 24px; } QMenu::item:selected { background: #2563eb; color: white; }')
        palette = QPalette(self.columns.menu().palette())
        for role, value in ((QPalette.ColorRole.Window, '#ffffff'), (QPalette.ColorRole.Base, '#ffffff'),
                            (QPalette.ColorRole.Text, '#172b45'), (QPalette.ColorRole.WindowText, '#172b45')):
            palette.setColor(role, QColor(value))
        self.columns.menu().aboutToShow.connect(lambda: self.columns.menu().setPalette(palette))
        self.columns.currentIndexChanged.connect(self.relayout)
        self.settings_menu.addSeparator()
        self.auto_layout_action = self.settings_menu.addAction('自动布局')
        self.auto_layout_action.setCheckable(True)
        self.auto_layout_action.setChecked(saved == '自动')
        self.auto_layout_action.triggered.connect(lambda _checked=False: self.choose_columns(0))
        segment = QFrame()
        segment.setObjectName('segment')
        segments = QHBoxLayout(segment)
        segments.setContentsMargins(2, 2, 2, 2)
        segments.setSpacing(0)
        self.column_buttons = {}
        for n in range(1, 5):
            button = QPushButton(str(n))
            button.setObjectName('segmentButton')
            button.setCheckable(True)
            button.setAccessibleName(f'每行 {n} 个画面')
            button.clicked.connect(lambda _checked=False, count=n: self.choose_columns(count))
            segments.addWidget(button)
            self.column_buttons[n] = button
        controls.addWidget(segment)
        self.refresh_button = QPushButton('刷新')
        self.refresh_button.clicked.connect(self.refresh_beds)
        controls.addWidget(self.refresh_button)
        middle.addWidget(toolbar)
        self.focus_hint = label('', 'subtle')
        self.focus_hint.setWordWrap(True)
        self.focus_hint.setContentsMargins(16, 4, 16, 4)
        self.focus_hint.hide()
        middle.addWidget(self.focus_hint)
        self.empty = label('从左侧认领床位', 'empty')
        self.empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.empty.setWordWrap(True)
        middle.addWidget(self.empty, 1)
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.wall = QWidget()
        self.wall.setObjectName('workspace')
        self.grid = QGridLayout(self.wall)
        self.grid.setContentsMargins(12, 12, 12, 12)
        self.grid.setSpacing(8)
        self.scroll.setWidget(self.wall)
        self.layout_timer = QTimer(self)
        self.layout_timer.setSingleShot(True)
        self.layout_timer.timeout.connect(self.relayout)
        self.scroll.viewport().installEventFilter(self)
        middle.addWidget(self.scroll, 1)
        layout.addWidget(center, 1)
        self.alarm_panel = alarms = QFrame()
        alarms.setObjectName('rail')
        right = QVBoxLayout(alarms)
        right.setContentsMargins(12, 16, 12, 12)
        right.setSpacing(12)
        alarm_header = QHBoxLayout()
        self.alarm_heading = label('当前报警', 'section')
        alarm_header.addWidget(self.alarm_heading, 1)
        self.alarm_count = label('0', 'badge')
        alarm_header.addWidget(self.alarm_count)
        self.drawer_close = QPushButton('收起')
        self.drawer_close.clicked.connect(self.toggle_alarm_drawer)
        self.drawer_close.hide()
        alarm_header.addWidget(self.drawer_close)
        right.addLayout(alarm_header)
        self.alarm_empty = label('暂无报警', 'subtle')
        self.alarm_empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        right.addWidget(self.alarm_empty)
        self.alarm_list = AlarmList()
        self.alarm_list.itemClicked.connect(self.open_alarm)
        right.addWidget(self.alarm_list, 1)
        hint = label('仅显示本站认领床位的报警。点击报警可定位到对应画面。', 'subtle')
        hint.setWordWrap(True)
        right.addWidget(hint)
        layout.addWidget(alarms)
        self.alarm_drawer_button = QPushButton('报警\n0')
        self.alarm_drawer_button.setObjectName('ghost')
        self.alarm_drawer_button.setFixedWidth(56)
        self.alarm_drawer_button.setAccessibleName('展开当前报警')
        self.alarm_drawer_button.clicked.connect(self.toggle_alarm_drawer)
        self.alarm_drawer_button.hide()
        layout.addWidget(self.alarm_drawer_button)
        self.pages.addWidget(page)

    def apply_theme(self, theme):
        self.theme = theme if theme in ('dark', 'light') else 'dark'
        self.settings.setValue('theme', self.theme)
        self.setStyleSheet(stylesheet(self.theme))
        c = colors(self.theme)
        self.brand_mark.setPixmap(icon('brand', '#ffffff', 20).pixmap(20, 20))
        self.fullscreen.setIcon(icon('fullscreen', c['ink-muted']))
        self.settings_button.setIcon(icon('settings', c['ink-muted']))
        self.account_button.setIcon(icon('logout', c['ink-muted']))
        self.refresh_button.setIcon(icon('refresh', c['ink']))
        self.search_action.setIcon(icon('search', c['ink-subtle']))
        for key, action in self.theme_actions.items():
            action.setChecked(key == self.theme)
        self.settings.sync()
        for tile in self.tiles.values():
            tile.setStyleSheet('')
            tile.set_alarm(tile.property('alarm'))
        if self.controller.alerts:
            self.alerts_changed(self.controller.alerts)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if not hasattr(self, 'alarm_panel'):
            return
        wide = self.width() >= 1280
        rail_width = 300 if self.width() >= 1680 else 280 if wide else 230
        self.bed_panel.setFixedWidth(rail_width)
        self.alarm_drawer_button.setVisible(not wide)
        self.drawer_close.setVisible(not wide)
        self.clock_label.setVisible(self.width() >= 1180)
        if wide:
            if self.body.indexOf(self.alarm_panel) < 0:
                self.body.insertWidget(2, self.alarm_panel)
            self.drawer_open = False
            self.alarm_panel.setFixedWidth(340 if self.width() >= 1680 else 320)
            self.alarm_panel.show()
        else:
            if self.body.indexOf(self.alarm_panel) >= 0:
                self.body.removeWidget(self.alarm_panel)
                self.alarm_panel.setParent(self.workspace_page)
            self.alarm_panel.setVisible(self.drawer_open)
            if self.drawer_open:
                self.position_alarm_drawer()
        self.layout_timer.start(0)

    def position_alarm_drawer(self):
        self.alarm_panel.setFixedWidth(320)
        self.alarm_panel.setGeometry(max(0, self.workspace_page.width() - 376), 0, 320, self.workspace_page.height())
        self.alarm_panel.raise_()

    def toggle_alarm_drawer(self):
        self.drawer_open = not self.drawer_open
        self.alarm_panel.setVisible(self.drawer_open)
        if self.drawer_open:
            self.position_alarm_drawer()

    def set_bed_filter(self, value):
        self.bed_filter = value
        for key, button in self.filter_buttons.items():
            button.setChecked(key == value)
        self.render_beds()

    def bed_checked(self, item):
        """护工勾选=认领，取消勾选=释放。程序重建列表时不会走到这里（见 rendering_beds）。"""
        bed = item.data(Qt.ItemDataRole.UserRole)
        if self.rendering_beds or not isinstance(bed, dict):
            return
        bid = int(bed['bed_id'])
        mine = {int(c['bed_id']): cid for cid, c in self.controller.claims.items()}
        wanted = item.checkState() == Qt.CheckState.Checked
        if bid in self.controller.in_flight():
            pass
        elif wanted and bid not in mine and self.bed_state(bed) == 'free':
            self.controller.claim(bed)
        elif not wanted and bid in mine:
            tile = self.tiles.get(mine[bid])
            if tile is not None:
                tile.release()
            else:
                self.controller.release(mine[bid])
        # 无论请求是否发出，都按控制器的真实状态重画，失败/被拒时勾选自动回到原样。
        self.schedule_render_beds()

    def schedule_render_beds(self):
        if not self.quitting and not self.render_pending:
            self.render_pending = True
            QTimer.singleShot(0, self.flush_render_beds)

    def flush_render_beds(self):
        self.render_pending = False
        if not self.quitting:
            self.render_beds()

    def claim_all(self):
        self.controller.claim_all()

    def choose_columns(self, index):
        self.columns.setCurrentIndex(index)
        self.relayout()  # 点已选项时下拉框不发信号，需手动刷新按钮勾选状态

    def refresh_beds(self):
        self.refresh_button.setEnabled(False)
        self.refresh_button.setText('刷新中…')
        self.controller.refresh()
        QTimer.singleShot(5000, self.finish_refresh)

    def finish_refresh(self):
        self.refresh_button.setEnabled(True)
        self.refresh_button.setText('刷新')

    def login(self):
        self.notice.hide()
        self.controller.login(self.code.text())

    def login_busy(self, busy):
        self.login_button.setEnabled(not busy)
        self.login_button.setText('正在连接…' if busy else '登录工作站')

    def session_changed(self, profile):
        if profile is None:
            self.seen_auto_events.clear()
        self.avatar_cache.clear()
        self.pages.setCurrentIndex(1 if profile is not None else 0)
        if profile is not None:
            self.code.clear()
            self.institution.setText(str(profile.get('institution_name') or profile.get('name') or '护理工作站'))
            name = str(profile.get('name') or '工作站')
            self.account_button.setText(name[:10])
            self.account_info.setText(name)
            self.notice.hide()
        else:
            self.institution.setText('护理工作站')
            self.account_button.setText('工作站')
            self.account_info.setText('护理工作站')
            self.pages.setEnabled(True)
            self.change_code.setEnabled(True)

    def lost_claims_changed(self, losses):
        self.current_losses = {cid: row['message'] for cid, row in losses.items()}
        shown = [m for cid, m in self.current_losses.items() if (cid, m) not in self.dismissed_losses]
        self.claim_notice.setText('\n'.join(shown))
        self.claim_notice.setVisible(bool(shown))
        self.claim_bar.setVisible(bool(shown))

    def dismiss_claim_notice(self):
        self.dismissed_losses.update(self.current_losses.items())
        self.claim_notice.hide()
        self.claim_bar.hide()

    def show_notice(self, text):
        self.network_notice_text = ''
        self.notice.setText(text)
        self.notice.show()

    def show_network_notice(self, text):
        self.show_notice(text)
        self.network_notice_text = text

    def hide_network_notice(self):
        # 只收起网络失败提示；黄条已换成其他内容（或已被收起）时不动。
        if self.network_notice_text and not self.notice.isHidden() and self.notice.text() == self.network_notice_text:
            self.notice.hide()
        self.network_notice_text = ''

    def connection_changed(self, online):
        self.connection.setText('● 报警已连接' if online else '● 报警重连中…' if self.controller.logged_in else '● 请重新登录')
        self.connection.setToolTip('此状态表示报警服务连接；视频是否接通请查看各床位画面。')
        self.connection.setProperty('online', bool(online))
        self.connection.style().unpolish(self.connection)
        self.connection.style().polish(self.connection)

    def beds_changed(self, beds):
        self.finish_refresh()
        self.render_beds()
        self.claims_changed(self.controller.claims)

    def bed_state(self, bed):
        return bed_claim_state(bed, {int(c['bed_id']) for c in self.controller.claims.values()})

    def render_beds(self):
        self.avatar_cache.set_beds(self.controller.beds)
        selected = self.bed_list.currentItem()
        selected_id = (selected.data(Qt.ItemDataRole.UserRole) or {}).get('bed_id') if selected else None
        scroll = self.bed_list.verticalScrollBar().value()
        flight = self.controller.in_flight()
        self.rendering_beds = True
        self.bed_list.blockSignals(True)
        self.bed_list.clear()
        query = self.search.text().strip().casefold()
        available = {int(b['bed_id']) for b in self.controller.beds if self.bed_state(b) == 'free'}
        self.bed_count.setText(str(len(self.controller.beds)))
        mine_count = sum(self.bed_state(b) == 'mine' for b in self.controller.beds)
        self.filter_buttons['mine'].setText(f'本站 {mine_count}')
        self.filter_buttons['free'].setText(f'未认领 {len(available)}')
        def natural(text):
            return tuple((0, int(v)) if v.isdigit() else (1, v.casefold()) for v in re.split(r'(\d+)', text))
        beds = sorted(self.controller.beds, key=lambda b: ({'mine': 0, 'free': 1, 'other': 2}[self.bed_state(b)], natural(title(b))))
        for bed in beds:
            info = resident_summary(bed)
            name, person, state = title(bed), info['name'], self.bed_state(bed)
            if query and query not in (name + person).casefold():
                continue
            if self.bed_filter != 'all' and state != self.bed_filter:
                continue
            status = '本站' if state == 'mine' else '' if state == 'other' else '未认领'
            if state == 'mine':
                status += ' · 在线' if (bed.get('device') or {}).get('online') else ' · 离线'
            busy = flight.get(int(bed['bed_id']))
            if busy:
                status = '认领中…' if busy == 'claim' else '释放中…'
            occupied = occupied_text(bed) if state == 'other' or (state == 'free' and int(bed['bed_id']) in self.controller.occupied) else ''
            lines = [card_title(bed), identity_line(bed), info['care']] + ([status] if status else []) + ([occupied] if occupied else [])
            item = QListWidgetItem('\n'.join(lines))
            item.setData(Qt.ItemDataRole.UserRole, bed)
            item.setData(int(Qt.ItemDataRole.UserRole) + 1, status)
            item.setData(int(Qt.ItemDataRole.UserRole) + 3, state)
            item.setData(int(Qt.ItemDataRole.UserRole) + 4, occupied)
            item.setToolTip('\n'.join([name] + lines[1:]))
            if state in ('free', 'mine'):
                # 勾选状态以控制器的认领集合和在途集合为准；在途时显示半选并禁止再点。
                if busy:
                    item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsUserCheckable)
                    item.setCheckState(Qt.CheckState.PartiallyChecked)
                else:
                    item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
                    item.setCheckState(Qt.CheckState.Checked if state == 'mine' else Qt.CheckState.Unchecked)
            elif state == 'other':
                item.setFlags(Qt.ItemFlag.ItemIsEnabled)
                item.setForeground(QColor(colors(self.theme)['ink-subtle']))
            self.bed_list.addItem(item)
            if bed.get('bed_id') == selected_id:
                self.bed_list.setCurrentItem(item)
        if self.bed_list.count() == 0:
            item = QListWidgetItem('没有匹配的床位' if query or self.bed_filter != 'all' else '暂无已绑定床旁屏的床位')
            item.setFlags(Qt.ItemFlag.NoItemFlags)
            self.bed_list.addItem(item)
        self.bed_list.blockSignals(False)
        self.rendering_beds = False
        self.bed_list.verticalScrollBar().setValue(scroll)
        self.claim_all_button.setEnabled(any(self.bed_state(b) == 'free' and int(b['bed_id']) not in flight
                                             for b in self.controller.beds))
        self.cancel_all_button.setEnabled(bool(self.controller.claims) and 'release' not in flight.values())
        self.update_play_button()

    def repaint_beds(self, _url):
        if not self.quitting:
            self.bed_list.viewport().update()

    def selection_changed(self, current, previous=None, *, from_user=True):
        self.update_play_button()
        bed = current.data(Qt.ItemDataRole.UserRole) if current else None
        if bed and from_user:
            self.select_bed(int(bed['bed_id']))

    def update_play_button(self):
        item = self.bed_list.currentItem()
        bed = item.data(Qt.ItemDataRole.UserRole) if item else None
        owned = {int(c['bed_id']) for c in self.controller.claims.values()}
        self.play_selected_button.setEnabled(bool(bed and int(bed['bed_id']) in owned))

    def play_selected_bed(self):
        self.play_bed_item(self.bed_list.currentItem())

    def play_bed_item(self, item):
        bed = item.data(Qt.ItemDataRole.UserRole) if item else None
        if bed:
            self.open_alarm_bed(int(bed['bed_id']))

    def claims_changed(self, claims):
        for cid in list(self.tiles):
            if cid not in claims:
                tile = self.tiles.pop(cid)
                self.manually_muted_cids.discard(cid)
                self.grid.removeWidget(tile)
                self.retired_tiles.append(tile)
                tile.destroyed.connect(lambda _obj=None, item=tile: self.forget_retired(item))
                tile.retire()
        for cid, claim in claims.items():
            if cid not in self.tiles:
                self.tiles[cid] = Tile(self.controller, cid, self.wall, self.decoder_factory)
                self.tiles[cid].recording_dir = self.recording_target()
                self.tiles[cid].disk_guard = self.disk_guard
                self.tiles[cid].listen_requested.connect(self.toggle_listen)
                self.tiles[cid].selected.connect(self.select_bed)
                self.tiles[cid].playback_changed.connect(self.follow_audio)
                self.tiles[cid].playback_changed.connect(self.relayout)
            bed = next((b for b in self.controller.beds if int(b['bed_id']) == int(claim['bed_id'])), {})
            self.tiles[cid].set_claim(claim, bed)
        self.summary.setText(f'我的监护 · {len(claims)}')
        self.relayout()
        self.render_beds()
        self.alerts_changed(self.controller.alerts)

    def toggle_listen(self, cid):
        target = self.tiles.get(cid)
        if target is None:
            return
        enabled = not target.want_audio
        for other in self.tiles.values():
            if other is not target and other.want_audio:
                other.set_listening(False)
        target.set_listening(enabled)
        if self.attention.default_audio:
            if self.focus_bed is None:
                self.selected_bed = int(target.claim['bed_id'])
            if enabled:
                self.manually_muted_cids.discard(target.cid)
            else:
                self.manually_muted_cids.add(target.cid)
            self.audio_policy_key = self.audio_target_key()

    def recording_target(self):
        return self.recording_dir if self.recording_enabled else None

    def recording_intro(self):
        """第一次开启录像时说明一次保存位置、保留天数和空间策略。"""
        QMessageBox.information(self, '本机录像说明',
            f'录像将保存在：\n{self.recording_dir}\n\n'
            f'· 默认保留 {self.recording_days} 天，到期自动删除；\n'
            f'· 保存位置所在磁盘剩余空间低于 {MIN_FREE_BYTES // 1024 ** 3}GB 时，会自动从最旧的录像开始删除；'
            '仍不够则暂停录像，空间恢复后自动继续；\n'
            '· 保存位置和保留天数都可以在“设置”里修改；\n'
            '· 如果保存位置无法创建（例如没有权限），请在“设置”里改到其他磁盘。')

    def show_space_paused(self, paused):
        if paused:
            self.show_notice(SPACE_TEXT)
        elif self.notice.text() == SPACE_TEXT:
            self.notice.hide()

    def run_space_check(self):
        """每 5 分钟在后台检查一次剩余空间（仅录像开启时）；不足时从最旧的录像开始删。"""
        if not self.recording_enabled or self.quitting:
            return None
        directory, guard = self.recording_dir, self.disk_guard
        thread = threading.Thread(target=lambda: guard.ensure(directory), daemon=True)
        thread.start()
        return thread

    def set_recording_enabled(self, enabled):
        if enabled and not self.recording_enabled and str(self.settings.value('recording/intro_shown', False)).lower() not in ('1', 'true'):
            self.settings.setValue('recording/intro_shown', True)
            self.settings.sync()
            self.recording_intro()
        self.recording_enabled = bool(enabled)
        self.settings.setValue('recording/enabled', self.recording_enabled)
        self.settings.sync()
        for tile in self.tiles.values():
            tile.set_recording_dir(self.recording_target())

    def choose_recording_dir(self):
        chosen = QFileDialog.getExistingDirectory(self, '选择录像保存位置', self.recording_dir)
        if chosen:
            self.set_recording_dir(chosen)

    def set_recording_dir(self, directory):
        self.recording_dir = str(directory)
        self.settings.setValue('recording/dir', self.recording_dir)
        self.settings.sync()
        self.record_dir_action.setToolTip(self.recording_dir)
        for tile in self.tiles.values():
            tile.set_recording_dir(self.recording_target())   # 目录变化：当前文件收尾，之后写入新位置
        if self.history_dialog is not None:
            self.history_dialog.set_directory(self.recording_dir)

    def choose_retention_days(self):
        days, ok = QInputDialog.getInt(self, '录像保留天数', '超过多少天的录像会被自动删除（1–3650）：',
                                       self.recording_days, 1, 3650)
        if not ok:
            return
        if days < self.recording_days:
            # 预演计数要扫描目录：放到后台线程，结果回到界面线程再确认。
            directory = self.recording_dir
            threading.Thread(target=lambda: self.retention_counted.emit(days, cleanup_old(directory, days, dry_run=True)),
                             daemon=True).start()
            return
        self.set_retention_days(days)

    def confirm_retention(self, days, count):
        if count and QMessageBox.question(self, '缩短保留天数', f'改为保留 {days} 天后，将立即删除 {count} 个更早的录像，无法恢复。是否继续？',
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No) != QMessageBox.StandardButton.Yes:
            return
        self.set_retention_days(days)

    def set_retention_days(self, days):
        self.recording_days = min(3650, max(1, int(days)))
        self.settings.setValue('recording/days', self.recording_days)
        self.settings.sync()
        self.run_cleanup()

    def run_cleanup(self, wait=False):
        """后台线程清理过期录像，不阻塞界面；只删除符合命名规则的 .mp4。"""
        if self.cleanup_running or self.quitting:
            return None
        self.cleanup_running = True
        directory, days = self.recording_dir, self.recording_days
        def work():
            try:
                cleanup_old(directory, days)
            except Exception:
                pass
            finally:
                self.cleanup_running = False
        thread = threading.Thread(target=work, daemon=True)
        thread.start()
        if wait:
            thread.join()
        return thread

    def open_history(self):
        from .history import HistoryDialog
        if self.history_dialog is None:
            self.history_dialog = HistoryDialog(self.recording_dir, self)
        self.history_dialog.set_directory(self.recording_dir)
        self.history_dialog.show()
        self.history_dialog.raise_()
        self.history_dialog.activateWindow()

    def attention_action(self, text, name):
        action = self.settings_menu.addAction(text)
        action.setCheckable(True)
        action.setChecked(getattr(self.attention, name))
        action.toggled.connect(lambda checked: self.set_attention(name, checked))
        return action

    def set_attention(self, name, checked):
        was_enabled = getattr(self.attention, name)
        setattr(self.attention, name, checked)
        if checked and not was_enabled and name in ('call_auto', 'sleep_auto'):
            kinds = ('call', 'room_call') if name == 'call_auto' else ('bed_band',)
            self.seen_auto_events = {k: v for k, v in self.seen_auto_events.items() if k[0] not in kinds}
        if name == 'sleep_auto' and checked and not self.attention.types:
            # 打开床带自动播放时没有选择类型，默认全选。
            self.attention.types = set(ALARM_TYPES)
        self.attention.save(self.settings)
        self.sync_attention_actions()
        if name == 'default_audio':
            self.audio_policy_key = None
            if not checked:
                for tile in self.tiles.values():
                    tile.set_listening(False)
        self.update_attention()

    def set_alarm_type(self, key, checked):
        if checked:
            was_enabled = self.attention.sleep_auto
            self.seen_auto_events = {k: v for k, v in self.seen_auto_events.items()
                                     if k[0] != 'bed_band' or (was_enabled and v != key)}
        if checked:
            self.attention.types.add(key)
        else:
            self.attention.types.discard(key)
        # 勾上某类型就打开总开关；取消某类型只有在类型全空时才关总开关，否则总开关不动
        if checked:
            self.attention.sleep_auto = True
        elif not self.attention.types:
            self.attention.sleep_auto = False
        self.attention.save(self.settings)
        self.sync_attention_actions()
        self.update_attention()

    def sync_attention_actions(self):
        """让菜单勾选与策略一致；blockSignals 避免总开关与类型互相触发。"""
        pairs = [(self.sleep_auto_action, self.attention.sleep_auto)]
        pairs += [(a, k in self.attention.types) for k, a in self.alarm_type_actions.items()]
        for action, checked in pairs:
            if action.isChecked() != checked:
                action.blockSignals(True)
                action.setChecked(checked)
                action.blockSignals(False)

    def select_bed(self, bed_id):
        owned = {int(t.claim['bed_id']) for t in self.tiles.values()}
        bed_id = bed_id if bed_id in owned else None
        if bed_id == self.selected_bed:
            return
        self.selected_bed = bed_id
        self.follow_audio()

    def audio_target_key(self):
        # 优先级：最新符合自动播放的报警床 > 手动点选床 > 第一张正在播放的床。
        # 只收听能播放的床；目标床断开、停止画面或释放时顺延到下一个符合条件的床。
        def playable(tile):
            return tile.want_video and bool(tile.active_url) and not tile.retiring
        tiles = list(self.tiles.values())
        for bed_id in (self.focus_bed, self.selected_bed):
            if bed_id is None:
                continue
            tile = next((t for t in tiles if int(t.claim['bed_id']) == bed_id and playable(t)), None)
            if tile:
                return (tile.cid, tile.active_url, tile.want_video)
        tile = next((t for t in tiles if playable(t)), None)
        return (tile.cid, tile.active_url, tile.want_video) if tile else (None, '', False)

    def follow_audio(self):
        if self.applying_alarm_batch or not self.attention.default_audio or self.quitting or self.session_ending:
            return
        key = self.audio_target_key()
        if key == self.audio_policy_key:
            return
        self.audio_policy_key = key
        # Stop the old output before enabling the new one, including unavailable targets.
        for tile in self.tiles.values():
            if tile.cid != key[0]:
                tile.set_listening(False)
        if key[0] in self.tiles:
            self.tiles[key[0]].set_listening(key[0] not in self.manually_muted_cids)

    def update_attention(self):
        owned = {int(t.claim['bed_id']) for t in self.tiles.values()}
        if self.selected_bed not in owned:
            self.selected_bed = None
        events = self.attention.events(self.controller.alerts, owned)
        fresh = [e for e in events if e['key'] not in self.seen_auto_events]
        # 本次登录会话保留已处理身份，旧报警重新出现也不撤销用户的停止。
        self.seen_auto_events.update((e['key'], e['type']) for e in events)
        latest = events[-1] if events else None
        key = latest['key'] if latest else None
        if key != self.focus_event_key or key is None or self.manual_focus_bed not in owned:
            self.manual_focus_bed = None
        self.focus_event_key = key
        new_focus = self.manual_focus_bed if self.manual_focus_bed is not None else latest['bed_id'] if latest else None
        previous = self.focus_bed
        self.focus_bed = new_focus
        # 同一批报警先确定收听目标，再接通全部视频，最后统一更新音频和布局。
        self.applying_alarm_batch = True
        try:
            for event in fresh:
                for tile in self.tiles.values():
                    if (int(tile.claim['bed_id']) == event['bed_id']
                            and (not tile.want_video or tile.playback_source == 'alarm')):
                        tile.play_video('alarm', event['reason'])
        finally:
            self.applying_alarm_batch = False
        if fresh or new_focus != previous:
            self.relayout()
        enabled = self.attention.call_auto or self.attention.sleep_auto
        legacy = enabled and any('focus_events' not in row for row in self.controller.alerts.values())
        self.focus_hint.setText('后台尚未提供自动播放所需的报警信息，请更新后台；报警和手动查看仍可使用。')
        self.focus_hint.setVisible(legacy)
        self.follow_audio()

    def restore_attention_scroll(self):
        if self.focus_bed is None and not self.quitting:
            self.scroll.verticalScrollBar().setValue(self.saved_scroll)

    def forget_retired(self, tile):
        if tile in self.retired_tiles:
            self.retired_tiles.remove(tile)

    def eventFilter(self, watched, event):
        if hasattr(self, 'scroll') and watched is self.scroll.viewport() and event.type() == QEvent.Type.Resize:
            self.layout_timer.start(0)
        return super().eventFilter(watched, event)

    def relayout(self, *_):
        if self.applying_alarm_batch:
            return
        visible = [t for t in self.tiles.values() if t.want_video and not t.retiring]
        self.empty.setText('从左侧认领床位' if not self.tiles else '尚未播放视频\n选择左侧床位后点击“播放选中床位”，或等待已开启自动播放的报警。')
        self.empty.setVisible(not visible)
        self.scroll.setVisible(bool(visible))
        for tile in self.tiles.values():
            self.grid.removeWidget(tile)
            tile.setVisible(tile in visible)
        count = len(visible)
        choice = self.columns.currentText() or '自动'
        self.settings.setValue('columns', choice)
        if choice == '自动':
            width, height = self.scroll.viewport().width(), self.scroll.viewport().height()
            def usable_area(columns):
                rows = (count + columns - 1) // columns
                tile_width = (width - (columns - 1) * 8) / columns - 30
                tile_height = max(240, (height - (rows - 1) * 8) / rows) - 110
                area = max(0, min(tile_width, tile_height * 16 / 9)) ** 2
                scroll = max(0, rows * 240 + (rows - 1) * 8 - height)
                return area, -scroll, -rows
            columns = max(range(1, min(4, count) + 1), key=usable_area) if count else 1
        else:
            # 手动列数不受画面数限制：画面少于列数时靠左上排列，剩余格子留空。
            columns = int(choice)
        # 自动模式不高亮任何数字；手动模式只反映护工自己的选择。
        for n, button in self.column_buttons.items():
            button.setChecked(choice != '自动' and n == int(choice))
            button.setEnabled(True)
            button.setToolTip(f'每行 {n} 个画面')
        self.auto_layout_action.setEnabled(True)
        self.auto_layout_action.setChecked(choice == '自动')
        self.auto_layout_action.setToolTip('按当前播放数量和窗口大小排列画面')
        fill = count == 1 and choice == '自动'
        rows = (count + columns - 1) // columns
        for row in range(self.grid.rowCount()):
            self.grid.setRowStretch(row, 0)
        for column in range(self.grid.columnCount()):
            self.grid.setColumnStretch(column, 0)
        tile_width = max(1, (self.scroll.viewport().width() - 24 - (columns - 1) * 8) / columns)
        # 窄的四列卡片也要为来源、操作条之间保留可见的视频区域。
        tile_height = max(160, round((tile_width - 2) * 9 / 16) + 2)
        self.grid.setAlignment(Qt.AlignmentFlag(0) if fill else Qt.AlignmentFlag.AlignTop)
        for index, tile in enumerate(visible):
            self.grid.addWidget(tile, index // columns, index % columns)
            if not fill:
                tile.setFixedHeight(tile_height)
            else:
                tile.setMinimumHeight(240)
                tile.setMaximumHeight(16777215)
            tile.person.setVisible(tile_width >= 270)
            tile.status.setVisible(tile_width >= 270)
        for row in range(rows):
            self.grid.setRowStretch(row, 1 if fill else 0)
        for column in range(columns):
            self.grid.setColumnStretch(column, 1)
        self.wall.setMinimumHeight(rows * (240 if fill else tile_height) + max(0, rows - 1) * 8 + 24)

    def alerts_changed(self, snapshots):
        keys, alarming_beds, entries = set(), {}, []
        for bed_id, snapshot in snapshots.items():
            bed = next((b for b in self.controller.beds if int(b['bed_id']) == int(bed_id)), {'bed_id': bed_id})
            for alert in alert_entries(snapshot):
                keys.add((bed_id, alert['key']))
                alarming_beds[int(bed_id)] = alert['label']
                entries.append((bed_id, alert['key'], alert['label'], title(bed), resident(bed)))
        # 内容和主题都没变时不重建卡片，避免新卡片尺寸未就绪的那一帧造成闪烁。
        signature = (tuple(entries), self.theme)
        if signature != self.alarm_signature:
            self.alarm_signature = signature
            self.alarm_list.setUpdatesEnabled(False)
            try:
                self.alarm_list.clear()
                for bed_id, _key, label, bed_title, name in entries:
                    frame = AlarmCard(label, bed_title, name,
                        lambda _checked=False, bid=bed_id: self.open_alarm_bed(bid), self.theme)
                    self.alarm_list.add_card(bed_id, frame)
                self.alarm_list.fit_cards()
            finally:
                self.alarm_list.setUpdatesEnabled(True)
        self.alarm_count.setText(str(len(keys)))
        self.alarm_count.setObjectName('alarmBadge' if keys else 'badge')
        self.alarm_count.style().unpolish(self.alarm_count)
        self.alarm_count.style().polish(self.alarm_count)
        self.alarm_empty.setVisible(not keys)
        self.alarm_drawer_button.setText(f'报警\n{len(keys)}')
        self.alert_keys = keys
        for tile in self.tiles.values():
            bid = int(tile.claim['bed_id'])
            tile.set_alarm(bid in alarming_beds, alarming_beds.get(bid, ''))
        self.update_attention()

    def open_alarm(self, item):
        self.open_alarm_bed(item.data(Qt.ItemDataRole.UserRole))

    def open_alarm_bed(self, bed_id):
        bed_id = int(bed_id)
        self.select_bed(bed_id)
        for tile in self.tiles.values():
            if int(tile.claim['bed_id']) == bed_id:
                if self.focus_bed is not None and self.focus_bed != bed_id:
                    self.manual_focus_bed = bed_id
                    self.update_attention()
                tile.play_video()
                self.scroll.ensureWidgetVisible(tile)
                tile.setStyleSheet('QFrame#card { border: 2px solid ' + colors(self.theme)['accent-ink'] + '; border-radius: 10px; }')
                tile.highlight_timer.start()
                break

    def release_all(self):
        if self.controller.claims and QMessageBox.question(self, '全部取消认领', f'确定释放全部 {len(self.controller.claims)} 张床位？释放后本工作站将不再接收这些床位的报警，下次登录也不会自动认领。',
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No) == QMessageBox.StandardButton.Yes:
            for tile in self.tiles.values():
                tile.stop_video()
            self.controller.release_all()

    def logout(self):
        if self.isFullScreen() and not request_unlock(self, self.lock):
            return
        if QMessageBox.question(self, '更换授权码', '将释放当前全部床位并清除本机登录，然后返回授权码输入页。是否继续？',
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No) == QMessageBox.StandardButton.Yes:
            self.pages.setEnabled(False)
            self.change_code.setEnabled(False)
            self.show_notice('正在停止监护并释放床位，请稍候…')
            for tile in self.tiles.values():
                tile.cancel_keep_prompt()
                tile.want_video = tile.want_audio = False
                tile.active_url = ''
                tile.stop_decoder()
            self.controller.logout()

    def save_start_fullscreen(self, enabled):
        self.settings.setValue('start_fullscreen', enabled)
        self.settings.sync()

    def set_autostart(self, enabled):
        ok = self.autostart.enable() if enabled else self.autostart.disable()
        if enabled and not ok:
            self.show_notice(failure_message(self.autostart.last_error))
            self.auto.blockSignals(True)
            self.auto.setChecked(False)
            self.auto.blockSignals(False)
            self.auto_action.setChecked(False)
        self.settings.setValue('autostart', bool(enabled and ok))
        self.settings.sync()

    def password_settings(self):
        PasswordSettingsDialog(self.lock, self).exec()

    def toggle_fullscreen(self):
        if self.isFullScreen():
            self.exit_fullscreen()
        else:
            self.showFullScreen()

    def exit_fullscreen(self):
        if self.isFullScreen() and request_unlock(self, self.lock):
            # 用户输对密码正常退出：保护期立即取消，之后不得再被拉回全屏
            self.fullscreen_guard.cancel()
            self.showNormal()

    def start_fullscreen(self):
        """启动时自动全屏：进全屏并开保护期，保护期内被系统挤出会自动重新全屏（不弹密码）。"""
        if self.quitting or self.session_ending or self.close_allowed:
            return
        logger.info('启动自动全屏（保护期 %d 秒）', FULLSCREEN_GUARD_SECONDS)
        self.fullscreen_guard.arm()
        self.last_reassert = None
        self.showFullScreen()
        self.raise_()
        self.activateWindow()
        for delay in FULLSCREEN_CHECKS_MS:
            QTimer.singleShot(delay, self, self.check_fullscreen)

    def reassert_fullscreen(self):
        if self.quitting or self.session_ending or self.close_allowed or not self.fullscreen_guard.active:
            return
        if self.isFullScreen():
            return
        # 1 秒内最多拉回一次，避免和系统反复抢窗口；后面的主动检查（1/3/10 秒）会补上
        now = self.fullscreen_guard.clock()
        if self.last_reassert is not None and now - self.last_reassert < REASSERT_MIN_INTERVAL:
            return
        self.last_reassert = now
        logger.info('保护期内被系统退出全屏，重新全屏，不弹密码')
        self.showFullScreen()
        self.raise_()
        self.activateWindow()

    def check_fullscreen(self):
        # 系统挤窗口不一定都报状态变化，自动全屏后隔几拍主动看一眼
        if self.fullscreen_guard.active and not self.isFullScreen():
            self.reassert_fullscreen()

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() == QEvent.Type.WindowStateChange and hasattr(self, 'fullscreen_guard'):
            was = bool(event.oldState() & Qt.WindowState.WindowFullScreen)
            now = self.isFullScreen()
            if was != now:
                logger.info('%s全屏（保护期=%s）', '进入' if now else '退出', self.fullscreen_guard.active)
            if was and not now and self.fullscreen_guard.active:
                QTimer.singleShot(0, self, self.reassert_fullscreen)

    def closeEvent(self, event):
        if self.close_allowed:
            event.accept()
            return
        event.ignore()
        if self.session_ending:
            event.accept()
            self.begin_quit()
            return
        if self.quitting:
            return
        if self.isFullScreen() and not request_unlock(self, self.lock):
            return
        self.begin_quit()

    def begin_quit(self):
        if self.quitting:
            return
        self.quitting = True
        self.fullscreen_guard.cancel()
        self.avatar_cache.clear()
        if self.history_dialog is not None:
            self.history_dialog.close()
        self.show_notice('正在释放床位并关闭画面，请稍候…')
        self.setEnabled(False)
        for tile in self.tiles.values():
            tile.cancel_keep_prompt()
            tile.want_video = False
            tile.active_url = ''
            tile.stop_decoder()
        self.controller.shutdown()

    def released_for_quit(self):
        self.close_timer.start()
        self.finish_close()

    def finish_close(self):
        # 认领释放后tile已移至retired列表，仍须等其解码线程结束再销毁窗口。
        for tile in list(self.tiles.values()) + self.retired_tiles:
            try:
                if tile.decoder and tile.decoder.isRunning():
                    return
            except RuntimeError:
                pass
        self.close_timer.stop()
        # history 在模块顶部导入：更新时退出清理里不能有首次导入（见 camera_monitor/updater.py）
        stop_retired()
        self.close_allowed = True
        self.close()
        self.shutdown_complete.emit()


class _UpdateHost:
    """给更新模块用的窗口适配：什么时候不能更新、怎么走真正的退出路径。"""

    def __init__(self, window):
        self.w = window

    def window(self):
        return self.w

    def base_url(self):
        return getattr(getattr(self.w.controller, 'client', None), 'base_url', None) or DEFAULT_BASE_URL

    def blocked_reason(self):
        # 全屏时退出需要全屏密码，更新不能绕过：先退出全屏再更新
        if self.w.isFullScreen():
            return '现在是全屏状态，请先退出全屏（需要输入全屏密码），再更新。'
        if self.w.quitting:
            return '软件正在退出。'
        return ''

    def quit_for_update(self):
        # 走 closeEvent -> begin_quit：先释放认领、停掉画面，等 shutdown_complete 才真正退出
        from camera_monitor import updater
        self.closed_windows = updater.close_other_windows(self.w)
        self.w.close()

    def quit_started(self):
        # begin_quit 之后画面已停、认领在释放，不能再放弃更新
        return bool(self.w.quitting)

    def resume_after_abort(self):
        from camera_monitor import updater
        return updater.restore_windows(self.w, getattr(self, 'closed_windows', []))

    def describe(self):
        w = self.w
        running = 0
        for tile in list(w.tiles.values()) + list(w.retired_tiles):
            try:
                running += bool(tile.decoder and tile.decoder.isRunning())
            except RuntimeError:
                pass
        return (f'quitting={w.quitting} close_allowed={w.close_allowed} '
                f'workers_closed={getattr(w.controller, "workers_closed", None)} decoders_running={running}')


class QuitGuard(QObject):
    def __init__(self, window):
        super().__init__(window)
        self.window = window

    def eventFilter(self, watched, event):
        # macOS 菜单Cmd+Q走应用Quit事件，也必须先释放床位而不是直接终止HTTP线程。
        if event.type() == QEvent.Type.Quit and not self.window.close_allowed:
            self.window.close()
            return True
        return False


def allow_session_quit(app, window):
    def session_end(_manager):
        # Never request interaction/cancel shutdown. The OS may terminate us before
        # the asynchronous, timeout-limited release completes; the lease is the fallback.
        window.session_ending = True
        window.begin_quit()
    app.commitDataRequest.connect(session_end)


def instance_lock(path=None):
    if path is None:
        folder = Path(QStandardPaths.writableLocation(QStandardPaths.StandardLocation.AppLocalDataLocation))
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / 'bedside-workstation.lock'
    lock = QLockFile(str(path))
    lock.setStaleLockTime(0)  # Never steal a live instance's lock based on elapsed time.
    return lock if lock.tryLock(0) else None


def setup_logging(directory=None):
    """现场出问题靠日志：写到数据目录 logs 下，满 1 MB 轮换留 3 份；打不开就不写，不影响软件运行。"""
    if directory is None:
        data = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.AppLocalDataLocation)
        if not data:
            return None
        directory = os.path.join(data, 'logs')
    root = logging.getLogger()
    path = os.path.abspath(os.path.join(directory, LOG_FILE))
    for existing in root.handlers:
        if getattr(existing, 'baseFilename', None) == path:
            return existing
    try:
        os.makedirs(directory, exist_ok=True)
        handler = logging.handlers.RotatingFileHandler(path, maxBytes=1024 * 1024, backupCount=3, encoding='utf-8')
    except OSError:
        return None
    handler.setFormatter(logging.Formatter('%(asctime)s %(levelname)s %(name)s: %(message)s'))
    root.addHandler(handler)
    root.setLevel(logging.INFO)
    return handler


def main(argv=None):
    parser = argparse.ArgumentParser(description='床位监护护理工作站')
    parser.add_argument('--server', default=DEFAULT_BASE_URL)
    parser.add_argument('--autostart', action='store_true')
    parser.add_argument('--fullscreen', action='store_true')
    # 更新后重新打开：先等旧进程退出（它在释放床位），再往下走，避免两个实例同时认领床位
    from camera_monitor import updater
    raw_argv = sys.argv[1:] if argv is None else list(argv)
    app = QApplication.instance() or QApplication(sys.argv[:1])
    # 等待最长约 3.5 分钟：给个小提示窗，免得护士以为没打开、反复双击
    notice = updater.WaitNotice('床位监护') if updater.extract_wait_pid(raw_argv)[0] else None
    pump = notice.pump if notice is not None else time.sleep
    argv, wait_pids = updater.startup_housekeeping(
        raw_argv, updater.BEDSIDE_MONITOR, wait=lambda pids: updater.wait_for_pid_exit(pids, sleep=pump))
    args = parser.parse_args(argv)
    QCoreApplication.setOrganizationName('BedsideMonitor')
    QCoreApplication.setApplicationName('BedsideMonitor')
    lock = instance_lock()
    if lock is None and wait_pids:
        # 更新后启动：旧进程可能还在释放床位，等满 30 秒仍占着锁时不弹「已运行」，继续等并重试（约 3 分钟）
        lock = updater.acquire_lock_after_update(instance_lock, wait_pids, sleep=pump)
    if lock is not None and getattr(sys, 'frozen', False):
        # 拿到单实例锁才能确定没有别的实例在下载，此时才清暂存目录
        updater.cleanup_staging(sys.platform, sys.executable, updater.BEDSIDE_MONITOR)
    if notice is not None:
        notice.close()
    if lock is None:
        QMessageBox.information(None, '床位监护已运行', '床位监护工作站已经运行，请切换到现有窗口。')
        return 0
    setup_logging()
    settings = QSettings('BedsideMonitor', 'Workstation')
    try:
        client = BedsideClient(args.server)
    except ValueError as exc:
        QMessageBox.warning(None, '无法启动床位监护', str(exc))
        return 2
    controller = Controller(client, settings)
    window = BedsideWindow(controller, settings)
    app.setQuitOnLastWindowClosed(False)
    window.shutdown_complete.connect(app.quit)
    allow_session_quit(app, window)
    guard = QuitGuard(window)
    app.installEventFilter(guard)
    icon = Path(__file__).resolve().parent / 'assets' / 'bedside-icon-v2.png'
    if icon.is_file():
        app.setWindowIcon(QIcon(str(icon)))
        window.setWindowIcon(QIcon(str(icon)))
    window.show()
    if window.auto.isChecked():
        window.set_autostart(True)
    logger.info('启动：start_fullscreen=%s --fullscreen=%s --autostart=%s',
                window.auto_fullscreen.isChecked(), args.fullscreen, args.autostart)
    if args.fullscreen or window.auto_fullscreen.isChecked():
        QTimer.singleShot(5000 if args.autostart else 0, window.start_fullscreen)
    QTimer.singleShot(0, controller.restore)
    window.updates.start()
    return app.exec()


if __name__ == '__main__':
    raise SystemExit(main())
