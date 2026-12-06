"""MpvEngine behaviour without libmpv: methods are called unbound on a stub player."""
import collections
import os
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QEvent, QPoint, QPointF, Qt  # noqa: E402
from PySide6.QtGui import QMouseEvent, QWheelEvent  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from isoplay.hddvd import SEEK_HOLD  # noqa: E402
from isoplay.mpv import MpvEngine, end_to_event, track_entries, track_label  # noqa: E402


class MpvEventTests(unittest.TestCase):
    def test_end_file_reasons_map_onto_app_events(self):
        self.assertEqual(end_to_event(0), "end")  # EOF
        self.assertEqual(end_to_event(4), "error")  # ERROR
        self.assertIsNone(end_to_event(1))  # RESTARTED: a menu hand-off, not an end
        self.assertIsNone(end_to_event(3))  # QUIT: the user closed it
        self.assertIsNone(end_to_event(None))

    def test_encryption_failures_are_reported_only_for_their_playback(self):
        callbacks = {}

        def register(name):
            def add(callback):
                callbacks[name] = callback
                return callback
            return add

        player = Mock(mpv_version_tuple=(0, 42, 0), event_callback=register, message_handler=register)
        mpv = Mock(MPV=Mock(return_value=player))
        with (patch("isoplay.mpv.binding", return_value=mpv),
              patch("isoplay.mpv.threading.Thread"),
              patch.object(MpvEngine, "_apply_options"),
              patch.object(MpvEngine, "_observe")):
            engine = MpvEngine()
        emit = Mock()
        engine.set_bridge(emit)
        log = mpv.MPV.call_args.kwargs["log_handler"]

        callbacks["start-file"](None)
        callbacks["isoplay-dvd-css-error"]()
        callbacks["end-file"](SimpleNamespace(data=SimpleNamespace(reason=0)))
        emit.assert_called_once_with("dvd-css-error")

        emit.reset_mock()
        callbacks["start-file"](None)
        callbacks["isoplay-bluray-encryption-error"](b"AACS", b"missing config file", b"AB" * 20)
        callbacks["end-file"](SimpleNamespace(data=SimpleNamespace(reason=4)))
        emit.assert_called_once_with(f"bluray-encryption-error:AACS:{'AB' * 20}: missing config file")

        emit.reset_mock()
        callbacks["start-file"](None)
        log("warn", "stream/dvdnav//libdvdnav", "Encrypted DVD support unavailable.\n")
        callbacks["end-file"](SimpleNamespace(data=SimpleNamespace(reason=4)))
        emit.assert_called_once_with("error")


class MpvTrackTests(unittest.TestCase):
    def test_off_first_and_selected_alongside_it(self):
        tracks = [{"type": "audio", "id": 1, "lang": "eng", "codec": "dts", "selected": False},
                  {"type": "audio", "id": 2, "title": "Commentary", "lang": "eng", "selected": True},
                  {"type": "video", "id": 0, "selected": True}]  # never listed
        rows, current = track_entries(tracks, "audio", 1)
        self.assertEqual([tid for tid, _ in rows], [-1, 1, 2])
        self.assertEqual(current, 2)

    def test_the_menu_lever_is_the_argument_when_nothing_is_selected(self):
        rows, current = track_entries([{"type": "sub", "id": 3, "lang": "fre"}], "sub", 3)
        self.assertEqual(current, 3)
        self.assertEqual(rows[0], (-1, "Off"))

    def test_other_kinds_are_kept_out(self):
        rows, _ = track_entries([{"type": "video", "id": 1}], "sub", -1)
        self.assertEqual(rows, [(-1, "Off")])

    def test_labels_use_what_the_disc_gives(self):
        self.assertEqual(track_label({"title": "Commentary", "lang": "eng"}), "Commentary · English")
        self.assertEqual(track_label({"lang": "jpn", "codec": "opus"}), "Japanese (Opus)")
        self.assertEqual(track_label({"codec": "ac3"}), "AC-3")  # a track with no language
        self.assertEqual(track_label({"lang": "eng", "codec": "hdmv_pgs_subtitle"}), "English (PGS)")
        self.assertEqual(track_label({"id": 7}), "")  # the caller falls back to Track 7

    def test_unknown_codes_pass_through_instead_of_vanishing(self):
        self.assertEqual(track_label({"lang": "qaa", "codec": "somecodec"}), "qaa (somecodec)")

    def test_tracks_without_a_name_or_language_are_called_by_their_place(self):
        tracks = [{"type": "audio", "id": i, "codec": "mp2"} for i in (1, 2)]  # a CVD's two streams
        rows, _ = track_entries(tracks, "audio", 1)
        self.assertEqual([label for _, label in rows], ["Off", "Audio 1 (MP2)", "Audio 2 (MP2)"])

    def test_repeated_languages_are_numbered_from_their_second_showing(self):
        tracks = [{"type": "audio", "id": i, "lang": "spa", "codec": "ac3"} for i in (1, 2)]
        rows, _ = track_entries(tracks, "audio", 1)
        self.assertEqual([label for _, label in rows],
                         ["Off", "Spanish (AC-3)", "Spanish (AC-3) (2)"])


