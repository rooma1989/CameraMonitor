"""录像历史窗口：列出本机录像、按姓名/日期筛选，并在软件内播放（仅画面，不播放声音）。"""
from __future__ import annotations

import subprocess
import sys
import threading
import time
from datetime import date, datetime
from pathlib import Path

import av
from PySide6.QtCore import QDate, QSize, Qt, QThread, QUrl, Signal
from PySide6.QtGui import QDesktopServices, QImage, QPixmap
from PySide6.QtWidgets import (QAbstractItemView, QCheckBox, QDateEdit, QDialog, QHBoxLayout, QHeaderView, QLabel,
                               QLineEdit, QPushButton, QSlider, QSplitter, QTableWidget, QTableWidgetItem,
                               QVBoxLayout, QWidget)

from .recording import list_recordings


def filter_recordings(rows, keyword='', start=None, end=None):
    """按老人姓名关键字（也匹配床位）与开始日期（含起止当天）筛选。"""
    keyword = (keyword or '').strip().casefold()
    result = []
    for row in rows:
        if keyword and keyword not in (row['name'] + ' ' + row['place']).casefold():
            continue
        day = row['started'].date()
        if start is not None and day < start:
            continue
        if end is not None and day > end:
            continue
        result.append(row)
    return result


def human_size(size):
    for unit in ('B', 'KB', 'MB', 'GB'):
        if size < 1024 or unit == 'GB':
            return f'{size:.0f} {unit}' if unit == 'B' else f'{size:.1f} {unit}'
        size /= 1024


def clock_text(seconds):
    seconds = max(0, int(seconds))
    return f'{seconds // 60:02d}:{seconds % 60:02d}'


def reveal(path):
    """在系统文件管理器中定位文件。"""
    path = str(path)
    try:
        if sys.platform == 'darwin':
            subprocess.Popen(['open', '-R', path])
        elif sys.platform.startswith('win'):
            subprocess.Popen(['explorer', '/select,', path.replace('/', '\\')])
        else:
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(Path(path).parent)))
    except OSError:
        pass


class FilePlayer(QThread):
    """后台线程解码本地录像并按时间戳节奏发出画面；支持暂停与拖动定位。声音不播放。"""
    opened = Signal(float)           # 总时长（秒），未知为 0
    frame = Signal(object, float)    # QImage, 当前秒数
    ended = Signal()
    failed = Signal(str)

    def __init__(self, path, parent=None, max_width=960):
        super().__init__(parent)
        self.path, self.max_width = str(path), max_width
        self.cancel = threading.Event()
        self._wake = threading.Event()
        self._lock = threading.Lock()
        self._paused = False
        self._seek = None

    def set_paused(self, paused):
        with self._lock:
            self._paused = bool(paused)
        self._wake.set()

    def seek(self, seconds):
        with self._lock:
            self._seek = max(0.0, float(seconds))
        self._wake.set()

    def stop(self):
        self.cancel.set()
        self._wake.set()

    def _take_seek(self):
        with self._lock:
            target, self._seek = self._seek, None
        return target

    def _is_paused(self):
        with self._lock:
            return self._paused

    def run(self):
        try:
            with av.open(self.path) as container:
                if not container.streams.video:
                    self.failed.emit('这个录像文件没有画面。')
                    return
                stream = container.streams.video[0]
                total = (container.duration or 0) / 1_000_000
                self.opened.emit(float(total))
                target, step, first = 0.0, True, True
                while not self.cancel.is_set():
                    if target > 0 or not first:
                        container.seek(int(target * 1_000_000), backward=True, any_frame=False)
                    first = False
                    restart = False
                    base = None
                    for frame in container.decode(stream):
                        if self.cancel.is_set():
                            return
                        pending = self._take_seek()
                        if pending is not None:
                            target, step, restart = pending, True, True
                            break
                        now = frame.time if frame.time is not None else 0.0
                        if now + 1e-3 < target:
                            continue   # 定位后从关键帧解到目标位置前不显示
                        while self._is_paused() and not step and not self.cancel.is_set():
                            base = None
                            self._wake.wait(0.1)
                            self._wake.clear()
                            if self._seek is not None:
                                break
                        if self._seek is not None:
                            continue
                        if self.cancel.is_set():
                            return
                        if base is None:
                            base = (time.monotonic(), now)
                        delay = (now - base[1]) - (time.monotonic() - base[0])
                        if delay > 0 and not step:
                            self.cancel.wait(min(delay, 1.0))
                        step = False
                        width = min(frame.width, self.max_width)
                        rgb = frame.reformat(width=width, height=max(1, round(frame.height * width / frame.width)),
                                             format='rgb24')
                        plane = rgb.planes[0]
                        image = QImage(bytes(plane), width, rgb.height, plane.line_size,
                                       QImage.Format.Format_RGB888).copy()
                        self.frame.emit(image, float(now))
                    if restart:
                        continue
                    # 播放到结尾：等待重新播放（拖动/播放）或关闭
                    self.ended.emit()
                    target, step = 0.0, False
                    self.set_paused(True)
                    while not self.cancel.is_set():
                        self._wake.wait(0.1)
                        self._wake.clear()
                        pending = self._take_seek()
                        if pending is not None:
                            target, step = pending, True
                            break
                        if not self._is_paused():
                            break
        except Exception:
            if not self.cancel.is_set():
                self.failed.emit('无法播放这个录像文件，文件可能已损坏或被移动。')


