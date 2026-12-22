"""Player behaviour that needs no libmpv: methods are called unbound on a stub."""
import json
import os
import sys
import tempfile
import time
import unittest
from collections import deque
from pathlib import Path
from unittest import mock
from unittest.mock import Mock, call

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from isoplay.app import Player
from isoplay import media
from isoplay.media import prepare
from isoplay.mpv import MpvEngine


def waiting(**overrides):
    player = Mock(buffering=False, osd_until=0.0, busy_until=float("inf"), disc="bluray", use_menus=True,
                  deadline=0.0, stalls=[], stall_from=0.0, seek_from=0.0, prompt_from=0.0, menu_seen=False, proxy=None,
                  launched=False)
    player.engine.time.return_value = 5000
    player.engine.length.return_value = 900_000
    player.engine.position.return_value = 0.5
    player.engine.playing.return_value = True
    player.engine.has_media.return_value = True
    player.engine.seeking.return_value = False
    player.engine.waiting.return_value = False
    player.engine.paused.return_value = False
    player.engine.menu_active.return_value = False
    player.buffering_text = lambda: Player.buffering_text(player)
    player.engine.buttons_active = lambda: player.engine.menu_active()
    player.menu_active = lambda: Player.menu_active(player)
    player.buttons_active = lambda: Player.buttons_active(player)
    player.arriving = lambda: Player.arriving(player)
    player.__dict__.update(overrides)
    return player


class DiscErrorTests(unittest.TestCase):
    def test_css_failure_explains_the_error_with_menus_enabled(self):
        player = waiting(disc="dvd")
        Player.on_event(player, "dvd-css-error")
        player.fail.assert_called_once_with("This DVD is CSS-protected and could not be decrypted")
        player.flash.assert_not_called()

    def test_bluray_decryption_failure_preserves_the_backend_reason(self):
        for protection, detail in (("AACS", "libaacs is unavailable"), ("BD+", "libbdplus is unavailable")):
            with self.subTest(protection=protection):
                player = waiting(disc="bluray")
                Player.on_event(player, f"bluray-encryption-error:{protection}:{'0' * 40}: {detail}")
                player.fail.assert_called_once_with(f"Blu-ray decryption failed ({protection}: {detail})")
                player.need_key.assert_not_called()

    def test_video_its_key_does_not_decrypt_is_not_blamed_on_a_missing_key(self):
        player = waiting(disc="bluray")
        Player.on_event(player, f"bluray-encryption-error:AACS:{'AB' * 20}: could not decrypt a video clip")
        self.assertIn("bad rip", player.fail.call_args.args[0])
        player.need_key.assert_not_called()

    def test_missing_aacs_key_asks_for_a_keydb_with_the_disc_id(self):
        player = waiting(disc="bluray")
        Player.on_event(player, f"bluray-encryption-error:AACS:{'AB' * 20}: no matching key")
        player.need_key.assert_called_once_with("Blu-ray decryption failed (AACS: no matching key)", "AB" * 20)
        player.fail.assert_not_called()


class NeedKeyTests(unittest.TestCase):
    ID = "3E50C99BDF90F71902DAEAFF5212ED648D426946"

    def setUp(self):
        import tempfile
        from pathlib import Path
        self.dir = Path(tempfile.mkdtemp())
        self.cfg = self.dir / "KEYDB.cfg"
        self.player = Mock(current="disc.iso", use_menus=False, disc_root="/", key_retry=False)

    def ask(self, button, path):
        from isoplay import app
        with mock.patch.object(app, "QMessageBox") as box, \
                mock.patch.object(app.QFileDialog, "getOpenFileName", return_value=(str(path), "")), \
                mock.patch.object(app.keydb, "folder", return_value=self.dir / "installed"):
            buttons = {}
            box.return_value.addButton.side_effect = lambda label, role: buttons.setdefault(label, Mock())
            box.return_value.clickedButton.side_effect = lambda: buttons[button]
            Player.need_key(self.player, "no key", self.ID)

    def test_a_keydb_with_the_disc_is_installed_and_the_disc_reopened(self):
        self.cfg.write_text(f"; comment\n0x{self.ID.lower()} = 300 | V | 0x00\n")
        self.ask("Choose KEYDB.cfg…", self.cfg)
        self.assertEqual((self.dir / "installed/KEYDB.cfg").read_text(), self.cfg.read_text())
        self.player.play.assert_called_once_with("disc.iso", menus=False, disc_root="/", key_retry=True)

    def test_a_keydb_without_the_disc_stops_with_the_id(self):
        self.cfg.write_text("0x" + "11" * 20 + " = other\n")
        self.ask("Choose KEYDB.cfg…", self.cfg)
        self.player.fail.assert_called_with(f"KEYDB.cfg has no key for this disc\nDisc ID: {self.ID}")
        self.player.play.assert_not_called()

    def test_stop_playback_stops_with_the_id(self):
        self.ask("Stop Playback", self.cfg)
        self.player.close_video.assert_called_once_with()
        self.player.fail.assert_not_called()
        self.player.play.assert_not_called()

    def test_a_retry_that_still_fails_does_not_ask_again(self):
        self.player.key_retry = True
        with mock.patch("isoplay.app.QMessageBox") as box:
            Player.need_key(self.player, "no key", self.ID)
        box.assert_not_called()
        self.player.fail.assert_called_once_with(f"no key\nDisc ID: {self.ID}")


