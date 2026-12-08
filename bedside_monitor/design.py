"""Native Qt adaptation of the supplied BedWatch design tokens and SVG assets."""
import json
from pathlib import Path
from PySide6.QtCore import QByteArray, Qt
from PySide6.QtGui import QIcon, QPixmap, QPainter
from PySide6.QtSvg import QSvgRenderer

ASSETS = Path(__file__).parent / 'assets'
TOKENS = json.loads((ASSETS / 'design-tokens.json').read_text(encoding='utf-8'))
ICONS = json.loads((ASSETS / 'design-icons.json').read_text(encoding='utf-8'))


def colors(theme):
    return {t['name']: t['value'][theme] for t in TOKENS['color']['tokens']}


def icon(name, color, size=16):
    svg = ICONS[name].replace('<svg ', '<svg xmlns="http://www.w3.org/2000/svg" '
        f'fill="none" stroke="{color}" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round" ', 1)
    pixmap = QPixmap(size * 2, size * 2)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    QSvgRenderer(QByteArray(svg.encode())).render(painter)
    painter.end()
    pixmap.setDevicePixelRatio(2)
    return QIcon(pixmap)


def stylesheet(theme):
    c = colors(theme)
    # QSS has no CSS variables; resolve the supplied source tokens once per theme.
    return '''
QWidget { font-family: "PingFang SC", "Microsoft YaHei UI", "Microsoft YaHei", "Noto Sans SC"; font-size: 13px; color: %(ink)s; }
QMainWindow, QWidget#workspace, QStackedWidget { background: %(bg-000)s; }
QFrame#top, QFrame#rail, QFrame#toolbar, QFrame#card { background: %(bg-100)s; border: 1px solid %(line)s; }
QFrame#card { border-radius: 10px; }
QFrame#top { border-width: 0 0 1px 0; }
QFrame#rail { border-width: 0 1px; }
QFrame#toolbar { border-width: 0 0 1px 0; }
QFrame#segment { background: %(bg-200)s; border: 1px solid %(line)s; border-radius: 6px; }
QLabel#brand { font-size: 18px; font-weight: 600; }
QLabel#section { font-size: 15px; font-weight: 600; }
QLabel#muted { color: %(ink-muted)s; }
QLabel#subtle { color: %(ink-subtle)s; font-size: 12px; }
QLabel#clock { font-family: "DIN Alternate", "Bahnschrift", "SF Mono"; font-size: 22px; font-weight: 600; }
QLabel#badge { background: %(bg-300)s; color: %(ink-muted)s; border-radius: 10px; padding: 2px 6px; font-weight: 600; }
QLabel#alarmBadge { background: %(alarm-fill)s; color: white; border-radius: 10px; padding: 2px 6px; font-weight: 700; }
QLabel#brandMark { background: %(accent)s; border-radius: 6px; padding: 4px; }
QLabel#notice { background: %(warn-soft)s; color: %(warn)s; padding: 12px; }
QFrame#claimBar { background: %(alarm-soft)s; }
QPushButton#claimClose { background: transparent; border: 1px solid %(alarm)s; color: %(alarm)s; margin: 8px 12px; }
QLabel#claimNotice { background: %(alarm-soft)s; color: %(alarm)s; padding: 12px; font-weight: 600; }
QLabel#connection { background: %(bg-200)s; color: %(ink-muted)s; border-radius: 12px; padding: 4px 10px; font-size: 12px; }
QLabel#connection[online="true"] { background: %(ok-soft)s; color: %(ok)s; }
QLabel#connection[online="false"] { background: %(warn-soft)s; color: %(warn)s; }
QPushButton, QToolButton { background: %(bg-200)s; border: 1px solid %(line-strong)s; border-radius: 6px; padding: 5px 10px; min-height: 20px; }
QPushButton:hover, QToolButton:hover { background: %(bg-300)s; }
QPushButton:focus, QToolButton:focus, QLineEdit:focus { border: 2px solid %(accent-ink)s; }
QPushButton:disabled { color: %(ink-subtle)s; border-color: %(line)s; }
QPushButton#primary { background: %(accent)s; border-color: %(accent)s; color: white; }
QPushButton#primary:hover { background: %(accent-hover)s; }
QPushButton#primary:disabled { background: %(bg-300)s; color: %(ink-muted)s; border-color: %(line)s; }
QPushButton#danger { background: transparent; color: %(danger-ink)s; }
QPushButton#ghost, QToolButton#ghost { background: transparent; border: 1px solid transparent; color: %(ink-muted)s; }
QPushButton#ghost:hover, QToolButton#ghost:hover { background: %(bg-200)s; }
QToolButton::menu-indicator { subcontrol-origin: padding; subcontrol-position: right center; right: 5px; width: 10px; height: 6px; }
QToolButton[menuRole="settings"] { padding: 0; }
QToolButton[menuRole="settings"]::menu-indicator { image: none; width: 0; height: 0; }
QToolButton[menuRole="account"] { padding-right: 20px; }
QPushButton#segmentButton { background: transparent; border: none; padding: 2px 6px; min-width: 20px; min-height: 22px; color: %(ink-muted)s; }
QPushButton#segmentButton:checked { background: %(bg-300)s; color: %(ink)s; }
QPushButton#segmentButton:disabled { background: transparent; color: %(ink-subtle)s; text-decoration: line-through; }
QPushButton#segmentButton:checked:disabled { background: %(bg-200)s; color: %(ink-subtle)s; }
QPushButton#chip { background: transparent; border: 1px solid %(line-strong)s; border-radius: 13px; padding: 2px 8px; font-size: 12px; }
QPushButton#chip:checked { background: %(accent-soft)s; border-color: %(accent-soft)s; color: %(accent-ink)s; }
QLineEdit { background: %(bg-200)s; border: 1px solid %(line-strong)s; border-radius: 6px; padding: 8px; selection-background-color: %(accent)s; color: %(ink)s; }
QLineEdit#bedSearch { padding: 6px 8px 6px 6px; }
QLineEdit#bedSearch QToolButton { background: transparent; border: none; padding: 0; min-height: 0; min-width: 0; }
QListWidget { background: %(bg-100)s; border: none; outline: none; padding: 4px; }
QListWidget::item { border-radius: 6px; padding: 10px 8px; }
QListWidget::item:hover { background: %(bg-200)s; }
QListWidget::item:selected { background: %(accent-soft)s; color: %(accent-ink)s; }
QListWidget::item:disabled { color: %(ink-subtle)s; }
QListWidget#alarmList { padding: 0; }
QListWidget#alarmList::item { padding: 0; margin-bottom: 8px; }
QListWidget::indicator { width: 16px; height: 16px; border: 1px solid %(line-strong)s; border-radius: 4px; }
QListWidget::indicator:checked { background: %(accent)s; }
QScrollArea { border: none; background: %(bg-000)s; }
QScrollBar:vertical { background: %(bg-100)s; width: 8px; }
QScrollBar::handle:vertical { background: %(line-strong)s; min-height: 24px; border-radius: 4px; }
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0; }
QMenu { background: %(bg-100)s; color: %(ink)s; border: 1px solid %(line-strong)s; padding: 4px; }
QMenu::item { padding: 8px 24px; }
QMenu::item:selected { background: %(accent-soft)s; color: %(accent-ink)s; }
QMenu::separator { height: 1px; background: %(line)s; margin: 4px; }
QDialog, QMessageBox, QInputDialog { background: %(bg-100)s; }
QFrame#videoStrip { background: %(scrim)s; border: none; }
QFrame#videoStrip QLabel { color: %(on-video)s; background: transparent; }
QFrame#videoStrip QLabel#muted { color: %(on-video-muted)s; }
QFrame#videoStrip QLabel#live { color: %(ok-on-video)s; font-size: 11px; font-weight: 600; }
QFrame#videoStrip QLabel#live[offline="true"] { color: %(warn)s; }
QFrame#videoStrip QLabel#live[alarm="true"] { color: %(on-video)s; }
QFrame#videoStrip QPushButton { font-size: 12px; min-height: 18px; padding: 3px 6px; }
QFrame#videoStrip[alarm="true"] { background: %(alarm-fill)s; }
QFrame#card[alarm="true"] { border: 2px solid %(alarm)s; }
QFrame#alarmItem { background: %(alarm-soft)s; border: 1px solid %(alarm)s; border-radius: 10px; }
QLabel#alarmTitle { font-size: 16px; font-weight: 700; color: %(alarm)s; }
QLabel#alarmGlyph { background: %(alarm-fill)s; border-radius: 16px; }
QLabel#empty { color: %(ink-subtle)s; border: 1px dashed %(line-strong)s; border-radius: 10px; padding: 32px; }
''' % c