class HdAudioTests(unittest.TestCase):
    # TMNT's feature clip as mpv lists it: the 2ch commentary (0xC4) first, the English 5.1 (0xC0, stream 1) last
    FEATURE = [{"type": "video", "id": 1, "src-id": 0xFD55, "selected": True},
               {"type": "audio", "id": 1, "src-id": 0xC4, "selected": True},
               {"type": "audio", "id": 2, "src-id": 0xB1}, {"type": "audio", "id": 3, "src-id": 0xC3},
               {"type": "audio", "id": 4, "src-id": 0xC2}, {"type": "audio", "id": 5, "src-id": 0xC0}]

    def test_the_stream_named_before_its_clip_loads_is_picked_once_the_tracks_arrive(self):
        engine, player = _unbound(track_list=[{"type": "audio", "id": 1, "src-id": 0x80, "selected": True}])
        engine.hd = SimpleNamespace(streams={})
        engine.hd_load("http://127.0.0.1/clip/3/feature.EVO")
        engine.hd_audio(1)  # still the MPAA clip's tracks, whose stream 1 is track 1: the feature's commentary
        self.assertNotIn("aid", player._set)
        engine._tracks_changed(self.FEATURE)
        self.assertEqual(player._set["aid"], "5")
        player._set.clear()
        engine._tracks_changed([dict(t, selected=t["id"] == 5) if t["type"] == "audio" else t for t in self.FEATURE])
        self.assertNotIn("aid", player._set)  # already playing it: no re-select loop


class _Player:
    """Stand-in for a python-mpv MPV: properties by attribute name, options by subscript."""

    def __init__(self, **props):
        object.__setattr__(self, "_props", props)
        object.__setattr__(self, "_set", {})
        object.__setattr__(self, "commands", [])
        object.__setattr__(self, "observed", {})

    def __getattr__(self, name):
        try:
            return self._props[name]
        except KeyError as e:
            raise AttributeError(name) from e

    def __setattr__(self, name, value):
        self._set[name] = value  # mpv treats writes of both kinds the same

    def __setitem__(self, name, value):
        self._set[name] = value

    def observe_property(self, name, callback):
        self.observed[name] = callback

    def command(self, *args):
        self.commands.append(args)

    def command_async(self, *args, callback=None, **kwargs):  # `set` lands in _set like an option write
        if args[0] == "set":
            self.__setitem__(args[1], args[2])
        else:
            self.commands.append(args)


def _unbound(**props):
    import queue as _queue
    import threading as _threading
    engine = MpvEngine.__new__(MpvEngine)
    engine.player = _Player()
    engine.state = dict(props)  # what mpv's property observers would have pushed
    engine.log = collections.deque(maxlen=500)
    engine._mouse_lock = _threading.Lock()  # hover queue, like __init__ but with no worker
    engine._mouse_queue = _queue.Queue()
    engine._mouse_gen = 0
    engine.hd = None
    engine._hd_mixing = engine._hd_aid = engine._hd_want = None
    engine._hd_loading = engine._hd_rewinding = False
    engine._hd_move = None
    engine._hd_lavfi = ""
    engine._hd_gain = 1.0
    engine._bd_pip = None
    engine._hd_entries = {}
    engine._hd_observers = {}
    engine._hd_observer_serial = 0
    engine._hd_event_entry = engine._hd_loaded_entry = engine._hd_restarted_entry = None
    return engine, engine.player


class SeekPositionTests(unittest.TestCase):
    """mpv reports the old position until a seek lands, which over a slow link takes seconds: a second press of
    Right would skip from there (lost), and the time and seek bar would jump back."""

    def test_the_target_stands_in_until_playback_gets_there(self):
        engine, _ = _unbound(time_pos=600.0, duration=6000.0, percent_pos=10.0)
        engine.seek(610_000)
        self.assertEqual(engine.time(), 610_000)
        self.assertAlmostEqual(engine.position(), 610 / 6000)
        engine.state["time_pos"] = 609.2  # landed, a keyframe short
        self.assertEqual(engine.time(), 609_200)

    def test_a_seek_that_never_lands_stops_standing_in(self):
        engine, _ = _unbound(time_pos=600.0, duration=6000.0)
        with patch("time.monotonic", return_value=0.0):
            engine.seek(610_000)
        with patch("time.monotonic", return_value=SEEK_HOLD + 1):
            self.assertEqual(engine.time(), 600_000)


