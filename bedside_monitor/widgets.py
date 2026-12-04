"""Alarm cards measured after styling and at their actual rail width."""
from PySide6.QtCore import Qt, QSize, QTimer
from PySide6.QtWidgets import QFrame, QLabel, QPushButton, QHBoxLayout, QVBoxLayout, QListWidget, QListWidgetItem
from .design import colors, icon


def plain_label(text, name=''):
    label = QLabel(text)
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setObjectName(name)
    label.setWordWrap(True)
    label.setMinimumWidth(0)
    return label


class AlarmCard(QFrame):
    def __init__(self, alarm, location, person, open_video, theme):
        super().__init__()
        self.setObjectName('alarmItem')
        row = QHBoxLayout(self)
        row.setContentsMargins(12, 12, 12, 12)
        row.setSpacing(12)
        glyph = plain_label('', 'alarmGlyph')
        glyph.setFixedSize(32, 32)
        glyph.setPixmap(icon('bell', '#ffffff', 20).pixmap(20, 20))
        glyph.setAlignment(Qt.AlignmentFlag.AlignCenter)
        row.addWidget(glyph, 0, Qt.AlignmentFlag.AlignTop)
        content = QVBoxLayout()
        content.setSpacing(6)
        content.addWidget(plain_label(alarm, 'alarmTitle'))
        content.addWidget(plain_label(location, 'alarmLocation'))
        content.addWidget(plain_label(person, 'muted'))
        view = QPushButton('查看画面')
        view.setIcon(icon('eye', colors(theme)['ink']))
        view.clicked.connect(open_video)
        content.addWidget(view)
        row.addLayout(content, 1)


class AlarmList(QListWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName('alarmList')
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.fit_timer = QTimer(self)
        self.fit_timer.setSingleShot(True)
        self.fit_timer.timeout.connect(self.fit_cards)

    def add_card(self, bed_id, card):
        item = QListWidgetItem()
        item.setData(Qt.ItemDataRole.UserRole, bed_id)
        self.addItem(item)
        self.setItemWidget(item, card)
        self.fit_timer.start(0)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if hasattr(self, 'fit_timer'):
            self.fit_timer.start(0)

    def fit_cards(self):
        width = max(1, self.viewport().width())
        for i in range(self.count()):
            item = self.item(i)
            card = self.itemWidget(item)
            if card is None:
                continue
            card.ensurePolished()
            layout = card.layout()
            layout.activate()
            height = max(card.minimumSizeHint().height(), layout.totalHeightForWidth(width))
            size = QSize(width, height + 8)  # Include the style's inter-card margin.
            if item.sizeHint() != size:
                item.setSizeHint(size)
