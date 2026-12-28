"""Controller ownership is independent of the rendered HDi graphics plane."""
import os
import queue
import time
import unittest
from types import SimpleNamespace
from unittest import mock
from unittest.mock import Mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtCore import QEvent, Qt
from PySide6.QtGui import QKeyEvent

from isoplay import hddvd
from isoplay.app import Player
from isoplay.hddvd import HdDvd, VK
from isoplay.mpv import MpvEngine


class ControllerRoutingTests(unittest.TestCase):
    def engine(self, hd=None, menu=False):
        engine = SimpleNamespace(hd=hd, state={"disc_menu_active": menu})
        engine.menu_active = lambda: MpvEngine.menu_active(engine)
        engine.buttons_active = lambda: MpvEngine.buttons_active(engine)
        return engine

    def player(self, disc="hddvd", menus=True, visible=False, minutes=18):
        hd = SimpleNamespace(menus=menus, visible=visible, asks_disc=lambda: True,
                             length_ms=lambda: minutes * 60_000) if disc == "hddvd" else None
        engine = self.engine(hd)
        engine.film_playing = lambda: MpvEngine.film_playing(engine)
        engine.navigation_active = lambda: MpvEngine.navigation_active(engine)
        engine.navigate = Mock()
        return SimpleNamespace(disc=disc, engine=engine, NAV=Player.NAV, TRICK=Player.TRICK,
                               seek_by=Mock(), nudge_volume=Mock(), toggle_pause=Mock())

    def press(self, player, key, modifiers=Qt.NoModifier):
        Player.keyPressEvent(player, QKeyEvent(QEvent.KeyPress, key, modifiers))

    def test_hidden_hdi_still_receives_all_navigation_buttons(self):
        player = self.player()
        self.assertFalse(player.engine.menu_active())
        for key, name in Player.NAV.items():
            with self.subTest(name=name):
                self.press(player, key)
                player.engine.navigate.assert_called_with(name)
        player.seek_by.assert_not_called()
        player.nudge_volume.assert_not_called()

    def test_arrows_are_the_players_during_the_film_until_a_menu_shows(self):
        player = self.player(minutes=117)
        self.press(player, Qt.Key_Right)
        self.press(player, Qt.Key_Down)
        player.seek_by.assert_called_once_with(10000)
        player.nudge_volume.assert_called_once_with(-5)
        player.engine.navigate.assert_not_called()
        self.press(player, Qt.Key_Return)
        player.engine.navigate.assert_called_once_with(Player.NAV[Qt.Key_Return])
        player.engine.hd.visible = True
        self.press(player, Qt.Key_Right)
        player.engine.navigate.assert_called_with("right")
        player.seek_by.assert_called_once()

    def test_subtitle_plane_does_not_decide_controller_ownership(self):
        engine = self.engine(SimpleNamespace(menus=False, visible=False))
        self.assertFalse(MpvEngine.navigation_active(engine))

    def test_an_older_library_gets_arrows_only_while_a_menu_shows(self):
        for visible in (False, True):
            engine = self.engine(SimpleNamespace(menus=True, visible=visible, asks_disc=lambda: False))
            self.assertEqual(MpvEngine.navigation_active(engine), visible)

    def test_an_arrow_the_disc_hands_back_is_the_players(self):
        player = self.player()
        for key, call in (("left", player.seek_by), ("up", player.nudge_volume)):
            Player.arrow(player, VK[key])
            call.assert_called_once()

    def test_shift_arrows_still_seek_during_hdi(self):
        player = self.player()
        self.press(player, Qt.Key_Right, Qt.ShiftModifier)
        player.seek_by.assert_called_once_with(10000)
        player.engine.navigate.assert_not_called()

    def test_no_menu_hddvd_and_plain_video_retain_seek_and_volume(self):
        for disc in ("hddvd", None):
            player = self.player(disc, menus=False)
            self.press(player, Qt.Key_Left)
            self.press(player, Qt.Key_Up)
            player.seek_by.assert_called_once_with(-10000)
            player.nudge_volume.assert_called_once_with(5)
            player.engine.navigate.assert_not_called()

    def test_dvd_and_bluray_keep_their_existing_menu_routing(self):
        for disc in ("dvd", "bluray"):
            for menu in (False, True):
                with self.subTest(disc=disc, menu=menu):
                    player = self.player(disc)
                    player.engine.state["disc_menu_active"] = menu
                    self.press(player, Qt.Key_Right)
                    if menu:
                        player.engine.navigate.assert_called_once_with("right")
                        player.seek_by.assert_not_called()
                    else:
                        player.seek_by.assert_called_once_with(10000)
                        player.engine.navigate.assert_not_called()


class PauseRoutingTests(unittest.TestCase):
    def session(self, menus):
        session = HdDvd.__new__(HdDvd)
        session.menus, session.engine, session.inbox, session.pause_due = menus, Mock(), queue.Queue(), None
        return session

    def test_hdi_pause_is_a_controller_event_and_pauses_itself_or_the_grace_does(self):
        session = self.session(True)
        session.toggle_pause(False)
        self.assertEqual(session.inbox.get_nowait(), ("key", VK["pause"]))
        session.engine.hd_pause.assert_not_called()
        session.engine.paused.return_value = False
        with mock.patch.object(hddvd.time, "monotonic", return_value=time.monotonic() + 1):
            session._pause_unanswered()
        session.engine.hd_pause.assert_called_once_with(True)

    def test_resume_is_the_players(self):
        session = self.session(True)
        session.toggle_pause(True)
        session.engine.hd_pause.assert_called_once_with(False)
        self.assertTrue(session.inbox.empty())

    def test_without_menus_pause_and_resume_are_direct(self):
        session = self.session(False)
        session.toggle_pause(False)
        session.toggle_pause(True)
        self.assertEqual([c.args for c in session.engine.hd_pause.call_args_list], [(True,), (False,)])
        self.assertTrue(session.inbox.empty())


if __name__ == "__main__":
    unittest.main()