class BufferingTests(unittest.TestCase):
    def test_buffering_does_not_interrupt_a_loading_message(self):
        player = waiting()
        Player.on_event(player, "buffer:0")
        player.flash.assert_not_called()

    def test_buffering_shows_once_nothing_else_is_waiting(self):
        player = waiting(busy_until=0.0)
        Player.on_event(player, "buffer:35")
        player.flash.assert_called_once_with("Buffering", sticky=True, busy=True, percent=35)

    def test_buffering_keeps_updating_once_it_has_started(self):
        player = waiting(buffering=True)
        Player.on_event(player, "buffer:60")
        player.flash.assert_called_once_with("Buffering", sticky=True, busy=True, percent=60)

    def stall(self, player, seconds):
        player.buffering = False
        Player.on_event(player, "buffer:10")
        player.stall_from -= seconds  # as if it had buffered that long
        Player.on_event(player, "buffer:100")
        player.buffering = False

    def test_repeated_long_stalls_say_the_connection_is_too_slow_with_the_rate_arriving(self):
        player = waiting(busy_until=0.0, proxy=Mock(rate=Mock(return_value=5_300_000)))
        for _ in range(3):
            self.stall(player, 5)
        Player.on_event(player, "buffer:10")
        text = player.flash.call_args.args[0]
        self.assertEqual(text, "Buffering\nSlow connection (5.3 MB/s)")

    def test_brief_buffering_after_seeks_and_menus_never_says_too_slow(self):
        player = waiting(busy_until=0.0, proxy=Mock(rate=Mock(return_value=5_300_000)))
        for _ in range(10):
            self.stall(player, 1)
        Player.on_event(player, "buffer:10")
        self.assertEqual(player.flash.call_args.args[0], "Buffering")

    def test_one_stall_is_just_buffering(self):
        player = waiting(busy_until=0.0, proxy=Mock(rate=Mock(return_value=5_300_000)))
        Player.on_event(player, "buffer:10")
        player.flash.assert_called_once_with("Buffering", sticky=True, busy=True, percent=10)

    def test_a_disc_menu_waiting_for_a_choice_is_not_buffering(self):
        player = waiting(busy_until=0.0)
        player.engine.menu_active.return_value = True  # the top menu is up
        Player.on_event(player, "buffer:0")
        player.flash.assert_not_called()
        self.assertEqual(player.stalls, [])

    def test_a_dvd_games_answer_still_is_not_buffering(self):
        player = waiting(busy_until=0.0, disc="dvd")
        player.engine.buttons_active = lambda: True  # buttons on the title itself, no menu domain
        Player.on_event(player, "buffer:0")
        player.flash.assert_not_called()

    def test_a_buffering_spinner_already_up_clears_when_the_menu_appears(self):
        player = waiting(buffering=True)
        player.engine.menu_active.return_value = True
        Player.on_event(player, "buffer:0")
        player.flash.assert_called_once_with("")

    def test_full_buffer_clears_only_after_buffering(self):
        player = waiting(buffering=True, busy_until=0.0)
        Player.on_event(player, "buffer:100")
        player.flash.assert_called_once_with("")

    def test_buffering_replaces_a_seek_position_toast(self):
        import time as _time
        player = waiting(busy_until=0.0, osd_until=_time.monotonic() + 1.2)  # "0:05 / 1:30" still up
        Player.on_event(player, "buffer:35")
        player.flash.assert_called_once_with("Buffering", sticky=True, busy=True, percent=35)

    def test_buffering_shows_for_a_seek_back_to_zero(self):
        player = waiting(busy_until=0.0)
        player.engine.time.return_value = 0  # time-pos resets while the seek lands
        Player.on_event(player, "buffer:10")
        player.flash.assert_called_once_with("Buffering", sticky=True, busy=True, percent=10)

    def test_a_stall_with_no_fill_counts_spins_without_a_number(self):
        player = waiting(busy_until=0.0)
        Player.on_event(player, "buffer:0")
        player.flash.assert_called_once_with("Buffering", sticky=True, busy=True, percent=None)


