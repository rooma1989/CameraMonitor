"""Minimal resident rows and bounded, transient photo loading independent of leases."""
from collections import OrderedDict, deque
import time
from urllib.parse import urlsplit
from PySide6.QtCore import QObject, Signal, Slot, QRunnable, QThreadPool, QTimer, Qt, QUrl, QSize, QBuffer, QByteArray, QIODevice, QRect, QRectF
from PySide6.QtGui import QImage, QImageReader, QPainterPath, QColor, QFont
from PySide6.QtNetwork import QNetworkAccessManager, QNetworkRequest, QNetworkReply
from PySide6.QtWidgets import QStyledItemDelegate, QStyleOptionViewItem, QStyle
from .design import colors
from .state import resident


def resident_summary(bed):
    data = bed.get('resident')
    data = data if isinstance(data, dict) else {}
    gender = str(data.get('gender_text') or '').strip()
    age = data.get('age')
    age = f'{age}岁' if isinstance(age, int) and not isinstance(age, bool) and 0 < age <= 130 else '年龄未填写'
    return dict(name=str(data.get('name') or resident(bed) or '未填写'),
                demographics=f'{gender or "性别未填写"} · {age}',
                care='护理：' + str(data.get('care_level_name') or '未填写'),
                avatar_url=str(data.get('avatar_url') or ''))


def resident_name(bed):
    data = bed.get('resident')
    data = data if isinstance(data, dict) else {}
    return str(data.get('name') or resident(bed) or '').strip()


def identity_line(bed):
    """左侧床位卡片用：姓名 · 性别 · 年龄 合并成一行，缺哪项省略哪项。"""
    data = bed.get('resident')
    data = data if isinstance(data, dict) else {}
    name = resident_name(bed)
    gender = str(data.get('gender_text') or '').strip()
    age = data.get('age')
    age = f'{age}岁' if isinstance(age, int) and not isinstance(age, bool) and 0 < age <= 130 else ''
    return ' · '.join(v for v in (name, gender, age) if v) or '未填写'


def occupied_text(bed):
    """床位被其他工作站占用时的卡片提示；不含占用方授权码名、电脑名或设备编号。"""
    name = resident_name(bed)
    return f'{name}老人床头屏被他人调取' if name else '床头屏被他人调取'


def safe_avatar_url(url):
    try:
        p = urlsplit(url)
        return len(url) <= 4096 and p.scheme == 'https' and bool(p.hostname) and not p.username and not p.password and not p.fragment
    except ValueError:
        return False


class DecodeSignals(QObject):
    finished = Signal(object, object)


class DecodePhoto(QRunnable):
    def __init__(self, context, data):
        super().__init__()
        self.context, self.data = context, data
        self.signals = DecodeSignals()

    def run(self):
        image = None
        try:
            buffer = QBuffer()
            buffer.setData(QByteArray(self.data))
            buffer.open(QIODevice.OpenModeFlag.ReadOnly)
            reader = QImageReader(buffer)
            size = reader.size()
            if (bytes(reader.format()) in (b'png', b'jpeg', b'jpg', b'webp')
                    and 0 < size.width() <= 4096 and 0 < size.height() <= 4096 and size.width() * size.height() <= 16_000_000):
                reader.setAutoTransform(True)
                reader.setScaledSize(size.scaled(QSize(112, 112), Qt.AspectRatioMode.KeepAspectRatio))
                decoded = reader.read()
                if not decoded.isNull(): image = decoded
            buffer.close()
        except Exception:
            pass  # Malformed photos remain placeholders, never affect monitoring.
        finally:
            self.data = b''
        self.signals.finished.emit(self.context, image)