class TrickPauseTests(unittest.TestCase):
    def test_space_in_fast_forward_plays_at_normal_speed(self):
        engine, _ = _unbound(pause=False)
        engine.emit = None
        engine.trick("ff")
        engine.pause()
        self.assertEqual(engine.state["speed"], 1.0)
        self.assertFalse(engine.state["pause"])
        engine.pause()
        self.assertTrue(engine.state["pause"])


class MpvPropertiesTests(unittest.TestCase):
    """python-mpv reads properties by attribute (core_idle -> core-idle), not by subscripts,
    which reach options; the real spike run caught the engine reading the wrong layer."""

    def test_state_comes_from_properties_with_dash_names(self):
        engine, _ = _unbound(playlist_count=1, core_idle=False, percent_pos=42.0)
        self.assertTrue(engine.has_media())
        self.assertTrue(engine.playing())
        self.assertAlmostEqual(engine.position(), 0.42)

    def test_the_screen_stays_awake_through_stalls_but_not_past_the_end(self):
        stalled = _unbound(playlist_count=1, idle_active=False, core_idle=True, pause=False)[0]
        self.assertTrue(stalled.keeps_awake())
        self.assertFalse(_unbound(playlist_count=1, idle_active=False, pause=True)[0].keeps_awake())
        self.assertFalse(_unbound(playlist_count=1, idle_active=True, pause=False)[0].keeps_awake())  # ended
        self.assertFalse(_unbound()[0].keeps_awake())

    def test_a_player_without_things_loaded_degrades_quietly(self):
        engine, _ = _unbound(playlist_count=0, core_idle=True,
                             time_pos=None, duration=None, percent_pos=None)  # mpv's idle answers
        self.assertFalse(engine.has_media())
        self.assertFalse(engine.playing())
        self.assertEqual(engine.position(), -1.0)
        self.assertEqual(engine.time(), 0)
        self.assertEqual(engine.length(), 0)

    def test_the_menu_flag_is_a_property(self):
        self.assertTrue(_unbound(disc_menu_active=1)[0].menu_active())
        self.assertFalse(_unbound()[0].menu_active())  # property not implemented yet: not a menu

    def test_a_titles_buttons_take_input_without_being_a_menu(self):
        engine = _unbound(disc_buttons_active=1)[0]  # a DVD game's answers, on the title itself
        self.assertEqual((engine.buttons_active(), engine.menu_active()), (True, False))
        self.assertTrue(_unbound(disc_menu_active=1)[0].buttons_active())
        self.assertFalse(_unbound()[0].buttons_active())

    def test_chapters_degrade_to_zero(self):
        self.assertEqual(_unbound(chapters=4, chapter=2)[0].chapter_count(), 4)
        self.assertEqual(_unbound(chapters=None, chapter=None)[0].chapter_count(), 0)
        self.assertEqual(_unbound(chapter=-1)[0].chapter(), 0)  # before the first chapter

    def test_chapter_times_come_from_mpv_or_the_hd_dvd(self):
        self.assertEqual(_unbound(chapter_list=[{"time": 0.0, "title": "a"}, {"time": 61.5}])[0].chapter_times(), [0.0, 61.5])
        self.assertEqual(_unbound()[0].chapter_times(), [])
        engine, _ = _unbound()
        engine.hd = SimpleNamespace(chapter_ms=[0, 90500])
        self.assertEqual(engine.chapter_times(), [0, 90.5])

    def test_an_hd_dvd_warning_prohibits_seeking(self):
        engine, _ = _unbound()
        self.assertFalse(engine.seek_prohibited())
        engine.hd = SimpleNamespace(can_seek=False)  # the disc forbids time search while its warning plays
        self.assertTrue(engine.seek_prohibited())
        engine.hd.can_seek = True
        self.assertFalse(engine.seek_prohibited())

    def test_each_fit_mode_touches_its_own_levers(self):
        engine = _unbound()[0]
        MpvEngine.set_fit(engine, "fill", 800, 400)
        self.assertEqual(engine.player._set, {"video-aspect-override": "no", "panscan": "1.0"})
        MpvEngine.set_fit(engine, "fit", 800, 400)
        self.assertEqual(engine.player._set, {"video-aspect-override": "no", "panscan": "0.0"})
        MpvEngine.set_fit(engine, "stretch", 800, 400)
        self.assertEqual(engine.player._set, {"video-aspect-override": "800:400", "panscan": "0.0"})

    def test_tracks_read_off_the_property_list(self):
        engine = _unbound(track_list=[{"type": "audio", "id": 1, "lang": "eng", "selected": True}],
                          aid=1, sid="no")[0]
        tracks = MpvEngine.tracks(engine)
        self.assertEqual(tracks["audio"], ([(-1, "Off"), (1, "English")], 1))
        self.assertEqual(tracks["sub"][0], [(-1, "Off")])
        MpvEngine.select_track(engine, "sub", -1)
        self.assertEqual(engine.player._set, {"sid": "no"})


