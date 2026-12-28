"""The playback engine: libmpv 0.42+, patched by tools/build_mpv.py to open disc images over a
stream, so disc menus play from isoplay's loopback URL and take the mouse.

Video is drawn by MpvRenderContext into a QOpenGLWidget, so it is an ordinary Qt widget and
mouse events reach it. Menu positions go to discnav normalized 0..1 against the drawn picture;
the `mouse` command's mouse-pos is in OSD units, so pixels would misland.
"""
import collections
import ctypes
import ctypes.util
import locale
import os
import queue
import re
import sys
import tempfile
import threading
import time
import urllib.parse

from PySide6.QtCore import QPoint, Qt, Signal
from PySide6.QtGui import QOpenGLContext
from PySide6.QtOpenGLWidgets import QOpenGLWidget

from isoplay import bluray, hddvd
from isoplay.media import UA


LIBMPV = ("/opt/homebrew/lib/libmpv.2.dylib", "/usr/local/lib/libmpv.2.dylib")  # ctypes misses Homebrew


def binding():
    """python-mpv, loaded against LIBMPV_PATH or the first libmpv found; python-mpv itself only
    asks ctypes.util.find_library, so the path is lent to that for the import."""
    found = (os.environ.get("LIBMPV_PATH") or ctypes.util.find_library("mpv")
             or next((c for c in LIBMPV if os.path.exists(c)), None))
    search = ctypes.util.find_library
    if found:
        ctypes.util.find_library = lambda name: found if "mpv" in name else search(name)
    try:
        import mpv
    except OSError as e:
        cause = f": {e.__cause__}" if e.__cause__ else ""  # PyInstaller hides the loader's reason here
        raise SystemExit(f"the mpv engine can't load libmpv ({e}{cause}); set LIBMPV_PATH") from e
    finally:
        ctypes.util.find_library = search
    return mpv


def end_to_event(reason):
    """Map an end-file reason onto isoplay's event names (MpvEventEndFile: 0 EOF, 4 ERROR;
    RESTARTED/QUIT/ABORTED keep quiet)."""
    return {0: "end", 4: "error"}.get(reason)


# ISO 639 codes (mpv reports 3-letter bibliographic, sometimes 2-letter) to the names a
# track menu shows.
LANGS = {
    "eng": "English", "en": "English",
    "fra": "French", "fre": "French", "fr": "French",
    "deu": "German", "ger": "German", "de": "German",
    "ita": "Italian", "it": "Italian",
    "spa": "Spanish", "es": "Spanish",
    "por": "Portuguese", "pt": "Portuguese",
    "nld": "Dutch", "dut": "Dutch", "nl": "Dutch",
    "ces": "Czech", "cze": "Czech", "cs": "Czech",
    "slk": "Slovak", "slo": "Slovak", "sk": "Slovak",
    "pol": "Polish", "pl": "Polish",
    "rus": "Russian", "ru": "Russian",
    "ukr": "Ukrainian", "uk": "Ukrainian",
    "bul": "Bulgarian", "bg": "Bulgarian",
    "hrv": "Croatian", "hr": "Croatian",
    "srp": "Serbian", "sr": "Serbian",
    "ell": "Greek", "gre": "Greek", "el": "Greek",
    "hun": "Hungarian", "hu": "Hungarian",
    "ron": "Romanian", "rum": "Romanian", "ro": "Romanian",
    "zho": "Chinese", "chi": "Chinese", "zh": "Chinese",
    "yue": "Cantonese",
    "kor": "Korean", "ko": "Korean",
    "jpn": "Japanese", "ja": "Japanese",
    "ara": "Arabic", "ar": "Arabic",
    "heb": "Hebrew", "he": "Hebrew",
    "dan": "Danish", "da": "Danish",
    "fin": "Finnish", "fi": "Finnish", "isl": "Icelandic", "ice": "Icelandic", "is": "Icelandic",
    "nor": "Norwegian", "no": "Norwegian", "nob": "Norwegian", "nno": "Norwegian",
    "swe": "Swedish", "sv": "Swedish",
    "tur": "Turkish", "tr": "Turkish",
    "hin": "Hindi", "hi": "Hindi",
    "tha": "Thai", "th": "Thai",
    "vie": "Vietnamese", "vi": "Vietnamese",
    "ind": "Indonesian", "id": "Indonesian",
    "msa": "Malay", "may": "Malay", "ms": "Malay",
    "cat": "Catalan", "ca": "Catalan",
    "eus": "Basque", "eu": "Basque",
    "glg": "Galician", "gl": "Galician",
}

# FFmpeg codec names to the words on the box: what mpv reports, not what people read.
CODECS = {
    "truehd": "TrueHD", "mlp": "MLP",
    "ac3": "AC-3", "eac3": "E-AC-3",
    "dts": "DTS", "dca": "DTS",
    "aac": "AAC", "mp3": "MP3", "mp2": "MP2",
    "flac": "FLAC", "opus": "Opus", "vorbis": "Vorbis",
    "pcm_bluray": "PCM",
    "hdmv_pgs_subtitle": "PGS", "pgssub": "PGS",
    "dvd_subtitle": "VobSub", "vobsub": "VobSub",
    "dvb_subtitle": "DVB", "xsub": "XSUB",
    "subrip": "SubRip", "ass": "ASS", "ssa": "SSA",
    "webvtt": "WebVTT", "mov_text": "TX3G", "eia_608": "EIA-608",
}


def track_label(item):
    """One line for the track menu: title, language name and friendly codec."""
    title = (item.get("title") or "").strip()
    lang = LANGS.get((item.get("lang") or "").lower(), item.get("lang") or "")
    codec = CODECS.get((item.get("codec") or "").lower(), item.get("codec") or "")
    label = " · ".join(p for p in (title, lang) if p)
    if codec:
        label = f"{label} ({codec})" if label else codec
    return label


def track_entries(track_list, kind, selected):
    """([(tid, label)], current_tid) for audio or subtitle tracks, Off first. Discs often list a
    language twice, so repeats are numbered from their second showing; a track with neither a name nor a
    language (a Video CD's, a CVD's) is called by its place: Audio 1, Audio 2."""
    items = [t for t in track_list or () if t.get("type") == kind]
    rows = [(-1, "Off")]
    seen = {}
    for n, t in enumerate(items, 1):
        unnamed = not (t.get("title") or "").strip() and not t.get("lang")
        label = track_label({**t, "title": f"{'Audio' if kind == 'audio' else 'Subtitles'} {n}"} if unnamed else t)
        seen[label] = seen.get(label, 0) + 1
        if seen[label] > 1:
            label = f"{label} ({seen[label]})"
        rows.append((t["id"], label))
    current = next((t["id"] for t in items if t.get("selected")), selected)
    return rows, current