class ToastTests(unittest.TestCase):
    def test_the_toast_fits_each_new_text_at_once(self):
        from PySide6.QtWidgets import QApplication, QFrame, QHBoxLayout, QLabel, QVBoxLayout, QWidget
        app = QApplication.instance() or QApplication([])
        osd = QWidget()
        bubble = QFrame(osd)
        label = QLabel()
        QHBoxLayout(bubble).addWidget(label)
        QVBoxLayout(osd).addWidget(bubble)
        player = Mock(osd=osd, osd_label=label)
        Player.flash(player, "Subtitles: Off")
        app.processEvents()
        Player.flash(player, "Audio: English Dolby Digital 5.1")  # longer than the last: it was cut off
        self.assertGreaterEqual(osd.width(), label.sizeHint().width())


class SeekWatchdogTests(unittest.TestCase):
    """A seek mpv never reports as buffering (small files have no cache events) still earns
    the spinner from the tick, after instant seeks had their grace period."""

    def seeking(self, **overrides):
        overrides.setdefault("busy_until", 0.0)
        player = waiting(**overrides)
        player.engine.seeking.return_value = True
        player.controls.isVisible.return_value = False  # skip the play/pause icon refresh
        return player

    def test_a_silent_seek_arms_quietly_then_shows_the_spinner(self):
        player = self.seeking()
        Player.tick(player)  # first sighting: start the clock, show nothing yet
        player.flash.assert_not_called()
        self.assertNotEqual(player.seek_from, 0.0)
        player.seek_from -= 1.0  # the seek has been hanging past its grace period
        Player.tick(player)
        player.flash.assert_called_once_with("Buffering", sticky=True, busy=True, percent=None)
        self.assertTrue(player.buffering)

    def test_a_finished_seek_resets_the_clock(self):
        player = self.seeking()
        Player.tick(player)
        player.engine.seeking.return_value = False
        Player.tick(player)
        player.flash.assert_not_called()
        self.assertEqual(player.seek_from, 0.0)

    def test_no_watchdog_while_an_open_is_already_showing(self):
        player = self.seeking(busy_until=float("inf"))  # "Loading" owns the screen
        player.seek_from = time.monotonic() - 1.0
        Player.tick(player)
        player.flash.assert_not_called()


class SilentWaitTests(unittest.TestCase):
    """mpv opening a disc's next title or clip reports no buffering: the tick shows the wait,
    and the play button keeps saying what was asked for rather than that nothing moves."""

    def opening(self, **overrides):
        overrides.setdefault("busy_until", 0.0)
        player = waiting(**overrides)
        player.engine.playing.return_value = False
        player.engine.waiting.return_value = True
        player.controls.isVisible.return_value = False
        return player

    def test_an_unreported_wait_earns_the_spinner_after_its_grace(self):
        player = self.opening()
        Player.tick(player)
        player.flash.assert_not_called()
        player.seek_from -= 1.0
        Player.tick(player)
        player.flash.assert_called_once_with("Buffering", sticky=True, busy=True, percent=None)

    def test_a_menu_waiting_for_a_choice_is_not_buffering(self):
        player = self.opening(seek_from=time.monotonic() - 1.0)
        player.engine.menu_active.return_value = True
        Player.tick(player)
        player.flash.assert_not_called()

    def test_a_dvd_games_answer_still_is_not_buffering(self):
        player = self.opening(seek_from=time.monotonic() - 1.0, disc="dvd")
        player.engine.buttons_active = lambda: True  # buttons on the title itself, no menu domain
        Player.tick(player)
        player.flash.assert_not_called()

    def game_still(self, held_for):
        player = self.opening(disc="dvd", buffering=False, prompt_from=time.monotonic() - held_for, osd_until=0.0)
        player.engine.buttons_active = lambda: True
        return player

    def test_a_dvd_game_still_asks_for_enter_after_five_seconds(self):
        player = self.game_still(held_for=5.5)
        Player.tick(player)
        player.flash.assert_called_once_with("Press Enter to continue", sticky=True)

    def test_a_dvd_game_still_is_quiet_at_first(self):
        player = self.game_still(held_for=2)
        Player.tick(player)
        player.flash.assert_not_called()

    def test_a_disc_menu_never_asks_for_enter(self):
        player = self.game_still(held_for=60)
        player.engine.menu_active.return_value = True
        Player.tick(player)
        player.flash.assert_not_called()

    def test_the_enter_prompt_goes_once_the_game_moves_on(self):
        player = self.game_still(held_for=60)
        player.engine.waiting.return_value = False
        player.osd_label.text.return_value = "Press Enter to continue"
        player.osd_until = float("inf")
        Player.tick(player)
        self.assertEqual((player.prompt_from, player.osd_until), (0.0, 0))

    def test_the_spinner_goes_once_playback_moves_even_unannounced(self):
        player = self.opening(buffering=True)
        player.engine.playing.return_value = True
        Player.tick(player)
        player.flash.assert_called_once_with("")

    def test_the_play_button_shows_pause_while_waiting_unpaused(self):
        player = self.opening(saved_at=time.monotonic(), saved=[], seek_hold=None, remaining=False)
        player.play_icons = {True: Mock(name="pause"), False: Mock(name="play")}
        player.controls.isVisible.return_value = True
        player.seek.isSliderDown.return_value = True
        player.engine.cached_ranges.return_value = []
        player.engine.chapter_times.return_value = []
        Player.tick(player)
        player.play_btn.setIcon.assert_called_once_with(player.play_icons[True])


