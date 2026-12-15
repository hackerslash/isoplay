"""Chapter search, time jumps and personal scene marks."""
import hashlib
import json
import re

from PySide6.QtCore import QEvent, Qt
from PySide6.QtWidgets import QDialog, QHBoxLayout, QLabel, QLineEdit, QListWidget, QListWidgetItem, QPushButton, QVBoxLayout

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


class Scenes(QDialog):
    def __init__(self, player):
        super().__init__(player)
        self.setWindowTitle("Scenes")
        self.resize(470, 440)
        self.setStyleSheet("""
            QDialog { background: #19191d; }
            QLabel, QListWidget, QLineEdit, QPushButton { color: #f5f5f7; font-size: 14px; }
            QLineEdit, QListWidget, QPushButton { background: #26262b; border: 1px solid #38383f; border-radius: 7px; padding: 8px; }
            QListWidget::item { padding: 8px; border-radius: 4px; }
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
        layout.addWidget(QLabel(f"Scenes     ·     {fmt(self.at)} / {fmt(self.length)}"))
        self.query = QLineEdit(placeholderText="Search scenes or jump to 1:23:45")
        self.query.setClearButtonEnabled(True)
        self.query.installEventFilter(self)
        self.query.setAccessibleName("Find a scene or jump to a time")
        layout.addWidget(self.query)
        self.listing = QListWidget()
        layout.addWidget(self.listing)
        self.name = QLineEdit(placeholderText=f"Name this moment at {fmt(self.at)}")
        self.name.setMaxLength(100)
        self.name.setAccessibleName("Scene name")
        buttons = QHBoxLayout()
        layout.addLayout(buttons)
        buttons.addWidget(self.name)
        self.save = QPushButton("Save scene")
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
        self.populate()

    def eventFilter(self, obj, event):
        if obj is self.query and event.type() == QEvent.KeyPress and event.key() in (Qt.Key_Up, Qt.Key_Down):
            step = 1 if event.key() == Qt.Key_Down else -1
            row = self.listing.currentRow() + step
            if 0 <= row < self.listing.count():
                self.listing.setCurrentRow(row)
            return True
        return super().eventFilter(obj, event)

    def populate(self):
        self.listing.clear()
        query = self.query.text().strip()
        target = timestamp(query)
        rows = self.rows + [(t, name, True, False) for t, name in self.player.marks.items()]
        if target is not None and target < self.length:
            rows = [(target, "Jump to " + query, False, False)]
        elif target is not None and ":" in query:
            rows = []
        selected = None
        for t, name, mark, current in sorted(rows):
            if not 0 <= t < self.length or query.casefold() not in name.casefold():
                continue
            item = QListWidgetItem(f"{fmt(t)}     {'★  ' if mark else ''}{name}")
            item.setData(Qt.UserRole, (t, mark))
            self.listing.addItem(item)
            if current:
                selected = item
        if self.listing.count():
            self.listing.setCurrentItem(selected or self.listing.item(0))
        else:
            hint = "No matches  ·  Try a name or time" if query else "No chapters  ·  Type a time to jump"
            item = QListWidgetItem(hint)
            item.setFlags(Qt.NoItemFlags)
            self.listing.addItem(item)
        self.selection()

    def selection(self):
        item = self.listing.currentItem()
        data = item.data(Qt.UserRole) if item else None
        self.remove.setEnabled(bool(data and data[1]))

    def jump(self):
        item = self.listing.currentItem()
        data = item.data(Qt.UserRole) if item else None
        if data and self.token == self.player.token:
            self.accept()
            self.player.jump_to(data[0])

    def add(self):
        if self.token != self.player.token or self.player.marks_key is None or self.at >= self.length:
            return
        self.player.marks[self.at] = self.name.text().strip() or f"Scene at {fmt(self.at)}"
        self.player.store_marks()
        self.name.clear()
        self.query.clear()
        self.populate()
        for i in range(self.listing.count()):
            item = self.listing.item(i)
            if item.data(Qt.UserRole) == (self.at, True):
                self.listing.setCurrentItem(item)
                break

    def delete(self):
        if self.token == self.player.token and self.remove.isEnabled():
            del self.player.marks[self.listing.currentItem().data(Qt.UserRole)[0]]
            self.player.store_marks()
            self.populate()