MAX_ROWS = 2000
_RETIRED = set()   # 还没结束的播放线程：在结束前由这里持有引用，绝不硬销毁


def stop_retired(timeout_ms=1000):
    """程序退出时：对还没结束的播放线程逐个 stop 并限时等待。"""
    for player in list(_RETIRED):
        player.stop()
        player.wait(timeout_ms)


def scan_directory(directory):
    """后台线程里调用：（目录是否存在, 录像列表）。"""
    return Path(directory).is_dir(), list_recordings(directory)


class HistoryDialog(QDialog):
    scanned = Signal(int, object)

    def __init__(self, directory, parent=None):
        super().__init__(parent)
        self.setWindowTitle('录像历史')
        self.setModal(False)
        self.resize(1100, 640)
        self.directory = str(directory)
        self.rows, self.shown = [], []
        self.scan_token = 0
        self.scanning = False
        self.dir_exists = True
        self.scanned.connect(self.scan_done)
        self.player = None
        self.duration = 0.0
        self.dragging = False
        root = QVBoxLayout(self)
        self.where = QLabel()
        self.where.setTextFormat(Qt.TextFormat.PlainText)
        self.where.setObjectName('subtle')
        root.addWidget(self.where)
        splitter = QSplitter(Qt.Orientation.Horizontal)
        root.addWidget(splitter, 1)
        left = QWidget()
        side = QVBoxLayout(left)
        side.setContentsMargins(0, 0, 0, 0)
        filters = QHBoxLayout()
        self.search = QLineEdit()
        self.search.setPlaceholderText('按老人姓名或床位搜索')
        self.search.setClearButtonEnabled(True)
        self.search.textChanged.connect(self.apply_filter)
        filters.addWidget(self.search, 1)
        self.refresh_button = QPushButton('刷新')
        self.refresh_button.clicked.connect(self.reload)
        filters.addWidget(self.refresh_button)
        side.addLayout(filters)
        dates = QHBoxLayout()
        self.use_dates = QCheckBox('按日期')
        self.use_dates.toggled.connect(self.apply_filter)
        dates.addWidget(self.use_dates)
        self.start_date, self.end_date = QDateEdit(QDate.currentDate()), QDateEdit(QDate.currentDate())
        for edit in (self.start_date, self.end_date):
            edit.setCalendarPopup(True)
            edit.setDisplayFormat('yyyy-MM-dd')
            edit.dateChanged.connect(self.apply_filter)
        dates.addWidget(self.start_date)
        dates.addWidget(QLabel('至'))
        dates.addWidget(self.end_date)
        dates.addStretch()
        side.addLayout(dates)
        self.table = QTableWidget(0, 4)
        self.table.setHorizontalHeaderLabels(['开始时间', '老人', '床位', '大小'])
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.verticalHeader().hide()
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.table.cellDoubleClicked.connect(lambda row, _col: self.play_row(row))
        side.addWidget(self.table, 1)
        self.empty = QLabel()
        self.empty.setTextFormat(Qt.TextFormat.PlainText)
        self.empty.setWordWrap(True)
        self.empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        side.addWidget(self.empty)
        buttons = QHBoxLayout()
        self.play_button = QPushButton('播放')
        self.play_button.clicked.connect(lambda: self.play_row(self.table.currentRow()))
        self.reveal_button = QPushButton('在文件夹中显示')
        self.reveal_button.clicked.connect(self.reveal_selected)
        buttons.addWidget(self.play_button)
        buttons.addWidget(self.reveal_button)
        buttons.addStretch()
        side.addLayout(buttons)
        splitter.addWidget(left)
        right = QWidget()
        view = QVBoxLayout(right)
        view.setContentsMargins(0, 0, 0, 0)
        self.video = QLabel('双击左侧录像，或选中后点“播放”')
        self.video.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.video.setMinimumSize(320, 240)
        self.video.setStyleSheet('background: #000; color: #9aa4b2; border-radius: 8px;')
        view.addWidget(self.video, 1)
        self.note = QLabel('历史播放只显示画面，不播放声音。')
        self.note.setObjectName('subtle')
        view.addWidget(self.note)
        controls = QHBoxLayout()
        self.pause_button = QPushButton('暂停')
        self.pause_button.setEnabled(False)
        self.pause_button.clicked.connect(self.toggle_pause)
        self.slider = QSlider(Qt.Orientation.Horizontal)
        self.slider.setEnabled(False)
        self.slider.sliderPressed.connect(lambda: setattr(self, 'dragging', True))
        self.slider.sliderReleased.connect(self.slider_released)
        self.time_label = QLabel('00:00 / 00:00')
        controls.addWidget(self.pause_button)
        controls.addWidget(self.slider, 1)
        controls.addWidget(self.time_label)
        view.addLayout(controls)
        splitter.addWidget(right)
        splitter.setStretchFactor(1, 1)
        self.reload()

    # ---- 列表 ----
    def set_directory(self, directory):
        if str(directory) != self.directory:
            self.stop_player()
            self.directory = str(directory)
        self.reload()

    def reload(self, wait=False):
        """目录扫描放到后台线程（录像多时不卡界面）；筛选只在内存列表上做。"""
        self.scan_token += 1
        token, directory = self.scan_token, self.directory
        self.where.setText('保存位置：' + directory)
        self.scanning = True
        self.apply_filter()
        if wait:
            self.scan_done(token, scan_directory(directory))
            return
        threading.Thread(target=lambda: self.scanned.emit(token, scan_directory(directory)), daemon=True).start()

    def scan_done(self, token, result):
        if token != self.scan_token:
            return   # 过期的扫描结果（目录已换或又刷新过）
        (self.dir_exists, self.rows), self.scanning = result, False
        self.apply_filter()

    def current_filter(self):
        start = end = None
        if self.use_dates.isChecked():
            start, end = self.start_date.date().toPython(), self.end_date.date().toPython()
            if start > end:
                start, end = end, start
        return self.search.text(), start, end

    def apply_filter(self, *_):
        keyword, start, end = self.current_filter()
        matched = filter_recordings(self.rows, keyword, start, end)
        truncated = len(matched) > MAX_ROWS
        self.shown = matched[:MAX_ROWS]
        self.table.setRowCount(len(self.shown))
        for index, row in enumerate(self.shown):
            for column, text in enumerate((row['started'].strftime('%Y-%m-%d %H:%M:%S'), row['name'], row['place'],
                                           human_size(row['size']))):
                item = QTableWidgetItem(text)
                item.setToolTip(row['path'])
                self.table.setItem(index, column, item)
        if self.scanning and not self.rows:
            text = '正在读取录像…'
        elif not self.rows and not self.dir_exists:
            text = '录像保存位置不存在或无法访问。开启“录制视频”后会自动创建。'
        elif not self.rows:
            text = '还没有录像。在设置中打开“录制视频”后，这里会出现录像。'
        elif not self.shown:
            text = '没有符合条件的录像，请调整姓名或日期。'
        else:
            text = ''
        if truncated:
            self.where.setText(f'保存位置：{self.directory}　（仅显示最近 {MAX_ROWS} 条，可用日期筛选缩小范围）')
        else:
            self.where.setText('保存位置：' + self.directory)
        self.empty.setText(text)
        self.empty.setVisible(bool(text))
        self.table.setVisible(not text or bool(self.shown))
        self.play_button.setEnabled(bool(self.shown))
        self.reveal_button.setEnabled(bool(self.shown))
        if self.shown:
            self.table.selectRow(0)

    def selected(self, row=None):
        row = self.table.currentRow() if row is None else row
        return self.shown[row] if 0 <= row < len(self.shown) else None

    def reveal_selected(self):
        row = self.selected()
        if row:
            reveal(row['path'])

    # ---- 播放 ----
    def play_row(self, row):
        recording = self.selected(row)
        if recording is None:
            return
        self.stop_player()
        self.video.setText('正在打开…')
        self.duration = 0.0
        player = FilePlayer(recording['path'])
        player.opened.connect(self.player_opened)
        player.frame.connect(self.show_frame)
        player.failed.connect(self.player_failed)
        player.ended.connect(self.player_ended)
        self.player = player
        self.pause_button.setEnabled(True)
        self.pause_button.setText('暂停')
        player.start()

    def stop_player(self):
        player, self.player = self.player, None
        if player is not None:
            for signal in (player.opened, player.frame, player.failed, player.ended):
                try:
                    signal.disconnect()
                except (RuntimeError, TypeError):
                    pass
            player.stop()
            if not player.wait(500):
                # 没来得及结束：不硬销毁也不无限阻塞界面线程，结束后再释放。
                _RETIRED.add(player)
                release = lambda p=player: (_RETIRED.discard(p), p.deleteLater())
                player.finished.connect(release)
                if player.isFinished():   # 连接前刚好结束：信号已错过，立即释放
                    release()
            else:
                player.deleteLater()
        self.pause_button.setEnabled(False)
        self.slider.setEnabled(False)
        self.time_label.setText('00:00 / 00:00')

    def player_opened(self, total):
        self.duration = total
        self.slider.setEnabled(total > 0)
        self.slider.setRange(0, int(total * 1000))
        self.slider.setValue(0)

    def show_frame(self, image, seconds):
        pixmap = QPixmap.fromImage(image).scaled(self.video.size(), Qt.AspectRatioMode.KeepAspectRatio,
                                                 Qt.TransformationMode.SmoothTransformation)
        self.video.setPixmap(pixmap)
        if not self.dragging:
            self.slider.setValue(int(seconds * 1000))
        total = clock_text(self.duration) if self.duration > 0 else '--:--'
        self.time_label.setText(f'{clock_text(seconds)} / {total}')

    def player_failed(self, message):
        self.video.setPixmap(QPixmap())
        self.video.setText(message)
        self.pause_button.setEnabled(False)

    def player_ended(self):
        self.pause_button.setText('重播')

    def toggle_pause(self):
        if self.player is None:
            return
        if self.pause_button.text() == '暂停':
            self.player.set_paused(True)
            self.pause_button.setText('继续')
        else:
            self.player.set_paused(False)
            self.pause_button.setText('暂停')

    def slider_released(self):
        self.dragging = False
        if self.player is not None:
            self.player.seek(self.slider.value() / 1000)

    def done(self, result):
        self.stop_player()
        super().done(result)

    def closeEvent(self, event):
        self.stop_player()
        super().closeEvent(event)