class MpvOpenTests(unittest.TestCase):
    """Discs go through bd:// or dvd:// with the source as the device, so libbluray and
    libdvdnav read it with their block callbacks -- local paths and loopback URLs alike."""

    def test_a_bluray_opens_in_menu_mode_through_the_disc_backend(self):
        engine, player = _unbound()
        MpvEngine.open(engine, "http://127.0.0.1:5/disc.iso", kind="bluray", menus=True)
        self.assertEqual(player._set["bluray-device"], "http://127.0.0.1:5/disc.iso")
        self.assertEqual(player._set["disc-menu"], "yes")
        self.assertEqual(player.commands[-1], ("loadfile", "bd://", "replace"))

    def test_a_dvd_without_menus_still_goes_through_dvdnav(self):
        engine, player = _unbound()
        MpvEngine.open(engine, "/discs/film.iso", kind="dvd", menus=False)
        self.assertEqual(player._set["dvd-device"], "/discs/film.iso")
        self.assertEqual(player._set["disc-menu"], "no")
        self.assertEqual(player.commands[-1], ("loadfile", "dvd://", "replace"))

    def test_a_plain_video_is_loaded_as_itself(self):
        engine, player = _unbound()
        MpvEngine.open(engine, "/films/a.mkv")
        self.assertEqual(player.commands[-1], ("loadfile", "/films/a.mkv", "replace"))
        self.assertNotIn("dvd-device", player._set)

    def test_mute_survives_opening_the_next_file(self):
        engine, _ = _unbound(mute=True, time_pos=12.0)
        MpvEngine.open(engine, "/films/b.mkv")
        self.assertIsNone(engine.state.get("time_pos"))
        self.assertFalse(MpvEngine.toggle_mute(engine))  # unmutes, not a second "Muted"


class MpvNetworkTests(unittest.TestCase):
    """mpv's own network layer is tuned for isoplay's inputs: the loopback proxy behind discs
    and remote https straight behind plain videos."""

    def test_network_options_reach_the_player(self):
        engine, _ = _unbound()
        MpvEngine._apply_options(engine)
        self.assertEqual(engine.player._set["cache"], "yes")
        self.assertEqual(engine.player._set["demuxer-readahead-secs"], "10")
        self.assertEqual(engine.player._set["stream-buffer-size"], "1048576")
        self.assertEqual(engine.player._set["network-timeout"], "30")
        self.assertEqual(engine.player._set["curl-max-retries"], "8")
        self.assertEqual(engine.player._set["force-seekable"], "yes")

    def test_a_missing_option_does_not_sink_the_engine(self):
        engine, player = _unbound()
        real_setitem = _Player.__setitem__

        def fail_once(self, name, value):
            if name == "curl-max-retries":
                raise RuntimeError("no such option")
            real_setitem(self, name, value)

        original = _Player.__setitem__
        _Player.__setitem__ = fail_once
        try:
            MpvEngine._apply_options(engine)  # must not raise
        finally:
            _Player.__setitem__ = original
        self.assertEqual(player._set["cache"], "yes")


