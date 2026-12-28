"""Regression coverage for real-mpv EOF ownership and HDi gain reconfiguration."""
import ctypes
import queue
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from isoplay import hddvd
from isoplay.hddvd import Clip, HdDvd
from tests.test_engine import _unbound
from tests.test_hddvd import TRACKS, mix


class GainTests(unittest.TestCase):
    def engine(self):
        e, p = _unbound(track_list=TRACKS)
        e._hd_gain = 1.0
        e._hd_aid = 0xC0
        return e, p

    def test_gain_fade_never_owns_or_reconnects_video(self):
        e, p = self.engine()
        e.hd_mix(mix(main_gain=0.7499))
        e.hd_mix(mix(main_gain=1.0))
        self.assertEqual(p.commands, [('af', 'add', '@hdi-main:lavfi=[volume=0.7499]'),
                                      ('af', 'add', '@hdi-main:lavfi=[volume=1.0000]')])
        self.assertNotIn('lavfi-complex', p._set)
        self.assertNotIn('volume', p._set)
        self.assertNotIn('mute', p._set)

    def test_identical_gain_and_track_notifications_do_no_work(self):
        e, p = self.engine()
        e.hd_mix(mix(main_gain=0.7499))
        before = list(p.commands)
        e.hd_mix(mix(main_gain=0.7499))
        e._hd_graph(TRACKS)
        self.assertEqual(p.commands, before)

    def test_pip_and_commentary_still_mix_and_gain_alone_keeps_live_graph(self):
        e, p = self.engine()
        e.hd_mix(mix(sub_audio=True, sub_video=True, sub_alpha=255, main_gain=0.7499))
        self.assertIn('overlay=', p._set['lavfi-complex'])
        self.assertIn('amix=', p._set['lavfi-complex'])
        self.assertIn('volume=0.7499', p._set['lavfi-complex'])
        e.hd_mix(mix(main_gain=0.5))
        self.assertIn('[base]null[vo]', p._set['lavfi-complex'])
        self.assertIn('volume=1.0000', p._set['lavfi-complex'])
        self.assertEqual(p.commands[-1], ('af', 'add', '@hdi-main:lavfi=[volume=0.5000]'))

    def test_clearing_the_graph_restores_the_main_tracks(self):
        e, p = self.engine()
        e.hd_mix(mix(sub_audio=True, sub_video=True, sub_alpha=255, main_gain=0.7499))
        e._hd_mixing = None
        e._hd_graph()
        self.assertEqual((p._set['lavfi-complex'], p._set['vid'], p._set['aid']), ('', '1', '1'))

    def test_open_plain_file_removes_disc_gain(self):
        e, p = self.engine()
        e.hd_mix(mix(main_gain=0.5))
        e.open('/plain.mkv')
        self.assertIn(('af', 'remove', '@hdi-main'), p.commands)


