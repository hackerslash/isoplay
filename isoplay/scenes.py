"""Chapter search, time jumps and personal scene marks."""
import hashlib
import json
import re

from PySide6.QtCore import QEvent, QSize, Qt
from PySide6.QtGui import QColor
from PySide6.QtWidgets import QDialog, QHBoxLayout, QLabel, QLineEdit, QListWidget, QPushButton, QStyle, QStyledItemDelegate, QVBoxLayout

from isoplay.media import fmt


def timestamp(text):
    """Accept seconds, M:SS or H:MM:SS, with optional milliseconds."""
    match = re.fullmatch(r"(\d{1,7}(?::[0-5]\d){0,2})(?:\.(\d{1,3}))?", text.strip(), re.ASCII)
    if not match:
        return None
    total = 0
    for field in match[1].split(":"):
        total = total * 60 + int(field)
    return total * 1000 + int((match[2] or "").ljust(3, "0"))


def scene_key(source, root):
    identity = json.dumps([source, root], default=str).encode()
    return "scenes/" + hashlib.sha256(identity).hexdigest()


def read_marks(settings, key):
    try:
        data = json.loads(settings.value(key, "[]"))
    except (ValueError, TypeError):
        return {}
    if not isinstance(data, list):
        return {}
    return {row[0]: row[1] for row in data if isinstance(row, list) and len(row) == 2
            and type(row[0]) is int and row[0] >= 0 and isinstance(row[1], str)}


class SceneRow(QStyledItemDelegate):
    """Keep timecodes aligned without allocating a widget for every chapter."""
    def sizeHint(self, option, index):
        return QSize(100, option.fontMetrics.height() + 20)

    def paint(self, painter, option, index):
        text = index.data()
        stamp, _, name = text.partition("     ")
        if not name:
            super().paint(painter, option, index)
            return
        painter.save()
        rect = option.rect.adjusted(0, 1, 0, -1)
        selected = option.state & QStyle.State_Selected
        if selected or option.state & QStyle.State_MouseOver:
            painter.setPen(Qt.NoPen)
            painter.setBrush(QColor("#354842" if selected else "#303037"))
            painter.drawRoundedRect(rect, 6, 6)
        painter.setFont(option.font)
        width = option.fontMetrics.horizontalAdvance("00:00:00") + 12
        painter.setPen(QColor("#ffca64" if name.startswith("★") else "#9ce8c3" if selected else "#b4b4c0"))
        painter.drawText(rect.adjusted(0, 0, width - rect.width(), 0), Qt.AlignRight | Qt.AlignVCenter, stamp)
        body = rect.adjusted(width + 16, 0, -10, 0)
        painter.setPen(QColor("#f5f5f7"))
        painter.drawText(body, Qt.AlignLeft | Qt.AlignVCenter, option.fontMetrics.elidedText(name, Qt.ElideRight, body.width()))
        painter.restore()


