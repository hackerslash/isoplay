"""The player window."""
import ctypes
import html
import json
import os
import platform
import sys
import tempfile
import threading
import time
from pathlib import Path

from isoplay import runtime  # noqa: F401 - points libmpv, libbluray and Java at the bundle

import PySide6  # noqa: E402 - the diagnostics report names the Qt binding version

from PySide6.QtCore import (  # noqa: E402
    QEvent, QObject, QPoint, QSettings, QSize, QStandardPaths, Qt, QTimer, Signal, qVersion,
)
from PySide6.QtGui import QAction, QActionGroup, QCursor, QKeySequence, QSurfaceFormat  # noqa: E402
from PySide6.QtWidgets import (  # noqa: E402
    QApplication, QFileDialog, QFrame, QGridLayout, QHBoxLayout, QInputDialog, QLabel, QMainWindow,
    QMenu, QMessageBox, QPushButton, QScrollArea, QSizePolicy, QSlider, QStackedWidget, QToolButton, QVBoxLayout, QWidget,
)

from isoplay import hddvd, keydb, media, updates  # noqa: E402
from isoplay import __version__  # noqa: E402
from isoplay.bluray import DECRYPTION_LIBS, LOADER_SUFFIX  # noqa: E402
from isoplay.media import display_name, fmt, is_url, normalize, prepare  # noqa: E402
from isoplay.diskcache import GB, DiskCache  # noqa: E402
from isoplay.awake import Awake  # noqa: E402
from isoplay.mpv import LOG_FILE, USERINFO, MpvEngine  # noqa: E402
from isoplay.runtime import BASE, MPV_DIR  # noqa: E402
from isoplay.theme import CSS, ICON, INK, MAC, MENU_CSS, MOD, OPTIONS_CSS, svg_icon, tabular  # noqa: E402
from isoplay.update_ui import UpdateUI  # noqa: E402
from isoplay.widgets import (  # noqa: E402
    DiscChooser, Loader, OptionsMenu, Overlay, RecentRow, SeekBar, disc_label,
)

NAME = "isoplay" if getattr(sys, "frozen", False) else "isoplay (dev)"
KIND = {"bluray": "Blu-ray", "dvd": "DVD", "hddvd": "HD DVD"}
BADGE = 36  # shared height of the back control and the status bubble beside it
INSET = 18
TITLE_BAR = 28  # height macOS slides over a full-screen window, below the menu bar
STALL = 45  # seconds of a black screen before an open is called a failure
LONG_STALL = 3  # seconds of buffering that interrupt playback; seeks and menu hand-offs are shorter
SEEK_GRACE = 0.4  # seconds an instant seek gets before its frozen frame earns the spinner
SLOW_STALLS = 3  # long stalls within SLOW_WINDOW seconds that mean the link can't keep up
SLOW_WINDOW = 180
STUCK = 8  # seconds a feature-length title may sit frozen at its end, just opened, before menus are given up
IDLE_STUCK = 30  # seconds a BD-J title may sit with no playlist, no menu and no data before it is given up
APP_LOG = os.path.join(tempfile.gettempdir(), "isoplay.log")  # isoplay's own stderr, in ISOPLAY_DEBUG=verbose
FIT = {"fit": "Fit to Window", "fill": "Fill Window", "stretch": "Stretch to Window"}
SUB_EXT = {".srt", ".ass", ".ssa", ".sub", ".vtt", ".idx", ".smi", ".ttml"}
CACHE_GB = (0, 1, 2, 5, 10, 20, 50)  # disk cache sizes offered; 2 unless changed
LANG_CHOICES = (("Disc Default", ""), ("English", "en,eng"), ("Spanish", "es,spa"),
                ("French", "fr,fra,fre"), ("German", "de,deu,ger"), ("Italian", "it,ita"),
                ("Portuguese", "pt,por"), ("Japanese", "ja,jpn"), ("Korean", "ko,kor"),
                ("Chinese", "zh,zho,chi"), ("Hindi", "hi,hin"), ("Russian", "ru,rus"))


class Bridge(QObject):
    prepared = Signal(int, object)
    progress = Signal(int, str)
    event = Signal(str)


