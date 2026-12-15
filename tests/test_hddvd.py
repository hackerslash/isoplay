import os
import tempfile
import threading
import time
import unittest
from unittest import mock

from isoplay import hddvd

TRACKS = [{"id": 1, "type": "video", "src-id": 0x1E0, "demux-w": 1920, "demux-h": 1080},
          {"id": 2, "type": "video", "src-id": 0x1E1, "demux-w": 720, "demux-h": 480},
          {"id": 1, "type": "audio", "src-id": 0xC0}, {"id": 2, "type": "audio", "src-id": 0xC8}]


def mix(**kw):
    base = dict(main=None, sub=None, sub_video=False, sub_audio=False, sub_alpha=0, main_gain=1.0, sub_gain=1.0,
                aw=1920, ah=1080)
    return hddvd.Mix(**{**base, **kw})


class GraphTest(unittest.TestCase):
    def test_plain_clip_needs_no_graph(self):
        self.assertEqual(hddvd.graph(mix(), TRACKS, 1), "")
        self.assertEqual(hddvd.graph(mix(sub_video=True), TRACKS, 1), "")  # hidden until an application shows it

    def test_live_graph_passes_through_instead_of_clearing(self):
        g = hddvd.graph(mix(), TRACKS, 1, live=True)
        self.assertIn("[base]null[vo]", g)
        self.assertIn("[aid1]volume=1.0000[ao]", g)

    def test_pip_placed_by_layout(self):
        g = hddvd.graph(mix(sub_video=True, sub_alpha=255, sub=(1300, 60, 0.75, (0, 0, 540, 360))), TRACKS, 1)
        self.assertIn("[vid2]scale=540:360,crop=540:360:0:0", g)
        self.assertIn("overlay=1300:60", g)
        self.assertIn("[aid1]volume=1.0000[ao]", g)

    def test_pip_default_is_centred_at_its_size(self):
        g = hddvd.graph(mix(sub_video=True, sub_alpha=128), TRACKS, 1)
        self.assertIn("[vid2]scale=720:480", g)
        self.assertIn("overlay=600:300", g)

    def test_commentary_mixed_in(self):
        g = hddvd.graph(mix(sub_audio=True, sub_gain=0.5), TRACKS, 1)
        self.assertIn("[aid2]volume=0.5000[a1]", g)
        self.assertIn("amix=inputs=2", g)

    def test_main_video_scaled_and_cropped(self):
        g = hddvd.graph(mix(main=(100, 50, 0.5, (0, 0, 960, 540))), TRACKS, 1)
        self.assertIn("[vid1]scale=960:540,crop=960:540:0:0,pad=1920:1080:100:50:black[base]", g)
        self.assertNotIn("color=", g)  # a generated background would hold back frames with disc timestamps

    def test_main_video_clipped_to_aperture(self):
        g = hddvd.graph(mix(main=(-100, 600, 1.0, (0, 0, 1920, 1080))), TRACKS, 1)
        self.assertIn("crop=1820:480:100:0,pad=1920:1080:0:600:black[base]", g)


if __name__ == "__main__":
    unittest.main()


class MoveTest(unittest.TestCase):
    def test_timed_layout_change_moves_the_video_over_its_time(self):
        g = hddvd.graph(mix(main=(960, 540, 0.5, (0, 0, 960, 540)), main_ms=2000), TRACKS, 1,
                        move=hddvd.Move(1002.0, None, None, 2000, 0))
        self.assertIn("eval=frame", g)
        self.assertIn("clip((t-1002.000)/2.000,0,1)", g)
        self.assertIn("overlay=x='trunc((0+(960)*clip((t-1002.000)/2.000,0,1))/2)*2'", g)


class RewindTest(unittest.TestCase):
    def session(self, pos, menus=False):
        s = hddvd.HdDvd.__new__(hddvd.HdDvd)
        s.engine, s.lib, s.h, s.menus, s.fps = mock.Mock(), mock.Mock(), 1, menus, 1000
        s.speed, s.rewind, s.rewind_pos, s.rewind_at, s.rewind_load = -4.0, 4.0, pos, 0.0, None
        s.range = (590_000, 1000.0)  # the loaded clip starts at title 9:50, stream time 1000 s
        return s

    def test_a_step_inside_the_loaded_clip_seeks_mpv_back(self):
        s = self.session(600_000)
        s._rewind()
        s.engine.hd_seek_pts.assert_called_once_with(1009.0, exact=False)
        s.lib.hddvd_seek.assert_not_called()

    def test_a_step_before_the_loaded_clip_loads_from_further_back(self):
        s = self.session(590_500)
        s._rewind()
        s.lib.hddvd_seek.assert_called_once_with(1, 589_500 - hddvd.REWIND_CHUNK_MS)
        self.assertEqual((s.range, s.rewind_load), (None, 589_500))
        s.engine.hd_seek_pts.assert_not_called()

    def test_the_title_start_ends_the_rewind(self):
        s = self.session(500)
        s._rewind()
        s.lib.hddvd_seek.assert_called_once_with(1, 0)
        s.engine.hd_speed.assert_called_once_with(1.0)
        self.assertEqual(s.rewind, 0.0)


