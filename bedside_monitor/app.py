"""独立床位监护桌面程序入口。"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path
from PySide6.QtCore import QCoreApplication, QSettings, Qt, QTimer, QEvent, QObject, Signal, QLockFile, QStandardPaths
from PySide6.QtGui import QIcon, QKeySequence, QShortcut
from PySide6.QtWidgets import (QApplication, QMainWindow, QWidget, QVBoxLayout, QHBoxLayout,
    QLabel, QPushButton, QLineEdit, QListWidget, QListWidgetItem, QSplitter, QScrollArea,
    QGridLayout, QComboBox, QCheckBox, QFrame, QStackedWidget, QMessageBox, QDialog)
from camera_monitor.playback import VideoSurface
from camera_monitor.screen_lock import ScreenLock, request_unlock, PasswordSettingsDialog
from camera_monitor.autostart import failure_message
from .api import BedsideClient, DEFAULT_BASE_URL
from .autostart import BedsideAutoStart
from .state import title, resident, alert_entries, claim_id, playback_url, unavailable
from .sync import Controller
from .video import BedsideDecoder

STYLE = '''
QMainWindow, QWidget#workspace { background: #f1f5f9; color: #172b45; }
QWidget { font-family: "PingFang SC", "Microsoft YaHei", sans-serif; font-size: 13px; color: #172b45; }
QFrame#top { background: white; border-bottom: 1px solid #e2e8f0; }
QFrame#card { background: white; border: 1px solid #dce5ef; border-radius: 12px; }
QLabel#brand { font-size: 21px; font-weight: 650; color: #15375e; }
QLabel#muted { color: #64748b; }
QLabel#notice { background: #fffbeb; color: #92400e; padding: 10px; border-radius: 6px; }
QPushButton { background: white; border: 1px solid #cbd5e1; border-radius: 6px; padding: 8px 13px; color: #334155; }
QPushButton:hover { background: #eff6ff; border-color: #60a5fa; }
QPushButton:disabled { color: #94a3b8; background: #f8fafc; }
QPushButton#primary { background: #2563eb; border-color: #2563eb; color: white; }
QPushButton#danger { color: #b91c1c; }
QLineEdit, QComboBox { background: white; border: 1px solid #cbd5e1; border-radius: 6px; padding: 8px; }
QListWidget { background: white; border: 1px solid #dce5ef; border-radius: 8px; padding: 4px; }
QListWidget::item { padding: 10px 7px; border-bottom: 1px solid #f1f5f9; }
QListWidget::item:selected { background: #eff6ff; color: #1d4ed8; border-radius: 6px; }
QScrollArea { border: none; }
'''


def label(text='', name=''):
    widget = QLabel(text)
    widget.setTextFormat(Qt.TextFormat.PlainText)
    if name:
        widget.setObjectName(name)
    return widget


class Tile(QFrame):
    def __init__(self, controller, cid, parent=None, decoder_factory=BedsideDecoder):
        super().__init__(parent)
        self.setObjectName('card')
        self.controller, self.cid, self.decoder_factory = controller, cid, decoder_factory
        self.decoder = None
        self.claim = {}
        self.active_url = ''
        self.restart_pending = False
        self.want_video = True
        self.retiring = False
        self.decoder_live = False
        self.decoder_status = '正在连接床旁屏…'
        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 12, 14, 12)
        header = QHBoxLayout()
        self.heading = label('床位')
        self.heading.setStyleSheet('font-weight: 650; font-size: 15px;')
        self.person = label('', 'muted')
        header.addWidget(self.heading, 1)
        header.addWidget(self.person)
        layout.addLayout(header)
        self.surface = VideoSurface()
        self.surface.setMinimumSize(220, 125)
        self.surface.reset('正在准备视频…')
        layout.addWidget(self.surface, 1)
        self.status = label('等待授权', 'muted')
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        controls = QHBoxLayout()
        self.toggle = QPushButton('停止画面')
        self.toggle.clicked.connect(self.toggle_video)
        self.release_button = QPushButton('释放床位')
        self.release_button.clicked.connect(self.release)
        controls.addWidget(self.toggle)
        controls.addStretch()
        controls.addWidget(self.release_button)
        layout.addLayout(controls)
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
        self.heading.setText(title(bed or claim))
        self.person.setText(resident(bed or claim))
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
            self.status.setText(self.decoder_status)
        self.toggle.setText('停止画面' if self.want_video else '打开画面')

    def start_decoder(self):
        if not self.active_url or self.retiring or self.decoder is not None:
            return
        self.decoder_live = False
        self.decoder_status = '正在连接床旁屏…'
        self.status.setText(self.decoder_status)
        self.surface.reset(self.decoder_status)
        self.restart_pending = False
        self.decoder = self.decoder_factory(self.active_url, self, max_width=1280, transport='tcp')
        decoder, url = self.decoder, self.active_url
        def current(callback, text):
            if self.decoder is decoder and self.active_url == url and not self.retiring:
                callback(text)
        decoder.ready.connect(lambda text: current(self.ready, text))
        decoder.recovering.connect(lambda text: current(self.recovering, text))
        decoder.error.connect(lambda text: current(self.failed, text))
        self.decoder.finished.connect(self.decoder_finished)
        self.decoder.start()

    def stop_decoder(self):
        self.retry_timer.stop()
        if self.decoder:
            self.decoder.cancel.set()

    def decoder_finished(self):
        finished = self.decoder
        self.decoder = None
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
        self.decoder_status = text
        self.status.setText(text)

    def recovering(self, text):
        if not self.active_url or self.retiring:
            return
        self.decoder_live = False
        self.decoder_status = text
        self.status.setText(text)
        self.surface.reset(text)

    def failed(self, text):
        if not self.active_url or self.retiring:
            return
        self.decoder_live = False
        self.decoder_status = text
        self.status.setText(text)
        self.surface.reset(text)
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

    def toggle_video(self):
        self.want_video = not self.want_video
        self.set_claim(self.claim, next((b for b in self.controller.beds if int(b['bed_id']) == int(self.claim['bed_id'])), {}))

    def release(self):
        self.controller.release(self.cid)

    def retire(self):
        self.retiring = True
        self.active_url = ''
        self.render_timer.stop()
        self.stop_decoder()
        self.hide()
        if self.decoder is None:
            self.deleteLater()


class BedsideWindow(QMainWindow):
    shutdown_complete = Signal()
    def __init__(self, controller, settings, autostart=None, decoder_factory=BedsideDecoder):
        super().__init__()
        self.controller, self.settings = controller, settings
        self.autostart = autostart or BedsideAutoStart()
        self.decoder_factory = decoder_factory
        self.tiles, self.retired_tiles = {}, []
        self.alert_keys = set()
        self.close_allowed = False
        self.quitting = False
        self.session_ending = False
        self.lock = ScreenLock(settings)
        self.setWindowTitle('床位监护 · 护理工作站')
        self.resize(1440, 900)
        self.setMinimumSize(950, 650)
        self.setStyleSheet(STYLE)
        root = QWidget()
        root.setObjectName('workspace')
        outer = QVBoxLayout(root)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        top = QFrame()
        top.setObjectName('top')
        bar = QHBoxLayout(top)
        bar.setContentsMargins(22, 16, 22, 16)
        bar.addWidget(label('床位监护', 'brand'))
        self.institution = label('护理工作站', 'muted')
        bar.addWidget(self.institution, 1)
        self.connection = label('请登录', 'muted')
        bar.addWidget(self.connection)
        self.auto = QCheckBox('开机启动')
        self.auto.setChecked(str(settings.value('autostart', False)).lower() in ('1', 'true'))
        self.auto.toggled.connect(self.set_autostart)
        bar.addWidget(self.auto)
        self.auto_fullscreen = QCheckBox('启动全屏')
        self.auto_fullscreen.setChecked(str(settings.value('start_fullscreen', False)).lower() in ('1', 'true'))
        self.auto_fullscreen.toggled.connect(self.save_start_fullscreen)
        bar.addWidget(self.auto_fullscreen)
        self.fullscreen = QPushButton('全屏')
        self.fullscreen.clicked.connect(self.toggle_fullscreen)
        bar.addWidget(self.fullscreen)
        password = QPushButton('全屏密码')
        password.clicked.connect(self.password_settings)
        bar.addWidget(password)
        outer.addWidget(top)
        self.notice = label('', 'notice')
        self.notice.setWordWrap(True)
        self.notice.hide()
        outer.addWidget(self.notice)
        self.claim_notice = label('', 'notice')
        self.claim_notice.setWordWrap(True)
        self.claim_notice.setStyleSheet('background: #fee2e2; color: #991b1b; padding: 14px; font-weight: 650;')
        self.claim_notice.hide()
        outer.addWidget(self.claim_notice)
        self.pages = QStackedWidget()
        outer.addWidget(self.pages, 1)
        self.build_login()
        self.build_workspace()
        self.setCentralWidget(root)
        controller.beds_changed.connect(self.beds_changed)
        controller.claims_changed.connect(self.claims_changed)
        controller.alerts_changed.connect(self.alerts_changed)
        controller.notice.connect(self.show_notice)
        controller.lost_claims_changed.connect(self.lost_claims_changed)
        controller.session_changed.connect(self.session_changed)
        controller.connection_changed.connect(self.connection_changed)
        controller.busy_changed.connect(self.login_busy)
        controller.exit_ready.connect(self.released_for_quit)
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
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(20, 18, 20, 18)
        controls = QHBoxLayout()
        self.summary = label('我的监护床位 · 0 张')
        self.summary.setStyleSheet('font-size: 17px; font-weight: 650;')
        controls.addWidget(self.summary, 1)
        controls.addWidget(label('每行画面', 'muted'))
        self.columns = QComboBox()
        self.columns.addItems(['1', '2', '3', '4'])
        self.columns.setCurrentText(str(self.settings.value('columns', '2')))
        self.columns.currentTextChanged.connect(self.relayout)
        controls.addWidget(self.columns)
        refresh = QPushButton('刷新床位')
        refresh.clicked.connect(self.controller.refresh)
        controls.addWidget(refresh)
        release_all = QPushButton('释放全部')
        release_all.setObjectName('danger')
        release_all.clicked.connect(self.release_all)
        controls.addWidget(release_all)
        logout = QPushButton('退出登录')
        logout.clicked.connect(self.logout)
        controls.addWidget(logout)
        layout.addLayout(controls)
        splitter = QSplitter()
        sidebar = QWidget()
        side = QVBoxLayout(sidebar)
        side.setContentsMargins(0, 8, 8, 0)
        side.addWidget(label('机构床位'))
        self.search = QLineEdit()
        self.search.setPlaceholderText('搜索房间、床号或姓名')
        self.search.textChanged.connect(self.render_beds)
        side.addWidget(self.search)
        self.bed_list = QListWidget()
        self.bed_list.itemDoubleClicked.connect(self.claim_selected)
        self.bed_list.currentItemChanged.connect(self.selection_changed)
        side.addWidget(self.bed_list, 1)
        self.claim_button = QPushButton('认领选中床位')
        self.claim_button.setObjectName('primary')
        self.claim_button.clicked.connect(self.claim_selected)
        self.claim_button.setEnabled(False)
        side.addWidget(self.claim_button)
        splitter.addWidget(sidebar)
        center = QWidget()
        middle = QVBoxLayout(center)
        middle.setContentsMargins(8, 8, 8, 0)
        self.empty = label('从左侧选择床位并认领，即可查看画面和当前报警。', 'muted')
        self.empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.empty.setWordWrap(True)
        middle.addWidget(self.empty)
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.wall = QWidget()
        self.wall.setObjectName('workspace')
        self.grid = QGridLayout(self.wall)
        self.grid.setContentsMargins(0, 0, 0, 0)
        self.grid.setSpacing(14)
        self.scroll.setWidget(self.wall)
        middle.addWidget(self.scroll, 1)
        splitter.addWidget(center)
        alarms = QWidget()
        right = QVBoxLayout(alarms)
        right.setContentsMargins(8, 8, 0, 0)
        self.alarm_heading = label('当前报警 · 0')
        self.alarm_heading.setStyleSheet('font-weight: 650; color: #b45309;')
        right.addWidget(self.alarm_heading)
        self.alarm_list = QListWidget()
        self.alarm_list.itemClicked.connect(self.open_alarm)
        right.addWidget(self.alarm_list, 1)
        hint = label('仅显示本工作站认领床位的当前报警。点击报警可打开对应画面。', 'muted')
        hint.setWordWrap(True)
        right.addWidget(hint)
        splitter.addWidget(alarms)
        splitter.setSizes([270, 850, 270])
        splitter.setStretchFactor(1, 1)
        layout.addWidget(splitter, 1)
        self.pages.addWidget(page)

    def login(self):
        self.notice.hide()
        self.controller.login(self.code.text())

    def login_busy(self, busy):
        self.login_button.setEnabled(not busy)
        self.login_button.setText('正在连接…' if busy else '登录工作站')

    def session_changed(self, profile):
        self.pages.setCurrentIndex(1 if profile is not None else 0)
        if profile is not None:
            self.code.clear()
            self.institution.setText(str(profile.get('institution_name') or profile.get('name') or '护理工作站'))
            self.notice.hide()

    def lost_claims_changed(self, losses):
        self.claim_notice.setText('\n'.join(row['message'] for row in losses.values()))
        self.claim_notice.setVisible(bool(losses))

    def show_notice(self, text):
        self.notice.setText(text)
        self.notice.show()

    def connection_changed(self, online):
        offline = '● 实时通道恢复中，已切换网络轮询' if self.controller.logged_in else '● 登录恢复中，暂无法接收新报警'
        self.connection.setText('● 实时连接' if online else offline)
        self.connection.setStyleSheet('color: #15803d;' if online else 'color: #b45309;')

    def beds_changed(self, beds):
        self.render_beds()
        self.claims_changed(self.controller.claims)

    def render_beds(self):
        selected = self.bed_list.currentItem()
        selected_id = selected.data(Qt.ItemDataRole.UserRole).get('bed_id') if selected else None
        self.bed_list.clear()
        query = self.search.text().strip().casefold()
        mine = {int(c['bed_id']) for c in self.controller.claims.values()}
        for bed in self.controller.beds:
            name = title(bed)
            person = resident(bed)
            if query and query not in (name + person).casefold():
                continue
            claim = bed.get('claim') or {}
            state = claim if isinstance(claim, str) else claim.get('state') or claim.get('status')
            if int(bed['bed_id']) in mine:
                status = '本工作站监护中'
            elif state == 'other':
                status = f"已认领 · {claim.get('profile_name') or '其他工作站'}" if isinstance(claim, dict) else '其他工作站监护中'
                if isinstance(claim, dict) and claim.get('device_name'):
                    status += f"\n{claim['device_name']}"
            else:
                status = '可以认领'
            if not (bed.get('device') or {}).get('online'):
                status += ' · 屏离线'
            item = QListWidgetItem(f'{name}\n{person}\n{status}')
            item.setData(Qt.ItemDataRole.UserRole, bed)
            self.bed_list.addItem(item)
            if bed.get('bed_id') == selected_id:
                self.bed_list.setCurrentItem(item)
        if self.bed_list.count() == 0:
            item = QListWidgetItem('没有匹配的床位' if query else '暂无已绑定床旁屏的床位')
            item.setFlags(Qt.ItemFlag.NoItemFlags)
            self.bed_list.addItem(item)

    def selection_changed(self, current, previous=None):
        bed = current.data(Qt.ItemDataRole.UserRole) if current else None
        owned = {int(c['bed_id']) for c in self.controller.claims.values()}
        claim = bed.get('claim') if bed else None
        state = claim if isinstance(claim, str) else (claim or {}).get('state') or (claim or {}).get('status')
        self.claim_button.setEnabled(bool(bed) and int(bed['bed_id']) not in owned and state != 'other')

    def claim_selected(self, *_):
        item = self.bed_list.currentItem()
        bed = item.data(Qt.ItemDataRole.UserRole) if item else None
        if bed and self.claim_button.isEnabled():
            self.controller.claim(bed)

    def claims_changed(self, claims):
        for cid in list(self.tiles):
            if cid not in claims:
                tile = self.tiles.pop(cid)
                self.grid.removeWidget(tile)
                self.retired_tiles.append(tile)
                tile.destroyed.connect(lambda _obj=None, item=tile: self.forget_retired(item))
                tile.retire()
        for cid, claim in claims.items():
            if cid not in self.tiles:
                self.tiles[cid] = Tile(self.controller, cid, self.wall, self.decoder_factory)
            bed = next((b for b in self.controller.beds if int(b['bed_id']) == int(claim['bed_id'])), {})
            self.tiles[cid].set_claim(claim, bed)
        self.summary.setText(f'我的监护床位 · {len(claims)} 张')
        self.empty.setVisible(not claims)
        self.scroll.setVisible(bool(claims))
        self.relayout()
        self.render_beds()

    def forget_retired(self, tile):
        if tile in self.retired_tiles:
            self.retired_tiles.remove(tile)

    def relayout(self, *_):
        columns = int(self.columns.currentText() or 2)
        self.settings.setValue('columns', str(columns))
        for row in range(self.grid.rowCount()):
            self.grid.setRowStretch(row, 0)
        for index, tile in enumerate(self.tiles.values()):
            self.grid.addWidget(tile, index // columns, index % columns)
            tile.setMinimumHeight(240 if columns > 2 else 300)
        self.grid.setRowStretch(max(1, (len(self.tiles) + columns - 1) // columns), 1)

    def alerts_changed(self, snapshots):
        self.alarm_list.clear()
        keys = set()
        new_item = None
        for bed_id, snapshot in snapshots.items():
            bed = next((b for b in self.controller.beds if int(b['bed_id']) == int(bed_id)), {'bed_id': bed_id})
            for alert in alert_entries(snapshot):
                keys.add((bed_id, alert['key']))
                item = QListWidgetItem(f"{title(bed)}\n{resident(bed)} · {alert['label']}")
                item.setData(Qt.ItemDataRole.UserRole, bed_id)
                self.alarm_list.addItem(item)
                if new_item is None and (bed_id, alert['key']) not in self.alert_keys:
                    new_item = item
        self.alarm_heading.setText(f'当前报警 · {len(keys)}')
        if keys - self.alert_keys:
            QApplication.alert(self, 5000)
            self.show_alarm_popup(new_item)
        self.alert_keys = keys

    def show_alarm_popup(self, new_item=None):
        if getattr(self, 'alarm_popup', None) is not None:
            self.alarm_popup.close()
        if not self.alarm_list.count():
            return
        first = new_item if new_item is not None else self.alarm_list.item(0)
        dialog = self.alarm_popup = QDialog(self)
        dialog.setWindowTitle('床位报警提醒')
        dialog.setModal(False)
        box = QVBoxLayout(dialog)
        heading = label('请及时查看床位报警')
        heading.setStyleSheet('font-size: 17px; font-weight: 650; color: #b45309;')
        box.addWidget(heading)
        box.addWidget(label(first.text()))
        actions = QHBoxLayout()
        open_button = QPushButton('查看画面')
        open_button.setObjectName('primary')
        bed_id = first.data(Qt.ItemDataRole.UserRole)
        open_button.clicked.connect(lambda: self.open_alarm_bed(bed_id))
        open_button.clicked.connect(dialog.close)
        dismiss = QPushButton('稍后查看')
        dismiss.clicked.connect(dialog.close)
        actions.addWidget(open_button)
        actions.addWidget(dismiss)
        box.addLayout(actions)
        dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        dialog.finished.connect(self.alarm_popup_closed)
        dialog.show()

    def alarm_popup_closed(self, *_):
        self.alarm_popup = None

    def open_alarm(self, item):
        self.open_alarm_bed(item.data(Qt.ItemDataRole.UserRole))

    def open_alarm_bed(self, bed_id):
        bed_id = int(bed_id)
        for tile in self.tiles.values():
            if int(tile.claim['bed_id']) == bed_id:
                if not tile.want_video:
                    tile.toggle_video()
                self.scroll.ensureWidgetVisible(tile)
                tile.setStyleSheet('QFrame#card { border: 2px solid #f59e0b; background: white; border-radius: 12px; }')
                tile.highlight_timer.start()
                break

    def release_all(self):
        if self.controller.claims and QMessageBox.question(self, '释放全部床位', '释放后本工作站将停止接收这些床位的画面和报警。是否继续？',
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No) == QMessageBox.StandardButton.Yes:
            self.controller.release_all()

    def logout(self):
        if QMessageBox.question(self, '退出工作站登录', '退出将释放本工作站的全部床位，是否继续？',
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No) == QMessageBox.StandardButton.Yes:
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
            self.showNormal()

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
        self.show_notice('正在释放床位并关闭画面，请稍候…')
        self.setEnabled(False)
        for tile in self.tiles.values():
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
        self.close_allowed = True
        self.close()
        self.shutdown_complete.emit()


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


def main(argv=None):
    parser = argparse.ArgumentParser(description='床位监护护理工作站')
    parser.add_argument('--server', default=DEFAULT_BASE_URL)
    parser.add_argument('--autostart', action='store_true')
    parser.add_argument('--fullscreen', action='store_true')
    args = parser.parse_args(argv)
    app = QApplication.instance() or QApplication(sys.argv[:1])
    QCoreApplication.setOrganizationName('BedsideMonitor')
    QCoreApplication.setApplicationName('BedsideMonitor')
    lock = instance_lock()
    if lock is None:
        QMessageBox.information(None, '床位监护已运行', '床位监护工作站已经运行，请切换到现有窗口。')
        return 0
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
    icon = Path(__file__).resolve().parents[1] / 'camera_monitor' / 'assets' / 'app-icon.png'
    if icon.is_file():
        window.setWindowIcon(QIcon(str(icon)))
    window.show()
    if window.auto.isChecked():
        window.set_autostart(True)
    if args.fullscreen or window.auto_fullscreen.isChecked():
        QTimer.singleShot(5000 if args.autostart else 0, window.showFullScreen)
    QTimer.singleShot(0, controller.restore)
    return app.exec()


if __name__ == '__main__':
    raise SystemExit(main())