class MpvBufferTests(unittest.TestCase):
    """Seeks and stalls collapse into one buffering state: seeking or stalled means waiting,
    whatever the cache percentage still reads."""

    def engine(self):
        engine, player = _unbound()
        events = []
        engine.emit = events.append
        engine._cache_state, engine._stalled, engine._seeking = None, False, False
        MpvEngine._observe(engine)
        self.assertLessEqual({"paused-for-cache", "cache-buffering-state", "seeking", "video-format"},
                             set(player.observed))
        return engine, player, events

    def fire(self, player, name, value):
        player.observed[name](name, value)

    def test_sound_counts_as_playing_only_when_no_picture_is_coming(self):
        engine, player, events = self.engine()
        engine._vout = False
        engine.state = {"track_list": [{"type": "audio", "selected": True}]}  # an audio CD
        self.fire(player, "audio-params", {"samplerate": 44100})
        self.assertEqual(events, ["vout"])
        engine._vout, events[:] = False, []
        engine.state = {"track_list": [{"type": "video", "selected": True}, {"type": "audio", "selected": True}]}
        self.fire(player, "audio-params", {"samplerate": 48000})
        self.assertEqual(events, [])  # a film waits for its first frame

    def test_sound_alone_gets_a_visualizer_and_its_name(self):
        engine, player, _ = self.engine()
        engine.hd = engine._bd_pip = None
        engine._hd_lavfi, engine._name, engine.log, engine.state = "", "Album", [], {"chapters": 3, "chapter": 1}
        self.fire(player, "track-list", [{"type": "video", "id": 1}, {"type": "audio", "id": 1}])
        self.assertNotIn("lavfi-complex", player._set)  # a film has a picture
        self.fire(player, "track-list", [{"type": "video", "id": 1, "image": True}, {"type": "audio", "id": 2}])  # cover art only
        self.assertTrue(player._set["lavfi-complex"].startswith("[aid2]asplit[ao][a];"))
        overlay = player.commands[-1]
        self.assertEqual(overlay[:3], ("osd-overlay", 1, "ass-events"))
        self.assertIn("Album", overlay[3])
        self.assertIn("Track 2 of 3", overlay[3])

    def test_a_loose_file_caption_follows_the_chapter(self):
        engine, player, _ = self.engine()
        engine.hd = engine._bd_pip = None
        engine._hd_lavfi, engine._name, engine.log = "", "10 - Last.flac", []
        engine._names = ("01 - First.flac", "02 - Second.flac")
        engine.state = {"chapters": 2, "chapter": 0}
        self.fire(player, "track-list", [{"type": "audio", "id": 1}])
        overlay = player.commands[-1][3]
        self.assertIn("01 - First", overlay)
        self.assertIn("Track 1 of 2", overlay)
        self.fire(player, "chapter", 1)
        overlay = player.commands[-1][3]
        self.assertIn("02 - Second", overlay)
        self.assertIn("Track 2 of 2", overlay)

    def test_a_seek_reports_waiting_then_filling(self):
        _, player, events = self.engine()
        self.fire(player, "seeking", True)  # small files have no cache events of their own
        self.assertEqual(events, ["buffer:0"])
        self.fire(player, "seeking", False)
        self.assertEqual(events, ["buffer:0", "buffer:100"])

    def test_a_full_cache_does_not_clear_a_seek(self):
        _, player, events = self.engine()
        self.fire(player, "seeking", True)
        self.fire(player, "cache-buffering-state", 100)
        self.assertEqual(events, ["buffer:0"])  # the seek still holds the spinner
        self.fire(player, "seeking", False)
        self.assertEqual(events[-1], "buffer:100")  # landing re-sends the fill it held back

    def test_a_stall_inside_a_seek_stays_waiting(self):
        _, player, events = self.engine()
        self.fire(player, "seeking", True)
        self.fire(player, "paused-for-cache", True)
        self.fire(player, "cache-buffering-state", 100)  # libbluray blocks on our callback at 100
        self.fire(player, "paused-for-cache", False)
        self.assertNotIn("buffer:100", events)  # nothing cleared the spinner mid-seek
        self.fire(player, "seeking", False)
        self.assertEqual(events[-1], "buffer:100")

    def test_cache_fill_mid_seek_reports_progress_not_a_clear(self):
        _, player, events = self.engine()
        self.fire(player, "seeking", True)
        self.fire(player, "cache-buffering-state", 35)  # data actually arriving mid-stall
        self.assertEqual(events, ["buffer:0", "buffer:35"])
        self.fire(player, "cache-buffering-state", 100)  # stale full-reading: held back
        self.assertEqual(events, ["buffer:0", "buffer:35"])
        self.fire(player, "seeking", False)
        self.assertEqual(events[-1], "buffer:100")

    def test_open_resets_seek_and_stall_state(self):
        engine, player = _unbound()
        engine._stalled, engine._seeking, engine._cache_state, engine._vout = True, True, 50, True
        MpvEngine.open(engine, "/films/a.mkv")
        self.assertEqual((engine._stalled, engine._seeking, engine._cache_state), (False, False, None))

    def test_seeking_reads_the_property(self):
        self.assertTrue(MpvEngine.seeking(_unbound(seeking=True)[0]))
        self.assertFalse(MpvEngine.seeking(_unbound(seeking=False)[0]))
        self.assertFalse(MpvEngine.seeking(_unbound()[0]))  # unset while nothing plays