class EngineWaitingTests(unittest.TestCase):
    def test_waiting_means_loaded_unpaused_and_still(self):
        engine = MpvEngine.__new__(MpvEngine)
        for state, expected in (({"idle_active": False, "pause": False, "core_idle": True}, True),
                                ({"idle_active": False, "pause": True, "core_idle": True}, False),
                                ({"idle_active": False, "pause": False, "core_idle": False}, False),
                                ({"idle_active": True, "pause": False, "core_idle": True}, False),
                                ({"pause": False, "core_idle": True}, True)):
            engine.state = state
            self.assertEqual(engine.waiting(), expected, state)


class StuckMenuTests(unittest.TestCase):
    def stuck(self, length, frozen_for, opened_ago=10):
        now = time.monotonic()
        player = waiting(opened_at=now - opened_ago, stuck_at=(length - 400, now - frozen_for), notice=None)
        player.engine.length.return_value = length
        player.engine.time.return_value = length - 400
        player.engine.position.return_value = 1.0
        Player.watch_menu(player, now)
        return player

    def test_a_feature_frozen_at_its_end_just_after_opening_falls_back_to_the_main_title(self):
        player = self.stuck(9_111_800, frozen_for=9)
        player.replay_main.assert_called_once()
        self.assertIn("main title", player.notice)

    def test_not_before_it_has_been_frozen_a_while(self):
        self.stuck(9_111_800, frozen_for=2).replay_main.assert_not_called()

    def test_a_short_menu_clip_holding_its_last_frame_is_left_alone(self):
        self.stuck(45_000, frozen_for=60).replay_main.assert_not_called()

    def test_a_film_that_really_reached_its_end_is_left_alone(self):
        self.stuck(9_111_800, frozen_for=60, opened_ago=7200).replay_main.assert_not_called()

    def test_a_menu_that_ran_once_is_loading_not_dead(self):
        player = self.stuck(9_111_800, frozen_for=60)
        player.menu_seen = True  # disc-menu-active was true: BD-J boot, not a still failure
        player.replay_main.reset_mock()
        Player.watch_menu(player, time.monotonic())
        player.replay_main.assert_not_called()

    def test_a_menu_still_pulling_data_gets_more_time(self):
        player = self.stuck(9_111_800, frozen_for=60)
        player.proxy = Mock(rate=Mock(return_value=200_000))  # intros/JARs still arriving
        player.replay_main.reset_mock()
        Player.watch_menu(player, time.monotonic())
        player.replay_main.assert_not_called()
        self.assertEqual(player.stuck_at[0], player.engine.time.return_value)

    def idle(self, frozen_for, menu=False):
        now = time.monotonic()
        player = waiting(opened_at=now - 900, stuck_at=(0, now - frozen_for), notice=None, menu_seen=True)
        player.engine.length.return_value = 0
        player.engine.time.return_value = 0
        player.engine.menu_active.return_value = menu
        Player.watch_menu(player, now)
        return player

    def test_a_bdj_title_idle_with_nothing_to_show_falls_back_however_late(self):
        self.idle(frozen_for=31).replay_main.assert_called_once()

    def test_an_idle_title_gets_time_to_boot(self):
        self.idle(frozen_for=10).replay_main.assert_not_called()

    def test_a_drawn_menu_with_no_playlist_is_left_alone(self):
        self.idle(frozen_for=600, menu=True).replay_main.assert_not_called()


