"""Widgets the player is assembled from."""
import html
import math
import re
import time

from PySide6.QtCore import (
    QEasingCurve, QPoint, QPointF, QPropertyAnimation, QRect, QRectF, QSize, Qt, QTimer, Signal,
)
from PySide6.QtGui import QColor, QFont, QLinearGradient, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import (
    QFrame, QGraphicsOpacityEffect, QGridLayout, QHBoxLayout, QLabel, QMenu, QPushButton, QSizePolicy, QSlider,
    QStyle, QStyleOptionSlider, QToolTip, QVBoxLayout, QWidget, QWidgetAction,
)

from isoplay.media import DISC_EXT, ago, display_name, fmt, is_url, origin, suffix
from isoplay.theme import BADGES, ICON, INK, OPTIONS_CSS, badge_art, svg_icon


class SeekBar(QSlider):
    """Shades buffered (start, end) fractions, bright in memory and dim on disk, and notches chapter starts."""
    CACHED = QColor(110, 220, 140, 190)
    SAVED = QColor(110, 220, 140, 80)
    NOTCH = QColor(28, 28, 30)  # the panel behind the bar: a gap, splitting it into chapters

    def __init__(self, *args, **kw):
        super().__init__(*args, **kw)
        self.ranges, self.saved, self.chapters, self.marks = [], [], [], []
        self.duration, self.labels, self.released_mark = 0, {}, None
        self.setMouseTracking(True)
        self.setAccessibleName("Playback position")

    def point_at(self, x):
        """Use the same timeline for clicks, drag previews and painted scene marks."""
        width = max(1, self.width())
        fraction = min(1, max(0, x / width))
        nearest = min(self.marks, key=lambda mark: abs(mark - fraction), default=None)
        if nearest is not None and abs(nearest - fraction) * width <= 4:
            fraction = nearest
        return fraction

    def mousePressEvent(self, event):
        if event.button() != Qt.LeftButton:
            return super().mousePressEvent(event)
        self.setSliderDown(True)
        self.setSliderPosition(round(self.maximum() * self.point_at(event.position().x())))
        event.accept()

    def mouseMoveEvent(self, event):
        fraction = self.point_at(event.position().x())
        if self.isSliderDown():
            self.setSliderPosition(round(self.maximum() * fraction))
        if self.duration:
            ms = round(fraction * self.duration)
            label = self.labels.get(ms)
            text = f"<span>{fmt(ms)}  ·  {html.escape(label)}</span>" if label else fmt(ms)
            QToolTip.showText(event.globalPosition().toPoint() - QPoint(0, 42), text, self)

    def mouseReleaseEvent(self, event):
        if event.button() != Qt.LeftButton or not self.isSliderDown():
            return super().mouseReleaseEvent(event)
        fraction = self.point_at(event.position().x())
        self.setSliderPosition(round(self.maximum() * fraction))
        stamp = round(fraction * self.duration)
        self.released_mark = stamp if stamp in self.labels else None
        self.setSliderDown(False)
        self.released_mark = None
        event.accept()

    def leaveEvent(self, event):
        QToolTip.hideText()
        super().leaveEvent(event)

    def set_ranges(self, ranges, saved, chapters=(), marks=()):
        chapters = [c for c in chapters if 0 < c < 1]
        marks = [m for m in marks if 0 <= m < 1]
        if (ranges, saved, chapters, marks) != (self.ranges, self.saved, self.chapters, self.marks):
            self.ranges, self.saved, self.chapters, self.marks = ranges, saved, chapters, marks
            self.update()

    def paintEvent(self, e):
        super().paintEvent(e)
        if not (self.ranges or self.saved or self.chapters or self.marks):
            return
        opt = QStyleOptionSlider()
        self.initStyleOption(opt)
        groove = self.style().subControlRect(QStyle.CC_Slider, opt, QStyle.SC_SliderGroove, self)
        handle = self.style().subControlRect(QStyle.CC_Slider, opt, QStyle.SC_SliderHandle, self)
        p = QPainter(self)
        for color, ranges in ((self.SAVED, self.saved), (self.CACHED, self.ranges)):
            for start, end in ranges:  # ahead of the handle only; behind it is the played bar
                left = max(groove.x() + groove.width() * start, handle.right() + 1)
                right = groove.x() + groove.width() * end
                if right > left:
                    p.fillRect(QRectF(left, groove.y(), right - left, groove.height()), color)
        dense = len(self.chapters) * 10 > groove.width()  # a slideshow's pictures: a ruler, not chapters
        for c in () if dense else self.chapters:
            x = groove.x() + groove.width() * c
            if not handle.left() <= x <= handle.right():
                p.fillRect(QRectF(x - 0.5, groove.y(), 1, groove.height()), self.NOTCH)
        for mark in self.marks:
            x = groove.x() + groove.width() * mark
            p.fillRect(QRectF(x - 1, groove.y() - 2, 2, groove.height() + 4), QColor("#ffca64"))
        p.end()


