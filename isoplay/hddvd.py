"""HD DVD discs, menus and all: libhddvd runs the disc's playlist and its HDi applications, mpv plays
the EVOB ranges it asks for, and the graphics plane it draws goes over the video as an mpv overlay.

Every libhddvd call for a session happens on the session's own thread; the Qt and mpv threads only
queue work for it.
"""
import collections
import ctypes
import os
import queue
import sys
import threading
import time
from pathlib import Path

from isoplay import keydb
from isoplay.runtime import MPV_DIR

LIB = {"darwin": "libhddvd-isoplay.dylib", "win32": "hddvd-isoplay.dll"}.get(sys.platform, "libhddvd-isoplay.so")
DEV_LIB = Path.home() / "Developer/libhddvd-isoplay/zig-out/lib" / LIB

# Annex V virtual keys; digits are VK_0-VK_9 ("0"-"9") and the remote's A-D buttons VK_A_BUTTON-VK_D_BUTTON
VK = {"up": 0x26, "down": 0x28, "left": 0x25, "right": 0x27, "select": 0x0D, "back": 0x1B,
      "popup": 0xCE, "menu": 0xCF, "next": 0xC7, "prev": 0xC8, "play": 0xFA, "pause": 0xB3,
      "ff": 0xC1, "fr": 0xC2, "sf": 0xC3, "sr": 0xC4, "step+": 0xC5, "step-": 0xC6,
      "a": 0x70, "b": 0x71, "c": 0x72, "d": 0x73, **{str(d): 0x30 + d for d in range(10)}}

PLAY, BLANK, PAUSE, STOP, AUDIO, SUBTITLE, MIX, SPEED, STEP, ANGLE, KEY, SEEK_REFUSED = range(1, 13)
OVERLAY = 63  # mpv overlay id, the highest, so nothing else isoplay draws covers it
# mpv can't play an EVOB backwards: reverse trick play shows a picture this often, that much further back each time
REWIND_STEP = 0.25
REWIND_CHUNK_MS = 60000  # before what mpv has loaded, the library loads from this much further back
PAUSE_GRACE = 0.3  # seconds a disc has to answer VK_PAUSE before the player pauses anyway
CLOSE_GRACE_MS = 2000  # a closing disc's scripts (its exit handlers saving settings) get this long, then are aborted

ReadFn = ctypes.CFUNCTYPE(ctypes.c_int64, ctypes.c_void_p, ctypes.c_uint64, ctypes.c_void_p, ctypes.c_size_t)
LogFn = ctypes.CFUNCTYPE(None, ctypes.c_void_p, ctypes.c_int, ctypes.c_char_p)


class Options(ctypes.Structure):
    _fields_ = [("path", ctypes.c_char_p), ("read", ReadFn), ("read_ctx", ctypes.c_void_p),
                ("size", ctypes.c_uint64), ("log", LogFn), ("log_ctx", ctypes.c_void_p),
                ("menu_language", ctypes.c_char_p), ("keydb", ctypes.c_char_p),
                ("trust_content", ctypes.c_int), ("no_menus", ctypes.c_int)]


Mix = collections.namedtuple("Mix", "main sub sub_video sub_audio sub_alpha main_gain sub_gain aw ah main_ms sub_ms",
                             defaults=(0, 0))
# A layout change on its way: from where (layouts as Mix has them), starting at stream time t0 (s), over how long (ms)
Move = collections.namedtuple("Move", "t0 main sub main_ms sub_ms")
SUB_AUDIO = (0xC8, 0x98, 0xB8)


def _place(layout, sw, sh, aw, ah, main):
    """(scale w, h, crop x, y, w, h, dest x, y) of a video placed by a changeLayout (compose.place in libhddvd)."""
    if layout is None:
        if not main:
            return sw, sh, 0, 0, sw, sh, (aw - sw) // 2, (ah - sh) // 2
        w, h = round(sw * ah / sh), ah
        if w > aw:
            w, h = aw, round(sh * aw / sw)
        w, h = w & ~1, h & ~1
        return w, h, 0, 0, w, h, (aw - w) // 2 & ~1, (ah - h) // 2 & ~1
    x, y, scale, (cx, cy, cw, ch) = layout
    fw, fh = round(sw * scale), round(sh * scale)
    x0, y0 = min(max(cx, 0), fw), min(max(cy, 0), fh)
    x1, y1 = min(max(cx + cw, 0), fw), min(max(cy + ch, 0), fh)
    if fw <= 0 or fh <= 0 or x1 <= x0 or y1 <= y0:
        return None
    return fw, fh, x0, y0, x1 - x0, y1 - y0, x + x0, y + y0


SEEK_NEAR, SEEK_HOLD = 5000, 15.0  # ms a seek counts as landed within; s before giving up on it