class StallTests(unittest.TestCase):
    def test_a_black_screen_past_the_deadline_fails_the_open(self):
        player = waiting(deadline=time.monotonic() - 1, current="http://host/x.bin",
                         engine=Mock(time=Mock(return_value=0)))
        Player.tick(player)
        player.fail.assert_called_once()

    def test_a_slow_host_still_sending_data_gets_more_time(self):
        player = waiting(deadline=time.monotonic() - 1, current="http://host/x.iso",
                         proxy=Mock(rate=Mock(return_value=200_000)),
                         engine=Mock(time=Mock(return_value=0)))
        player.controls.isVisible.return_value = False
        Player.tick(player)
        player.fail.assert_not_called()
        self.assertGreater(player.deadline, time.monotonic())

    def test_a_host_that_stopped_sending_still_fails(self):
        player = waiting(deadline=time.monotonic() - 1, current="http://host/x.iso",
                         proxy=Mock(rate=Mock(return_value=0)),
                         engine=Mock(time=Mock(return_value=0)))
        Player.tick(player)
        player.fail.assert_called_once()

    def test_playback_clears_the_deadline_instead_of_failing(self):
        player = waiting(deadline=time.monotonic() - 1)
        player.controls.isVisible.return_value = False
        Player.tick(player)
        player.fail.assert_not_called()
        self.assertEqual(player.deadline, 0)

    def test_buffering_progress_pushes_the_deadline_back(self):
        player = waiting(deadline=time.monotonic() + 1)
        Player.on_event(player, "buffer:20")
        self.assertGreater(player.deadline, time.monotonic() + 30)


class EndedTests(unittest.TestCase):
    def test_a_file_that_ends_without_a_frame_is_a_failure_not_a_finish(self):
        player = waiting(deadline=time.monotonic() + 30, disc=None)
        Player.on_event(player, "end")
        player.fail.assert_called_once()
        player.flash.assert_not_called()

    def test_a_film_that_actually_played_still_finishes_normally(self):
        player = waiting(deadline=0.0, disc=None)
        Player.on_event(player, "end")
        player.fail.assert_not_called()
        player.flash.assert_called_once_with("Finished", seconds=3)

    def test_a_film_launched_by_a_frontend_quits_back_to_it_at_its_end(self):
        player = waiting(deadline=0.0, disc=None, launched=True)
        Player.on_event(player, "end")
        player.close.assert_called_once()
        player.flash.assert_not_called()

    def test_recent_records_the_film_only_once_a_frame_arrives(self):
        player = waiting(deadline=time.monotonic() + 30, current="/tmp/film.mkv")
        player.controls.isVisible.return_value = False
        player.engine.time.return_value = 0
        Player.tick(player)
        player.remember.assert_not_called()
        player.engine.time.return_value = 120
        Player.tick(player)
        player.remember.assert_called_once_with("/tmp/film.mkv", "bluray")

    def test_an_unplayable_file_never_reaches_recent(self):
        player = waiting(deadline=time.monotonic() + 30, current="/tmp/notes.json", disc=None)
        Player.on_event(player, "end")
        player.remember.assert_not_called()


class LinkTests(unittest.TestCase):
    def answer(self, status, content_type="application/octet-stream", body=b""):
        return media._Body(status, {"Content-Type": content_type}, body)

    def test_archives_are_refused_before_anything_opens(self):
        with self.assertRaises(OSError) as caught:
            prepare("https://host/movie.rar")
        self.assertIn("can't open .rar", str(caught.exception))

    def test_a_dead_link_raises_instead_of_reaching_the_player(self):
        with mock.patch("isoplay.media._fetch", return_value=self.answer(404)):
            with self.assertRaises(OSError) as caught:
                prepare("https://host/x.mkv")
        self.assertIn("no longer available", str(caught.exception))

    def test_a_web_page_is_not_mistaken_for_a_video(self):
        with mock.patch("isoplay.media._fetch",
                        return_value=self.answer(200, "text/html", b"<html><body>watch</body></html>")):
            with self.assertRaises(OSError) as caught:
                prepare("https://host/watch?v=1")
        self.assertIn("web page", str(caught.exception))

    def test_a_range_the_server_dislikes_is_not_treated_as_a_dead_link(self):
        with mock.patch("isoplay.media._fetch", return_value=self.answer(416)):
            self.assertEqual(prepare("https://host/clip.mkv"),
                             ("https://host/clip.mkv", None, None, (), None))

    def test_a_web_page_behind_a_range_refusal_is_still_caught(self):
        with mock.patch("isoplay.media._fetch", return_value=self.answer(416, "text/html")):
            with self.assertRaises(OSError) as caught:
                prepare("https://host/clip.mkv")
        self.assertIn("web page", str(caught.exception))