class MpvMouseTests(unittest.TestCase):
    """Disc-menu clicks go through discnav with normalized 0..1 coordinates, never pixels:
    mouse-pos is in OSD units, so FBO pixels misland."""

    def test_click_and_move_reach_discnav_normalized(self):
        engine, player = _unbound()
        MpvEngine.menu_mouse(engine, 0.5, 0.25, True)
        # a click activates only a button under it: never "select", which pressed whatever was highlighted
        self.assertEqual(player.commands[-1], ("discnav", "mouse-click", "0.5000", "0.2500"))
        self.assertNotIn(("discnav", "select"), player.commands)
        MpvEngine.menu_mouse(engine, 0.5, 0.25, False)
        self.assertEqual(player.commands[-1], ("discnav", "mouse-move", "0.5000", "0.2500"))

    def test_back_and_colour_keys_use_mpvs_discnav_names(self):
        engine, player = _unbound()
        for action, sent in (("back", "prev"), ("a", "red"), ("d", "blue"), ("up", "up")):
            MpvEngine.navigate(engine, action)
            self.assertEqual(player.commands[-1], ("discnav", sent))

    def test_positions_outside_the_window_land_on_an_edge(self):
        engine, player = _unbound()
        MpvEngine.menu_mouse(engine, 2.0, -1.0, True)
        self.assertEqual(player.commands[-1], ("discnav", "mouse-click", "1.0000", "0.0000"))

    def test_an_hd_dvd_menu_takes_the_mouse_only_once_its_cursor_is_on(self):
        engine = _unbound()[0]
        engine.hd = Mock(visible=True, takes_mouse=False)  # a keyboard-only menu: the mouse stays the player's
        self.assertEqual((engine.buttons_active(), engine.mouse_on_buttons()), (True, False))
        engine.hd.takes_mouse = True
        self.assertTrue(engine.mouse_on_buttons())

    def test_widget_normalizes_pixels_and_ignores_non_menus(self):
        from isoplay.mpv import MpvVideoWidget
        QApplication.instance() or QApplication([])
        engine = Mock()
        engine.mouse_on_buttons.return_value = True
        engine.video_rect.return_value = (0.0, 0.0, 200.0, 100.0)
        widget = MpvVideoWidget(engine, None)
        widget.resize(200, 100)
        widget.mouseMoveEvent(QMouseEvent(QEvent.Type.MouseMove, QPointF(50, 25),
                                          Qt.NoButton, Qt.NoButton, Qt.NoModifier))
        engine.menu_mouse_async.assert_called_once_with(0.25, 0.25)
        engine.mouse_on_buttons.return_value = False  # normal playback: nothing to forward
        engine.menu_mouse.reset_mock()
        widget.mousePressEvent(QMouseEvent(QEvent.Type.MouseButtonPress, QPointF(10, 10),
                                           Qt.LeftButton, Qt.LeftButton, Qt.NoModifier))
        engine.menu_mouse.assert_not_called()

    def test_clicks_on_the_letterbox_bars_never_reach_the_disc(self):
        from isoplay.mpv import MpvVideoWidget
        QApplication.instance() or QApplication([])
        engine = Mock()
        engine.mouse_on_buttons.return_value = True
        engine.video_rect.return_value = (140.0, 0.0, 840.0, 630.0)  # 4:3 menu in a wide window
        widget = MpvVideoWidget(engine, None)
        widget.resize(1120, 630)
        widget.mousePressEvent(QMouseEvent(QEvent.Type.MouseButtonPress, QPointF(70, 315),
                                           Qt.LeftButton, Qt.LeftButton, Qt.NoModifier))
        engine.menu_mouse.assert_not_called()
        widget.mousePressEvent(QMouseEvent(QEvent.Type.MouseButtonPress, QPointF(560, 315),
                                           Qt.LeftButton, Qt.LeftButton, Qt.NoModifier))
        engine.menu_mouse.assert_called_once_with(0.5, 0.5, True)

    def test_hover_moves_coalesce_to_the_latest_position(self):
        from isoplay.mpv import MpvVideoWidget
        QApplication.instance() or QApplication([])
        engine = Mock()
        engine.mouse_on_buttons.return_value = True
        engine.video_rect.return_value = (0.0, 0.0, 200.0, 100.0)
        widget = MpvVideoWidget(engine, None)
        widget.resize(200, 100)

        def move(x, y):
            widget.mouseMoveEvent(QMouseEvent(QEvent.Type.MouseMove, QPointF(x, y),
                                              Qt.NoButton, Qt.NoButton, Qt.NoModifier))

        move(50, 25)
        engine.menu_mouse_async.assert_called_once_with(0.25, 0.25)
        move(50, 25)  # no movement: nothing to say
        engine.menu_mouse_async.assert_called_once_with(0.25, 0.25)
        move(60, 30)  # at once: a throttle here dropped where the pointer came to rest
        engine.menu_mouse_async.assert_called_with(0.3, 0.3)
        widget.mousePressEvent(QMouseEvent(QEvent.Type.MouseButtonPress, QPointF(60, 30),
                                           Qt.LeftButton, Qt.LeftButton, Qt.NoModifier))
        engine.menu_mouse.assert_called_with(0.3, 0.3, True)  # clicks stay synchronous

    def test_the_worker_forwards_only_the_latest_hover(self):
        import threading
        import time
        engine, player = _unbound()
        engine._mouse_queue.put_nowait((0.1, 0.1, 0))
        engine._mouse_queue.put_nowait((0.2, 0.2, 0))
        engine._mouse_gen = 1  # a click landed since: both queued hovers are stale
        engine._mouse_queue.put_nowait((0.5, 0.5, 1))
        worker = threading.Thread(target=MpvEngine._mouse_drain, args=(engine,), daemon=True)
        worker.start()
        deadline = time.monotonic() + 5
        while ("discnav", "mouse-move", "0.5000", "0.5000") not in player.commands:
            assert time.monotonic() < deadline, "the worker never forwarded the hover"
            time.sleep(0.02)
        engine._mouse_queue.put_nowait(None)
        worker.join(timeout=5)
        moves = [c for c in player.commands if c[1] == "mouse-move"]
        self.assertEqual(moves, [("discnav", "mouse-move", "0.5000", "0.5000")])

    def test_video_rect_letterboxes_fit_and_covers_fill(self):
        from isoplay.mpv import MpvEngine as E
        engine, _ = _unbound(video_params={"dw": 853, "dh": 480, "w": 720, "h": 480})
        E.set_fit(engine, "fit", 1120, 630)
        ox, oy, dw, dh = E.video_rect(engine, 1120, 630)  # same shape: no bars
        self.assertAlmostEqual(ox, 0.0, delta=1.0)
        self.assertAlmostEqual(dw, 1120.0, delta=1.0)
        engine2, _ = _unbound(video_params={"dw": 640, "dh": 480, "w": 720, "h": 480})
        E.set_fit(engine2, "fit", 1120, 630)  # a 4:3 menu pillarboxed in the wide window
        self.assertEqual(E.video_rect(engine2, 1120, 630), (140.0, 0.0, 840.0, 630.0))
        E.set_fit(engine2, "fill", 1120, 630)  # cropped, so it spills past the widget
        ox, oy, dw, dh = E.video_rect(engine2, 1120, 630)
        self.assertLess(oy, 0.0)
        self.assertGreater(dh, 630.0)
        E.set_fit(engine2, "stretch", 1120, 630)
        self.assertEqual(E.video_rect(engine2, 1120, 630), (0.0, 0.0, 1120.0, 630.0))
        self.assertEqual(E.video_rect(_unbound()[0], 1120, 630),  # nothing playing yet
                         (0.0, 0.0, 1120.0, 630.0))