def held(sought, now_ms):
    """A seek's target (ms, when) still stands in for the position: playback hasn't got near it yet."""
    ms, at = sought
    return abs(now_ms - ms) > SEEK_NEAR and time.monotonic() - at < SEEK_HOLD


def _whole(p):
    """A placement showing all of its scaled video: one a move can scale and slide without cropping."""
    return p is not None and p[2] == 0 and p[3] == 0 and p[4] == p[0] and p[5] == p[1]


def _tween(a, b, t0, ms):
    """An expression going from a to b over ms from stream time t0 (lavfi's t), on even values."""
    if a == b:
        return str(b)
    return f"trunc(({a}+({b - a})*clip((t-{t0:.3f})/{ms / 1000:.3f},0,1))/2)*2"


def graph(mix, tracks, aid, live=False, move=None):
    """mpv's lavfi-complex for a clip's picture-in-picture and commentary, or "" when plain playback does.
    `aid`: the main audio track's mpv id. `live`: a graph is already running, so plain playback gets a
    pass-through one: clearing it mid-clip deselects mpv's tracks, which then reports the clip ended.
    `move`: a timed layout change (Move), drawn as the video scaling and sliding there. A change that crops
    at either end lands at once (ponytail: animate the crop too if a disc does that)."""
    video = sorted((t for t in tracks if t.get("type") == "video"), key=lambda t: t.get("src-id") or 0)
    sub_a = next((t for t in tracks if t.get("type") == "audio" and isinstance(t.get("src-id"), int)
                  and (t["src-id"] & 0xF8) in SUB_AUDIO), None)
    main_v = video[0] if video else None
    sub_v = video[1] if len(video) > 1 and mix.sub_video and mix.sub_alpha else None
    sub_a = sub_a if mix.sub_audio and aid else None
    # Main-audio gain alone belongs in mpv's audio filter, not a graph owning video.
    if not main_v or (not live and not move and mix.main is None and not sub_v and not sub_a):
        return ""
    aw, ah = mix.aw, mix.ah
    # ponytail: tracks taken as square-pixel at their coded size; the sub video's luma key is not applied
    size = lambda t: (t.get("demux-w") or aw, t.get("demux-h") or ah)  # noqa: E731
    p = _place(mix.main, *size(main_v), aw, ah, True)
    tw = lambda a, b, ms: _tween(a, b, move.t0, ms)  # noqa: E731
    p0 = _place(move.main, *size(main_v), aw, ah, True) if move and move.main_ms else None
    # The frame is the main video padded out, never drawn over a generated background: the output keeps the
    # EVOB's timestamps, which can be hours in (a background from 0 would hold every frame back until then).
    if _whole(p0) and _whole(p) and p0 != p:
        # moving: scaled each frame and laid over black made from the video itself, which clips what's outside
        ms = move.main_ms
        parts = [f"[vid{main_v['id']}]split[m0][m1]", f"[m0]scale={aw}:{ah},drawbox=c=black:t=fill[bg]",
                 f"[m1]scale=w='{tw(p0[0], p[0], ms)}':h='{tw(p0[1], p[1], ms)}':eval=frame[mv]",
                 f"[bg][mv]overlay=x='{tw(p0[6], p[6], ms)}':y='{tw(p0[7], p[7], ms)}':eof_action=pass[base]"]
    else:
        if p:
            fw, fh, cx, cy, cw, ch, dx, dy = p
            x0, y0 = max(0, -dx), max(0, -dy)  # the part outside the aperture is cut off
            cw, ch = min(cw - x0, aw - dx - x0), min(ch - y0, ah - dy - y0)
            p = (fw, fh, cx + x0, cy + y0, cw, ch, dx + x0, dy + y0) if cw > 0 and ch > 0 else None
        if p:
            fw, fh, cx, cy, cw, ch, dx, dy = p
            parts = [f"[vid{main_v['id']}]scale={fw}:{fh},crop={cw}:{ch}:{cx}:{cy},pad={aw}:{ah}:{dx}:{dy}:black[base]"]
        else:
            parts = [f"[vid{main_v['id']}]scale={aw}:{ah},drawbox=c=black:t=fill[base]"]
    q = _place(mix.sub, *size(sub_v), aw, ah, False) if sub_v else None
    q0 = _place(move.sub, *size(sub_v), aw, ah, False) if sub_v and move and move.sub_ms else None
    if _whole(q0) and _whole(q) and q0 != q:
        ms = move.sub_ms
        parts.append(f"[vid{sub_v['id']}]scale=w='{tw(q0[0], q[0], ms)}':h='{tw(q0[1], q[1], ms)}':eval=frame,"
                     f"format=yuva420p,colorchannelmixer=aa={mix.sub_alpha / 255:.3f}[p]")
        parts.append(f"[base][p]overlay=x='{tw(q0[6], q[6], ms)}':y='{tw(q0[7], q[7], ms)}':eof_action=pass[vo]")
    elif q:
        fw, fh, cx, cy, cw, ch, dx, dy = q
        parts.append(f"[vid{sub_v['id']}]scale={fw}:{fh},crop={cw}:{ch}:{cx}:{cy},format=yuva420p,"
                     f"colorchannelmixer=aa={mix.sub_alpha / 255:.3f}[p]")
        parts.append(f"[base][p]overlay={dx}:{dy}:eof_action=pass[vo]")
    else:
        parts.append("[base]null[vo]")
    if sub_a:  # set only with aid
        parts.append(f"[aid{aid}]volume={mix.main_gain:.4f}[a0]")
        parts.append(f"[aid{sub_a['id']}]volume={mix.sub_gain:.4f}[a1]")
        parts.append("[a0][a1]amix=inputs=2:normalize=0:duration=first[ao]")
    elif aid:
        parts.append(f"[aid{aid}]volume={mix.main_gain:.4f}[ao]")
    return ";".join(parts)