class FitTests(unittest.TestCase):
    def shape(self, mode):
        player = waiting(fit=mode)
        player.video.width.return_value, player.video.height.return_value = 1600, 900
        Player.apply_fit(player)
        return player.engine.set_fit.call_args

    def test_the_window_shape_is_handed_to_the_engine_each_time_it_is_needed(self):
        self.assertEqual(self.shape("fit"), call("fit", 1600, 900))
        self.assertEqual(self.shape("fill"), call("fill", 1600, 900))
        self.assertEqual(self.shape("stretch"), call("stretch", 1600, 900))

    def test_a_collapsed_window_still_names_its_extent(self):
        player = waiting(fit="fill")
        player.video.width.return_value = player.video.height.return_value = 0
        Player.apply_fit(player)
        self.assertEqual(player.engine.set_fit.call_args, call("fill", 0, 0))


class SubtitleTests(unittest.TestCase):
    def drop(self, path, playing=True):
        player = waiting()
        player.engine.has_media.return_value = bool(playing)
        event = Mock()
        event.mimeData.return_value.hasUrls.return_value = False
        event.mimeData.return_value.text.return_value = path
        Player.dropEvent(player, event)
        return player

    def test_a_subtitle_dropped_on_a_playing_film_is_loaded_not_played(self):
        player = self.drop("/tmp/film.srt")
        player.play.assert_not_called()
        player.load_subtitles.assert_called_once_with("/tmp/film.srt")

    def test_a_subtitle_dropped_with_nothing_playing_still_opens_normally(self):
        player = self.drop("/tmp/film.srt", playing=False)
        player.play.assert_called_once_with("/tmp/film.srt")

    def test_a_film_dropped_while_playing_replaces_it(self):
        player = self.drop("/tmp/other.mkv")
        player.play.assert_called_once_with("/tmp/other.mkv")


class ResumeTests(unittest.TestCase):
    def played(self, **overrides):
        player = Mock(current="https://host/film.mkv", disc=None, use_menus=False)
        player.engine.length.return_value = 3_600_000
        player.engine.time.return_value = 300_000
        player.settings.value.return_value = "{}"
        player.resume = lambda: Player.resume(player)
        player.__dict__.update(overrides)
        return player

    def saved(self, player):
        Player.save_position(player)
        return json.loads(player.settings.setValue.call_args.args[1])

    def test_a_film_left_midway_is_offered_again(self):
        self.assertEqual(self.saved(self.played())["https://host/film.mkv"]["t"], 300)

    def test_a_menu_a_short_clip_the_first_minute_and_the_credits_are_not_kept(self):
        cases = [dict(disc="bluray", use_menus=True),  # menus always start over
                 dict(engine=Mock(length=Mock(return_value=240_000), time=Mock(return_value=120_000))),
                 dict(engine=Mock(length=Mock(return_value=3_600_000), time=Mock(return_value=30_000))),
                 dict(engine=Mock(length=Mock(return_value=3_600_000), time=Mock(return_value=3_540_000)))]
        for kwargs in cases:
            with self.subTest(kwargs=kwargs):
                self.assertEqual(self.saved(self.played(**kwargs)), {})

    def test_a_finished_film_forgets_its_position(self):
        player = self.played()
        player.settings.value.return_value = json.dumps({"https://host/film.mkv": {"t": 300, "at": 1}})
        Player.forget_position(player)
        self.assertEqual(json.loads(player.settings.setValue.call_args.args[1]), {})

    def test_garbage_resume_settings_read_as_empty(self):
        player = self.played()
        player.settings.value.return_value = "garbage{"
        self.assertEqual(Player.resume(player), {})

    def test_start_offers_the_remembered_spot_for_a_plain_video(self):
        player = Mock(token=0, current="https://host/film.mkv", disc=None, use_menus=True)
        player.resume.return_value = {"https://host/film.mkv": {"t": 745, "at": 1}}
        Player.start(player, 0, ("http://127.0.0.1/disc.iso", None, None, (), None))
        player.engine.open.assert_called_once_with("http://127.0.0.1/disc.iso", kind=None, menus=True, start=745,
                                                   seekable=True, source=player.proxy)

    def test_a_link_without_range_support_opens_unseekable_from_the_start(self):
        player = Mock(token=0, current="https://host/film.mkv", disc=None, use_menus=True)
        player.resume.return_value = {"https://host/film.mkv": {"t": 745, "at": 1}}
        with mock.patch("isoplay.media._fetch", return_value=media._Body(200, {}, b"\0" * 64)):
            result = prepare("https://host/film.mkv")
        Player.start(player, 0, result)
        player.engine.open.assert_called_once_with("https://host/film.mkv", kind=None, menus=True, start=0,
                                                   seekable=False, source=player.proxy)
        player.seek.setEnabled.assert_called_once_with(False)

    def test_an_unseekable_link_only_seeks_inside_its_cache(self):
        player = Mock(seekable=False)
        player.seek_refused.return_value = False  # a link, not a disc
        player.engine.time.return_value, player.engine.length.return_value = 60_000, 600_000
        player.engine.state = {"demuxer_cache_state": {"seekable-ranges": [{"start": 30.0, "end": 75.0}]}}
        player.engine.cached_ranges = lambda: MpvEngine.cached_ranges(player.engine)
        player.engine.cached = lambda ms: MpvEngine.cached(player.engine, ms)
        Player.seek_by(player, -10_000)
        Player.seek_by(player, 30_000)
        player.engine.seek.assert_called_once_with(50_000)

    def test_a_disc_that_forbids_skipping_is_not_sought(self):
        player = Mock(seekable=True, disc="dvd")
        player.seek_refused = lambda: Player.seek_refused(player)
        player.engine.seek_prohibited.return_value = True  # a warning screen, a game's question
        Player.seek_by(player, 10_000)
        Player.step(player, 1)
        Player.seek_released(player)
        player.engine.seek.assert_not_called()
        player.engine.step_chapter.assert_not_called()
        player.engine.set_position.assert_not_called()
        player.flash.assert_called_with("The disc doesn't allow skipping here", 1.5)
        player.engine.seek_prohibited.return_value = False
        player.engine.time.return_value, player.engine.length.return_value = 0, 600_000
        Player.seek_by(player, 10_000)
        player.engine.seek.assert_called_once_with(10_000)

    def test_a_disc_with_menus_starts_from_the_beginning(self):
        player = Mock(token=0, current="https://host/disc.iso", disc="bluray", use_menus=True)
        player.resume.return_value = {"https://host/disc.iso": {"t": 745, "at": 1}}
        Player.start(player, 0, ("http://127.0.0.1/disc.iso", "bluray", None, (), None))
        player.engine.open.assert_called_once_with("http://127.0.0.1/disc.iso", kind="bluray", menus=True, start=0,
                                                   seekable=True, source=player.proxy)