HD_MAIN_AUDIO = (0xC0, 0x88, 0xB0, 0xA0, 0x80)  # main audio sub_stream_ids (& 0xF8) of an EVOB; 0xC8... are sub audio


def hd_main_audio(sid):
    return isinstance(sid, int) and (sid & 0xF8) in HD_MAIN_AUDIO


# Set one at a time after construction, so a libmpv missing one still starts. Discs arrive over
# the loopback proxy and plain videos straight over https.
OPTIONS = {
    "osc": "no",  # only exists in builds with Lua
    # mpv's default list minus vc1: GPU VC-1 decoding (d3d11va) speckles dark frames on Windows, and
    # VC-1 (every HD DVD, many Blu-rays) is light in software, which is all the Mac ever does with it
    "hwdec-codecs": "h264,hevc,vp8,vp9,av1,prores,prores_raw,ffv1,dpx,apv",
    "cache": "yes",  # always keep a demuxer cache, even for inputs mpv deems local
    "demuxer-readahead-secs": "10",  # headroom past the play head (default 1); seeks stall less
    "stream-buffer-size": "1048576",  # fewer round trips per megabyte (default 128 KiB)
    "network-timeout": "30",  # idle seconds before a dead socket errors (the open deadline is 45)
    "curl-connect-timeout": "15",
    "curl-max-retries": "8",  # resumes at the next missing byte after a drop or an HTTP/2 reset
    "curl-max-request-size": str(16 << 20),  # hosts that throttle one long-lived connection
    "force-seekable": "yes",  # hosts that omit Accept-Ranges still honor Range on GET
    "volume-max": "150",  # default 130; the volume slider goes to 150
}


# app key names that mpv's discnav spells differently: prev is its back (Escape on DVD, popup on Blu-ray),
# and the remote's A-D are Blu-ray's colour keys
DISCNAV = {"back": "prev", "a": "red", "b": "green", "c": "yellow", "d": "blue"}

# Polled by the app every tick. Read from values mpv pushes, never by asking it: a get blocks
# until mpv's core is free, and a disc seek over a slow link holds the core for seconds.
STATE = ("time-pos", "duration", "percent-pos", "core-idle", "pause", "mute", "disc-menu-active", "disc-buttons-active",
         "disc-seek-prohibited", "seeking",
         "chapters", "chapter", "chapter-list", "track-list", "aid", "sid", "playlist-count", "video-params",
         "demuxer-cache-state", "idle-active")
# Pushed only while the statistics overlay shows: avsync alone changes with every frame
STATS = ("audio-params", "video-out-params", "container-fps", "display-fps", "video-bitrate", "audio-bitrate",
         "avsync", "frame-drop-count", "decoder-frame-drop-count", "playlist-pos", "hwdec-current")
FILM_MS = 40 * 60_000  # an HD DVD title at least this long is a film (or an episode), not a game
CAPTION = 1  # osd-overlay id of an audio-only file's name and track number
SPDIF = "ac3,eac3,dts,dts-hd,truehd"
USERINFO = re.compile(r"(://)[^/\s@]+@")
LOG_FILE = os.path.join(tempfile.gettempdir(), "isoplay-mpv.log")  # mpv and libbluray, in ISOPLAY_DEBUG=verbose