class Player(QMainWindow):
    NAV = {Qt.Key_Up: "up", Qt.Key_Down: "down", Qt.Key_Left: "left", Qt.Key_Right: "right",
           Qt.Key_Return: "select", Qt.Key_Enter: "select", Qt.Key_Backspace: "back"}
    TRICK = {Qt.Key_BracketRight: "ff", Qt.Key_BracketLeft: "sf", Qt.Key_Backslash: "normal",
             Qt.Key_Period: "step+", Qt.Key_Comma: "step-"}

    def __init__(self):
        super().__init__()
        self.setWindowTitle(NAME)
        self.resize(1120, 630)
        self.setMinimumSize(640, 400)
        self.setAcceptDrops(True)
        self.setStyleSheet(CSS + ("" if MAC else MENU_CSS))
        self.settings = QSettings("isoplay", "isoplay")
        cache_gb = self.settings.value("cache/gb", 2, type=int)
        media.DISK = DiskCache(Path(QStandardPaths.writableLocation(QStandardPaths.CacheLocation)) / "blocks",
                               cache_gb * GB)
        self.engine = MpvEngine()
        self.apply_languages()
        self.engine.set_passthrough(self.settings.value("audio/passthrough", False, type=bool))
        self.disc = self.proxy = self.current = None
        self.disc_root, self.discs = None, ()
        self.ask_disc = False
        self.pending_disc = None
        self.token = 0
        self.use_menus = self.remaining = True
        self.last_pos, self.last_move = QPoint(), 0.0
        self.cursor_hidden = False

        self.bridge = Bridge()
        self.bridge.prepared.connect(self.start)
        self.bridge.progress.connect(self.show_progress)
        self.bridge.event.connect(self.on_event)
        self.engine.set_bridge(self.bridge.event.emit)

        self.updater = UpdateUI(self, __version__, self.settings, lambda: [self.current] if self.current else [])
        self.build_actions()
        self.stack = QStackedWidget()
        self.welcome = self.build_welcome()
        self.stack.addWidget(self.welcome)
        self.video = self.engine.surface(self)
        self.click_timer = QTimer(self, singleShot=True, timeout=self.toggle_pause)
        self.video.wheeled.connect(lambda steps: self.nudge_volume(5 * steps))
        self.video.double_clicked.connect(self.on_video_double_clicked)
        self.video.clicked.connect(self.on_video_clicked)
        self.video.context_requested.connect(self.tracks_menu)
        self.stack.addWidget(self.video)
        self.chooser = DiscChooser()
        self.chooser.selected.connect(self.choose_disc)
        self.chooser.cancelled.connect(self.close_video)
        self.stack.addWidget(self.chooser)
        self.setCentralWidget(self.stack)

        self.controls = Overlay(self, clickable=True)
        self.build_controls()
        self.back = self.build_back()
        self.osd = Overlay(self, clickable=False)
        bubble = QFrame(self.osd, objectName="osd")
        bubble.setFixedHeight(BADGE)
        row = QHBoxLayout(bubble)
        row.setContentsMargins(12, 0, 14, 0)
        row.setSpacing(8)
        self.osd_label = QLabel(styleSheet="background: transparent; border: none;")
        row.addWidget(self.osd_label)
        QVBoxLayout(self.osd).setContentsMargins(0, 0, 0, 0)
        self.osd.layout().addWidget(bubble)
        self.waiting = Overlay(self, clickable=False)
        self.loader = Loader()
        QVBoxLayout(self.waiting).setContentsMargins(0, 0, 0, 0)
        self.waiting.layout().addWidget(self.loader)
        self.stats = QLabel(self, objectName="stats")
        self.stats.setTextFormat(Qt.RichText)
        self.stats.setAttribute(Qt.WA_TransparentForMouseEvents)
        self.stats.setStyleSheet(
            "QLabel#stats { font-family: 'DejaVu Sans Mono', 'Courier New', monospace; font-size: 12px;"
            " color: #e6edf3; background-color: rgba(8, 10, 14, 200); border-radius: 6px; padding: 8px 10px; }")
        self.stats.hide()
        self.stats_at = 0.0
        self.osd_until = self.busy_until = 0.0
        self.buffering = False
        self.deadline = 0.0
        self.opened_at, self.stuck_at, self.notice = 0.0, (-1, 0.0), None
        self.menu_seen = False  # disc-menu-active was ever true: the menu runs, however slowly
        self.stalls, self.stall_from = [], 0.0  # when long buffering ended, and when the current one began
        self.seek_from = 0.0  # when the current unreported seek started freezing the picture
        self.seek_hold = None  # (slider value, when): shown until playback catches up
        self.seekable = True  # False: server ignores Range, seeks stay inside mpv's cache
        self.saved, self.saved_at = [], 0.0  # disk-cached fractions of a lifted title

        self.awake = Awake()
        self.timer = QTimer(self, interval=100, timeout=self.tick)
        self.timer.start()
        QTimer.singleShot(3000, self.updater.automatic_check)

    # --- structure ---------------------------------------------------------------------------------

    def action(self, text, key, slot, checkable=False):
        a = QAction(text, self, checkable=checkable)
        if key:
            a.setShortcut(QKeySequence(key))
        a.triggered.connect(slot)
        self.addAction(a)
        return a

    def build_actions(self):
        self.act_open = self.action("Open File…", QKeySequence.Open, self.browse)
        self.act_folder = self.action("Open Disc Folder…", "Ctrl+Shift+O", self.browse_folder)
        self.act_url = self.action("Open Link…", "Ctrl+L", self.ask_url)
        self.act_paste = self.action("Play Copied Link", QKeySequence.Paste, self.paste)
        self.act_close = self.action("Close Video", QKeySequence.Close, self.close_video)
        self.act_subs = self.action("Add Subtitle File…", "Ctrl+Shift+S", self.add_subtitles)
        self.fit = self.settings.value("fit", "fit")
        if self.fit not in FIT:
            self.fit = "fit"
        self.fit_group = QActionGroup(self)
        for mode, label in FIT.items():
            item = self.action(label, None, lambda _=False, m=mode: self.set_fit(m), checkable=True)
            item.setChecked(mode == self.fit)
            self.fit_group.addAction(item)
        self.act_pause = self.action("Play/Pause", None, self.toggle_pause)
        self.act_discmenu = self.action("Disc Menu", None, lambda: self.engine.navigate("popup"))
        self.act_topmenu = self.action("Top Menu", None, lambda: self.engine.navigate("menu"))
        self.act_menus = self.action("Start Discs at Their Menu", None, self.menus_changed, checkable=True)
        self.act_menus.setChecked(self.settings.value("menus", True, type=bool))
        self.act_main = self.action("Play Main Title Without Menus", None, self.replay_main)
        self.act_prev = self.action("Previous Chapter", None, lambda: self.step(-1))
        self.act_next = self.action("Next Chapter", None, lambda: self.step(1))
        self.act_full = self.action("Enter Full Screen", "Ctrl+Meta+F" if MAC else "F11", self.toggle_full)
        self.act_stats = self.action("Statistics", "Shift+I", self.toggle_stats, checkable=True)
        self.act_stats.setChecked(self.settings.value("stats", False, type=bool))
        self.act_updates = self.action("Check for Updates…", None, lambda: self.updater.check(manual=True))
        self.act_auto_updates = self.action("Check for Updates Automatically", None,
                                           lambda: self.settings.setValue("updates/automatic", self.act_auto_updates.isChecked()),
                                           checkable=True)
        self.act_auto_updates.setChecked(self.settings.value("updates/automatic", True, type=bool))
        self.updater.busy_changed.connect(lambda busy: self.act_updates.setEnabled(not busy))
        self.cache_menu = self.build_cache_menu()
        self.audio_menu = self.build_language_menu("Audio Language", "lang/audio")
        self.sub_menu = self.build_language_menu("Subtitle Language", "lang/sub", off=True)
        self.act_passthrough = self.action("Pass Audio Through to Receiver", None, self.passthrough_changed,
                                           checkable=True)
        self.act_passthrough.setChecked(self.settings.value("audio/passthrough", False, type=bool))
        self.act_diagnostics = self.action("Copy Diagnostics", None, self.copy_diagnostics)
        self.act_verbose = self.action("Detailed Logging", None, self.verbose_changed, checkable=True)
        self.act_verbose.setChecked(self.settings.value("debug/verbose", False, type=bool))
        self.act_save_log = self.action("Save Log…", None, self.save_log)
        if MAC:
            bar = self.menuBar()
            for title, acts in (("File", (self.act_open, self.act_folder, self.act_url, self.act_paste,
                                          None, self.act_close)),
                                ("Playback", (self.act_pause, None, self.act_prev, self.act_next, None,
                                              self.act_discmenu, self.act_topmenu, self.act_main, None, self.act_menus,
                                              self.cache_menu, self.audio_menu, self.sub_menu,
                                              self.act_passthrough)),
                                ("Video", (self.act_full, None, *self.fit_group.actions(),
                                           None, self.act_stats, self.act_subs)),
                                ("Help", (self.act_updates, self.act_auto_updates, self.act_diagnostics,
                                          None, self.act_verbose, self.act_save_log))):
                m = bar.addMenu(title)
                for a in acts:
                    if isinstance(a, QMenu):
                        m.addMenu(a)
                    else:
                        m.addAction(a) if a else m.addSeparator()

    def build_cache_menu(self):
        """How much disk keeps what discs were opened with, so they reopen without the round trips."""
        menu = QMenu("Disk Cache", self, objectName="cacheMenu")
        menu.setStyleSheet(OPTIONS_CSS)  # opened from the Options menu, so dressed like it
        sizes = QActionGroup(menu)
        chosen = self.settings.value("cache/gb", 2, type=int)
        for gb in CACHE_GB:
            item = menu.addAction(f"{gb} GB" if gb else "Off")
            item.setCheckable(True)
            item.setChecked(gb == chosen)
            item.triggered.connect(lambda _=False, n=gb: self.set_cache(n))
            sizes.addAction(item)
        menu.addSeparator()
        clear = menu.addAction("Clear Disk Cache", self.clear_cache)
        # The running total, not a scan: a large cache is tens of thousands of files to stat.
        menu.aboutToShow.connect(lambda: clear.setText(
            "Clear Disk Cache" if media.DISK.size is None else f"Clear Disk Cache ({media.DISK.size / GB:.1f} GB)"))
        return menu

    def set_cache(self, gb):
        self.settings.setValue("cache/gb", gb)
        threading.Thread(target=media.DISK.set_limit, args=(gb * GB,), daemon=True).start()
        self.flash(f"Disk cache: {gb} GB" if gb else "Disk cache off", 1.5)

    def clear_cache(self):
        threading.Thread(target=media.DISK.clear, daemon=True).start()
        self.flash("Disk cache cleared", 1.5)

    def build_language_menu(self, title, key, off=False):
        menu = QMenu(title, self, objectName="cacheMenu")
        menu.setStyleSheet(OPTIONS_CSS)
        group = QActionGroup(menu)
        chosen = self.settings.value(key, "")
        choices = list(LANG_CHOICES)
        if off:
            choices.insert(1, ("Off", "no"))
        name = title.replace("Language", "language")
        for label, code in choices:
            item = menu.addAction(label)
            item.setCheckable(True)
            item.setChecked(code == chosen)
            item.triggered.connect(lambda _=False, k=key, n=name, c=code, lb=label:
                                   self.set_language(k, n, c, lb))
            group.addAction(item)
        return menu

    def set_language(self, key, name, code, label):
        self.settings.setValue(key, code)
        self.apply_languages()
        self.flash(f"{name}: {label}", 1.5)

    def apply_languages(self):
        self.engine.set_languages(self.settings.value("lang/audio", ""), self.settings.value("lang/sub", ""))

    def passthrough_changed(self):
        on = self.act_passthrough.isChecked()
        self.settings.setValue("audio/passthrough", on)
        self.engine.set_passthrough(on)
        self.flash("Audio passthrough on" if on else "Audio passthrough off", 1.5)

    def verbose_changed(self):
        on = self.act_verbose.isChecked()
        self.settings.setValue("debug/verbose", on)
        self.flash(f"Detailed logging {'starts' if on else 'stops'} when isoplay restarts", 2.5)

    def save_log(self):
        start = str(Path(QStandardPaths.writableLocation(QStandardPaths.DesktopLocation)) / "isoplay-log.txt")
        path, _ = QFileDialog.getSaveFileName(self, "Save Log", start, "Text (*.txt)")
        if not path:
            return
        parts = [self.diagnostics()]
        if os.environ.get("ISOPLAY_DEBUG") == "verbose":
            for name in (APP_LOG, LOG_FILE):
                if os.path.isfile(name):
                    parts += [f"--- {Path(name).name} ---", Path(name).read_text(encoding="utf-8", errors="replace")]
        else:
            parts += ["--- recent log (turn on Detailed Logging and restart isoplay for the full one) ---",
                      self.engine.log_tail()]
        Path(path).write_text(USERINFO.sub(r"\1***@", "\n".join(parts)), encoding="utf-8")  # links' passwords stay home
        self.flash("Log saved")

    def copy_diagnostics(self):
        QApplication.clipboard().setText(f"{self.diagnostics()}\n\n{self.engine.log_tail()}")
        self.flash("Diagnostics copied")

    def diagnostics(self):
        if media.DISK is not None:
            size = media.DISK.size
            cache = f"Disk cache: {size / GB:.1f} GB of {media.DISK.limit / GB:.1f} GB" if size is not None \
                else f"Disk cache: limit {media.DISK.limit / GB:.1f} GB"
        else:
            cache = "Disk cache: none"
        src = USERINFO.sub(r"\1***@", self.current or "")
        hd = "ready" if hddvd.library() else f"unusable: {hddvd.problem}" if hddvd.problem else "missing"
        return "\n".join((f"isoplay {__version__}",
                          platform.platform(),
                          f"Python {platform.python_version()} · PySide6 {PySide6.__version__} · Qt {qVersion()}",
                          f"mpv {self.engine.version()}",
                          f"HD DVD library: {hd}",
                          cache,
                          f"Source: {src}",
                          f"Disc: {KIND.get(self.disc) if self.disc else 'none'}"))

    def build_welcome(self):
        page = QWidget(objectName="welcome")
        outer = QHBoxLayout(page)
        outer.setContentsMargins(32, 28, 32, 24)
        col = QVBoxLayout()
        col.setSpacing(0)
        box = QWidget()
        box.setMaximumWidth(640)
        box.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        box.setLayout(col)
        outer.addStretch()
        outer.addWidget(box, 1)
        outer.addStretch()

        head = QHBoxLayout()
        head.setSpacing(14)
        logo = QLabel()
        logo.setPixmap(svg_icon((BASE / "assets/icon.svg").read_bytes(), 112).pixmap(56, 56))
        names = QVBoxLayout()
        names.setSpacing(2)
        names.addStretch()
        names.addWidget(QLabel(NAME, objectName="appname"))
        names.addWidget(QLabel(f"Version {__version__}", objectName="version"))
        names.addStretch()
        head.addWidget(logo)
        head.addLayout(names)
        head.addStretch()
        options = QToolButton(objectName="link", cursor=Qt.PointingHandCursor)
        options.setIcon(svg_icon("settings", 44, ICON))
        options.setIconSize(QSize(19, 19))
        options.setAccessibleName("Options")
        options.setToolTip("Playback and update preferences")
        options.setPopupMode(QToolButton.InstantPopup)
        preferences = OptionsMenu(options, self.act_menus, self.act_auto_updates, self.act_updates, self.cache_menu)
        if not MAC:
            preferences.insertMenu(self.act_updates, self.audio_menu)
            preferences.insertMenu(self.act_updates, self.sub_menu)
            preferences.add_toggle(self.act_passthrough, self.act_updates)
            preferences.addAction(self.act_diagnostics)
            preferences.add_toggle(self.act_verbose)
            preferences.addAction(self.act_save_log)
        options.setMenu(preferences)
        head.addWidget(options)
        col.addLayout(head)
        col.addSpacing(22)

        acts = QHBoxLayout()
        acts.setSpacing(10)
        for icon, text, key, slot in (("folder", "Open File…", f"{MOD}O", self.browse),
                                      ("link", "Open Link…", f"{MOD}L", self.ask_url)):
            b = QPushButton(objectName="action", cursor=Qt.PointingHandCursor, icon=svg_icon(icon, 36, ICON),
                            iconSize=QSize(16, 16), clicked=slot)
            row = QHBoxLayout(b)
            row.setContentsMargins(38, 0, 12, 0)
            row.addWidget(QLabel(text, styleSheet=f"color:{INK}; font-size:13px; background:transparent;"))
            row.addStretch()
            row.addWidget(QLabel(key, objectName="muted", styleSheet="background:transparent;"))
            acts.addWidget(b)
        col.addLayout(acts)
        self.problem = QLabel(objectName="problem", wordWrap=True, visible=False)
        col.addWidget(self.problem)
        col.addSpacing(24)

        top = QHBoxLayout()
        top.setContentsMargins(10, 0, 10, 0)  # line up with the row text, whose hover fill is inset
        top.addWidget(QLabel("Recent", objectName="section"))
        top.addStretch()
        self.clear_btn = QPushButton("Clear", objectName="link", cursor=Qt.PointingHandCursor,
                                     clicked=self.clear_recent)
        top.addWidget(self.clear_btn)
        col.addLayout(top)
        col.addSpacing(6)
        scroll = QScrollArea(objectName="recentScroll")
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        scroll.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        scroll.setMinimumHeight(80)
        scroll.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        content = QWidget(objectName="recentContent")
        self.recent_box = QVBoxLayout(content)
        self.recent_box.setContentsMargins(0, 0, 8, 0)
        self.recent_box.setSpacing(0)
        self.recent_box.setAlignment(Qt.AlignTop)
        scroll.setWidget(content)
        col.addWidget(scroll, 1)
        self.refresh_recent()
        return page

    def build_back(self):
        """Leave the video and return to the start screen, for people who never find Close Video."""
        overlay = Overlay(self, clickable=True)
        button = QPushButton(objectName="back", toolTip=f"Back to the start screen ({MOD}W)",
                             focusPolicy=Qt.NoFocus, cursor=Qt.PointingHandCursor,
                             icon=svg_icon("back", 40), iconSize=QSize(20, 20), clicked=self.close_video)
        button.setAccessibleName("Back to the start screen")
        button.setFixedSize(BADGE, BADGE)
        layout = QVBoxLayout(overlay)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(button)
        return overlay

    def build_controls(self):
        panel = QFrame(self.controls, objectName="panel")
        lay = QVBoxLayout(self.controls)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.addWidget(panel)
        v = QVBoxLayout(panel)
        v.setContentsMargins(12, 6, 12, 9)
        v.setSpacing(2)

        def btn(icon, tip, slot, size=18):
            b = QPushButton(toolTip=tip, focusPolicy=Qt.NoFocus, cursor=Qt.PointingHandCursor,
                            icon=svg_icon(icon), iconSize=QSize(size, size))
            if slot:
                b.clicked.connect(slot)
            return b

        top = QGridLayout()
        top.setContentsMargins(0, 0, 0, 0)
        left = QHBoxLayout()
        left.setSpacing(4)
        self.mute_btn = btn("volume", "Mute", self.toggle_mute, 17)
        self.vol = QSlider(Qt.Horizontal, maximum=150, value=100, focusPolicy=Qt.NoFocus, fixedWidth=72)
        self.vol.valueChanged.connect(self.engine.set_volume)
        left.addWidget(self.mute_btn)
        left.addWidget(self.vol)
        left.addStretch()
        mid = QHBoxLayout()
        mid.setSpacing(10)
        self.play_btn = btn("pause", "Play/Pause (Space)", self.toggle_pause, 26)
        self.play_icons = {True: svg_icon("pause"), False: svg_icon("play")}
        mid.addWidget(btn("prev", "Previous chapter", lambda: self.step(-1)))
        mid.addWidget(self.play_btn)
        mid.addWidget(btn("next", "Next chapter", lambda: self.step(1)))
        right = QHBoxLayout()
        right.setSpacing(2)
        right.addStretch()
        self.menu_btn = btn("disc", "Disc menu (M)", lambda: self.engine.navigate("popup"))
        self.tracks_btn = btn("tracks", "Audio, subtitles and disc options", lambda: self.tracks_menu())
        self.full_btn = btn("full", "Full screen (F)", self.toggle_full)
        for b in (self.menu_btn, self.tracks_btn, self.full_btn):
            right.addWidget(b)
        for i, part in enumerate((left, mid, right)):
            top.addLayout(part, 0, i, Qt.AlignVCenter | (Qt.AlignHCenter if i == 1 else Qt.AlignLeft))
            top.setColumnStretch(i, 1)
        v.addLayout(top)

        bottom = QHBoxLayout()
        bottom.setSpacing(10)
        self.pos_lbl = tabular(QLabel("0:00", objectName="time", minimumWidth=44,
                                      alignment=Qt.AlignRight | Qt.AlignVCenter))
        self.seek = SeekBar(Qt.Horizontal, maximum=10000, focusPolicy=Qt.NoFocus, objectName="seek")
        self.seek.sliderReleased.connect(self.seek_released)
        self.seek.sliderMoved.connect(lambda v: self.pos_lbl.setText(fmt(int(self.engine.length() * v / 10000))))
        self.len_btn = tabular(QPushButton("0:00", objectName="time", focusPolicy=Qt.NoFocus, minimumWidth=50,
                                           cursor=Qt.PointingHandCursor, toolTip="Show remaining or total time"))
        self.len_btn.clicked.connect(lambda: setattr(self, "remaining", not self.remaining))
        bottom.addWidget(self.pos_lbl)
        bottom.addWidget(self.seek, 1)
        bottom.addWidget(self.len_btn)
        v.addLayout(bottom)

    def seek_released(self):
        if self.seek_refused():
            return
        self.seek_hold = (self.seek.value(), time.monotonic())
        self.engine.set_position(self.seek.value() / 10000)

    # --- recent ------------------------------------------------------------------------------------

    def recent(self):
        try:
            items = json.loads(self.settings.value("recent", "[]"))
        except ValueError:
            return []
        return [i for i in items if isinstance(i, dict) and isinstance(i.get("src"), str)
                and isinstance(i.get("name"), str) and isinstance(i.get("ts"), (int, float))]

    def remember(self, src, kind):
        items = [i for i in self.recent() if i["src"] != src]
        items.insert(0, {"src": src, "name": display_name(src), "kind": kind, "ts": time.time()})
        self.settings.setValue("recent", json.dumps(items[:8]))

    def forget(self, src):
        self.settings.setValue("recent", json.dumps([i for i in self.recent() if i["src"] != src]))
        self.refresh_recent()

    def clear_recent(self):
        self.settings.setValue("recent", "[]")
        self.refresh_recent()

    def refresh_recent(self):
        while self.recent_box.count():
            w = self.recent_box.takeAt(0).widget()
            if w:
                w.deleteLater()
        items = self.recent()
        for item in items:
            self.recent_box.addWidget(RecentRow(item, self.play, self.forget))
        if not items:
            empty = QLabel(f"Nothing played yet. Drop a disc image or video anywhere in this window, "
                           f"or copy a link and press {MOD}V.", objectName="empty", wordWrap=True)
            empty.setContentsMargins(10, 6, 10, 6)
            self.recent_box.addWidget(empty)
        self.clear_btn.setVisible(bool(items))

    # --- resume -----------------------------------------------------------------------------------

    def resume(self):
        try:
            entries = json.loads(self.settings.value("resume", "{}"))
        except ValueError:
            return {}
        return entries if isinstance(entries, dict) else {}

    def save_position(self):
        src = self.current
        if not src:
            return
        entries = self.resume()
        length, position = self.engine.length() / 1000, self.engine.time() / 1000
        if (not (self.disc and self.use_menus) and length > 5 * 60 and 60 < position < length - 120):
            entries[src] = {"t": position, "at": time.time()}
        else:
            entries.pop(src, None)
        newest = sorted(entries.items(), key=lambda kv: kv[1].get("at", 0), reverse=True)[:50]
        self.settings.setValue("resume", json.dumps(dict(newest)))

    def forget_position(self):
        src = self.current
        if not src:
            return
        entries = self.resume()
        if src in entries:
            entries.pop(src)
            self.settings.setValue("resume", json.dumps(entries))

    # --- opening -----------------------------------------------------------------------------------

    def browse(self):
        f, _ = QFileDialog.getOpenFileName(
            self, "Open File", self.settings.value("dir", ""),
            "Disc images and video (*.iso *.img *.cue *.bin *.zip *.mkv *.mp4 *.m4v *.m2ts *.ts *.avi *.mov "
            "*.webm *.vob *.evo);;"
            "All files (*)")
        if f:
            self.settings.setValue("dir", str(Path(f).parent))
            self.play(f)

    def add_subtitles(self):
        if not self.engine.has_media():
            return
        start = str(Path(self.current).parent) if self.current and not is_url(self.current) else ""
        path, _ = QFileDialog.getOpenFileName(self, "Add Subtitle File", start,
                                              "Subtitles (" + " ".join("*" + e for e in sorted(SUB_EXT)) + ")")
        if path:
            self.load_subtitles(path)

    def load_subtitles(self, path):
        uri = path if is_url(path) else Path(path).as_uri()
        self.engine.subtitles(uri)
        self.flash(f"Subtitles: {display_name(path)}", 2.0)

    def set_fit(self, mode):
        self.fit = mode
        self.settings.setValue("fit", mode)
        self.apply_fit()
        self.flash(FIT[mode], 1.2)

    def apply_fit(self):
        """Fill crops the overflow, stretch distorts; both track the window's own shape."""
        self.engine.set_fit(self.fit, self.video.width(), self.video.height())

    def browse_folder(self):
        folder = QFileDialog.getExistingDirectory(self, "Open Disc Folder", self.settings.value("dir", ""))
        if folder:
            self.settings.setValue("dir", str(Path(folder).parent))
            self.play(folder)

    def ask_url(self):
        clip = QApplication.clipboard().text().strip()
        url, ok = QInputDialog.getText(self, "Open Location", "Link to a disc image or video file:",
                                       text=clip if is_url(clip) else "")
        if ok and url.strip():
            self.play(url.strip())

    def paste(self):
        text = QApplication.clipboard().text().strip()
        if is_url(text) or (text and Path(text).exists()):
            self.play(text)
        else:
            self.flash("The clipboard has no link or file path")

    def menus_changed(self):
        self.settings.setValue("menus", self.act_menus.isChecked())

    def toggle_stats(self):
        self.settings.setValue("stats", self.act_stats.isChecked())
        if self.act_stats.isChecked() and self.stack.currentWidget() is self.video:
            self.update_stats()
            self.stats.show()
            self.stats.raise_()
        else:
            self.stats.hide()

    def update_stats(self):
        self.stats_at = time.monotonic()
        self.stats.setText(self.stats_text())
        self.stats.adjustSize()

    def stats_text(self):
        """The nerd-stats overlay: colour-coded monospace lines from the engine's live state."""
        e = self.engine

        def row(label, value, color="#e6edf3", raw=False):
            pad = label.ljust(7).replace(" ", "&nbsp;")
            shown = value if raw else html.escape(value)
            return f'<span style="color:#7d8590">{pad}</span><span style="color:{color}">{shown}</span>'

        all_tracks = e.tracks()

        def label_of(kind):
            tracks, current = all_tracks.get(kind) or ([], -1)
            return next((lb for tid, lb in tracks if tid == current), "")

        lines = []
        name = display_name(self.current) if self.current else ""
        stem = name.rsplit(".", 1)[0] if "." in name else name
        head = KIND.get(self.disc, "")
        if head or stem:
            lines.append(f'<span style="color:#79c0ff"><b>{html.escape(head or "MEDIA")}</b></span> '
                         f'<span style="color:#e6edf3"><b>{html.escape(stem)}</b></span>')
        pos, length = e.time(), e.length()
        pct = min(1.0, max(0.0, e.position())) if length else 0.0
        lines.append(row("POS", f"{fmt(pos)} / {fmt(length)} · -{fmt(max(0, length - pos))} ({pct * 100:.1f}%)"
                         if length else fmt(pos)))
        ranges = e.cached_ranges()
        lines.append(None)  # the timeline graph below, sized to the widest line once all lines exist
        if e.paused():
            state, color = "Paused", "#e3b341"
        elif self.buffering:
            state, color = "Buffering", "#e3b341"
        elif e.seeking():
            state, color = "Seeking", "#79c0ff"
        elif self.menu_active():
            state, color = "Disc menu", "#d2a8ff"
        elif e.playing():
            state, color = "Playing", "#7ee787"
        else:
            state, color = "Stopped", "#7d8590"
        volume = getattr(e, "_volume", 100)
        if not isinstance(volume, (int, float)):
            volume = 100
        speed = e.state.get("speed") or 1.0
        value = f"{state} · speed {speed:g}x · vol {int(volume)}%"
        if e.state.get("mute"):
            value += " · muted"
        lines.append(row("STATE", value, color))

        def bitrate(b):
            if isinstance(b, (int, float)) and b > 0:
                return f"{b / 1e6:.1f} Mb/s" if b >= 1e6 else f"{b / 1e3:.0f} kb/s"
            return ""

        sync = e.state.get("avsync")
        dropped = e.state.get("frame_drop_count")
        sync_bits = []
        if isinstance(sync, (int, float)):
            sync_bits.append(f"{sync * 1000:+.0f} ms")
        if isinstance(dropped, (int, float)):
            dec = e.state.get("decoder_frame_drop_count")
            sync_bits.append(f"dropped {int(dropped)}" + (f" (dec {int(dec)})" if dec else ""))
        frame_no = e.state.get("estimated_frame_number")
        if isinstance(frame_no, (int, float)):
            total = e.state.get("estimated_frame_count")
            sync_bits.append(f"frame {int(frame_no)}" + (f"/{int(total)}" if total else ""))
        if sync_bits:
            bad = (isinstance(dropped, (int, float)) and dropped >= 10) or \
                (isinstance(sync, (int, float)) and abs(sync) > 0.1)
            warn = (isinstance(dropped, (int, float)) and dropped > 0) or \
                (isinstance(sync, (int, float)) and abs(sync) > 0.04)
            lines.append(row("SYNC", " · ".join(sync_bits), "#ff7b72" if bad else "#e3b341" if warn else "#7ee787"))
        vp = e.state.get("video_params") or {}
        vo = e.state.get("video_out_params") or {}
        if vp:
            bits = []
            if vp.get("w") and vp.get("h"):
                coded = f"{vp['w']}x{vp['h']}"
                shown_w, shown_h = vo.get("dw") or vp.get("dw"), vo.get("dh") or vp.get("dh")
                shown = f"{shown_w}x{shown_h}" if shown_w and shown_h else ""
                bits.append(f"{coded} -> {shown}" if shown and shown != coded else coded)
            fps = vp.get("fps") or e.state.get("container_fps")
            if isinstance(fps, (int, float)) and fps:
                bits.append(f"@{fps:g} fps")
            if e.state.get("display_fps"):
                bits.append(f"{e.state['display_fps']:g} Hz")
            if bitrate(e.state.get("video_bitrate")):
                bits.append(bitrate(e.state.get("video_bitrate")))
            if vo.get("pixelformat") or vp.get("pixelformat"):
                bits.append(vo.get("pixelformat") or vp["pixelformat"])
            hwdec = vp.get("hwdec-current") or e.state.get("hwdec_current")
            bits.append(f"HW {hwdec}" if hwdec not in (None, "no") else "SW")
            if vp.get("codec-profile"):
                bits.insert(0, vp["codec-profile"])
            for key in ("primaries", "trc", "colorspace"):
                if vp.get(key):
                    bits.append(vp[key])
            lines.append(row("VIDEO", " · ".join(x for x in [vp.get("codec") or "", *bits] if x)))
        ap = e.state.get("audio_params") or {}
        audio = label_of("audio")
        raw_audio = next((t for t in e.state.get("track_list") or ()
                          if t.get("type") == "audio" and t.get("selected")), {})
        aformat = raw_audio.get("codec") or ap.get("format") or ""
        if audio or ap:
            spec = " · ".join(b for b in (
                aformat if aformat and (not audio or aformat.lower() not in audio.lower()) else "",
                bitrate(e.state.get("audio_bitrate")),
                f"{ap['samplerate'] // 1000} kHz" if ap.get("samplerate") else "",
                f"{ap['channel-count']} ch" if ap.get("channel-count") else "") if b)
            lines.append(row("AUDIO", " · ".join(x for x in (audio, spec) if x)))
        subs, _current = all_tracks.get("sub") or ([], -1)
        if len(subs) > 1:
            lines.append(row("SUBS", label_of("sub") or "Off"))
        cache = getattr(e, "_cache_state", None)
        if cache is None:
            ranges = []
        if cache is not None or ranges:
            bits = []
            if cache is not None:
                bits.append(f"{int(cache)}% buffered")
            cached = (e.state.get("demuxer_cache_state") or {}).get("file-cache-bytes")
            if isinstance(cached, (int, float)) and cached:
                bits.append(f"{cached / 1e6:.0f} MB cached")
            if ranges:
                bits.append(f"{max(end for _start, end in ranges) - e._seconds('time_pos'):.0f}s ahead")
            if self.arriving():
                bits.append(f"{self.proxy.rate() / 1e6:.1f} MB/s")
            conn = getattr(self.proxy, "limit", None)
            if not isinstance(conn, (int, float)):
                conn = sum(int(getattr(getattr(f, "cache", None), "limit", 0) or 0)
                           for f in (getattr(self.proxy, "streams", None) or {}).values()) or None
            if conn:
                bits.append(f"conn {int(conn)}")
            lines.append(row("CACHE", " · ".join(bits), "#e3b341" if self.buffering else "#e6edf3"))
        if (e.state.get("playlist_count") or 0) > 1:
            lines.append(row("LIST", f"File {(e.state.get('playlist_pos') or 0) + 1}/{e.state['playlist_count']}"))
        if self.disc:
            parts = [KIND.get(self.disc, self.disc)]
            info = getattr(getattr(e, "hd", None), "_info", None)
            tidx = getattr(info, "title", -1)
            if isinstance(tidx, int) and tidx >= 0:
                parts.append(f"Title {tidx + 1}/{getattr(info, 'titles', '?')}")
            if e.chapter_count():
                chapters = e.state.get("chapter-list") or []
                cur = e.chapter()
                cname = chapters[cur].get("title") if 0 <= cur < len(chapters) else ""
                parts.append(f"Chapter {cur + 1}/{e.chapter_count()}" + (f" · {cname}" if cname else ""))
            if e.menu_active():
                parts.append("Menu")
            if e.mouse_on_buttons():
                parts.append("Mouse")
            value = html.escape(" · ".join(parts))
            if e.seek_prohibited():
                value += ' <span style="color:#ff7b72">Seek locked</span>'
            lines.append(row("DISC", value, raw=True))
        sys_bits = []
        now = time.monotonic()
        cpu_t = time.process_time()
        prev = getattr(self, "_stats_cpu", None)
        if isinstance(prev, tuple) and len(prev) == 2 and now > prev[0]:
            sys_bits.append(f"{(cpu_t - prev[1]) / (now - prev[0]) * 100:.0f}% CPU")
        self._stats_cpu = (now, cpu_t)
        try:
            import resource  # unix only; ru_maxrss is bytes on macOS, KiB on Linux

            rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
            mb = rss / (1024 * 1024) if sys.platform == "darwin" else rss / 1024
            if mb > 0:
                sys_bits.append(f"RAM {mb:.0f} MB")
        except Exception:  # noqa: BLE001 - no resource module (Windows): the row omits it
            pass
        if threading.active_count() > 1:
            sys_bits.append(f"{threading.active_count()} threads")
        if sys_bits:
            lines.append(row("SYS", " · ".join(sys_bits)))

        def plain_len(s):
            out, in_tag = [], False
            for ch in s:
                if ch == "<":
                    in_tag = True
                elif ch == ">":
                    in_tag = False
                elif not in_tag:
                    out.append(ch)
            return len(html.unescape("".join(out)))

        legend = ('<span style="color:#3fb950">█</span><span style="color:#7d8590"> watched </span>'
                  '<span style="color:#58a6ff">█</span><span style="color:#7d8590"> buffered </span>'
                  '<span style="color:#e3b341">│</span><span style="color:#7d8590"> chapter</span>')
        width = max([plain_len(line) for line in lines if line] + [plain_len(legend), 40])
        filled = round(pct * width)
        ahead_end = max((end for _start, end in ranges), default=0.0)
        ahead = min(width, max(filled, round(width * ahead_end / (length / 1000)))) if length else filled
        markers = {round(width * t / (length / 1000)) for t in e.chapter_times() or []} if length else set()
        markers.discard(0)
        bar, run_color, run_chars = [], None, []

        def flush():
            if run_chars:
                bar.append(f'<span style="color:{run_color}">{"".join(run_chars)}</span>')
                run_chars.clear()

        for i in range(width):
            color, ch = ("#3fb950", "█") if i < filled else ("#58a6ff", "█") if i < ahead else ("#484f58", "░")
            if i in markers:
                color, ch = "#e3b341", "│"
            if color != run_color:
                flush()
                run_color = color
            run_chars.append(ch)
        flush()
        lines = [x for line in lines for x in (("".join(bar), legend) if line is None else (line,))]
        return "<br>".join(lines)

    def replay_main(self):
        if self.current:
            self.play(self.current, menus=False, disc_root=self.disc_root)

    def switch_disc(self, root):
        if self.current and root != self.disc_root:
            self.play(self.current, menus=self.use_menus, disc_root=root)

    def close_video(self):
        self.save_position()
        self.token += 1
        self.engine.close()
        if self.proxy:
            self.proxy.close()
            self.proxy = None
        self.current = self.disc = None
        self.disc_root, self.discs = None, ()
        self.ask_disc = False
        self.pending_disc = None
        self.setWindowTitle(NAME)
        self.refresh_recent()
        self.stack.setCurrentWidget(self.welcome)
        self.osd_until = self.busy_until = self.deadline = 0
        self.saved, self.saved_at = [], 0.0

    def play(self, src, menus=None, disc_root=None, key_retry=False):
        if not src:
            return
        self.close_video()
        self.key_retry = key_retry
        self.problem.setVisible(False)
        self.current = src = normalize(src)
        self.ask_disc = disc_root is None
        self.use_menus = self.act_menus.isChecked() if menus is None else menus
        self.setWindowTitle(display_name(src))
        self.stack.setCurrentWidget(self.video)
        self.flash("Opening", sticky=True, busy=True)
        token = self.token

        def work():
            try:
                result = prepare(src, disc_root=disc_root,
                                 progress=lambda stage: self.bridge.progress.emit(token, stage))
            except Exception as e:  # noqa: BLE001 - shown to the user
                result = e
            self.bridge.prepared.emit(token, result)

        threading.Thread(target=work, daemon=True).start()

    def show_progress(self, token, stage):
        if token == self.token:  # a newer play() owns the screen now
            self.flash(stage, sticky=True, busy=True)

    def start(self, token, result):
        if token != self.token:  # a newer play() superseded this one
            if isinstance(result, tuple) and result[2]:
                result[2].close()
            return
        if isinstance(result, Exception):
            media.trace(f"open failed: {result!r}")
            self.fail(str(result) if isinstance(result, OSError) else "Couldn't open this")
            return
        mrl, self.disc, self.proxy, self.discs, self.disc_root = result
        if self.ask_disc and len(self.discs) > 1:
            self.ask_disc = False
            self.pending_disc = (token, result)
            self.chooser.set_discs(self.discs)
            self.stack.setCurrentWidget(self.chooser)
            self.osd_until = self.busy_until = 0
            return
        resume = 0
        self.seekable = seekable = mrl not in media.UNSEEKABLE
        self.seek.setEnabled(seekable)
        self.seek_hold = None
        if seekable and not (self.disc and self.use_menus):
            entry = self.resume().get(self.current)
            if isinstance(entry, dict) and entry.get("t"):
                resume = entry["t"]
        try:
            self.engine.open(mrl, kind=self.disc, menus=self.use_menus, start=resume, seekable=seekable,
                             source=self.proxy)
        except OSError as e:
            if self.disc == "hddvd" and "encrypted (AACS)" in str(e):
                found = keydb.DISC_ID.search(str(e))
                self.need_key(str(e), found.group(1) if found else "")
            else:
                self.fail(str(e))
            return
        self.apply_fit()
        self.deadline = time.monotonic() + STALL
        self.opened_at, self.stuck_at, self.stalls = time.monotonic(), (-1, 0.0), []
        self.seek_from = 0.0
        self.menu_seen = False
        kind = KIND.get(self.disc)
        self.flash(f"{kind}: loading {'disc menu' if self.use_menus else 'main title'}" if kind else "Loading",
                   sticky=True, busy=True)
        if resume:
            self.flash(f"Resumed at {fmt(int(resume * 1000))} — press Home to start over")
        self.menu_btn.setVisible(bool(self.disc) and self.use_menus)
        self.act_discmenu.setEnabled(bool(self.disc) and self.use_menus)
        self.act_topmenu.setEnabled(bool(self.disc) and self.use_menus)

    def choose_disc(self, root):
        if not self.pending_disc:
            return
        token, result = self.pending_disc
        self.pending_disc = None
        if root == self.disc_root:
            self.stack.setCurrentWidget(self.video)
            self.start(token, result)
        else:
            self.play(self.current, menus=self.use_menus, disc_root=root)

    def on_event(self, name):
        if name.startswith("buffer:"):
            pct = int(name[7:])
            if self.deadline:
                self.deadline = time.monotonic() + STALL
            # A seek back to the start reads time 0 while the picture is frozen: length known
            # means the stream is open, which is what "started" is really asking.
            started = self.engine.time() > 0 or self.engine.length() > 0
            # The Loader ring means an open is already explaining the black screen; a position
            # toast ("0:05 / 1:30", flashed by the seek itself) must not hold the spinner off.
            loading = self.busy_until > time.monotonic()
            if pct < 100 and started and (self.buffering or not loading):
                if self.menu_active():  # waiting for a choice, not for data
                    if self.buffering:
                        self.flash("")
                    return
                if not self.buffering:
                    self.stall_from = time.monotonic()
                # 0 means stalled with nothing to count yet: spin without a number until the
                # engine reports real fill in between, instead of freezing on "0%".
                self.flash(self.buffering_text(), sticky=True, busy=True,
                           percent=pct if pct > 0 else None)
                self.buffering = True
            elif pct >= 100 and self.buffering:
                now = time.monotonic()
                if now - self.stall_from >= LONG_STALL:
                    self.stalls = [t for t in self.stalls if now - t < SLOW_WINDOW] + [now]
                self.flash("")
        elif name.startswith("speed:"):
            x = float(name[6:])
            self.flash("Normal speed" if x == 1 else f"Rewind {-x:g}×" if x < 0 else f"{x:g}×", 1.5)
        elif name == "vout":
            self.flash(self.notice, seconds=8) if self.notice else self.flash("")
            self.notice = None
        elif name == "end":
            if self.deadline:  # reached the end without ever showing a frame
                self.fail("This wouldn't play")
            else:
                self.forget_position()
                if not self.disc:
                    self.flash("Finished", seconds=3)
        elif name == "dvd-css-error" and self.disc == "dvd":
            self.fail("This DVD is CSS-protected and could not be decrypted")
        elif name.startswith("bluray-encryption-error:") and self.disc == "bluray":
            _, protection, disc_id, detail = name.split(":", 3)
            reason = f"Blu-ray decryption failed ({protection}:{detail})"
            if protection == "AACS" and detail != " libaacs is unavailable":
                self.need_key(reason, disc_id if disc_id.strip("0") else "")
            else:
                self.fail(reason)
        elif name == "bluray-pip-unsupported":
            self.flash("This disc's picture-in-picture is stored apart from the film and can't be shown here", seconds=8)
        elif name.startswith("hddvd-error:"):
            msg = name[len("hddvd-error:"):]
            if "encrypted (AACS)" in msg:
                found = keydb.DISC_ID.search(msg)
                self.need_key(msg, found.group(1) if found else "")
            else:
                self.fail(msg)
        elif name == "error":
            if self.disc and self.use_menus:
                self.flash("The disc menu didn't load. Try Play Main Title Without Menus", seconds=10)
            else:
                self.fail("This wouldn't play")

    def menu_active(self):
        return bool(self.disc) and self.engine.menu_active()

    def buttons_active(self):
        return bool(self.disc) and self.engine.buttons_active()

    def mouse_on_buttons(self):
        return bool(self.disc) and self.engine.mouse_on_buttons()

    def at_bottom_edge(self, pos):
        """The global point is over the strip the control bar occupies."""
        return self.mapFromGlobal(pos).y() >= self.height() - self.controls.height()

    def seek_refused(self):
        """The disc forbids seeking here (a warning, a game): say so rather than jump the bar."""
        if self.disc and self.engine.seek_prohibited():
            self.flash("The disc doesn't allow skipping here", 1.5)
            return True
        return False

    def arriving(self):
        return self.proxy is not None and hasattr(self.proxy, "rate") and self.proxy.rate() > 0

    def buffering_text(self):
        """Repeated stalls mean the link can't keep up; say so, with what is actually arriving."""
        now = time.monotonic()
        ongoing = self.buffering and now - self.stall_from >= LONG_STALL
        if sum(now - t < SLOW_WINDOW for t in self.stalls) + ongoing < SLOW_STALLS:
            return "Buffering"
        rate = self.proxy.rate() if self.arriving() else 0
        return f"Buffering\nSlow connection ({rate / 1e6:.1f} MB/s)" if rate else "Buffering\nSlow connection"

    # --- transport ---------------------------------------------------------------------------------

    def toggle_pause(self):
        if self.engine.has_media():
            self.engine.pause()
            QTimer.singleShot(120, lambda: self.flash("Paused" if self.engine.paused() else "Playing", 1.2))

    def toggle_mute(self):
        muted = self.engine.toggle_mute()
        self.mute_btn.setIcon(svg_icon("muted" if muted else "volume"))
        self.flash("Muted" if muted else f"Volume {self.vol.value()}%", 1.2)

    def nudge_volume(self, d):
        self.vol.setValue(self.vol.value() + d)
        self.flash(f"Volume {self.vol.value()}%", 1.2)

    def on_video_clicked(self):
        if self.mouse_on_buttons() or not self.engine.has_media():
            return
        self.click_timer.start(QApplication.doubleClickInterval())

    def on_video_double_clicked(self):
        self.click_timer.stop()
        self.toggle_full()

    def seek_by(self, ms):
        if self.seek_refused():
            return
        target = max(0, self.engine.time() + ms)
        if not self.seekable and not self.engine.cached(target):
            self.flash("Not loaded yet: this link can't skip ahead", 1.5)
            return
        self.engine.seek(target)
        self.flash(f"{fmt(target)} / {fmt(self.engine.length())}", 1.2)

    def step(self, d):
        if self.seek_refused():
            return
        count = self.engine.chapter_count()
        if count > 1:
            word = "Track" if self.engine.album else "Chapter"
            if self.engine.chapter() + d >= count:  # mpv would seek past the end and finish the file
                self.flash(f"{word} {count} of {count}", 1.2)
                return
            self.engine.step_chapter(d)
            QTimer.singleShot(150, lambda: self.flash(f"{word} {self.engine.chapter() + 1} of {count}", 1.2))
        else:
            self.seek_by(d * 10000)

    def tracks_menu(self, pos=None):
        menu = QMenu(self)
        listed = self.engine.tracks()
        for title, kind in (("Audio", "audio"), ("Subtitles", "sub"), ("Angle", "angle")):
            if kind not in listed:
                continue
            tracks, current = listed[kind]
            if not menu.isEmpty():
                menu.addSeparator()
            menu.addAction(title).setEnabled(False)
            for tid, label in tracks:
                a = menu.addAction(label)
                a.setCheckable(True)
                a.setChecked(tid == current)
                a.triggered.connect(lambda _=False, t=tid, k=kind, n=title, lb=label: (
                    self.engine.select_track(k, t), self.flash(f"{n}: {lb}", 1.5)))
            if not tracks:
                menu.addAction("None").setEnabled(False)
            if kind == "sub":
                menu.addAction(self.act_subs)
        menu.addSeparator()
        menu.addAction("Video").setEnabled(False)
        for item in self.fit_group.actions():
            menu.addAction(item)
        menu.addAction(self.act_stats)
        if self.disc:
            menu.addSeparator()
            menu.addAction("Disc").setEnabled(False)
            self.add_disc_choices(menu)
            menu.addAction(self.act_discmenu)
            menu.addAction(self.act_topmenu)
            menu.addAction(self.act_main)
            menu.addAction(self.act_menus)
        menu.addSeparator()
        menu.addAction(self.act_updates)
        if pos is None:
            pos = self.tracks_btn.mapToGlobal(QPoint(0, -menu.sizeHint().height() - 6))
        menu.exec(pos)
        menu.deleteLater()  # parented to the window, so it would otherwise live until the app quits

    def add_disc_choices(self, menu):
        if len(self.discs) < 2:
            return
        choices = menu.addMenu("Discs in This Image")
        for root in self.discs:
            label = disc_label(root)
            action = choices.addAction(label)
            action.setCheckable(True)
            action.setChecked(root == self.disc_root)
            action.triggered.connect(lambda _=False, selected=root: self.switch_disc(selected))

    # --- overlay -----------------------------------------------------------------------------------

    def need_key(self, reason, disc_id):
        """An AACS disc with no key: offer a KEYDB.cfg to install and retry once, else stop with the reason."""
        src, menus, root, retried = self.current, self.use_menus, self.disc_root, self.key_retry
        if retried:
            self.fail(f"{reason}\nDisc ID: {disc_id}" if disc_id and disc_id not in reason else reason)
            return
        self.close_video()
        box = QMessageBox(QMessageBox.Warning, NAME, "This disc is encrypted and needs its key from a KEYDB.cfg.",
                          parent=self)
        if disc_id:
            box.setInformativeText(f"Disc ID: {disc_id}")
        box.setTextInteractionFlags(Qt.TextSelectableByMouse)
        choose = box.addButton("Choose KEYDB.cfg…", QMessageBox.AcceptRole)
        box.addButton("Stop Playback", QMessageBox.RejectRole)
        box.exec()
        if box.clickedButton() is not choose:
            return
        path, _ = QFileDialog.getOpenFileName(self, "Choose KEYDB.cfg", "", "KEYDB (*.cfg);;All files (*)")
        if not path:
            return
        try:
            if disc_id and not keydb.has_entry(path, disc_id):
                self.fail(f"{Path(path).name} has no key for this disc\nDisc ID: {disc_id}")
                return
            keydb.install(path)
        except OSError as e:
            self.fail(f"Couldn't use {Path(path).name}: {e.strerror or e}")
            return
        self.play(src, menus=menus, disc_root=root, key_retry=True)

    def fail(self, message):
        """Give up on this source: back to the start screen, with the reason on it."""
        self.close_video()
        self.problem.setText(message)
        self.problem.setVisible(True)

    def flash(self, text, seconds=3.0, sticky=False, busy=False, percent=None):
        """Busy states take the centre ring; everything else is a corner toast."""
        self.buffering = False
        if not text:
            self.osd_until = self.busy_until = 0
            return
        if busy:
            self.loader.show_wait(text, percent)
            self.waiting.adjustSize()
            self.osd_until, self.busy_until = 0, float("inf") if sticky else time.monotonic() + seconds
        else:
            self.osd_label.setText(text)
            self.osd_label.parentWidget().layout().activate()  # else adjustSize() sizes for the previous text
            self.osd.adjustSize()
            self.busy_until, self.osd_until = 0, float("inf") if sticky else time.monotonic() + seconds
        self.place()

    def place(self):
        area = self.stack.geometry()
        w = min(520, area.width() - 40)
        self.controls.setGeometry(area.center().x() - w // 2, area.bottom() - 22 - 84, w, 84)
        top = area.top() + INSET
        if MAC and self.isFullScreen():  # the menu bar and title bar slide over this corner
            screen = self.screen()
            top += screen.availableGeometry().top() - screen.geometry().top() + TITLE_BAR
        self.back.setGeometry(area.left() + INSET, top, BADGE, BADGE)
        self.osd.move(area.left() + INSET + BADGE + 10, top)
        self.stats.move(area.left() + INSET, top + BADGE + 10)
        self.waiting.move(area.center().x() - self.waiting.width() // 2,
                          area.center().y() - self.waiting.height() // 2)

    def tick(self):
        self.awake.hold(self.engine.keeps_awake())
        if self.stack.currentWidget() is not self.video and not any(
                overlay.shown for overlay in (self.controls, self.back, self.osd, self.waiting)) \
                and not self.stats.isVisible():
            return
        now = time.monotonic()
        if self.deadline:
            if self.engine.time() > 0:  # the first frame is what makes this worth remembering
                self.deadline = 0
                self.remember(self.current, self.disc or getattr(getattr(self.proxy, "view", None), "badge", None))
            elif now > self.deadline:
                if self.arriving() or (self.engine.hd and not self.engine.hd.h):
                    # a slow host is not a dead one: keep waiting while data comes in, or while the
                    # HD DVD session is still opening the disc on its own thread
                    self.deadline = now + STALL
                else:
                    self.fail("Nothing played from this")
                    return
        if self.buffering and self.engine.playing():
            self.flash("")  # moving again, whether or not a buffer event said so
        elif not self.buffering and (self.engine.seeking() or (self.engine.waiting() and not self.menu_active())):
            # A wait the engine never reported as buffering (a small file has no cache events, and
            # mpv opening a disc's next title or clip says nothing): show the spinner instead of a
            # frozen frame, but give instant seeks and hand-offs a grace period so they never flicker.
            if not self.seek_from:
                self.seek_from = now
            elif now - self.seek_from >= SEEK_GRACE and self.busy_until <= now:
                self.stall_from = now
                self.flash(self.buffering_text(), sticky=True, busy=True, percent=None)
                self.buffering = True
        else:
            self.seek_from = 0.0
        if self.disc == "bluray" and self.use_menus:
            if self.menu_active():
                self.menu_seen = True
            self.watch_menu(now)
        pos = QCursor.pos()
        if pos != self.last_pos:
            self.last_pos = pos
            if self.frameGeometry().contains(pos):
                self.last_move = now
        active = QApplication.applicationState() == Qt.ApplicationActive and not self.isMinimized()
        on_video = self.stack.currentWidget() is self.video
        playing = self.engine.playing()
        hovering = self.controls.isVisible() and self.controls.geometry().contains(self.mapFromGlobal(pos))
        busy = playing or (bool(self.disc) and self.use_menus)  # a still menu reports "not playing"
        # over a disc's buttons the mouse is aiming at them: the bar comes up only at the bottom edge
        recent = now - self.last_move < 2.2
        moved = recent and (not self.mouse_on_buttons() or self.at_bottom_edge(pos))
        show = active and on_video and (not busy or moved or hovering)
        self.controls.fade(show)
        self.back.fade(show or (active and on_video and recent))  # the way out stays reachable over disc buttons
        self.osd.fade(active and on_video and now < self.osd_until)
        self.waiting.fade(active and on_video and now < self.busy_until)
        if self.act_stats.isChecked() and on_video:
            if not self.stats.isVisible():
                self.stats.show()
                self.stats.raise_()
            if now - self.stats_at >= 0.5:
                self.update_stats()
        elif self.stats.isVisible():
            self.stats.hide()
        hide_cursor = on_video and active and playing and not show and not recent and self.frameGeometry().contains(pos)
        if hide_cursor != self.cursor_hidden:
            self.cursor_hidden = hide_cursor
            QApplication.setOverrideCursor(Qt.BlankCursor) if hide_cursor else QApplication.restoreOverrideCursor()
        elif hide_cursor:  # macOS puts the arrow back on window changes (full screen) behind Qt's back
            QApplication.changeOverrideCursor(Qt.BlankCursor)
        if self.controls.isVisible():
            icon = self.play_icons[not self.engine.paused()]  # what was asked for: a wait is not a pause
            if self.play_btn.icon().cacheKey() != icon.cacheKey():
                self.play_btn.setIcon(icon)
            length, t = self.engine.length(), self.engine.time()
            if not self.seek.isSliderDown():
                value = int(self.engine.position() * 10000)
                if self.seek_hold:
                    target, at = self.seek_hold
                    settled = now - at > 1 and not self.engine.seeking() and not self.buffering
                    if abs(value - target) < 100 or settled:
                        self.seek_hold = None
                    else:
                        value = target
                if value != self.seek.value():
                    self.seek.setValue(value)
                text = fmt(t)
                if text != self.pos_lbl.text():
                    self.pos_lbl.setText(text)
            seconds = length / 1000
            if now - self.saved_at >= 2:
                view = getattr(self.proxy, "view", None)
                self.saved_at = now
                self.saved = view.disk_fractions() if hasattr(view, "disk_fractions") else []
            self.seek.set_ranges([(round(a / seconds, 3), round(min(b, seconds) / seconds, 3))
                                  for a, b in self.engine.cached_ranges()] if seconds > 0 else [], self.saved,
                                 [t / seconds for t in self.engine.chapter_times()] if seconds > 0 else [])
            text = f"-{fmt(length - t)}" if self.remaining and length > 0 else fmt(length)
            if text != self.len_btn.text():
                self.len_btn.setText(text)

    def watch_menu(self, now):
        """A BD-J menu libbluray can't run (Disney 3D) freezes at the end of a feature-length title
        just after opening; a still menu never looks like that, so play the main title instead.
        But a menu that ran once, or one still pulling data over the loopback, is loading,
        not dead: intros and a cold JVM boot both look frozen for a while on a slow link.
        Another (Disney 2D) plays its intros, then idles with no playlist and nothing drawn: dead whenever."""
        t, length, pos = self.engine.time(), self.engine.length(), self.engine.position()
        if self.arriving():
            self.stuck_at = (t, now)  # still pulling data: keep waiting instead of giving up
            return
        idle = length <= 0 and not self.engine.menu_active()
        stuck = idle or (now - self.opened_at < 120 and not self.menu_seen and length > 10 * 60_000 and pos >= 0.999)
        if not stuck or t != self.stuck_at[0]:
            self.stuck_at = (t, now)
        elif now - self.stuck_at[1] > (IDLE_STUCK if idle else STUCK):
            self.replay_main()
            self.notice = "This disc's menu doesn't run here, so the main title is playing"

    def resizeEvent(self, e):
        self.place()
        if self.fit != "fit":
            self.apply_fit()  # both modes are cut to the window, so they follow its shape
        super().resizeEvent(e)

    def changeEvent(self, e):
        if e.type() == QEvent.WindowStateChange:
            full = self.isFullScreen()
            self.full_btn.setIcon(svg_icon("unfull" if full else "full"))
            self.act_full.setText("Exit Full Screen" if full else "Enter Full Screen")
            QTimer.singleShot(250, self.place)
        super().changeEvent(e)

    def toggle_full(self):
        self.showNormal() if self.isFullScreen() else self.showFullScreen()

    # --- input -------------------------------------------------------------------------------------

    def keyPressEvent(self, e):
        k, shift = e.key(), e.modifiers() & Qt.ShiftModifier
        disc_nav = self.buttons_active()
        if k in (Qt.Key_Left, Qt.Key_Right) and (shift or not disc_nav):
            self.seek_by(10000 if k == Qt.Key_Right else -10000)
        elif k == Qt.Key_Home and (self.seekable or self.engine.cached(0)):
            if not self.seek_refused():
                self.engine.seek(0)
        elif k in (Qt.Key_Up, Qt.Key_Down) and not disc_nav:
            self.nudge_volume(5 if k == Qt.Key_Up else -5)
        elif k in self.NAV and disc_nav:
            self.engine.navigate(self.NAV[k])
        elif k == Qt.Key_Space:
            self.toggle_pause()
        elif k in self.TRICK:
            self.engine.trick(self.TRICK[k])
        elif k == Qt.Key_M:
            self.engine.navigate("popup")
        elif k == Qt.Key_T and self.disc and self.use_menus:
            self.engine.navigate("menu")  # the remote's Top Menu: the disc's main menu
        elif k == Qt.Key_J and self.disc == "hddvd":
            self.engine.trick("sr" if shift else "fr")  # the remote's rewind (slow with Shift)
        elif k == Qt.Key_F:
            self.toggle_full()
        elif k == Qt.Key_I and shift:
            self.act_stats.trigger()
        elif k in (Qt.Key_PageUp, Qt.Key_PageDown):
            self.step(1 if k == Qt.Key_PageDown else -1)
        elif k == Qt.Key_Escape and self.isFullScreen():
            self.toggle_full()
        elif k == Qt.Key_Escape and self.stack.currentWidget() is self.video:
            self.close_video()
        elif self.disc == "hddvd" and Qt.Key_0 <= k <= Qt.Key_9:
            self.engine.navigate(str(k - Qt.Key_0))  # the remote's number keys (text entry in games)
        elif self.disc in ("hddvd", "bluray") and Qt.Key_A <= k <= Qt.Key_D:
            self.engine.navigate("abcd"[k - Qt.Key_A])  # the remote's A-D/colour buttons (U-Control, My Scenes)
        else:
            super().keyPressEvent(e)

    def dragEnterEvent(self, e):
        if e.mimeData().hasUrls() or e.mimeData().hasText():
            e.acceptProposedAction()
            self.set_dropping(True)

    def dragLeaveEvent(self, e):
        self.set_dropping(False)

    def set_dropping(self, on):
        self.welcome.setProperty("dropping", on)
        self.welcome.style().unpolish(self.welcome)
        self.welcome.style().polish(self.welcome)

    def dropEvent(self, e):
        self.set_dropping(False)
        md = e.mimeData()
        if md.hasUrls():
            u = md.urls()[0]
            src = u.toLocalFile() if u.isLocalFile() else u.toString()
        else:
            src = md.text().strip()
        if Path(src).suffix.lower() in SUB_EXT and self.engine.has_media():
            self.load_subtitles(src)  # a subtitle dropped onto a playing film is not a new film
        else:
            self.play(src)

    def closeEvent(self, e):
        self.save_position()
        self.timer.stop()
        self.awake.hold(False)
        self.engine.close()
        self.engine.shutdown()
        if self.proxy:
            self.proxy.close()
        super().closeEvent(e)


class Tee:
    """Writes to a file and to the stream it stands in for, which a windowed build lacks (None)."""

    def __init__(self, path, stream):
        self.file, self.stream = open(path, "w", encoding="utf-8", buffering=1), stream

    def write(self, text):
        self.file.write(text)
        if self.stream:
            self.stream.write(text)
        return len(text)

    def flush(self):
        self.file.flush()
        if self.stream:
            self.stream.flush()

    def __getattr__(self, name):  # isatty, fileno, encoding: whatever asks, answered by the real stream
        return getattr(self.stream or self.file, name)


def check():
    """Bundle smoke test for CI: libmpv loads, the BD-J jar and JVM are where libbluray looks, and,
    asked by the build, the pruned Qt still draws the window.
    Exit code only on Windows: a windowed exe has no stdout, and an uncaught error opens a dialog."""
    say = (lambda *a: print(*a, flush=True)) if sys.stdout else (lambda *a: None)  # os._exit skips flushing
    try:
        engine = MpvEngine()  # the app's own options: one a build lacks fails here, not at first play
        say("libmpv", engine.version())
        engine.shutdown()
        if MPV_DIR.is_dir():
            assert list(MPV_DIR.glob("libbluray-j2se-*.jar")), "libbluray jar missing"
            jvm = {"darwin": "lib/server/libjvm.dylib", "win32": "bin/server/jvm.dll"}.get(sys.platform, "lib/server/libjvm.so")
            assert (BASE / "jre" / jvm).is_file(), "bundled JRE missing"
            say("jar", os.environ["LIBBLURAY_CP"])
        if os.environ.get("ISOPLAY_CHECK_QT"):  # the build's check, not the updater's: build.py prunes Qt
            assert (MPV_DIR / hddvd.LIB).is_file() and hddvd.library(), "bundled HD DVD library missing"
            for name, filename in DECRYPTION_LIBS.items():
                path = MPV_DIR / filename
                assert os.environ[f"{name.upper()}_PATH"] + LOADER_SUFFIX == str(path)
                ctypes.CDLL(str(path))
            os.environ["QT_QPA_PLATFORM"] = "offscreen"
            app = QApplication.instance() or QApplication([])
            Player().close()  # every widget, icon and image the start screen draws
            say("qt", app.platformName())
    except (Exception, SystemExit) as e:
        say("check failed:", e)
        os._exit(1)
    say("ok")


def main():
    args = sys.argv[1:]
    result_file = None
    if "--update-result" in args and args.index("--update-result") + 1 < len(args):
        index = args.index("--update-result")
        result_file = args[index + 1]
        del args[index:index + 2]
    if "--check" in sys.argv:
        check()
        if result_file:
            updates.finish_update(result_file)
        return
    if QSettings("isoplay", "isoplay").value("debug/verbose", False, type=bool):
        os.environ.setdefault("ISOPLAY_DEBUG", "verbose")  # before libmpv and libbluray read it
    for stream in (sys.stdout, sys.stderr):  # a Windows console is cp1252, and mpv's track list prints "●"
        if stream and hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="backslashreplace")
    if os.environ.get("ISOPLAY_DEBUG") == "verbose":
        sys.stderr = Tee(APP_LOG, sys.stderr)  # a windowed app has no console: traces and tracebacks go here
    # mpv needs GL 3.2 core; macOS otherwise gives QOpenGLWidget legacy 2.1. Before QApplication.
    surface_format = QSurfaceFormat()
    surface_format.setVersion(3, 2)
    surface_format.setProfile(QSurfaceFormat.OpenGLContextProfile.CoreProfile)
    QSurfaceFormat.setDefaultFormat(surface_format)
    app = QApplication(sys.argv)
    app.setApplicationName("isoplay")
    app.setApplicationDisplayName(NAME)
    app.setWindowIcon(svg_icon((BASE / "assets/icon.svg").read_bytes(), 256))
    w = Player()
    w.show()
    if args:
        w.play(args[0])
    if result_file:
        w.raise_()
        w.activateWindow()
        w.updater.complete_restart(result_file)
    sys.exit(app.exec())