class AvatarCache(QObject):
    updated = Signal(str)
    MAX_BYTES = 2 * 1024 * 1024

    def __init__(self, parent=None, manager=None, clock=time.monotonic):
        super().__init__(parent)
        self.manager = manager if manager is not None else QNetworkAccessManager(self)
        self.clock = clock
        self.images = OrderedDict()
        self.failed_at = {}
        self.allowed, self.identities = set(), {}
        self.pending, self.queued = {}, set()
        self.decoding = {}
        self.decode_pool = QThreadPool(self)
        self.decode_pool.setMaxThreadCount(2)
        self.jobs = deque()
        self.epoch = 0
        self.pump_timer = QTimer(self)
        self.pump_timer.setSingleShot(True)
        self.pump_timer.timeout.connect(self._pump)

    def clear(self):
        self.epoch += 1
        self.pump_timer.stop()
        self.allowed.clear(); self.identities.clear()
        self.images.clear(); self.failed_at.clear()
        self.jobs.clear(); self.queued.clear()
        pending, self.pending = self.pending, {}
        for context in pending.values():
            context['reply'].abort()

    def set_beds(self, beds):
        identities = {int(b['bed_id']): ((b.get('resident') or {}).get('id'), resident_summary(b)['avatar_url'])
                      for b in beds if b.get('bed_id') and isinstance(b.get('resident'), (dict, type(None)))}
        if any(key in identities and identities[key] != value for key, value in self.identities.items()):
            self.clear()  # Same bed, new person/photo: never reuse the previous image.
        self.identities = identities
        allowed = {value[1] for value in identities.values() if safe_avatar_url(value[1])}
        for url in set(self.pending) - allowed:
            context = self.pending.pop(url)
            context['reply'].abort()
        self.allowed = allowed
        self.jobs = deque(url for url in self.jobs if url in allowed)
        self.queued.intersection_update(allowed)
        for url in list(self.images):
            if url not in allowed:
                self.images.pop(url, None); self.failed_at.pop(url, None)

    def image(self, url):
        if url not in self.allowed:
            return None
        image = self.images.get(url)
        if image is not None:
            self.images.move_to_end(url)
            return image
        if url in self.failed_at and self.clock() - self.failed_at[url] < 30:
            return None
        decoding = any(c['url'] == url and c['epoch'] == self.epoch for c in self.decoding.values())
        if url not in self.pending and not decoding and url not in self.queued and len(self.jobs) < 32:
            self.jobs.append(url); self.queued.add(url); self.pump_timer.start(0)
        return None

    def _pump(self):
        while len(self.pending) + len(self.decoding) < 2 and self.jobs:
            url = self.jobs.popleft(); self.queued.discard(url)
            if url not in self.allowed:
                continue
            request = QNetworkRequest(QUrl(url))
            request.setTransferTimeout(5000)
            request.setAttribute(QNetworkRequest.Attribute.RedirectPolicyAttribute,
                                 QNetworkRequest.RedirectPolicy.NoLessSafeRedirectPolicy)
            request.setMaximumRedirectsAllowed(3)
            for attribute in (QNetworkRequest.Attribute.CookieLoadControlAttribute,
                              QNetworkRequest.Attribute.CookieSaveControlAttribute):
                request.setAttribute(attribute, QNetworkRequest.LoadControl.Manual)
            request.setRawHeader(b'Accept', b'image/png,image/jpeg,image/webp')
            # Dedicated manager: never copy the monitoring client's auth headers.
            reply = self.manager.get(request)
            reply.setReadBufferSize(65536)
            context = dict(reply=reply, url=url, epoch=self.epoch, data=bytearray(), oversized=False)
            self.pending[url] = context
            reply.readyRead.connect(lambda u=url, c=context: self._read(u, c))
            reply.finished.connect(lambda u=url, c=context: self._finish(u, c))

    def _read(self, url, context):
        if self.pending.get(url) is not context or context['epoch'] != self.epoch:
            return
        data = bytes(context['reply'].readAll())
        if len(context['data']) + len(data) > self.MAX_BYTES:
            context['oversized'] = True
            context['data'].clear()
            context['reply'].abort()
        else:
            context['data'].extend(data)

    def _finish(self, url, context):
        reply = context['reply']
        if self.pending.get(url) is not context or context['epoch'] != self.epoch:
            reply.deleteLater()
            return
        self._read(url, context)
        self.pending.pop(url, None)
        if (url in self.allowed and not context['oversized']
                and reply.error() == QNetworkReply.NetworkError.NoError
                and reply.attribute(QNetworkRequest.Attribute.HttpStatusCodeAttribute) == 200):
            task = DecodePhoto(context, bytes(context['data']))
            context['task'] = task
            self.decoding[id(context)] = context
            task.signals.finished.connect(self._decoded, Qt.ConnectionType.QueuedConnection)
            self.decode_pool.start(task)
        else:
            self._store(url, None)
        context['data'].clear()
        reply.deleteLater()
        self.pump_timer.start(0)

    @Slot(object, object)
    def _decoded(self, context, image):
        self.decoding.pop(id(context), None)
        context.pop('task', None)
        if context['epoch'] == self.epoch:
            self._store(context['url'], image)
        self.pump_timer.start(0)

    def _store(self, url, image):
        if url in self.allowed:
            self.images[url] = image
            if image is None:
                self.failed_at[url] = self.clock()
            else:
                self.failed_at.pop(url, None)
            while len(self.images) > 128:
                removed, _ = self.images.popitem(last=False); self.failed_at.pop(removed, None)
            self.updated.emit(url)