class MpvEngine:
    _fit = "fit"
    _dvd = _graphics = False
    _subs = ()  # subtitle files to add once the track list arrives (a Video CD's harvested subtitles)
    _volume = 100
    _sid = "auto"  # what set_languages chose: every file starts from it
    _sought = None  # (ms, when) of a seek mpv hasn't landed yet
    _stats = False  # STATS observed

    def __init__(self):
        self.mpv = binding()
        self.log = collections.deque(maxlen=500)
        debug = os.environ.get("ISOPLAY_DEBUG")
        disc_error = None

        def log(level, prefix, text):
            self.log.append(f"[{level}] {prefix}: {text.rstrip()}")
            if debug:
                print(f"[mpv {level} {prefix}] {text.strip()}", flush=True)

        if debug == "verbose":  # libbluray's own trace, BD-J xlets included: CRIT|BLURAY|HDMV|BDJ
            os.environ.setdefault("BD_DEBUG_MASK", "0x3840")
        # QApplication sets the user's locale, and mpv_create refuses (NULL, so a segfault) without C numbers
        locale.setlocale(locale.LC_NUMERIC, "C")
        self.player = self.mpv.MPV(config="no", vo="libmpv", idle="yes", keep_open="no",
                                   input_default_bindings="no", save_watch_history="no", user_agent=UA,
                                   hwdec="auto-safe", mf_fps="0.2", loglevel="v" if debug == "verbose" else "info",
                                   log_handler=log)
        if debug == "verbose":
            self.player["log-file"] = LOG_FILE
            print(f"[isoplay] debug log: {LOG_FILE}", file=sys.stderr, flush=True)
        self._version = self.player.mpv_version
        if self.player.mpv_version_tuple < (0, 42, 0):
            self.player.terminate()
            raise SystemExit(f"the mpv engine needs mpv 0.42.0 or newer for disc menus; {self._version} is installed.")
        self.video_widget = None
        self.render_context = None
        self.emit = None
        self.state = {}
        self._vout = False
        self.album = None  # an audio-only file's name, drawn over its visualizer with the track number
        self._names = ()  # loose files played in turn: their names, so the caption follows the chapter
        self.hd = None  # an HD DVD session (hddvd.HdDvd) while one plays
        self._hd_mixing = self._hd_aid = self._hd_want = None
        self._hd_loading = False  # a clip asked for whose tracks mpv hasn't listed yet
        self._hd_rewinding = False  # reverse trick play: mpv paused between the session's seeks, not by the viewer
        self._hd_move = None  # a timed layout change still running (hddvd.Move)
        self._hd_lavfi = ""
        self._bd_pip = None  # (video pid, full screen, audio pid) a Blu-ray program turned on
        self._hd_gain = 1.0
        self._hd_entries = {}
        self._hd_observers = {}
        self._hd_observer_serial = 0
        self._hd_event_entry = self._hd_loaded_entry = self._hd_restarted_entry = None
        self._cache_state = None
        self._stalled = False  # paused-for-cache
        self._seeking = False
        # discnav round trips can block behind stream reads, so hovers go through a worker that
        # forwards only the latest; a click bumps the generation and drops older hovers.
        self._mouse_lock = threading.Lock()
        self._mouse_queue = queue.Queue()
        self._mouse_gen = 0
        threading.Thread(target=self._mouse_drain, daemon=True).start()
        self._apply_options()
        self._observe()
        player = self.player

        @player.event_callback("start-file")
        def _start(event):
            nonlocal disc_error
            disc_error = None
            data = getattr(event, "data", None)
            self._hd_event_entry = getattr(data, "playlist_entry_id", None)
            self._hd_loaded_entry = self._hd_restarted_entry = None

        @player.message_handler("isoplay-dvd-css-error")
        def _dvd_css_error():
            nonlocal disc_error
            disc_error = "dvd-css-error"

        @player.message_handler("isoplay-bluray-encryption-error")
        def _bluray_encryption_error(protection, detail, disc_id=b""):
            nonlocal disc_error
            disc_error = f"bluray-encryption-error:{protection.decode()}:{disc_id.decode()}: {detail.decode()}"

        @player.message_handler("isoplay-bluray-pip")
        def _bluray_pip(video, size, audio):
            self._bd_pip = (int(video), size == b"full", int(audio))
            if -1 in (self._bd_pip[0], self._bd_pip[2]):
                self._emit("bluray-pip-unsupported")
            self._bd_graph()

        @player.event_callback("end-file")
        def _end(event):
            name = end_to_event(event.data.reason)
            if name and disc_error:
                self._emit(disc_error)
            else:
                entry = getattr(event.data, "playlist_entry_id", None)
                context = self._hd_entries.pop(entry, None)
                if context:
                    if name == "end":
                        self._hd_post(context, "ended")  # one clip: the session decides what's next
                    elif (name == "error" and self.hd is context[0]
                          and context[0].generation == context[1]):
                        self._emit(name)
                elif self.hd:
                    return  # a replaced file from before this HD DVD session
                elif name:
                    self._emit(name)

        @player.event_callback("file-loaded")
        def _loaded(event):
            self._hd_loaded_entry = self._hd_event_entry
            self._hd_bind(self._hd_loaded_entry)

        @player.event_callback("playback-restart")
        def _restart(_event):
            self._hd_restart(self._hd_event_entry)

        @player.event_callback("property-change")
        def _property(event):
            # These subscriptions have a unique userdata at creation. An old
            # queued value keeps its old identity across asynchronous loadfile.
            context = self._hd_observers.get(event.reply_userdata)
            if context:
                self._hd_property(context, event.data.name, event.data.value)

    def _apply_options(self):
        options = dict(OPTIONS)
        if sys.platform != "darwin" and os.environ.get("SSL_CERT_FILE"):  # an OpenSSL libcurl has no system store
            options["tls-ca-file"] = os.environ["SSL_CERT_FILE"]
        for name, value in options.items():
            try:
                self.player[name] = value
            except Exception as e:  # noqa: BLE001 - an older or newer libmpv without this option
                self.log.append(f"[engine] option {name} not applied: {e!r}")

    def _send(self, *args):
        """A command or `set`, queued without waiting for mpv's core, in order with the others."""
        try:
            self.player.command_async(*args)
        except Exception as e:  # noqa: BLE001 - rejected outright, e.g. nothing loaded
            self.log.append(f"[engine] {args[0]} {args[1] if len(args) > 1 else ''} failed: {e!r}")

    def _set(self, name, value):
        self._send("set", name, value if isinstance(value, str) else str(value))

    def _report(self):
        """One buffering state from three flags: seeking or stalled means waiting for data,
        whatever the cache percentage still reads (libbluray keeps it at 100 while blocked on
        our read callback, and a seek has no fill to report at all)."""
        if self._seeking or self._stalled:
            self._emit("buffer:0")
        elif self._cache_state is None:
            self._emit("buffer:100")  # no demuxer cache (a local file): nothing to report
        else:
            self._emit(f"buffer:{max(0, min(100, int(self._cache_state)))}")

    def _store(self, name, value):
        self.state[name.replace("-", "_")] = value

    def watch_stats(self, on):
        if on == self._stats:
            return
        self._stats = on
        for name in STATS:
            (self.player.observe_property if on else self.player.unobserve_property)(name, self._store)

    def _observe(self):
        player = self.player

        def _stalled(name, value):
            self._stalled = bool(value)
            self._report()

        def _cache(name, value):
            self._cache_state = value if isinstance(value, (int, float)) else None
            if self._cache_state is None:
                return
            if self._stalled or self._seeking:
                if self._cache_state >= 100:
                    return  # stale full-reading while blocked; the stall owns the overlay
                self._emit(f"buffer:{max(0, int(self._cache_state))}")  # real progress mid-stall
            else:
                self._report()

        def _seeking(name, value):
            self._store(name, value)
            self._seeking = bool(value)
            self._report()

        def _video(name, value):
            if value and not self._vout:
                self._vout = True
                self._emit("vout")

        def _audio(name, value):  # with no picture coming (an audio CD), sound is what playing means
            tracks = self.state.get("track_list") or ()
            if value and not self._vout and not any(t.get("type") == "video" and t.get("selected") for t in tracks):
                self._vout = True
                self._emit("vout")

        def _hd(name, value):
            hd = self.hd
            if not hd:
                return
            if name == "osd-dimensions" and value:
                w, h = value.get("w", 0), value.get("h", 0)
                ml, mt, mr, mb = (value.get(k, 0) for k in ("ml", "mt", "mr", "mb"))
                if w > 0 and h > 0:
                    hd.post("rect", (int(ml), int(mt), int(w - ml - mr), int(h - mt - mb)))

        for name in STATE:
            if name != "seeking":
                player.observe_property(name, self._store)
        player.observe_property("paused-for-cache", _stalled)
        player.observe_property("cache-buffering-state", _cache)
        player.observe_property("seeking", _seeking)
        player.observe_property("video-format", _video)
        player.observe_property("audio-params", _audio)
        player.observe_property("osd-dimensions", _hd)
        player.observe_property("track-list", lambda name, value: self._tracks_changed(value))
        player.observe_property("chapter", lambda name, value: self.album and self._caption(value))

    def _hd_post(self, context, name, *values):
        session, generation, _url = context
        if self.hd is session and session.generation == generation and session.running:
            session.post("playback", generation, name, *values)

    def _hd_property(self, context, name, value):
        if name == "time-pos" and isinstance(value, (int, float)):
            if not self._hd_loading:  # the clip ending's time, read against the next title, could end it at once
                self._hd_post(context, "pts", max(0, int(value * 90000)))
        elif name == "pause" and value is not None and not self._hd_rewinding:
            self._hd_post(context, "paused", bool(value))
        elif name == "eof-reached" and value:
            self._hd_post(context, "ended")

    def _hd_unobserve(self):
        for token in list(self._hd_observers):
            self.mpv._mpv_unobserve_property(self.player._event_handle, token)
        self._hd_observers.clear()

    def _hd_bind(self, entry):
        context = self._hd_entries.get(entry)
        if not context or self.hd is not context[0] or context[0].generation != context[1]:
            return
        self._hd_unobserve()
        self._hd_observe(context, "pause", "eof-reached")
        if self._hd_restarted_entry == entry:
            self._hd_observe(context, "time-pos")

    def _hd_restart(self, entry):
        if self._hd_restarted_entry == entry:
            return
        self._hd_restarted_entry = entry
        context = self._hd_entries.get(entry)
        if context and self._hd_loaded_entry == entry:
            # Before the decoder starts, time-pos can be 0 even for a ranged EVOB near the title's end.
            self._hd_observe(context, "time-pos")

    def _hd_observe(self, context, *names):
        for name in names:
            self._hd_observer_serial += 1
            token = self._hd_observer_serial
            self._hd_observers[token] = context
            self.mpv._mpv_observe_property(self.player._event_handle, token, name.encode(), self.mpv.MpvFormat.NODE)

    def _emit(self, name):
        if self.emit:
            self.emit(name)

    def set_bridge(self, emit):
        self.emit = emit

    def version(self):
        return self._version

    def log_tail(self):
        return USERINFO.sub(r"\1***@", "\n".join(self.log))

    # --- build and the widget video is drawn in -----------------------------------------------------

    def surface(self, parent):
        self.video_widget = MpvVideoWidget(self, parent)
        return self.video_widget

    def shutdown(self):
        if self.hd:
            self.hd.close()
            self.hd = None
        hddvd.HdDvd.wait_closed()  # out of libhddvd before the interpreter goes
        self._mouse_queue.put_nowait(None)
        if self.render_context:  # mpv requires the render context freed, GL current, before terminate
            self.video_widget.makeCurrent()
            self.render_context.free()
            self.video_widget.doneCurrent()
            self.render_context = None
        self.player.terminate()

    def _mouse_drain(self):
        """Forward hover positions, latest only, until shutdown. Runs off the Qt thread so
        a move stuck behind a slow stream read never freezes the interface; anything
        queued behind a newer hover, or behind a click, is dropped unsent."""
        while True:
            position = self._mouse_queue.get()
            if position is None:
                return
            x, y, gen = position
            while True:  # a newer hover already supersedes this one
                try:
                    position = self._mouse_queue.get_nowait()
                except queue.Empty:
                    break
                if position is None:
                    return
                x, y, gen = position
            with self._mouse_lock:
                current = self._mouse_gen
            if gen != current:
                continue
            try:
                self.player.command("discnav", "mouse-move", f"{x:.4f}", f"{y:.4f}")
            except Exception:  # noqa: BLE001 - the menu went away mid-hover
                pass

    # --- media ---------------------------------------------------------------------------------------

    def open(self, mrl, kind=None, menus=True, start=0, seekable=True, source=None):
        if self.hd:
            self.hd.close()
            self.hd = None
        self._hd_mixing = self._hd_aid = self._hd_want = self._bd_pip = self._hd_move = None
        self._hd_rewinding = False
        self._sought = None
        if getattr(self, "_hd_gain", 1.0) != 1.0:
            self._send("af", "remove", "@hdi-main")
            self._hd_gain = 1.0
        if hasattr(self, "_hd_observers"):
            self._hd_unobserve()
            self._hd_entries.clear()
        self._dvd = kind == "dvd"
        if self._hd_lavfi:
            self._hd_lavfi = ""
            self._set("lavfi-complex", "")
        # mpv keeps track choices from file to file: an HD DVD's sid=no hid the next DVD's button highlights
        self._set("aid", "auto")
        self._set("sid", self._sid)
        if self.state.get("speed", 1.0) != 1.0:  # mpv keeps it from file to file
            self.state["speed"] = 1.0
            self._set("speed", "1")
        self._vout = False
        self.album = None
        self._names = ()
        self._caption()
        self._name = os.path.splitext(urllib.parse.unquote(mrl.rpartition("/")[2]))[0]
        self._stalled = self._seeking = False
        self._cache_state = None
        mute = self.state.get("mute")
        self.state.clear()
        self.state["mute"] = mute  # mpv keeps mute across files, so no change event re-reports it
        self._set("pause", "no")
        # a global option, read when a file loads: a served CD's chapters (a Video CD's entry points, a Photo CD's pictures)
        view = getattr(source, "view", None)
        if getattr(view, "name", None) is None:  # files played in turn (an EDL): name follows the chapter
            self._names = tuple(getattr(view, "files", ()) or ())
        times = getattr(view, "chapters", ())
        self._set("mf-fps", str(getattr(view, "fps", 0.2)))  # how long a Photo CD shows each picture
        self._set("chapters-file", "memory://;FFMETADATA1\n" + "".join(
            f"[CHAPTER]\nTIMEBASE=1/1000\nSTART={round(t * 1000)}\nEND={round(t * 1000)}\ntitle=Chapter {i}\n"
            for i, t in enumerate(times, 1)) if times else "")
        if kind == "hddvd":
            self._set("disc-menu", "no")
            self.hd = hddvd.HdDvd(self, source, source.hd_source, menus)  # it loads what the disc plays
            self.hd.set_volume(self._volume / 100, bool(self.state.get("mute")))
            return
        if kind in ("dvd", "bluray"):
            self._set("disc-menu", "yes" if menus else "no")
            # A loopback URL as the device needs the patched libmpv (tools/build_mpv.py).
            self._set("bluray-device" if kind == "bluray" else "dvd-device", mrl)
            target = "bd://" if kind == "bluray" else "dvd://"
        else:
            target = mrl
        # force-seekable=no keeps mpv's seeks inside its cache
        options = [f"start={start:.3f}"] if start > 0 else []
        if not seekable:
            options.append("force-seekable=no")
        self._graphics = bool(getattr(view, "graphics", None))
        if self._graphics:  # a CD+G disc's pictures, beside its audio; they arrive after its tracks are listed
            url = f"{view.base}/{view.graphics}"
            options += [f"external-file=%{len(url)}%{url}", "vid=1"]  # mpv picks no external video by itself
        given = getattr(view, "subtitles", None) or ()
        base = getattr(view, "base", None) or target.rpartition("/")[0]
        self._subs = tuple(f"{base}/{urllib.parse.quote(name)}" for name in given)
        if options:
            self._send("loadfile", target, "replace", -1, ",".join(options))
        else:
            self._send("loadfile", target, "replace")

    def close(self):
        if self.hd:
            self.hd.close()
            self.hd = None
        self._hd_mixing = self._hd_aid = self._hd_want = self._bd_pip = self._hd_move = None
        self._hd_rewinding = False
        self._sought = None
        if getattr(self, "_hd_gain", 1.0) != 1.0:
            self._send("af", "remove", "@hdi-main")
            self._hd_gain = 1.0
        if hasattr(self, "_hd_observers"):
            self._hd_unobserve()
            self._hd_entries.clear()
        if self._hd_lavfi:
            self._hd_lavfi = ""
            self._set("lavfi-complex", "")
        self.album = None
        self._caption()
        self._send("stop")

    # --- what an HD DVD session asks of the player (hddvd.HdDvd, on its thread) ------------------

    def hd_load(self, url, at=None):
        """`at`: a stream time to open at, past where the clip's bytes begin (a rewind's earlier load).
        Decode from the supplied byte boundary and report the EVOB's original timestamps;
        libhddvd maps them to the title clock."""
        self._hd_loading = True
        self._hd_move = None
        context = (self.hd, getattr(self.hd, "generation", 0), url)
        self._hd_unobserve()
        if self._hd_lavfi:  # its tracks belong to the clip ending; track-list sets it again for the next
            self._hd_lavfi = ""
            self._set("lavfi-complex", "")
        # Timestamps as the EVOB has them: the session maps them to its title time.
        # Held on its last picture at its end (a menu's still), which eof-reached reports.
        def loaded(error, result):
            if error:
                self.log.append(f"[engine] HD DVD load failed: {error!r}")
                return
            entry = result["playlist_entry_id"]
            self._hd_entries[entry] = context
            if self._hd_loaded_entry == entry:
                self._hd_bind(entry)
        self.player.command_async("loadfile", url, "replace", -1,
                                  "rebase-start-time=no,demuxer-lavf-format=mpeg,keep-open=yes,keep-open-pause=no"
                                  + (f",start={at:.3f}" if at is not None else ""),
                                  callback=loaded)

    def hd_pause(self, on):
        self.state["pause"] = on
        self._set("pause", "yes" if on else "no")

    def hd_stopped(self):
        self._emit("end")

    def hd_audio(self, n):
        """Main audio stream n of the EVOB (sub_stream_id & 7 == n - 1). The disc names it as it asks for the
        clip, before mpv has the clip's tracks: kept, and picked again whenever they arrive."""
        self._hd_want = n
        if not self._hd_loading:  # the clip ending's track ids would carry over to the next one
            self._hd_pick()

    def _hd_pick(self, tracks=None):
        tracks = tracks if tracks is not None else self.state.get("track_list") or ()
        n = self._hd_want
        sid = next((t["src-id"] for t in tracks if n and t.get("type") == "audio" and hd_main_audio(t.get("src-id"))
                    and (t["src-id"] & 7) == n - 1), None)
        if sid is None:
            return
        chosen = any(t.get("src-id") == sid and t.get("selected") for t in tracks if t.get("type") == "audio")
        if sid != self._hd_aid or not (self._hd_lavfi or chosen):
            self._hd_select_audio(sid, tracks)

    def _hd_select_audio(self, sid, tracks=None):
        # kept as the stream's src-id: mpv renumbers tracks on every clip load
        # mpv can't switch aid while lavfi-complex feeds the audio output: the graph takes the track instead
        if sid == self._hd_aid and self._hd_lavfi:
            return
        self._hd_aid = sid
        if self._hd_lavfi:
            # rewiring a live graph a second time leaves mpv's audio filter at EOF (silence): rebuild it from none
            self._hd_lavfi = ""
            self._set("lavfi-complex", "")
        self._hd_graph(tracks)
        if not self._hd_lavfi:
            self._set("aid", self._hd_track(sid, tracks))

    def _hd_track(self, sid, tracks=None):
        tracks = tracks if tracks is not None else self.state.get("track_list") or ()
        return next((t["id"] for t in tracks if t.get("type") == "audio" and t.get("src-id") == sid), None)

    def hd_mix(self, mix):
        """The clip's picture-in-picture, commentary and layouts (hddvd.Mix). A timed layout change moves the
        video there from where the last mix put it, starting now."""
        prev, now = self._hd_mixing, self._seconds("time_pos")
        if mix.main_ms or mix.sub_ms:
            self._hd_move = hddvd.Move(now, prev and prev.main, prev and prev.sub, mix.main_ms, mix.sub_ms)
        elif self._hd_move and now > self._hd_move.t0 + max(self._hd_move.main_ms, self._hd_move.sub_ms) / 1000:
            self._hd_move = None
        self._hd_mixing = mix
        self._hd_graph()

    def hd_ready(self):
        """The clip asked for is loaded: mpv can seek in it."""
        return not self._hd_loading

    def hd_seek_pts(self, seconds, exact=False):
        self._send("seek", f"{seconds:.3f}", "absolute+exact" if exact else "absolute+keyframes")

    def _hd_graph(self, tracks=None):
        mix = self._hd_mixing
        tracks = tracks if tracks is not None else self.state.get("track_list") or ()
        aid = self._hd_track(self._hd_aid, tracks) if self._hd_aid is not None else None
        aid = aid or next((t["id"] for t in tracks if t.get("type") == "audio" and t.get("selected")), None)
        real = hddvd.graph(mix, tracks, aid, move=self._hd_move) if mix else ""
        plain_mix = mix._replace(main_gain=1.0) if mix and not real else mix
        g = hddvd.graph(plain_mix, tracks, aid, live=bool(self._hd_lavfi), move=self._hd_move) if mix else ""
        gain = mix.main_gain if mix and not real else 1.0
        if gain != getattr(self, "_hd_gain", 1.0):
            self._hd_gain = gain
            # Replacing a labelled audio filter keeps user volume/mute independent,
            # and never disconnects the video decoder for an authored fade.
            self._send("af", "add", f"@hdi-main:lavfi=[volume={gain:.4f}]")
        if g != self._hd_lavfi:
            removing = bool(self._hd_lavfi) and not g
            self._hd_lavfi = g
            self.log.append(f"[engine] lavfi-complex: {g or '(none)'}")
            self._set("lavfi-complex", g)
            if removing:
                # mpv unselects tracks owned by a removed complex graph. Without
                # reselecting them it has no decoder and signals false EOF.
                video = min((t for t in tracks if t.get("type") == "video"),
                            key=lambda t: t.get("src-id") or 0, default=None)
                self._set("vid", video["id"] if video else "auto")
                self._set("aid", aid or "auto")

    def _tracks_changed(self, tracks):
        if self._subs and tracks:
            subs, self._subs = self._subs, ()
            for url in subs[1:]:
                self._send("sub-add", url, "auto")
            self.subtitles(subs[0])
        if self.hd:
            if tracks:  # the clip ending empties the list first: that's not the new one arriving
                self._hd_loading = False
            self._hd_pick(tracks or ())
            self._hd_graph(tracks)
        elif self._bd_pip:
            self._bd_graph(tracks)
        else:
            self._visualize(tracks or ())

    def _visualize(self, tracks):
        """Sound with no picture (an audio CD, a music file: its cover art is a still image, not a picture) drawn as a glowing waveform,
        a colour for each channel, below its name and track number. Set once a file: clearing lavfi-complex mid-file deselects the
        audio, which ends it, and the graph taking the track can report it unselected."""
        if self._hd_lavfi or not tracks or any(t.get("type") == "video" and not t.get("image") for t in tracks) or self._graphics:
            return
        aid = next((t["id"] for t in tracks if t.get("type") == "audio"), None)
        if aid is None:
            return
        self._hd_lavfi = (f"[aid{aid}]asplit[ao][a];"
                          "[a]showwaves=s=1920x420:mode=cline:rate=30:colors=0x38bdf8|0xf472b6:scale=sqrt:draw=full,"
                          "format=yuva444p,hue=H=2*PI*t/40,premultiply=inplace=1,format=rgb24,"  # colours drift with time
                          "split[s][g];[g]gblur=sigma=20[gl];"
                          "[gl][s]blend=all_mode=screen,pad=1920:1080:0:330[vo]")
        self.log.append(f"[engine] lavfi-complex: {self._hd_lavfi}")
        self._set("lavfi-complex", self._hd_lavfi)
        self.album = self._name or "Audio"
        self._caption()

    def _caption(self, chapter=None):
        """The album name and track number over the visualizer (an OSD overlay, so it stays sharp), or none."""
        if not self.album:
            self._send("osd-overlay", CAPTION, "none", "")
            return
        clean = lambda text: text.replace("\\", "/").replace("{", "(").replace("}", ")")  # noqa: E731 - ASS syntax
        chapters = self.state.get("chapters") or 0
        chapter = self.state.get("chapter") if chapter is None else chapter
        names = getattr(self, "_names", ())
        title = os.path.splitext(names[chapter])[0] if isinstance(chapter, int) and 0 <= chapter < len(names) else self.album
        line = f"Track {chapter + 1} of {chapters}" if chapters and isinstance(chapter, int) and chapter >= 0 else ""
        self._send("osd-overlay", CAPTION, "ass-events",
                   "{\\an7\\pos(96,96)\\fs60\\b1\\bord0\\shad0}" + clean(title)
                   + ("\\N{\\fs40\\b0\\alpha&H40&}" + clean(line) if line else ""), 1920, 1080)

    def _bd_graph(self, tracks=None):
        tracks = tracks if tracks is not None else self.state.get("track_list") or ()
        g = bluray.pip_graph(*self._bd_pip, tracks) if self._bd_pip else ""
        if g != self._hd_lavfi:  # one lavfi-complex slot, which an HD DVD and a Blu-ray never both use
            self._hd_lavfi = g
            self.log.append(f"[engine] lavfi-complex: {g or '(none)'}")
            self._set("lavfi-complex", g)

    def hd_subtitle(self, n):
        """Sub-picture stream n (sub_stream_id 0x20 + n - 1), 0 for none."""
        for t in self.state.get("track_list") or () if n else ():
            if t.get("type") == "sub" and t.get("src-id") == 0x20 + n - 1:
                self._set("sid", t["id"])
                return
        self._set("sid", "no")

    def hd_overlay(self, oid, x, y, address, w, h, stride, dw, dh):
        try:  # synchronous: mpv copies the plane before the session draws the next one into it
            self.player.command("overlay-add", oid, x, y, f"&{address}", 0, "bgra", w, h, stride, dw, dh)
        except Exception as e:  # noqa: BLE001 - nothing loaded yet
            self.log.append(f"[engine] overlay-add failed: {e!r}")

    def hd_overlay_remove(self, oid):
        try:
            self.player.command("overlay-remove", oid)
        except Exception:  # noqa: BLE001 - there was none
            pass

    def has_media(self):
        return bool(self.state.get("playlist_count"))

    # --- state ---------------------------------------------------------------------------------------

    def playing(self):
        return self.state.get("core_idle") is False

    def paused(self):
        return bool(self.state.get("pause")) and not self._hd_rewinding

    def waiting(self):
        """Open and not paused, yet not moving: opening a title or clip, seeking or stalled, said or not.
        idle-active may be unset: open() clears state and a file replacing a file never re-reports it."""
        return not self.state.get("idle_active") and not self.state.get("pause") and self.state.get("core_idle") is True

    def keeps_awake(self):
        """Something is open and not paused. Not playing(): that drops at every stall and seek, and
        a film that ended still counts as media (idle-active, not playlist-count, says it's over)."""
        return self.state.get("idle_active") is False and not self.state.get("pause")

    def _seconds(self, name):
        value = self.state.get(name)
        # an idle player has None, and menu editions report -1
        return float(value) if isinstance(value, (int, float)) and value >= 0 else 0.0

    def time(self):
        if self.hd:
            return self.hd.time_ms()
        now = int(self._seconds("time_pos") * 1000)
        if self._sought and hddvd.held(self._sought, now):  # mpv shows the old position until the seek lands
            return self._sought[0]
        self._sought = None
        return now

    def length(self):
        if self.hd:
            return self.hd.length_ms()
        return int(self._seconds("duration") * 1000)

    def position(self):
        if self.hd:
            length = self.hd.length_ms()
            return self.hd.time_ms() / length if length else -1.0
        if self._sought and self.length():
            return self.time() / self.length()
        value = self.state.get("percent_pos")
        return value / 100.0 if isinstance(value, (int, float)) else -1.0

    def menu_active(self):
        if self.hd:
            return self.hd.visible
        return bool(self.state.get("disc_menu_active"))

    def buttons_active(self):
        """A menu, or buttons on a title (a DVD game's answers): arrows, Enter and clicks go to the disc."""
        return self.menu_active() or bool(self.state.get("disc_buttons_active"))

    def mouse_on_buttons(self):
        """The disc's buttons take the mouse too: an HD DVD's only once its script enables the cursor."""
        return self.buttons_active() and (not self.hd or self.hd.takes_mouse)

    def seek_prohibited(self):
        """The disc forbids seeking and chapter skips here, as its remote would be refused."""
        return (self.hd is not None and not self.hd.can_seek) or bool(self.state.get("disc_seek_prohibited"))

    def navigation_active(self):
        """Arrows and Enter go to the disc: an HD DVD's applications may want them with nothing drawn, and
        hand back the arrows they make no use of (hddvd-key)."""
        return self.buttons_active() or bool(self.hd and self.hd.menus and self.hd.asks_disc())

    def film_playing(self):
        """An HD DVD's film, with no menu over it: its scripts claim every arrow even then, so they aren't asked.
        A game wants arrows with nothing drawn too, but its titles are short."""
        return bool(self.hd) and not self.hd.visible and self.hd.length_ms() >= FILM_MS

    def seeking(self):
        return bool(self.state.get("seeking"))

    def cached_ranges(self):
        ranges = (self.state.get("demuxer_cache_state") or {}).get("seekable-ranges") or ()
        return [(r["start"], r["end"]) for r in ranges]

    def cached(self, ms):
        return any(start <= ms / 1000 <= end for start, end in self.cached_ranges())

    # --- transport -----------------------------------------------------------------------------------

    def pause(self):
        if self._hd_rewinding or (self.state.get("speed", 1.0) != 1.0 and not self.state.get("pause")):
            return self.trick("normal")  # out of trick play, as the remote's play
        if self.hd:
            self.hd.toggle_pause(bool(self.state.get("pause")))
            return
        paused = not self.state.get("pause")
        self.state["pause"] = paused  # until mpv confirms, so a quick second press toggles back
        self._set("pause", "yes" if paused else "no")

    def seek(self, ms):
        if self.hd:
            self.hd.seek_ms(ms)
            return
        self._sought = (ms, time.monotonic())
        self._send("seek", f"{ms / 1000.0:.3f}", "absolute")

    def set_position(self, fraction):
        if self.hd:
            self.hd.seek_ms(fraction * self.hd.length_ms())
            return
        self._send("seek", f"{fraction * 100:.3f}", "absolute-percent")

    def step_chapter(self, d):
        if self.hd:
            self.hd.chapter_step(d)
            return
        self._send("add", "chapter", str(d))

    def chapter_count(self):
        if self.hd:
            return self.hd._info.chapters
        return self.state.get("chapters") or 0

    def chapter_times(self):
        """Seconds each chapter starts at, from mpv's own list or an HD DVD's."""
        if self.hd:
            return [ms / 1000 for ms in self.hd.chapter_ms]
        return [c["time"] for c in self.state.get("chapter_list") or ()]

    def chapter(self):
        if self.hd:
            return max(0, self.hd._info.chapter - 1)
        return max(0, self.state.get("chapter") or 0)

    def set_volume(self, value):
        self._volume = int(value)
        self._set("volume", int(value))
        if self.hd:
            self.hd.set_volume(self._volume / 100, bool(self.state.get("mute")))

    def toggle_mute(self):
        muted = not self.state.get("mute")
        self.state["mute"] = muted
        self._set("mute", "yes" if muted else "no")
        if self.hd:
            self.hd.set_volume(self._volume / 100, muted)
        return muted

    # --- tracks -----------------------------------------------------------------------------------------

    def tracks(self):
        # a disc keeps the streams of playlists it played before; the patched libmpv marks them absent
        items = [t for t in self.state.get("track_list") or () if not t.get("absent")]
        aid = self._currently("aid")
        if self.hd and self.hd.streams:  # the disc's own list: mpv probes only some of its streams
            kinds = {hddvd.AUDIO: "audio", hddvd.SUBTITLE: "sub"}
            # audio plays through mpv, so only streams it found; the library draws subtitles itself
            heard = {(t["src-id"] & 7) + 1 for t in items if t.get("type") == "audio" and hd_main_audio(t.get("src-id"))}
            items = [{"id": n, "type": kinds[k], "title": desc, "lang": "" if desc else lang}
                     for (k, n), (lang, desc) in sorted(self.hd.streams.items())
                     if k in kinds and (k != hddvd.AUDIO or not heard or n in heard)]
            angles = [(n, f"Angle {n}") for k, n in sorted(self.hd.streams) if k == hddvd.ANGLE]
            aid = self.hd.aid or next(((t["src-id"] & 7) + 1 for t in self.state.get("track_list") or ()
                                       if t.get("selected") and t.get("type") == "audio" and hd_main_audio(t.get("src-id"))), -1)
            return {"audio": (track_entries(items, "audio", -1)[0][1:], aid),
                    "sub": (track_entries(items, "sub", -1)[0], self.hd.sid or -1),
                    **({"angle": (angles, self.hd.angle)} if len(angles) > 1 else {})}
        if self.hd:
            items = sorted((t for t in items if t.get("type") != "audio" or hd_main_audio(t.get("src-id"))),
                           key=lambda t: t.get("src-id") if isinstance(t.get("src-id"), int) else 0)
            aid = self._hd_track(self._hd_aid) if self._hd_lavfi and self._hd_aid is not None else aid
            if self._hd_lavfi:  # the graph plays the audio: mpv's own selection says nothing
                items = [dict(t, selected=False) if t.get("type") == "audio" else t for t in items]
        if self._dvd:  # a sub-picture stream the title names no language for is the menu's buttons, not subtitles
            items = [t for t in items if t.get("type") != "sub" or t.get("lang") or t.get("external")]
        return {"audio": track_entries(items, "audio", aid),
                "sub": track_entries(items, "sub", self._currently("sid"))}

    def _currently(self, prop):
        value = self.state.get(prop)
        # "no"/False means Off and None means nothing loaded; neither is a track id to hand back
        return value if isinstance(value, int) and not isinstance(value, bool) else -1

    def select_track(self, kind, tid):
        if self.hd and self.hd.streams:  # tid is the disc's stream: it picks, draws the subtitles, and mpv follows
            kinds = {"audio": hddvd.AUDIO, "sub": hddvd.SUBTITLE, "angle": hddvd.ANGLE}
            return self.hd.post("select", kinds[kind], max(tid, 0))
        if kind == "audio" and self.hd and tid != -1:
            sid = next((t.get("src-id") for t in self.state.get("track_list") or () if t.get("id") == tid), None)
            self._hd_want = (sid & 7) + 1 if hd_main_audio(sid) else None  # the next track list mustn't undo the pick
            return self._hd_select_audio(sid)
        self._set("aid" if kind == "audio" else "sid", "no" if tid == -1 else tid)

    def subtitles(self, uri):
        self._send("sub-add", uri, "select")

    def set_languages(self, audio, sub):
        """Comma lists of ISO 639 codes, "" for the file's own default; sub "no" starts with none."""
        self._set("alang", audio)
        self._set("slang", "" if sub == "no" else sub)
        self._sid = "no" if sub == "no" else "auto"
        self._set("sid", self._sid)

    def set_passthrough(self, on):
        self._set("audio-spdif", SPDIF if on else "")

    # --- appearance ------------------------------------------------------------------------------------

    def set_fit(self, mode, width, height):
        self._fit = mode
        self._set("video-aspect-override", f"{max(width, 1)}:{max(height, 1)}" if mode == "stretch" else "no")
        self._set("panscan", "1.0" if mode == "fill" else "0.0")

    # --- disc menus ------------------------------------------------------------------------------------

    def video_rect(self, width, height):
        """Where the picture is drawn inside a widget of width x height, in the same pixels:
        fit letterboxes it, fill crops the overflow, stretch distorts it edge to edge. Mouse
        positions map against this rect, not the widget, so clicks on the bars never reach
        the disc and 4:3 menus in a wide window still land."""
        params = self.state.get("video_params") or {}
        vw, vh = params.get("dw") or params.get("w"), params.get("dh") or params.get("h")
        if not vw or not vh or not width or not height:
            return 0.0, 0.0, float(max(1, width)), float(max(1, height))
        if self._fit == "stretch":
            return 0.0, 0.0, float(width), float(height)
        scale = (max if self._fit == "fill" else min)(width / vw, height / vh)
        dw, dh = vw * scale, vh * scale
        return (width - dw) / 2, (height - dh) / 2, dw, dh

    def trick(self, action):
        """Fast forward ("ff": 2x to 16x, then normal), slow motion ("sf": 1/2, 1/4, then normal), "normal",
        and frame steps ("step+", "step-"); on an HD DVD also rewind ("fr", "sr"). With its menus the disc
        decides, as its remote's keys; without them its session steps through the same speeds."""
        if self.hd and self.hd.menus:
            self.hd.key("play" if action == "normal" else action)
            return
        if action in ("step+", "step-"):
            return self.step_frame(1 if action == "step+" else -1)
        if self.hd:
            return self.hd.post("trick", action)
        cycle = {"ff": [2, 4, 8, 16], "sf": [0.5, 0.25]}.get(action, []) + [1.0]
        speed = self.state.get("speed") or 1.0
        self.hd_speed(cycle[cycle.index(speed) + 1] if speed in cycle[:-1] else cycle[0])

    def hd_speed(self, x):
        """Trick play at x times normal speed; negative x: backwards, which the HD DVD session steps through
        with seeks while mpv holds each picture."""
        self.state["speed"] = x
        if x < 0:
            self._hd_rewinding = True
            self._set("pause", "yes")
        else:
            if self._hd_rewinding:
                self._hd_rewinding = False
                self._set("pause", "no")
            self._set("speed", f"{x:g}")
        self._emit(f"speed:{x:g}")

    def step_frame(self, d):
        self._send("frame-step" if d > 0 else "frame-back-step")

    def navigate(self, action):
        if self.hd:
            self.hd.key(action)
            return
        self._send("discnav", DISCNAV.get(action, action))

    def menu_mouse_async(self, x, y):
        if self.hd:
            self.hd.mouse(x, y, 0)
            return
        with self._mouse_lock:
            gen = self._mouse_gen
        self._mouse_queue.put_nowait((x, y, gen))

    def menu_mouse(self, x, y, click):
        """Normalized 0..1 position in the drawn picture (top-left 0,0); mpv maps it onto the disc.
        A click activates only a button under it: move-then-select pressed whatever was highlighted,
        wherever the click landed."""
        if self.hd:
            self.hd.mouse(x, y, 0)
            if click:
                self.hd.mouse(x, y, 1)
                self.hd.mouse(x, y, 2)
            return
        position = f"{max(0.0, min(1.0, x)):.4f}", f"{max(0.0, min(1.0, y)):.4f}"
        if click:
            with self._mouse_lock:  # queued hovers older than this are now stale
                self._mouse_gen += 1
        self._send("discnav", "mouse-click" if click else "mouse-move", *position)