class SeekTimeTest(unittest.TestCase):
    def test_a_seek_still_loading_after_seconds_keeps_its_target(self):
        s = hddvd.HdDvd.__new__(hddvd.HdDvd)
        s.rewind, s.rewind_pos = 0.0, None
        s._info = mock.Mock(time=0, fps=1000)  # mpv on nothing while the clip opens over a slow link
        s.sought = (610_000, 0.0)  # a seek at t=0
        with mock.patch("time.monotonic", return_value=3.0):
            self.assertEqual(s.time_ms(), 610_000)
        s._info.time = 609_500  # the clip is showing
        self.assertEqual(s.time_ms(), 609_500)
        self.assertIsNone(s.sought)


class ClipCloseTest(unittest.TestCase):
    def test_closing_the_session_waits_for_a_read_in_flight_and_ends_later_reads(self):
        class Lib:
            reading = closed_during_read = False

            def hddvd_file_read(self, fh, offset, buf, size):
                self.reading = True
                time.sleep(0.2)  # a clip read waiting on the network
                self.reading = False
                return size

            def hddvd_file_close(self, fh):
                self.closed_during_read |= self.reading

        session = hddvd.HdDvd.__new__(hddvd.HdDvd)
        session.lib, session.files = Lib(), {"MAINMENU.EVO": 1}
        session.reads, session.reading, session.files_closed = threading.Condition(), 0, False
        clip = hddvd.Clip(session.lib, 1, 0, 1 << 20, "MAINMENU.EVO", session)
        reader = threading.Thread(target=clip.read, args=(0, 4096))
        reader.start()
        time.sleep(0.05)
        session._close_files()
        reader.join()
        self.assertFalse(session.lib.closed_during_read)
        self.assertEqual(clip.read(0, 4096), b"")

    def test_closing_returns_at_once_and_the_winding_down_session_leaves_the_player_alone(self):
        engine = mock.Mock()
        release = threading.Event()
        session = hddvd.HdDvd.__new__(hddvd.HdDvd)
        session.engine, session.inbox, session.running = hddvd._Gate(engine), mock.Mock(), True
        session.lib, session.h, session.h_lock, session.h_open = mock.Mock(), 7, threading.Lock(), True

        def stuck():  # a disc script still running when Back is pressed
            release.wait()
            session.engine.hd_load("late", 0)
        session.thread = threading.Thread(target=stuck)
        session.thread.start()
        started = time.monotonic()
        session.close()
        self.assertLess(time.monotonic() - started, 0.5)
        engine.hd_overlay_remove.assert_called_once_with(hddvd.OVERLAY)
        release.set()
        session.thread.join()
        engine.hd_load.assert_not_called()

    def test_closing_gives_the_disc_scripts_a_deadline_but_never_after_the_library_closed_them(self):
        session = hddvd.HdDvd.__new__(hddvd.HdDvd)
        session.engine, session.inbox, session.thread = hddvd._Gate(mock.Mock()), mock.Mock(), mock.Mock()
        session.lib, session.h, session.h_lock, session.h_open = mock.Mock(), 7, threading.Lock(), True
        session.close()
        session.lib.hddvd_interrupt.assert_called_once_with(7, hddvd.CLOSE_GRACE_MS)
        session.lib.reset_mock()
        session.engine, session.h_open = hddvd._Gate(mock.Mock()), False
        session.close()
        session.lib.hddvd_interrupt.assert_not_called()

    def test_a_menu_frame_already_being_drawn_lands_before_the_menu_is_taken_down(self):
        calls, drawing = [], threading.Event()
        engine = mock.Mock()
        engine.hd_overlay.side_effect = lambda *a: (drawing.set(), time.sleep(0.1), calls.append("add"))
        engine.hd_overlay_remove.side_effect = lambda *a: calls.append("remove")
        gate = hddvd._Gate(engine)
        drawer = threading.Thread(target=gate.hd_overlay, args=(hddvd.OVERLAY,))
        drawer.start()
        drawing.wait()
        gate.detach().hd_overlay_remove(hddvd.OVERLAY)
        drawer.join()
        self.assertEqual(calls, ["add", "remove"])