class Overlay(QWidget):
    """A child widget over the video, so it moves with the window instead of trailing it."""

    def __init__(self, owner, clickable):
        super().__init__(owner)
        self.setAttribute(Qt.WA_TransparentForMouseEvents, not clickable)
        self.effect = QGraphicsOpacityEffect(self, opacity=0.0)
        self.setGraphicsEffect(self.effect)
        self.anim = QPropertyAnimation(self.effect, b"opacity", self, duration=180,
                                       easingCurve=QEasingCurve.OutCubic)
        self.anim.finished.connect(self._settled)
        self.hide()
        self.shown = False

    def _settled(self):
        if self.effect.opacity() < 0.01:
            self.hide()
        else:  # fully shown: skip the offscreen pass the effect costs on every repaint
            self.effect.setEnabled(False)

    def fade(self, show):
        if show == self.shown:
            return
        self.shown = show
        self.anim.stop()
        self.effect.setEnabled(True)
        if show:
            if not self.isVisible():
                self.effect.setOpacity(0.0)
                self.show()
                self.raise_()
            self.anim.setDuration(140)
        else:
            self.anim.setDuration(320)
        self.anim.setStartValue(self.effect.opacity())
        self.anim.setEndValue(1.0 if show else 0.0)
        self.anim.start()


class Bars(QWidget):
    """Radial bars with a highlight travelling smoothly around them."""

    COUNT = 18
    TURNS = 1.1  # revolutions a second

    def __init__(self, size=76, weight=4):
        super().__init__(fixedSize=QSize(size, size))
        self.weight, self.percent = weight, None
        self.started = time.monotonic()
        self.spin = QTimer(self, interval=16, timeout=self.update)

    def showEvent(self, event):
        self.started = time.monotonic()
        self.spin.start()

    def hideEvent(self, event):
        self.spin.stop()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        outer = self.width() / 2 - self.weight / 2
        inner = outer * 0.58
        head = (time.monotonic() - self.started) * self.TURNS * 360
        painter.save()
        painter.translate(QRectF(self.rect()).center())
        for i in range(self.COUNT):
            angle = i * 360 / self.COUNT
            lit = (1 - ((angle - head) % 360) / 360) ** 2.4
            pen = QPen(QColor(245, 245, 247, round(30 + 225 * lit)), self.weight)
            pen.setCapStyle(Qt.RoundCap)
            painter.setPen(pen)
            painter.save()
            painter.rotate(angle)
            painter.drawLine(QPointF(0, -inner - (outer - inner) * 0.12 * lit), QPointF(0, -outer))
            painter.restore()
        painter.restore()
        if self.percent is None:
            return
        font = painter.font()
        font.setPixelSize(round(self.height() * 0.24))
        font.setWeight(QFont.DemiBold)
        painter.setFont(font)
        painter.setPen(QColor(INK))
        painter.drawText(self.rect(), Qt.AlignCenter, f"{self.percent}%")