class Layout(ctypes.Structure):
    _fields_ = [("x", ctypes.c_int), ("y", ctypes.c_int), ("scale_n", ctypes.c_int), ("scale_d", ctypes.c_int),
                ("crop", ctypes.c_int * 4)]


class Out(ctypes.Structure):
    _fields_ = [("kind", ctypes.c_int), ("evob", ctypes.c_char * 64), ("start", ctypes.c_uint64),
                ("end", ctypes.c_uint64), ("pts", ctypes.c_uint64), ("time", ctypes.c_uint64),
                ("value", ctypes.c_int), ("main", Layout), ("sub", Layout), ("sub_alpha", ctypes.c_int),
                ("main_gain", ctypes.c_float), ("sub_gain", ctypes.c_float),
                ("main_ms", ctypes.c_int), ("sub_ms", ctypes.c_int)]  # 0 from a library before them: at once


class Track(ctypes.Structure):
    _fields_ = [("kind", ctypes.c_int), ("stream", ctypes.c_int), ("lang", ctypes.c_char * 4),
                ("description", ctypes.c_char * 64)]


class Info(ctypes.Structure):
    _fields_ = [("title", ctypes.c_int), ("titles", ctypes.c_int), ("time", ctypes.c_uint64),
                ("duration", ctypes.c_uint64), ("fps", ctypes.c_int), ("chapter", ctypes.c_int),
                ("chapters", ctypes.c_int), ("width", ctypes.c_int), ("height", ctypes.c_int),
                ("stopped", ctypes.c_int)]


_lib = None
problem = None  # why the library would not load, for the diagnostics


def library():
    """libhddvd, or None if it isn't there: HD DVDs then play their main title as before."""
    global _lib, problem
    if _lib is None:
        candidates = [os.environ.get("HDDVD_LIB"), str(MPV_DIR / LIB), str(DEV_LIB)]
        path = next((c for c in candidates if c and os.path.exists(c)), None)
        if not path:
            _lib = False
            return None
        try:
            lib = ctypes.CDLL(path)
        except OSError as e:  # e.g. Windows N without Media Foundation, which the Windows build imports
            problem = str(e)
            print(f"[isoplay] HD DVD library unusable: {e}", file=sys.stderr, flush=True)
            _lib = False
            return None
        h, p = ctypes.c_void_p, ctypes.POINTER
        for name, res, args in (
                ("hddvd_probe", ctypes.c_int, [p(Options)]),
                ("hddvd_open", h, [p(Options)]),
                ("hddvd_close", None, [h]),
                ("hddvd_step", ctypes.c_int, [h]),
                ("hddvd_next_due", ctypes.c_int64, [h]),
                ("hddvd_render", ctypes.c_int, [h, ctypes.c_void_p, ctypes.c_size_t]),
                ("hddvd_take", ctypes.c_int, [h, p(Out)]),
                ("hddvd_info", None, [h, p(Info)]),
                ("hddvd_set_pts", None, [h, ctypes.c_uint64]),
                ("hddvd_play_ended", None, [h]),
                ("hddvd_set_paused", None, [h, ctypes.c_int]),
                ("hddvd_set_volume", None, [h, ctypes.c_float, ctypes.c_int]),
                ("hddvd_chapter_begin", ctypes.c_int64, [h, ctypes.c_int]),
                ("hddvd_play_title", None, [h, ctypes.c_int, ctypes.c_uint64]),
                ("hddvd_seek", None, [h, ctypes.c_uint64]),
                ("hddvd_key", None, [h, ctypes.c_int]),
                ("hddvd_mouse", None, [h, ctypes.c_int, ctypes.c_int, ctypes.c_int]),
                ("hddvd_file_open", h, [h, ctypes.c_char_p]),
                ("hddvd_file_size", ctypes.c_uint64, [h]),
                ("hddvd_file_read", ctypes.c_int64, [h, ctypes.c_uint64, ctypes.c_void_p, ctypes.c_size_t]),
                ("hddvd_file_close", None, [h])):
            fn = getattr(lib, name)
            fn.restype, fn.argtypes = res, args
        if hasattr(lib, "hddvd_tracks"):  # libhddvd after 0.3.0
            lib.hddvd_tracks.restype, lib.hddvd_tracks.argtypes = ctypes.c_int, [h, p(Track), ctypes.c_int]
            lib.hddvd_select.restype, lib.hddvd_select.argtypes = None, [h, ctypes.c_int, ctypes.c_int]
        if hasattr(lib, "hddvd_interrupt"):
            lib.hddvd_interrupt.restype, lib.hddvd_interrupt.argtypes = None, [h, ctypes.c_int]
        if hasattr(lib, "hddvd_can_seek"):  # libhddvd after 0.4.1
            lib.hddvd_can_seek.restype, lib.hddvd_can_seek.argtypes = ctypes.c_int, [h]
        if hasattr(lib, "hddvd_user_seek"):  # libhddvd after 0.4.2
            lib.hddvd_user_seek.restype, lib.hddvd_user_seek.argtypes = None, [h, ctypes.c_uint64]
        _lib = lib
    return _lib or None