class BedListDelegate(QStyledItemDelegate):
    def __init__(self, cache, theme, parent=None):
        super().__init__(parent)
        self.cache, self.theme = cache, theme

    def sizeHint(self, option, index):
        return QSize(200, 108)

    def paint(self, painter, option, index):
        bed = index.data(Qt.ItemDataRole.UserRole)
        if not isinstance(bed, dict):
            return super().paint(painter, option, index)
        c = colors(self.theme())
        opt = QStyleOptionViewItem(option)
        self.initStyleOption(opt, index)
        opt.text = ''
        style = option.widget.style()
        style.drawControl(QStyle.ControlElement.CE_ItemViewItem, opt, painter, option.widget)
        rect = option.rect
        photo = QRect(rect.right() - 68, rect.top() + (rect.height() - 56) // 2, 56, 56)
        left = rect.left() + 12 + (22 if index.data(Qt.ItemDataRole.CheckStateRole) is not None else 0)
        width = max(1, photo.left() - left - 10)
        summary = resident_summary(bed)
        painter.save()
        if index.data(int(Qt.ItemDataRole.UserRole) + 3) == 'other':
            painter.setOpacity(.6)
        image = self.cache.image(summary['avatar_url'])
        path = QPainterPath(); path.addRoundedRect(QRectF(photo), 6, 6)
        painter.save(); painter.setClipPath(path)
        if image is not None:
            scaled = image.scaled(photo.size(), Qt.AspectRatioMode.KeepAspectRatioByExpanding,
                                  Qt.TransformationMode.SmoothTransformation)
            source = QRect((scaled.width()-56)//2, (scaled.height()-56)//2, 56, 56)
            painter.drawImage(photo, scaled, source)
        else:
            painter.fillRect(photo, QColor(c['bg-200']))
            painter.setPen(QColor(c['ink-subtle']))
            font = QFont(option.font); font.setPixelSize(11); painter.setFont(font)
            painter.drawText(photo, Qt.AlignmentFlag.AlignCenter, '未填写')
        painter.restore()
        lines = [((index.data(Qt.ItemDataRole.DisplayRole) or '').split('\n')[0], 14, True, None),
                 (identity_line(bed), 13, False, None),
                 (' · '.join(v for v in (summary['care'], str(index.data(int(Qt.ItemDataRole.UserRole)+1) or '')) if v), 12, False, None)]
        occupied = index.data(int(Qt.ItemDataRole.UserRole) + 4)
        if occupied:
            lines.append((str(occupied), 12, True, c['warn']))
        y = rect.top() + 12
        for text, pixels, bold, tint in lines:
            font = QFont(option.font); font.setPixelSize(pixels); font.setBold(bold); painter.setFont(font)
            painter.setPen(QColor(tint or (c['ink'] if bold else c['ink-muted'])))
            painter.drawText(QRect(left, y, width, 20), Qt.AlignmentFlag.AlignVCenter,
                             painter.fontMetrics().elidedText(text, Qt.TextElideMode.ElideRight, width))
            y += 20
        painter.restore()