class PreferenceTests(unittest.TestCase):
    def test_a_language_choice_is_saved_applied_and_announced(self):
        player = Mock()
        player.settings.value.return_value = ""
        Player.set_language(player, "lang/sub", "Subtitle language", "no", "Off")
        player.settings.setValue.assert_called_once_with("lang/sub", "no")
        player.apply_languages.assert_called_once_with()
        player.flash.assert_called_once_with("Subtitle language: Off", 1.5)

    def test_diagnostics_redact_the_password_in_the_link(self):
        player = Mock(current="https://me:s3cret@host/f", disc=None)
        player.engine.player.mpv_version = "0.42.0"
        with mock.patch("isoplay.media.DISK", None):
            text = Player.diagnostics(player)
        self.assertIn("https://***@host/f", text)
        self.assertNotIn("s3cret", text)
        self.assertIn("HD DVD library:", text)

    def test_a_saved_detailed_log_holds_both_logs_without_passwords(self):
        tmp = Path(tempfile.mkdtemp())
        app_log, mpv_log, out = tmp / "isoplay.log", tmp / "isoplay-mpv.log", tmp / "saved.txt"
        app_log.write_text("[isoplay] GET https://me:s3cret@host/f\n")
        mpv_log.write_text("[bluray] BD-J xlet started\n")
        player = Mock()
        player.diagnostics.return_value = "isoplay 0.0"
        with mock.patch("isoplay.app.QFileDialog.getSaveFileName", return_value=(str(out), "")), \
                mock.patch("isoplay.app.APP_LOG", str(app_log)), mock.patch("isoplay.app.LOG_FILE", str(mpv_log)), \
                mock.patch.dict(os.environ, {"ISOPLAY_DEBUG": "verbose"}):
            Player.save_log(player)
        text = out.read_text()
        self.assertIn("isoplay 0.0", text)
        self.assertIn("https://***@host/f", text)
        self.assertIn("BD-J xlet started", text)
        self.assertNotIn("s3cret", text)

    def test_languages_are_handed_to_the_engine(self):
        player = Mock()
        player.settings.value.side_effect = lambda key, default="": {"lang/audio": "en,eng", "lang/sub": "no"}.get(key, default)
        Player.apply_languages(player)
        player.engine.set_languages.assert_called_once_with("en,eng", "no")


class MouseTests(unittest.TestCase):
    def test_a_click_is_ignored_while_a_disc_menu_is_active(self):
        player = Mock(disc="bluray", use_menus=True)
        player.menu_active.return_value = True
        player.engine.has_media.return_value = True
        Player.on_video_clicked(player)
        player.click_timer.start.assert_not_called()

    def test_a_slow_open_replaces_the_spinner_text_until_superseded(self):
        player = Mock(token=3)
        Player.show_progress(player, 3, "Listing the share")
        player.flash.assert_called_once_with("Listing the share", sticky=True, busy=True)
        player.flash.reset_mock()
        Player.show_progress(player, 2, "Reading the disc")  # a newer play() owns the screen
        player.flash.assert_not_called()