class MpvNonBlockingTests(unittest.TestCase):
    """The Qt thread never waits on mpv's core: a disc seek over a slow link holds it for seconds."""

    def test_reads_come_from_pushed_state_and_writes_are_queued(self):
        engine, player = _unbound(time_pos=12.5, duration=60.0, core_idle=False, pause=False, playlist_count=1)
        player.command = None  # any synchronous command would now raise
        self.assertEqual((engine.time(), engine.length(), engine.playing(), engine.has_media()), (12500, 60000, True, True))
        MpvEngine.pause(engine)
        MpvEngine.pause(engine)  # a second press before mpv confirms toggles back
        MpvEngine.select_track(engine, "sub", 3)
        MpvEngine.seek(engine, 5000)
        MpvEngine.navigate(engine, "select")
        self.assertEqual(player._set["pause"], "no")
        self.assertEqual(player._set["sid"], "3")
        self.assertIn(("seek", "5.000", "absolute"), player.commands)
        self.assertIn(("discnav", "select"), player.commands)

    def test_every_file_starts_from_the_chosen_tracks(self):
        engine, player = _unbound()
        MpvEngine.set_languages(engine, "", "")
        player._set["sid"], player._set["aid"] = "no", "3"  # an HD DVD session's choices, which mpv keeps
        MpvEngine.open(engine, "/films/a.iso", kind="dvd")
        self.assertEqual((player._set["aid"], player._set["sid"]), ("auto", "auto"))
        MpvEngine.set_languages(engine, "", "no")
        MpvEngine.open(engine, "/films/b.mkv")
        self.assertEqual(player._set["sid"], "no")

    def test_a_start_position_rides_on_loadfile(self):
        engine, player = _unbound()
        MpvEngine.open(engine, "/films/a.mkv", start=12.5)
        self.assertEqual(player.commands[-1], ("loadfile", "/films/a.mkv", "replace", -1, "start=12.500"))

    def test_languages_and_passthrough(self):
        engine, player = _unbound()
        MpvEngine.set_languages(engine, "en,eng", "no")
        self.assertEqual((player._set["alang"], player._set["slang"], player._set["sid"]), ("en,eng", "", "no"))
        MpvEngine.set_languages(engine, "", "ja,jpn")
        self.assertEqual((player._set["alang"], player._set["slang"], player._set["sid"]), ("", "ja,jpn", "auto"))
        MpvEngine.set_passthrough(engine, True)
        self.assertIn("truehd", player._set["audio-spdif"])
        MpvEngine.set_passthrough(engine, False)
        self.assertEqual(player._set["audio-spdif"], "")

    def test_a_missing_option_in_set_languages_does_not_raise(self):
        engine, player = _unbound()
        original = _Player.command_async

        def fail_once(self, *args):
            if args[:2] == ("set", "sid"):
                raise RuntimeError("no such option")
            original(self, *args)

        _Player.command_async = fail_once
        try:
            MpvEngine.set_languages(engine, "en,eng", "no")  # must not raise
        finally:
            _Player.command_async = original
        self.assertEqual((player._set["alang"], player._set["slang"]), ("en,eng", ""))
        self.assertNotIn("sid", player._set)  # the failure only reached the log ring
        self.assertIn("set sid failed", "\n".join(engine.log))

    def test_the_log_tail_hides_credentials(self):
        engine, _ = _unbound()
        engine.log.append("[info] cplayer: Playing: https://user:pw@host/x.iso")
        self.assertEqual(MpvEngine.log_tail(engine), "[info] cplayer: Playing: https://***@host/x.iso")