def _reader(image):
    """A ReadFn over image.read(pos, n), kept alive by the caller."""
    prefetch = getattr(image, "prefetch", None)
    scanned = [None]  # end of the last read: a scan runs sector by sector, so read ahead along it

    def read(_ctx, offset, buf, size):
        try:
            if prefetch and (size >= 1 << 16 or offset == scanned[0]):
                prefetch(offset)
            data = image.read(offset, size)
        except Exception:  # noqa: BLE001 - a dropped link: the disc read fails, not the app
            return -1
        scanned[0] = offset + len(data)
        ctypes.memmove(buf, data, len(data))
        return len(data)
    return ReadFn(read)


def _options(source, log=None):
    """(Options, keep-alive refs) for a path or an object with read(pos, n) and size."""
    o = Options()
    refs = []
    if isinstance(source, (str, Path)):
        o.path = os.fsencode(str(source))
    else:
        refs.append(_reader(source))
        o.read, o.size = refs[-1], source.size
    installed = keydb.folder() / "KEYDB.cfg"
    if installed.is_file():  # the one the app installs; on the Mac libhddvd's own default is ~/.config/aacs
        o.keydb = os.fsencode(str(installed))
    if log:
        refs.append(LogFn(lambda _c, level, msg: log(level, msg.decode("utf-8", "replace"))))
        o.log = refs[-1]
    return o, refs


def probe(source):
    """1 for Advanced Content, 2 for Standard Content only, 0 for no HD DVD (or no libhddvd)."""
    lib = library()
    if not lib:
        return 0
    o, _refs = _options(source)
    return lib.hddvd_probe(ctypes.byref(o))


SECTOR = 2048


def dvd_lpcm(data):
    """EVOB packs with HD DVD LPCM rewritten as DVD LPCM, which FFmpeg reads. HD DVD's header has two bytes more,
    which FFmpeg would play as a sample in every packet (a crackle): PES stuffing takes their place."""
    out = None
    for at in range(0, len(data) - SECTOR + 1, SECTOR):
        p = at + 14 + (data[at + 13] & 7)
        if data[p:p + 4] != b"\x00\x00\x01\xbd":
            continue
        sub = p + 9 + data[p + 8]
        if not 0xA0 <= data[sub] <= 0xA7 or int.from_bytes(data[sub + 2:sub + 4], "big") < 6:
            continue  # a pointer under 6 leaves no room for the two bytes: DVD's layout already
        out = out if out is not None else bytearray(data)
        out[sub + 2:sub + 9] = out[sub:sub + 7]  # id, frames, pointer and the three bytes DVD has
        out[sub:sub + 2] = b"\xff\xff"
        out[p + 8] += 2
        out[sub + 4:sub + 6] = (int.from_bytes(out[sub + 4:sub + 6], "big") - 2).to_bytes(2, "big")
    return bytes(out) if out is not None else data