class ReaderTest(unittest.TestCase):
    def test_read_ahead_only_along_a_scan(self):
        import ctypes
        image = mock.Mock(size=1 << 20)
        image.read.side_effect = lambda pos, n: bytes(n)
        prefetched = []
        image.prefetch = prefetched.append
        read = hddvd._reader(image)
        buf = ctypes.create_string_buffer(4096)
        self.assertEqual(read(0, 10_000, buf, 2048), 2048)
        self.assertEqual(prefetched, [])
        self.assertEqual(read(0, 12_048, buf, 2048), 2048)  # continues the scan
        self.assertEqual(prefetched, [12_048])
        self.assertEqual(read(0, 900_000, buf, 2048), 2048)  # jumps elsewhere: no read-ahead
        self.assertEqual(prefetched, [12_048])


class LibraryTest(unittest.TestCase):
    def test_a_library_that_will_not_load_falls_back_to_none(self):
        with tempfile.NamedTemporaryFile(suffix=hddvd.LIB, delete=False) as f:
            f.write(b"not a library")
        self.addCleanup(os.unlink, f.name)
        with mock.patch.object(hddvd, "_lib", None), mock.patch.dict(os.environ, {"HDDVD_LIB": f.name}):
            self.assertIsNone(hddvd.library())
            self.assertEqual(hddvd.probe("/nowhere"), 0)

    def test_the_key_database_the_app_installed_is_the_one_used(self):
        from pathlib import Path
        from isoplay import keydb
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        with mock.patch.object(keydb, "folder", return_value=folder):
            self.assertIsNone(hddvd._options("/disc.iso")[0].keydb)  # none installed: libhddvd's own default
            (folder / "KEYDB.cfg").write_text("")
            self.assertEqual(hddvd._options("/disc.iso")[0].keydb, os.fsencode(str(folder / "KEYDB.cfg")))


class OpenTest(unittest.TestCase):
    def test_opening_a_disc_does_not_block_the_caller(self):
        lib = mock.Mock()
        opened = threading.Event()

        def slow_open(_o):
            time.sleep(1)
            opened.set()
            return 7

        lib.hddvd_open.side_effect = slow_open
        lib.hddvd_step.return_value = lib.hddvd_take.return_value = False
        lib.hddvd_next_due.return_value = 20_000_000
        engine, served = mock.Mock(), mock.Mock()
        engine.log = []
        with mock.patch.object(hddvd, "library", return_value=lib):
            started = time.monotonic()
            hd = hddvd.HdDvd(engine, served, "/disc.iso")
            self.assertLess(time.monotonic() - started, 0.5)  # the UI thread, not the session's
            self.assertTrue(opened.wait(3))
            hd.close()
            hd.thread.join(3)
            self.assertFalse(hd.thread.is_alive())
        hddvd.HdDvd.closing = None


class LpcmTest(unittest.TestCase):
    PACK = (bytes.fromhex("000001ba" + "44" * 9 + "f8") + bytes.fromhex("000001bd07ec8181082100032437 1e6620".replace(" ", ""))
            + bytes.fromhex("a00d0006000180 1001".replace(" ", "")))

    def test_hd_dvd_lpcm_header_becomes_dvd_with_stuffing(self):
        pack = (self.PACK + bytes(range(256)) * 8)[:hddvd.SECTOR]
        out = hddvd.dvd_lpcm(pack)
        self.assertEqual(len(out), len(pack))
        self.assertEqual(out[22], 0x0A)  # header data length: two stuffing bytes more
        self.assertEqual(out[31:42].hex(), "ffffa00d00040001800001")  # the audio follows DVD's 3 bytes at once
        self.assertEqual(out[42:], pack[42:])

    def test_other_packs_untouched(self):
        video = (bytes.fromhex("000001ba" + "44" * 9 + "f8000001e007ec") + bytes(2048))[:hddvd.SECTOR]
        self.assertIs(hddvd.dvd_lpcm(video), video)


class PauseTest(unittest.TestCase):
    def session(self):
        s = hddvd.HdDvd.__new__(hddvd.HdDvd)
        s.engine, s.menus, s.pause_due, s.inbox = mock.Mock(), True, None, mock.Mock()
        return s

    def test_with_menus_the_disc_pauses_and_the_player_only_if_it_does_not(self):
        s = self.session()
        s.toggle_pause(False)
        s.inbox.put.assert_called_once_with(("key", hddvd.VK["pause"]))
        s.engine.hd_pause.assert_not_called()
        s.engine.paused.return_value = False
        with mock.patch.object(hddvd.time, "monotonic", return_value=time.monotonic() + 1):
            s._pause_unanswered()
        s.engine.hd_pause.assert_called_once_with(True)

    def test_a_pause_the_disc_made_is_left_alone(self):
        s = self.session()
        s.toggle_pause(False)
        s.engine.paused.return_value = True
        with mock.patch.object(hddvd.time, "monotonic", return_value=time.monotonic() + 1):
            s._pause_unanswered()
        s.engine.hd_pause.assert_not_called()

    def test_resume_is_the_players(self):
        s = self.session()
        s.toggle_pause(True)
        s.engine.hd_pause.assert_called_once_with(False)
        s.inbox.put.assert_not_called()