def nice_ceiling(value):
    """The smallest 1-2-5 step at or above value, so a scale moves in readable jumps."""
    magnitude = 10 ** math.floor(math.log10(value))
    return next(m * magnitude for m in (1, 2, 5, 10) if m * magnitude >= value)


def tint(color, alpha):
    color = QColor(color)
    color.setAlpha(alpha)
    return color


class ScopeGraph(QWidget):
    """Bitrate (green) and download (blue) in Mb/s on one shared scale, newest sample on the right.

    hist holds (bitrate, download) samples; the latest values show top right in their colours. A trace
    that stayed at zero (a local file) is left out.
    """

    COLORS = (QColor("#3fb950"), QColor("#58a6ff"))

    def __init__(self, hist, owner):
        super().__init__(owner)
        self.hist = hist
        self.setFixedHeight(60)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.setAttribute(Qt.WA_TransparentForMouseEvents)
        font = self.font()
        font.setPixelSize(10)
        font.setFeature(QFont.Tag("tnum"), 1)
        self.setFont(font)

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        plot = QRectF(self.rect())
        p.setPen(Qt.NoPen)
        p.setBrush(tint(Qt.white, 10))
        p.drawRoundedRect(plot, 4, 4)
        p.setPen(QPen(tint(Qt.white, 22), 1, Qt.DashLine))
        for i in (1, 2, 3):
            y = plot.top() + plot.height() * i / 4
            p.drawLine(QPointF(plot.left() + 4, y), QPointF(plot.right() - 4, y))
        if len(self.hist) < 2:
            return

        top = nice_ceiling(max(1.0, *(v for sample in self.hist for v in sample)) * 1.1)
        inner = plot.adjusted(0, 16, -6, -3)  # below the labels, room for the end dot
        step = inner.width() / (self.hist.maxlen - 1)
        labels = []
        for idx, color in enumerate(self.COLORS):
            values = [sample[idx] for sample in self.hist]
            if not any(values):
                continue
            points = [QPointF(inner.right() - (len(values) - 1 - j) * step, inner.bottom() - v / top * inner.height())
                      for j, v in enumerate(values)]
            line = QPainterPath(points[0])
            for a, b in zip(points, points[1:]):  # eased between samples
                mid = (a.x() + b.x()) / 2
                line.cubicTo(QPointF(mid, a.y()), QPointF(mid, b.y()), b)
            area = QPainterPath(line)
            area.lineTo(points[-1].x(), plot.bottom())
            area.lineTo(points[0].x(), plot.bottom())
            fade = QLinearGradient(0, plot.top(), 0, plot.bottom())
            fade.setColorAt(0, tint(color, 90))
            fade.setColorAt(1, tint(color, 0))
            p.setPen(Qt.NoPen)
            p.setBrush(fade)
            p.drawPath(area)
            p.setBrush(Qt.NoBrush)
            p.setPen(QPen(color, 1.6, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
            p.drawPath(line)

            p.setPen(Qt.NoPen)
            p.setBrush(tint(color, 70))
            p.drawEllipse(points[-1], 4.5, 4.5)
            p.setBrush(color)
            p.drawEllipse(points[-1], 2.2, 2.2)
            labels.append((f"{values[-1]:.1f} Mb/s", color))

        right = self.width() - 6.0
        for text, color in reversed(labels):
            width = p.fontMetrics().horizontalAdvance(text)
            p.setPen(color)
            p.drawText(QRectF(right - width, 2, width, 12), Qt.AlignRight | Qt.AlignVCenter, text)
            right -= width + 10


class Loader(QWidget):
    """Centred wait indicator, painted straight onto the video."""

    def __init__(self, parent=None):
        super().__init__(parent, objectName="loader")
        self.bars = Bars()
        self.caption = QLabel(objectName="loaderCaption", alignment=Qt.AlignHCenter)
        column = QVBoxLayout(self)
        column.setContentsMargins(0, 0, 0, 0)
        column.setSpacing(14)
        column.addWidget(self.bars, alignment=Qt.AlignHCenter)
        column.addWidget(self.caption)

    def show_wait(self, text, percent=None):
        self.caption.setText(text)
        self.bars.percent = percent
        self.bars.update()
        self.adjustSize()


class ElidedLabel(QLabel):
    """Keep full text for accessibility; elide to the space actually allocated."""
    def __init__(self, text, mode=Qt.ElideRight, **kwargs):
        super().__init__(**kwargs)
        self.full_text, self.mode = text, mode
        self.setTextFormat(Qt.PlainText)
        self.setText(text)
        self.setAccessibleName(text)
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.setMinimumWidth(0)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.setText(self.fontMetrics().elidedText(self.full_text, self.mode, max(0, self.contentsRect().width())))


class PreferenceSwitch(QWidget):  # native menu checkmarks cannot be styled, so draw the toggle
    def __init__(self, action):
        super().__init__()
        self.action = action
        self.setFixedSize(28, 16)
        self.setAttribute(Qt.WA_TransparentForMouseEvents)
        action.toggled.connect(lambda _: self.update())

    def paintEvent(self, event):
        on = self.action.isChecked()
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor("#0a84ff") if on else QColor(255, 255, 255, 42))
        painter.drawRoundedRect(QRectF(self.rect()), 8, 8)
        painter.setBrush(QColor(INK))
        painter.drawEllipse(QRectF(14 if on else 2, 2, 12, 12))


class PreferenceRow(QPushButton):
    def __init__(self, action):
        super().__init__(objectName="preferenceRow", cursor=Qt.PointingHandCursor)
        self.setAccessibleName(action.text())
        self.setAccessibleDescription("On" if action.isChecked() else "Off")
        self.setFixedHeight(38)
        row = QHBoxLayout(self)
        row.setContentsMargins(12, 0, 12, 0)
        row.setSpacing(18)
        label = QLabel(action.text(), objectName="preferenceLabel")
        label.setAttribute(Qt.WA_TransparentForMouseEvents)
        row.addWidget(label)
        row.addStretch()
        row.addWidget(PreferenceSwitch(action))
        self.clicked.connect(action.trigger)
        action.toggled.connect(lambda value: self.setAccessibleDescription("On" if value else "Off"))


class OptionsMenu(QMenu):
    def __init__(self, parent, disc_menus, automatic_updates, check_updates, disk_cache=None):
        super().__init__(parent)
        self.setObjectName("optionsMenu")
        self.setMinimumWidth(330)
        self.setStyleSheet(OPTIONS_CSS)
        for action in (disc_menus, automatic_updates):
            self.add_toggle(action)
        self.addSeparator()
        if disk_cache:
            self.addMenu(disk_cache)
        self.addAction(check_updates)

    def add_toggle(self, action, before=None):
        item = QWidgetAction(self)
        item.setText(action.text())
        item.setDefaultWidget(PreferenceRow(action))
        item.triggered.connect(action.trigger)
        self.insertAction(before, item)


class MediaBadge(QWidget):
    def __init__(self, kind, source):
        super().__init__(objectName="mediaBadge")
        if kind not in BADGES:
            kind = "disc" if suffix(source) in DISC_EXT else "video"
        label, art = BADGES[kind]
        self.art = badge_art(art)
        self.setToolTip(label)
        self.setAccessibleName(label)
        self.setFixedSize(36, 36)
        self.setAttribute(Qt.WA_TransparentForMouseEvents)

    def paintEvent(self, event):
        target = QRect(QPoint(), self.art.size().scaled(self.size(), Qt.KeepAspectRatio))
        target.moveCenter(self.rect().center())
        painter = QPainter(self)
        painter.setRenderHint(QPainter.SmoothPixmapTransform)
        painter.drawPixmap(target, self.art)


class RecentRow(QFrame):
    def __init__(self, item, on_open, on_forget, position=0):
        super().__init__(objectName="row", cursor=Qt.PointingHandCursor)
        self.src, self.on_open = item["src"], on_open
        self.setMinimumHeight(60)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        lay = QGridLayout(self)
        lay.setContentsMargins(10, 7, 10, 7)
        lay.setHorizontalSpacing(12)
        lay.setVerticalSpacing(4)
        name = item["name"]
        if is_url(self.src) and ("@" in name or is_url(name)):
            name = display_name(self.src)
        title = ElidedLabel(name, mode=Qt.ElideMiddle, objectName="rowtitle")
        badge = MediaBadge(item.get("kind"), self.src)
        self.when = QLabel(ago(item["ts"]), objectName="rowmeta")
        self.forget = QPushButton(objectName="forget", cursor=Qt.PointingHandCursor, visible=False,
                                  icon=svg_icon("close", 32, ICON), iconSize=QSize(13, 13),
                                  toolTip="Remove from Recent", focusPolicy=Qt.NoFocus)
        self.forget.setFixedSize(26, 26)
        self.forget.setAccessibleName(f"Remove {name} from Recent")
        self.forget.clicked.connect(lambda: on_forget(self.src))
        lay.addWidget(badge, 0, 0, 2, 1)
        lay.addWidget(title, 0, 1)
        detail = origin(self.src)
        if position:
            detail = f"Resume at {fmt(int(position * 1000))}  ·  {detail}"
        lay.addWidget(ElidedLabel(detail, objectName="rowmeta"), 1, 1)
        lay.addWidget(self.when, 0, 2, 2, 1, Qt.AlignRight | Qt.AlignVCenter)
        lay.addWidget(self.forget, 0, 2, 2, 1, Qt.AlignRight | Qt.AlignVCenter)
        lay.setColumnStretch(1, 1)
        location = origin(self.src) if is_url(self.src) else self.src
        self.setToolTip(f"{badge.accessibleName()}\n{location}")

    def enterEvent(self, e):
        self.when.setVisible(False)
        self.forget.setVisible(True)

    def leaveEvent(self, e):
        self.forget.setVisible(False)
        self.when.setVisible(True)

    def mouseReleaseEvent(self, e):
        if e.button() == Qt.LeftButton and self.rect().contains(e.position().toPoint()):
            self.on_open(self.src)


def disc_label(root):
    name = re.sub(r"\.(iso|img|udf|cue)$", "", root.rstrip("/").rpartition("/")[2], flags=re.I)
    return name.replace("_", " ").title() or "Disc"


class DiscChooser(QWidget):
    """An opening menu within the player, only for images with multiple discs."""
    selected = Signal(str)
    cancelled = Signal()

    def __init__(self):
        super().__init__(objectName="welcome")
        outer = QVBoxLayout(self)
        outer.setContentsMargins(32, 32, 32, 32)
        outer.addStretch()
        holder = QHBoxLayout()
        holder.addStretch()
        content = QWidget()
        content.setMaximumWidth(500)
        content.setMinimumWidth(360)
        column = QVBoxLayout(content)
        column.setContentsMargins(0, 0, 0, 0)
        column.setSpacing(14)
        column.addWidget(QLabel("Choose a Disc", objectName="appname"))
        column.addWidget(QLabel("This image contains more than one disc.", objectName="muted"))
        self.choices = QVBoxLayout()
        self.choices.setSpacing(10)
        column.addLayout(self.choices)
        cancel = QPushButton("Cancel", objectName="link", cursor=Qt.PointingHandCursor)
        cancel.clicked.connect(self.cancelled)
        column.addWidget(cancel, alignment=Qt.AlignLeft)
        holder.addWidget(content)
        holder.addStretch()
        outer.addLayout(holder)
        outer.addStretch()

    def set_discs(self, roots):
        while self.choices.count():
            item = self.choices.takeAt(0)
            item.widget().deleteLater()
        for root in roots:
            button = QPushButton(disc_label(root), objectName="action", cursor=Qt.PointingHandCursor,
                                 icon=svg_icon("disc", 32), iconSize=QSize(24, 24))
            button.setMinimumHeight(56)
            button.clicked.connect(lambda _=False, selected=root: self.selected.emit(selected))
            self.choices.addWidget(button)