class MpvWidgetSignalTests(unittest.TestCase):
    def widget(self, menu=False):
        from isoplay.mpv import MpvVideoWidget
        QApplication.instance() or QApplication([])
        engine = Mock()
        engine.mouse_on_buttons.return_value = menu
        engine.video_rect.return_value = (0.0, 0.0, 200.0, 100.0)
        widget = MpvVideoWidget(engine, None)
        widget.resize(200, 100)
        seen = []
        for name in ("clicked", "double_clicked", "context_requested", "wheeled"):
            getattr(widget, name).connect(lambda *a, n=name: seen.append((n, *a)))
        return widget, engine, seen

    def press(self, widget, button, kind=QEvent.Type.MouseButtonPress):
        event = QMouseEvent(kind, QPointF(50, 25), QPointF(320, 240), button, button, Qt.NoModifier)
        (widget.mouseDoubleClickEvent if kind == QEvent.Type.MouseButtonDblClick else widget.mousePressEvent)(event)

    def test_clicks_go_to_the_app_unless_a_menu_takes_them(self):
        widget, engine, seen = self.widget()
        self.press(widget, Qt.LeftButton)
        self.assertEqual(seen, [("clicked",)])
        widget, engine, seen = self.widget(menu=True)
        self.press(widget, Qt.LeftButton)
        self.assertEqual(seen, [])
        engine.menu_mouse.assert_called_once()

    def test_a_double_click_on_a_disc_button_is_not_a_full_screen_toggle(self):
        widget, engine, seen = self.widget(menu=True)
        self.press(widget, Qt.LeftButton)
        self.press(widget, Qt.LeftButton, QEvent.Type.MouseButtonDblClick)
        engine.mouse_on_buttons.return_value = False  # the first click left the menu: still that click's double
        self.press(widget, Qt.LeftButton, QEvent.Type.MouseButtonDblClick)
        self.assertEqual(seen, [])

    def test_right_double_and_wheel(self):
        widget, _, seen = self.widget()
        self.press(widget, Qt.RightButton)
        self.press(widget, Qt.LeftButton, QEvent.Type.MouseButtonDblClick)
        for _ in range(2):  # half notches from a trackpad add up to one step
            widget.wheelEvent(QWheelEvent(QPointF(5, 5), QPointF(5, 5), QPoint(), QPoint(0, 60), Qt.NoButton,
                                          Qt.NoModifier, Qt.NoScrollPhase, False))
        self.assertEqual([s[0] for s in seen], ["context_requested", "double_clicked", "wheeled"])
        self.assertEqual(seen[0], ("context_requested", QPoint(320, 240)))  # the global point
        self.assertEqual(seen[-1], ("wheeled", 1))


if __name__ == "__main__":
    unittest.main()