class OwnershipTests(unittest.TestCase):
    def session(self, generation=2):
        s = HdDvd.__new__(HdDvd)
        s.generation, s.running, s.playing_clip = generation, True, True
        s.lib, s.h, s.inbox = Mock(), 123, queue.Queue()
        return s

    def test_a_second_skip_counts_from_the_first_until_the_disc_refuses(self):
        s = self.session()
        s.fps = 60
        s.rewind, s.rewind_pos = 0.0, None
        s.engine = SimpleNamespace(hd_ready=lambda: True)
        s._info = SimpleNamespace(time=120, fps=60)

        s.seek_ms(10_000)
        self.assertEqual(s.time_ms(), 10_000)
        s._handle(s.inbox.get_nowait())
        s.lib.hddvd_user_seek.assert_called_once_with(123, 600)
        s.lib.hddvd_seek.assert_not_called()  # that one is the rewind's, which the disc isn't asked about
        self.assertEqual(s.time_ms(), 10_000)

        s.engine._emit, s.visible = Mock(), False
        self.take(s, hddvd.SEEK_REFUSED)
        self.assertEqual(s.time_ms(), 2_000)
        s.engine._emit.assert_called_once_with("hddvd-seek-refused")

    def test_an_unused_arrow_comes_back_unless_a_menu_is_up(self):
        s = self.session()
        s.engine = Mock()
        for s.visible in (True, False):
            self.take(s, hddvd.KEY, hddvd.VK["left"])
        s.engine._emit.assert_called_once_with(f"hddvd-key:{hddvd.VK['left']}")

    def take(self, s, kind, value=0):
        outs = [(kind, value)]

        def take(_h, ref):
            if not outs:
                return 0
            ref._obj.kind, ref._obj.value = outs.pop()
            return 1
        s.lib.hddvd_take = take
        s._outs()

    def test_legitimate_and_duplicate_eof_advance_exactly_once(self):
        s = self.session()
        s._handle(('playback', 2, 'ended'))
        s._handle(('playback', 2, 'ended'))
        s.lib.hddvd_play_ended.assert_called_once_with(123)

    def test_queued_old_eof_cannot_end_authored_replacement(self):
        s = self.session()
        s._handle(('playback', 1, 'ended'))
        self.assertTrue(s.playing_clip)
        s.lib.hddvd_play_ended.assert_not_called()
        s._handle(('playback', 2, 'ended'))
        s.lib.hddvd_play_ended.assert_called_once()

    def test_pause_queued_after_eof_cannot_pause_the_next_native_title(self):
        s = self.session()
        s._handle(('playback', 2, 'ended'))
        s._handle(('playback', 2, 'paused', True))
        s.lib.hddvd_set_paused.assert_not_called()

    def test_old_pts_and_pause_are_rejected_but_current_values_reach_native(self):
        s = self.session()
        for name, value in [('pts', 3000000), ('paused', True)]:
            s._handle(('playback', 1, name, value))
        s.lib.hddvd_set_pts.assert_not_called()
        s.lib.hddvd_set_paused.assert_not_called()
        s._handle(('playback', 2, 'pts', 5635))
        s._handle(('playback', 2, 'paused', True))
        s._handle(('playback', 2, 'paused', False))
        s.lib.hddvd_set_pts.assert_called_once_with(123, 5635)
        self.assertEqual([c.args for c in s.lib.hddvd_set_paused.call_args_list], [(123, 1), (123, 0)])

    def test_callback_keeps_its_original_session_and_generation(self):
        e, _ = _unbound()
        old, current = self.session(1), self.session(1)
        context = (old, 1, '/clip/1/old.EVO')
        e.hd = current
        for prop, value in [('time-pos', 99), ('eof-reached', True), ('pause', True)]:
            e._hd_property(context, prop, value)
        self.assertTrue(old.inbox.empty())
        self.assertTrue(current.inbox.empty())
        e.hd = old
        old.generation = 2
        e._hd_property(context, 'eof-reached', True)
        self.assertTrue(old.inbox.empty())

    def test_native_pts_are_not_rebased_and_eof_false_does_not_complete(self):
        e, _ = _unbound()
        e.hd = s = self.session()
        context = (s, 2, '/clip/3/feature.EVO')
        e._hd_property(context, 'time-pos', 20523.753855555555)
        e._hd_property(context, 'eof-reached', False)
        self.assertEqual(s.inbox.get_nowait(), ('playback', 2, 'pts', 1847137847))
        self.assertTrue(s.inbox.empty())

    def observer_engine(self):
        e, _ = _unbound()
        e.player = SimpleNamespace(_event_handle=object())
        e.mpv = Mock()
        e._hd_entries = {}
        e._hd_loaded_entry = 8
        e._hd_restarted_entry = None
        e._hd_observers = {}
        e._hd_observer_serial = 0
        e.hd = self.session()
        context = (e.hd, e.hd.generation, '/clip/8/result.EVO')
        return e, context

    def test_ranged_clip_observes_pts_only_after_playback_restart(self):
        e, context = self.observer_engine()
        e._hd_entries[8] = context
        e._hd_bind(8)

        observe = e.mpv._mpv_observe_property
        self.assertEqual([call.args[2] for call in observe.call_args_list], [b'pause', b'eof-reached'])
        e._hd_restart(8)
        e._hd_restart(8)
        self.assertEqual([call.args[2] for call in observe.call_args_list], [b'pause', b'eof-reached', b'time-pos'])

        pts_context = e._hd_observers[observe.call_args.args[1]]
        e._hd_property(pts_context, 'time-pos', 1074.335811111111)
        self.assertEqual(e.hd.inbox.get_nowait(), ('playback', 2, 'pts', 96690223))

    def test_late_load_reply_after_restart_observes_a_genuine_zero_pts(self):
        e, context = self.observer_engine()
        e._hd_restart(8)
        e.mpv._mpv_observe_property.assert_not_called()
        e._hd_entries[8] = context
        e._hd_bind(8)

        observe = e.mpv._mpv_observe_property
        self.assertEqual([call.args[2] for call in observe.call_args_list], [b'pause', b'eof-reached', b'time-pos'])
        pts_context = e._hd_observers[observe.call_args.args[1]]
        e._hd_property(pts_context, 'time-pos', 0)
        self.assertEqual(e.hd.inbox.get_nowait(), ('playback', 2, 'pts', 0))


class RangeTests(unittest.TestCase):
    def test_evob_range_offsets_and_end_are_preserved(self):
        reads = []
        def read(fh, pos, buf, size):
            reads.append((fh, pos, size))
            ctypes.memmove(buf, b'x' * size, size)
            return size
        session = SimpleNamespace(reads=threading.Condition(), reading=0, files_closed=False)
        clip = Clip(SimpleNamespace(hddvd_file_read=read), 17, 49793024, 49793124, 'fixture.EVO', session)
        self.assertEqual(clip.size, 100)
        self.assertEqual(clip.read(90, 50), b'x' * 10)
        self.assertEqual(clip.read(100, 50), b'')
        self.assertEqual(reads, [(17, 49793024, 2048), (17, 49793024, 2048)])  # whole sectors, same alignment


if __name__ == '__main__':
    unittest.main()