class Clip:
    """Bytes [start, end) of an EVOB, read through libhddvd (which decrypts) and served to mpv."""

    def __init__(self, lib, fh, start, end, name, session):
        self.lib, self.fh, self.start, self.name, self.session = lib, fh, start, name, session
        self.size = max(0, end - start)
        self.buf = ctypes.create_string_buffer(1 << 20)
        self.lock = threading.Lock()

    def read(self, pos, size):
        size = max(0, min(size, self.size - pos, len(self.buf) - 2 * SECTOR))
        lead = (self.start + pos) % SECTOR  # whole packs, so each is rewritten the same whatever the read
        s = self.session
        with self.lock:
            with s.reads:  # the session frees fh on close: never while a read is in it
                if s.files_closed:
                    return b""
                s.reading += 1
            try:
                n = self.lib.hddvd_file_read(self.fh, self.start + pos - lead, self.buf, -(-(lead + size) // SECTOR) * SECTOR)
                return dvd_lpcm(self.buf.raw[:max(0, n)])[lead:lead + size]
            finally:
                with s.reads:
                    s.reading -= 1
                    s.reads.notify_all()

    def close(self):
        pass


class Router:
    """The served view: /clip/<n>/<name> is the n-th clip libhddvd asked for."""

    size = 0
    discs, disc_root, kind = (), None, "hddvd"

    def __init__(self):
        self.clips = {}

    def route(self, path):
        parts = path.strip("/").split("/")
        if len(parts) >= 2 and parts[0] == "clip" and parts[1].isdigit():
            return self.clips.get(int(parts[1]))
        return None

    def close(self):
        pass


class _Gate:
    """The player as a session sees it: once detached, what it still asks is dropped,
    and a call already under way finishes before detach returns."""

    def __init__(self, engine):
        self.engine, self.lock = engine, threading.Lock()

    def __getattr__(self, name):
        def call(*a, **k):
            with self.lock:
                if self.engine:
                    return getattr(self.engine, name)(*a, **k)
        return call

    def detach(self):
        got = self.lock.acquire(timeout=1)  # an overlay-add waits on mpv's core, which may itself be busy
        engine, self.engine = self.engine, None
        if got:
            self.lock.release()
        return engine


class HdDvd:
    """One disc's session, driving the mpv engine it belongs to."""

    closing = None  # the last closed session's thread, still in libhddvd until it ends

    @classmethod
    def wait_closed(cls):
        if cls.closing:
            cls.closing.join(5)

    def __init__(self, engine, served, source, menus=True):
        # No libhddvd call here: opening a remote disc reads it sector by sector and can take
        # tens of seconds, and this runs on the caller's (the UI's) thread. The session thread
        # opens it (_open); until then the defaults below say nothing is playing yet.
        self.engine, self.served, self.menus = _Gate(engine), served, menus
        self.lib = library()
        self.log = engine.log
        self.error = None
        self._source, self.h, self._refs = source, None, []
        self.router = Router()
        served.view = self.router
        self.files = {}
        # mpv's server threads read clips until close; clips read side by side, close waits for them all
        self.reads, self.reading, self.files_closed = threading.Condition(), 0, False
        self.serial = 0
        self.generation = 0
        self.width, self.height = 1920, 1080
        self.stride = self.width * 4
        self.plane = ctypes.create_string_buffer(self.stride * self.height)
        self.visible = self.drawn = self.takes_mouse = False
        self.can_seek = True  # false while the disc forbids seeking (a warning it plays first)
        self.rect = None
        self.fps = 60
        self._info = Info()
        self.chapter_ms, self._chapters_of = [], None  # chapter starts, and the (chapters, duration) they belong to
        self.inbox = queue.Queue()
        self.pts = None
        self.sought = None  # (ms, when) of the last seek
        self.playing_clip = False
        self.range = None  # (title ms, stream s) where what mpv has loaded begins: mpv seeks back to there
        self.speed = 1.0  # trick play: the speed the player plays at, negative backwards
        self.pause_due = None  # when a pause the disc was asked for is made here, if the disc hasn't
        self.rewind, self.rewind_pos, self.rewind_at = 0.0, None, 0.0  # reverse speed, title ms shown, next step
        self.rewind_load = None  # title ms a rewind's earlier load opens at, rather than where the load begins
        self.aid = self.sid = None
        self.angle = 1
        self.streams = {}  # (AUDIO or SUBTITLE, stream number): (language code, the disc's description)
        self.running = True
        self.h_lock, self.h_open = threading.Lock(), True  # hddvd_interrupt comes from another thread: never after close
        self.thread = threading.Thread(target=self._run, name="hddvd", daemon=True)
        self.thread.start()

    def _log(self, level, msg):
        if level == 1 and not self.error:
            self.error = msg.split("\n\nSee ")[0]  # the reason, for the user; the link is for the log
        self.log.append(f"[hddvd {level}] {msg}")
        if os.environ.get("ISOPLAY_DEBUG"):
            print(f"[hddvd {level}] {msg}", file=sys.stderr, flush=True)

    # --- what the app and mpv ask, from any thread ---------------------------------------------------

    def post(self, *call):
        self.inbox.put(call)

    def key(self, name):
        if name in VK:
            self.post("key", VK[name])

    def mouse(self, nx, ny, kind):
        self.post("mouse", kind, int(nx * self.width), int(ny * self.height))

    def asks_disc(self):
        """The library offers arrows and seeks to the disc, and hands back what it makes no use of."""
        return hasattr(self.lib, "hddvd_user_seek")

    def seek_ms(self, ms):
        self.sought = (max(0, int(ms)), time.monotonic())
        self.rewind_pos = self.rewind_load = None  # a rewind carries on from where the seek lands
        self.post("seek", max(0, int(ms * self.fps / 1000)))

    def chapter_step(self, d):
        """The remote's skip keys; with no menus running, the chapter list itself."""
        if self.menus:
            self.key("next" if d > 0 else "prev")
        else:
            self.post("chapter", d)

    def toggle_pause(self, paused):
        """Pause always pauses, even where the disc's menu ignores the key; the disc still gets it (its own
        pause screen, games' options) and pauses by its answer. Pausing here at once raced that answer: the
        player's pause reached the disc first, and its VK_PAUSE then resumed."""
        if not paused and self.menus:
            self.key("pause")
            self.pause_due = time.monotonic() + PAUSE_GRACE
            return
        self.pause_due = None
        self.engine.hd_pause(not paused)

    def _pause_unanswered(self):
        if self.pause_due and time.monotonic() >= self.pause_due:
            self.pause_due = None
            if not self.engine.paused():
                self.engine.hd_pause(True)

    def set_volume(self, volume, muted):
        self.post("volume", volume, muted)

    def info(self):
        info = Info()
        self.lib.hddvd_info(self.h, ctypes.byref(info))
        return info

    def time_ms(self):
        if self.rewind and self.rewind_pos is not None:  # where the rewind has got to, even while a load opens
            return int(self.rewind_pos)
        i = self._info
        now = int(i.time * 1000 / (i.fps or 60))
        # Until mpv shows the new clip it still reports the old position (or 0), and the session's time follows it:
        # a second skip would start from there. Over a slow link the clip takes seconds to open.
        if self.sought and held(self.sought, now):
            return self.sought[0]
        self.sought = None
        return now

    def length_ms(self):
        i = self._info
        return int(i.duration * 1000 / (i.fps or 60))

    def close(self):
        """Returns at once: the thread winds down on its own (a disc script, a clip read can hold it for seconds),
        cut off from the player first so nothing it draws or loads on the way out lands on the next file. A disc
        script that never returns would hold it for good: the library aborts scripts after CLOSE_GRACE_MS."""
        with self.h_lock:
            if self.h and self.h_open and hasattr(self.lib, "hddvd_interrupt"):
                self.lib.hddvd_interrupt(self.h, CLOSE_GRACE_MS)
        self.running = False
        self.generation = getattr(self, "generation", 0) + 1
        self.inbox.put(None)
        HdDvd.closing = self.thread
        self.engine.detach().hd_overlay_remove(OVERLAY)

    # --- the session thread ------------------------------------------------------------------------

    def _open(self):
        """Open the disc, on this thread: wait out any closing session, then let libhddvd read its
        filesystem and playlists. A failure goes to the app as an event, as an OSError from the
        constructor once did (the encrypted-disc key prompt keys off its wording)."""
        self.wait_closed()  # one libhddvd session at a time
        if not self.lib:
            self.engine._emit("hddvd-error:This HD DVD library is unavailable")
            return False
        o, self._refs = _options(self._source, self._log)
        o.no_menus = int(not self.menus)
        self.h = self.lib.hddvd_open(ctypes.byref(o))
        if not self.h:
            self.engine._emit("hddvd-error:" + (self.error or "This HD DVD wouldn't open"))
            return False
        info = self._info = self.info()
        self.width, self.height = info.width or 1920, info.height or 1080
        self.stride = self.width * 4
        self.plane = ctypes.create_string_buffer(self.stride * self.height)
        self.fps = info.fps or 60
        return True

    def _run(self):
        lib, h = self.lib, None
        try:
            if not self._open():
                return
            h = self.h
            if not self.running:
                return
            while self.running:
                for call in self._drain():
                    self._handle(call)
                if lib.hddvd_step(h):
                    self._draw()
                self._outs()
                self._pause_unanswered()
                if self.rewind:
                    self._rewind()
                info = self._info = self.info()
                if hasattr(lib, "hddvd_can_seek"):
                    self.can_seek = bool(lib.hddvd_can_seek(h))
                if (info.chapters, info.duration) != self._chapters_of:
                    self._chapters_of = info.chapters, info.duration
                    begins = (lib.hddvd_chapter_begin(h, n) for n in range(info.chapters))
                    self.chapter_ms = [b * 1000 // (info.fps or 60) for b in begins if b >= 0]
                wait = min(lib.hddvd_next_due(h) / 1e6, 0.02)
                try:
                    call = self.inbox.get(timeout=max(wait, 0.001))
                except queue.Empty:
                    continue
                if call is None:
                    break
                self._handle(call)
        except Exception as e:  # noqa: BLE001 - a dead session must say so, not leave the app spinning on it
            self.log.append(f"[hddvd] session ended: {e!r}")
            if self.running:
                self.engine._emit("hddvd-error:" + (self.error or "This HD DVD wouldn't play"))
        finally:
            if h or self.h:  # self.h covers a failure between opening and the loop taking it
                self._remove_overlay()
                self._close_files()
                with self.h_lock:
                    self.h_open = False
                lib.hddvd_close(h or self.h)

    def _close_files(self):
        with self.reads:
            self.files_closed = True
            self.reads.wait_for(lambda: self.reading == 0)
            for fh in self.files.values():
                self.lib.hddvd_file_close(fh)

    def _speed(self, x):
        self.speed = x
        if x >= 0:  # a faster rewind carries on from where the last one got to
            self.rewind_pos = None
        self.rewind = max(0.0, -x)
        self.engine.hd_speed(x)

    def _rewind(self):
        """A step of reverse trick play: the picture REWIND_STEP of play further back, found by mpv in what it
        has loaded; before that, the library loads from further back and the next step seeks into it. At the
        title's start it plays on, as a player does."""
        now = time.monotonic()
        if now < self.rewind_at or not self.range or not self.engine.hd_ready():
            return
        self.rewind_at = now + REWIND_STEP
        if self.rewind_pos is None:
            self.rewind_pos = self.time_ms()
        self.rewind_pos -= self.rewind * REWIND_STEP * 1000
        if self.rewind_pos <= 0:
            self.lib.hddvd_seek(self.h, 0)
            if self.menus:
                self.rewind = 0.0
                self.lib.hddvd_key(self.h, VK["play"])  # the disc's own play state follows, and sends the speed
            else:
                self._speed(1.0)
            return
        since, pts = self.range
        if self.rewind_pos >= since:
            # slow and 2x steps are shorter than a GOP: exact, or they'd keep landing on the same keyframe
            self.engine.hd_seek_pts(pts + (self.rewind_pos - since) / 1000, exact=self.rewind <= 2)
        else:
            self.range, self.rewind_load = None, self.rewind_pos  # until the load arrives, which opens here
            self.lib.hddvd_seek(self.h, int(max(0.0, self.rewind_pos - REWIND_CHUNK_MS) * self.fps / 1000))

    def _drain(self):
        calls = []
        while True:
            try:
                call = self.inbox.get_nowait()
            except queue.Empty:
                return calls
            if call is None:
                self.running = False
                return calls
            calls.append(call)

    def _handle(self, call):
        lib, h = self.lib, self.h
        if call[0] == "playback":
            if call[1] != self.generation or not self.running:
                return
            call = call[2:]
        what = call[0]
        if what == "key":
            lib.hddvd_key(h, call[1])
        elif what == "select":
            lib.hddvd_select(h, call[1], call[2])
        elif what == "mouse":
            lib.hddvd_mouse(h, call[1], call[2], call[3])
        elif what == "pts":
            if self.playing_clip:
                lib.hddvd_set_pts(h, call[1])
        elif what == "ended":
            if self.playing_clip:
                self.playing_clip = False
                # play_ended can select the next native title immediately,
                # before _outs issues its PLAY. Retire this generation now so
                # queued pause/PTS messages cannot affect that new title.
                self.generation += 1
                lib.hddvd_play_ended(h)
        elif what == "paused":
            lib.hddvd_set_paused(h, int(call[1]))
        elif what == "seek":
            (lib.hddvd_user_seek if self.asks_disc() else lib.hddvd_seek)(h, call[1])
        elif what == "volume":
            lib.hddvd_set_volume(h, call[1], int(call[2]))
        elif what == "chapter":
            info = self.info()
            n = info.chapter - 1 + call[1]  # chapter is 1-based, 0 before the first
            if call[1] < 0 and info.chapter > 0:
                begin = lib.hddvd_chapter_begin(h, info.chapter - 1)
                if begin >= 0 and info.time - begin > info.fps:
                    n = info.chapter - 1  # back to this chapter's start first
            begin = lib.hddvd_chapter_begin(h, max(0, n))
            if begin >= 0:
                lib.hddvd_seek(h, begin)
        elif what == "trick":  # no menus to take the remote's keys: its speed lists, then normal speed
            speeds = {"ff": (2, 4, 8, 16), "sf": (0.5, 0.25), "fr": (-2, -4, -8, -16), "sr": (-0.5, -0.25)}
            cycle = speeds.get(call[1], ())
            i = cycle.index(self.speed) + 1 if self.speed in cycle else 0
            self._speed(cycle[i] if i < len(cycle) else 1.0)
        elif what == "rect":
            self.rect = call[1]
            if self.drawn:
                self._draw()

    def _outs(self):
        out = Out()
        while self.lib.hddvd_take(self.h, ctypes.byref(out)):
            if out.kind == PLAY:
                since, pts = out.time * 1000 / self.fps, out.pts / 90000
                at = pts + (self.rewind_load - since) / 1000 if self.rewind_load is not None and self.rewind_load > since else None
                self.rewind_load = None
                self._play(out.evob.decode(), out.start, out.end, at)
                self.range = (since, pts)
            elif out.kind == BLANK:
                self.generation += 1
                self.playing_clip = False
                self.range = None
                self.engine.hd_load(f"av://lavfi:color=c=black:s={self.width}x{self.height}:r=24")
            elif out.kind == PAUSE:
                self.engine.hd_pause(bool(out.value))
            elif out.kind == STOP:
                self.generation += 1
                self.playing_clip = False
                self.engine.hd_stopped()
            elif out.kind == AUDIO:
                self._log(3, f"audio stream {out.value}")
                self.aid = out.value
                self.engine.hd_audio(out.value)
            elif out.kind == SUBTITLE:
                self._log(3, f"subtitle stream {out.value}")
                self.sid = out.value
                self.engine.hd_subtitle(out.value)
            elif out.kind == ANGLE:
                self.angle = out.value
            elif out.kind == SPEED:
                self._speed(out.value / 1000)
            elif out.kind == STEP:
                self.engine.step_frame(out.value)
            elif out.kind == KEY:
                if not self.visible:  # over a menu an arrow with nowhere to go does nothing
                    self.engine._emit(f"hddvd-key:{out.value}")
            elif out.kind == SEEK_REFUSED:
                self.sought = None
                self.engine._emit("hddvd-seek-refused")
            elif out.kind == MIX:
                lay = lambda o: (o.x, o.y, o.scale_n / o.scale_d, tuple(o.crop)) if o.scale_d else None  # noqa: E731
                self.engine.hd_mix(Mix(lay(out.main), lay(out.sub), bool(out.value & 1), bool(out.value & 2),
                                       out.sub_alpha, out.main_gain, out.sub_gain, self.width, self.height,
                                       max(0, out.main_ms), max(0, out.sub_ms)))

    def _play(self, evob, start, end, at=None):
        fh = self.files.get(evob)
        if fh is None:
            fh = self.files[evob] = self.lib.hddvd_file_open(self.h, f"HVDVD_TS/{evob}".encode())
        if not fh:
            self._log(1, f"cannot open {evob}")
            self.lib.hddvd_play_ended(self.h)
            return
        self.serial += 1
        self.generation += 1
        self.router.clips = {self.serial: Clip(self.lib, fh, start, end, evob, self)}
        self.playing_clip = True
        url = self.served.mrl.rpartition("/")[0] + f"/clip/{self.serial}/{evob}"
        self.engine.hd_load(url, at)
        if hasattr(self.lib, "hddvd_tracks"):
            buf = (Track * 64)()
            n = self.lib.hddvd_tracks(self.h, buf, 64)
            self.streams = {(t.kind, t.stream): (t.lang.decode("ascii", "replace"),
                                                 t.description.decode("utf-8", "replace")) for t in buf[:n]}

    # --- the graphics plane --------------------------------------------------------------------------

    def _draw(self):
        shown = self.lib.hddvd_render(self.h, self.plane, self.stride)
        self.visible = bool(shown & 2)  # a menu, which takes the arrow keys; a subtitle alone doesn't
        self.drawn = bool(shown & 1)
        self.takes_mouse = bool(shown & 4)  # the disc's script enabled its cursor; a keyboard-only menu leaves the mouse to us
        if not self.drawn:
            self._remove_overlay()
            return
        if not self.rect:
            return
        x, y, w, h = self.rect
        self.engine.hd_overlay(OVERLAY, x, y, ctypes.addressof(self.plane), self.width, self.height, self.stride, w, h)

    def _remove_overlay(self):
        self.engine.hd_overlay_remove(OVERLAY)