class MpvVideoWidget(QOpenGLWidget):
    """Draws mpv's frames into the Qt window itself, so mouse events reach disc menus."""

    frame_ready = Signal()
    clicked = Signal()
    double_clicked = Signal()
    context_requested = Signal(QPoint)
    wheeled = Signal(int)

    def __init__(self, engine, parent):
        super().__init__(parent)
        self.engine = engine
        self.setMouseTracking(True)  # hover must reach disc menus with no button held
        self._gl_ref = None  # the ctypes callback has to outlive initializeGL's scope
        self._last_mouse = (0.0, 0.0)  # last forwarded position
        self._disc_click = False  # the last press went to the disc's buttons
        self._wheel = 0  # trackpads send fractions of a notch
        self.frame_ready.connect(self.update, Qt.ConnectionType.QueuedConnection)

    def initializeGL(self):
        def proc(_ctx, name):
            if not name:
                return 0
            try:
                return int(QOpenGLContext.currentContext().getProcAddress(name.decode()))
            except Exception:  # noqa: BLE001
                return 0

        self._gl_ref = pointer = self.engine.mpv.MpvGlGetProcAddressFn(proc)

        def on_update():
            self.frame_ready.emit()  # called from an mpv thread; queued onto the Qt thread

        self.engine.render_context = ctx = self.engine.mpv.MpvRenderContext(
            self.engine.player, "opengl", opengl_init_params={"get_proc_address": pointer})
        ctx.update_cb = on_update

    def paintGL(self):
        if not self.engine.render_context:
            return
        self.engine.render_context.render(
            opengl_fbo={"w": int(self.width() * self.devicePixelRatioF()),
                        "h": int(self.height() * self.devicePixelRatioF()),
                        "fbo": int(self.defaultFramebufferObject()), "internal_format": 0},
            flip_y=True,
            block_for_target_time=True)

    def mouseMoveEvent(self, event):
        self._menu_mouse(event, click=False)

    def mousePressEvent(self, event):
        if event.button() == Qt.RightButton:
            self.context_requested.emit(event.globalPosition().toPoint())
        elif event.button() == Qt.LeftButton:
            self._disc_click = self.engine.mouse_on_buttons()
            if self._disc_click:
                self._menu_mouse(event, click=True)
            else:
                self.clicked.emit()

    def mouseDoubleClickEvent(self, event):
        # a double click on a disc's button is two presses of it, not a full screen toggle
        if event.button() == Qt.LeftButton and not self._disc_click:
            self.double_clicked.emit()

    def wheelEvent(self, event):
        self._wheel += event.angleDelta().y()
        steps = int(self._wheel / 120)
        if steps:
            self._wheel -= steps * 120
            self.wheeled.emit(steps)
        event.accept()

    def _menu_mouse(self, event, click):
        if not self.engine.mouse_on_buttons():
            return
        w, h = max(1, self.width()), max(1, self.height())
        ox, oy, dw, dh = self.engine.video_rect(w, h)
        pos = event.position()
        nx, ny = (pos.x() - ox) / dw, (pos.y() - oy) / dh
        if not 0.0 <= nx <= 1.0 or not 0.0 <= ny <= 1.0:
            return  # on the letterbox bars, not the picture: nothing to forward
        if not click:
            # Tracking reports every pixel, and each report used to be a synchronous round
            # trip into mpv that blocks this thread; at tracking rates stale positions
            # queue behind the cursor, which is what hover lag is. Coalesce to the latest
            # position here, and let the engine's worker forward that off this thread.
            if (nx, ny) == self._last_mouse:
                return
            self._last_mouse = (nx, ny)  # every position goes: the engine's worker keeps only the latest
            self.engine.menu_mouse_async(nx, ny)
        else:  # queued in order: the move lands before the select
            self.engine.menu_mouse(nx, ny, click)