class Scenes(QDialog):
    def __init__(self, player):
        super().__init__(player)
        self.setWindowTitle("Scenes")
        self.resize(510, 470)
        self.setStyleSheet("""
            QDialog { background: #19191d; }
            QLabel, QListWidget, QLineEdit, QPushButton { color: #f5f5f7; font-size: 14px; }
            QLineEdit, QListWidget, QPushButton { background: #26262b; border: 1px solid #38383f; border-radius: 7px; padding: 8px; }
            QLabel#heading { font-size: 20px; font-weight: 600; }
            QLabel#position { color: #b4b4c0; }
            QScrollBar:vertical { background: transparent; width: 7px; }
            QScrollBar::handle:vertical { background: #585861; min-height: 22px; border-radius: 3px; }
            QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0; }
            QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical { background: transparent; }
            QPushButton#save { color: #a1e9c6; background: #273c34; border-color: #385747; }
            QPushButton#save:hover, QPushButton#save:focus { border-color: #80d8b0; }
            QListWidget::item:selected, QPushButton:hover { background: #41414c; }
            QLineEdit:focus, QPushButton:focus { border-color: #80d8b0; }
            QPushButton:disabled { color: #91919b; }
        """)
        self.player = player
        self.token = player.token
        self.length = player.engine.length()
        self.at = max(0, int(player.engine.time()))
        self.rows = []
        chapter = player.engine.chapter()
        for i, seconds in enumerate(player.engine.chapter_times()):
            title = player.engine.chapter_title(i)
            label = "Track" if player.engine.album else "Chapter"
            self.rows.append((round(seconds * 1000), f"{label} {i + 1}" + (f"   {title}" if title else ""), False, i == chapter))
        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 18, 18, 18)
        layout.setSpacing(10)
        heading = QHBoxLayout()
        heading.addWidget(QLabel("Scenes", objectName="heading"))
        heading.addStretch()
        heading.addWidget(QLabel(f"{fmt(self.at)}  /  {fmt(self.length)}", objectName="position"))
        layout.addLayout(heading)
        self.query = QLineEdit(placeholderText="Search scenes or jump to 1:23:45")
        self.query.setClearButtonEnabled(True)
        self.query.installEventFilter(self)
        self.query.setAccessibleName("Find a scene or jump to a time")
        layout.addWidget(self.query)
        self.listing = QListWidget(uniformItemSizes=True)
        self.listing.setItemDelegate(SceneRow(self.listing))
        self.listing.setMouseTracking(True)
        self.listing.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.listing.setAccessibleName("Chapters and saved scenes")
        self.matches = []
        layout.addWidget(self.listing)
        self.name = QLineEdit(placeholderText=f"Name this moment at {fmt(self.at)}")
        self.name.setMaxLength(100)
        self.name.setAccessibleName("Scene name")
        buttons = QHBoxLayout()
        layout.addLayout(buttons)
        buttons.addWidget(self.name)
        self.save = QPushButton("Save scene", objectName="save")
        self.remove = QPushButton("Remove")
        for button in (self.save, self.remove):
            button.setAutoDefault(False)
            buttons.addWidget(button)
        for widget in (self.name, self.save, self.remove):
            widget.setVisible(player.marks_key is not None)
        self.query.textChanged.connect(self.populate)
        self.query.returnPressed.connect(self.jump)
        self.listing.itemActivated.connect(self.jump)
        self.listing.currentItemChanged.connect(self.selection)
        self.save.clicked.connect(self.add)
        self.name.returnPressed.connect(self.add)
        self.remove.clicked.connect(self.delete)
        self.rebuild()

    def eventFilter(self, obj, event):
        if obj is self.query and event.type() == QEvent.KeyPress and event.key() in (Qt.Key_Up, Qt.Key_Down):
            step = 1 if event.key() == Qt.Key_Down else -1
            row = self.listing.currentRow() + step
            if 0 <= row < self.listing.count():
                self.listing.setCurrentRow(row)
            return True
        return super().eventFilter(obj, event)

    def rebuild(self):
        rows = self.rows + [(t, name, True, False) for t, name in self.player.marks.items()]
        self.index = [(t, mark, current, name.casefold(), f"{fmt(t)}     {'★  ' if mark else ''}{name}")
                      for t, name, mark, current in sorted(rows) if 0 <= t < self.length]
        self.populate()

    def populate(self):
        query = self.query.text().strip()
        target = timestamp(query)
        needle = query.casefold()
        if target is not None and target < self.length:
            matches = [(target, False, False, "", f"{fmt(target)}     Jump to {query}")]
        elif target is not None and ":" in query:
            matches = []
        else:
            matches = [row for row in self.index if needle in row[3]] if needle else self.index
        if matches == self.matches and self.listing.count():
            return
        self.listing.clear()
        self.matches = matches
        if matches:
            self.listing.addItems([row[4] for row in matches])
            self.listing.setCurrentRow(next((i for i, row in enumerate(matches) if row[2]), 0))
        else:
            hint = "No matches  ·  Try a name or time" if query else "No chapters  ·  Type a time to jump"
            self.listing.addItem(hint)
            self.listing.item(0).setFlags(Qt.NoItemFlags)
        self.selection()

    def selection(self):
        i = self.listing.currentRow()
        self.remove.setEnabled(0 <= i < len(self.matches) and self.matches[i][1])

    def jump(self):
        i = self.listing.currentRow()
        if 0 <= i < len(self.matches) and self.token == self.player.token:
            self.accept()
            self.player.jump_to(self.matches[i][0])

    def add(self):
        if self.token != self.player.token or self.player.marks_key is None or self.at >= self.length:
            return
        self.player.marks[self.at] = self.name.text().strip() or f"Scene at {fmt(self.at)}"
        self.player.store_marks()
        self.name.clear()
        self.query.clear()
        self.rebuild()
        for i, row in enumerate(self.matches):
            if row[:2] == (self.at, True):
                self.listing.setCurrentRow(i)
                break

    def delete(self):
        if self.token == self.player.token and self.remove.isEnabled():
            del self.player.marks[self.matches[self.listing.currentRow()][0]]
            self.player.store_marks()
            self.rebuild()