class StatsTests(unittest.TestCase):
    def player(self):
        player = Mock(disc="hddvd", current="http://host/RESERVOIR_DOGS.iso", buffering=False, proxy=None)
        e = player.engine
        e.time.return_value = 65_000
        e.length.return_value = 5948000
        e.position.return_value = 65000 / 5948000
        e.paused.return_value = False
        e.playing.return_value = True
        e.seeking.return_value = False
        e.menu_active.return_value = False
        e.buttons_active.return_value = True
        e.mouse_on_buttons.return_value = True
        e.seek_prohibited.return_value = False
        e.state = {"speed": 1.0, "mute": False, "hwdec_current": "videotoolbox",
                   "video_params": {"codec": "vc1", "codec-profile": "advanced", "w": 1920, "h": 1080,
                                    "dw": 1920, "dh": 1080, "pixelformat": "yuv420p"},
                   "video_out_params": {"dw": 1920, "dh": 1080, "pixelformat": "yuv420p"},
                   "container_fps": 29.97, "display_fps": 60.0,
                   "video_bitrate": 25_000_000, "audio_bitrate": 448_000,
                   "avsync": 0.012, "frame_drop_count": 3, "decoder_frame_drop_count": 1,
                   "playlist_pos": 0, "playlist_count": 2,
                   "chapter_list": [{"title": ""}, {"title": ""}, {"title": "The Heist"}],
                   "demuxer_cache_state": {"file-cache-bytes": 52_000_000},
                   "audio_params": {"format": "eac3", "samplerate": 48000, "channel-count": "6"}}
        e._volume = 80
        e._cache_state = 84
        e.tracks.return_value = {"audio": ([(1, "English (EAC3)")], 1),
                                 "sub": ([(-1, "Off"), (2, "English")], 2)}
        e.state["track_list"] = [{"id": 1, "type": "audio", "selected": True, "codec": "eac3"}]
        e.chapter.return_value = 2
        e.chapter_count.return_value = 8
        e.chapter_times.return_value = [0.0, 60.0, 130.0]
        e.cached_ranges.return_value = [(0.0, 125.0)]
        e._seconds.return_value = 65.0
        e.hd = Mock(_info=Mock(title=0, titles=1))
        player.proxy = Mock(limit=8)
        player.arriving = lambda: False
        player.menu_active = lambda: Player.menu_active(player)
        player._stats_hist, player._stats_cpu = deque(maxlen=44), None
        return player

    def test_stats_show_playback_streams_cache_and_disc(self):
        text = Player.stats_text(self.player())
        for needle in ("HD DVD", "RESERVOIR_DOGS", "1:05", "1:39:08", "-1:38:03", "1.1%", "Playing",
                       "+12 ms", "dropped 3", "vc1", "advanced", "1920x1080", "29.97",
                       "25.0 Mb/s", "HW videotoolbox", "English (EAC3)", "448 kb/s", "48 kHz", "84%",
                       "52 MB cached", "conn 8", "threads",
                       "Title 1/1", "Chapter 3/8 · The Heist", "File 1/2", "#79c0ff"):
            self.assertIn(needle, text)
        self.assertNotIn("Seek locked", text)

    def test_stats_show_software_decode_without_hwaccel_and_cpu_on_the_second_call(self):
        player = self.player()
        player.engine.state["hwdec_current"] = "no"
        text = Player.stats_text(player)
        self.assertIn("SW", text)
        self.assertNotIn("hwdec", text)
        again = Player.stats_text(player)
        self.assertIn("CPU", again)
        if sys.platform != "win32":
            self.assertIn("RAM", again)

    def test_stats_mark_a_disc_that_forbids_seeking(self):
        player = self.player()
        player.engine.seek_prohibited.return_value = True
        text = Player.stats_text(player)
        self.assertIn("Seek locked", text)
        self.assertIn("#ff7b72", text)

    def test_toggle_stats_saves_the_preference_and_shows_the_overlay(self):
        player = self.player()
        player.act_stats.isChecked.return_value = True
        player.stack.currentWidget.return_value = player.video
        Player.toggle_stats(player)
        player.settings.setValue.assert_called_once_with("stats", True)
        player.engine.watch_stats.assert_called_with(True)
        player.stats.show.assert_called_once()
        player.act_stats.isChecked.return_value = False
        Player.toggle_stats(player)
        player.engine.watch_stats.assert_called_with(False)
        player.stats.hide.assert_called_once()


if __name__ == "__main__":
    unittest.main()
