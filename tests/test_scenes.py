"""Navigation and persistence across title changes."""
import os
import unittest
from unittest.mock import Mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtCore import QEvent, QPoint, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QWidget

from isoplay.app import Player, resume_key
from isoplay.media import display_name
from isoplay.scenes import Scenes, read_marks, scene_key, timestamp
from isoplay.widgets import RecentRow, SeekBar


class SceneTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.player = p = QWidget()
        self.addCleanup(self.app.sendPostedEvents, None, QEvent.DeferredDelete)
        self.addCleanup(p.deleteLater)
        self.addCleanup(p.close)
        p.engine = Mock(album=None)
        p.engine.time.return_value = 12345
        p.engine.length.return_value = 120000
        p.engine.chapter.return_value = 0
        p.engine.chapter_times.return_value = [0, 60]
        p.engine.chapter_title.side_effect = ["Opening", "The crossing"].__getitem__
        p.token, p.marks, p.marks_key = 1, {}, "scenes/test"
        p.settings, p.jump_to = Mock(), Mock()
        p.store_marks = lambda: Player.store_marks(p)
        self.addCleanup(delattr, p, "store_marks")
        self.dialog = Scenes(p)

    def test_click_and_drag_commit_once_and_snap_to_a_mark(self):
        bar = SeekBar(Qt.Horizontal, self.player, maximum=10000)
        bar.resize(400, 30)
        bar.duration, bar.labels = 7200000, {1800123: "The gate"}
        bar.set_ranges([], [], [], [1800123 / bar.duration])
        marks = []
        bar.sliderReleased.connect(lambda: marks.append(bar.released_mark))
        commits = []
        bar.sliderReleased.connect(lambda: commits.append(bar.value()))
        QTest.mouseClick(bar, Qt.LeftButton, pos=QPoint(103, 15))
        self.assertEqual(commits, [2500])
        QTest.mousePress(bar, Qt.LeftButton, pos=QPoint(200, 15))
        QTest.mouseMove(bar, QPoint(250, 15))
        self.assertEqual(commits, [2500])
        QTest.mouseRelease(bar, Qt.LeftButton, pos=QPoint(300, 15))
        self.assertEqual(commits, [2500, 7500])
        self.assertEqual(marks, [1800123, None])
        self.assertEqual(bar.point_at(-10), 0)
        self.assertEqual(bar.point_at(500), 1)

    def test_times(self):
        for text, expected in [("1:02:03.4", 3723400), ("75:01", 4501000), ("0.001", 1), (" 13 ", 13000)]:
            self.assertEqual(timestamp(text), expected)
        for bad in ("-1", "1:60", "2:3", "1:00:99", "4.1234", "1:2:3:4", ""):
            self.assertIsNone(timestamp(bad))

    def test_arrow_keys_select_from_search(self):
        QTest.keyClick(self.dialog.query, Qt.Key_Down)
        QTest.keyClick(self.dialog.query, Qt.Key_Return)
        self.player.jump_to.assert_called_once_with(60000)

    def test_search_and_activate(self):
        self.dialog.query.setText("CROSS")
        self.assertEqual(self.dialog.listing.count(), 1)
        QTest.keyClick(self.dialog.query, Qt.Key_Return)
        self.player.jump_to.assert_called_once_with(60000)

    def test_boundary_and_jump(self):
        self.dialog.query.setText("2:00")
        self.dialog.jump()
        self.player.jump_to.assert_not_called()
        self.dialog.query.setText("1:59.999")
        self.dialog.jump()
        self.player.jump_to.assert_called_once_with(119999)

    def test_save_select_and_remove(self):
        d = self.dialog
        d.name.setText("Door opens")
        QTest.keyClick(d.name, Qt.Key_Return)
        key, value = self.player.settings.setValue.call_args.args
        self.player.settings.value.return_value = value
        self.assertEqual(read_marks(self.player.settings, key), {12345: "Door opens"})
        self.assertTrue(d.remove.isEnabled())
        d.remove.click()
        self.player.settings.remove.assert_called_once_with(key)
        self.assertFalse(self.player.marks)

    def test_stale_dialog_cannot_change_next_title(self):
        self.player.token += 1
        self.dialog.add()
        self.dialog.jump()
        self.assertFalse(self.player.marks)
        self.player.jump_to.assert_not_called()

    def test_corrupt_entries_are_isolated(self):
        settings = Mock()
        settings.value.return_value = '[null, [1, "ok"], [true, "bad"], ["0", 4]]'
        self.assertEqual(read_marks(settings, "k"), {1: "ok"})
        settings.value.return_value = '{"bad": [], "bad2": {"t": NaN}, "ok": {"t": 55}}'
        self.assertEqual(Player.resume(Mock(settings=settings)), {"ok": {"t": 55}})
        settings.value.return_value = "null"
        self.assertEqual(Player.recent(Mock(settings=settings)), [])

    def test_private_links(self):
        src = "https://user:secret@host.example/?token=hidden"
        self.assertEqual(display_name(src), "host.example")
        row = RecentRow(dict(src=src, ts=1, name="user:secret@host.example"), Mock(), Mock())
        for text in (scene_key(src, None), row.toolTip(), row.forget.accessibleName()):
            self.assertNotIn("secret", text)
            self.assertNotIn("hidden", text)

    def test_disc_identity(self):
        p = Mock(current="collection.iso", discs=["a", "b"], disc_root="a")
        key = resume_key(p)
        p.disc_root = "b"
        self.assertNotEqual(key, resume_key(p))

    def test_menu_or_failed_open_preserves_resume(self):
        for menu in (True, False):
            p = Mock(current="film.iso", discs=(), disc="dvd", use_menus=menu)
            p.resume.return_value = {"film.iso": {"t": 125}}
            p.engine.length.return_value = 900000 if menu else 0
            p.engine.time.return_value = 0
            Player.save_position(p)
            if menu:
                Player.forget_position(p)
            p.settings.setValue.assert_not_called()

    def test_jump_respects_disc_and_cache(self):
        p = Mock(seekable=False)
        p.buttons_active.return_value = False
        p.engine.length.return_value = 90000
        p.seek_refused.return_value = True
        Player.jump_to(p, 20000)
        p.seek_refused.return_value = False
        p.engine.cached.return_value = False
        Player.jump_to(p, 20000)
        p.engine.seek.assert_not_called()
        p.engine.cached.return_value = True
        Player.jump_to(p, 20000)
        p.engine.seek.assert_called_once_with(20000)
