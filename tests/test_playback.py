"""A remote DVD image played to its first seconds through the loopback cache and libmpv, headless.

The origin is slow and throttles every fifth request with a 429, like a debrid host. Needs libmpv
0.42+ with tools/mpv-stream-discs.patch (the bundle's in CI, else LIBMPV_PATH or the system one).
"""
import json
import os
import re
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
bundled = ROOT / "dist" / ("isoplay.app/Contents/Frameworks" if sys.platform == "darwin" else "isoplay/_internal") / "mpv"
lib = bundled / {"darwin": "libmpv.2.dylib", "win32": "libmpv-2.dll"}.get(sys.platform, "libmpv.so.2")
if lib.is_file():
    os.environ["LIBMPV_PATH"] = str(lib)
    if sys.platform == "win32":
        os.add_dll_directory(str(bundled))

from isoplay import media  # noqa: E402
from isoplay.diskcache import DiskCache  # noqa: E402
from isoplay.mpv import binding  # noqa: E402

DISC = (ROOT / "tests/fixtures/tiny-dvd.iso").read_bytes()


class Origin(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    requests = 0

    def log_message(self, *a):
        pass

    def do_GET(self):
        Origin.requests += 1
        time.sleep(0.03)
        if Origin.requests % 5 == 0:
            self.send_response(429)
            self.send_header("Retry-After", "0")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        m = re.fullmatch(r"bytes=(\d+)-(\d*)", self.headers.get("Range", ""))
        start, end = int(m[1]), min(int(m[2] or len(DISC) - 1), len(DISC) - 1)
        self.send_response(206)
        self.send_header("Content-Range", f"bytes {start}-{end}/{len(DISC)}")
        self.send_header("Content-Length", str(end - start + 1))
        self.end_headers()
        self.wfile.write(DISC[start:end + 1])


class RemoteDiscTests(unittest.TestCase):
    def setUp(self):
        try:
            self.mpv = binding()
        except SystemExit as e:
            self.skipTest(str(e))
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Origin)
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        media.DISK = DiskCache(self.enterContext(tempfile.TemporaryDirectory()), 1 << 30)
        self.addCleanup(setattr, media, "DISK", None)

    def play(self):
        Origin.requests = 0
        mrl, kind, proxy, *_ = media.prepare(f"http://127.0.0.1:{self.server.server_port}/tiny-dvd.iso")
        self.assertEqual(kind, "dvd")
        log = []
        player = self.mpv.MPV(vo="null", ao="null", config="no", loglevel="v",
                              log_handler=lambda level, prefix, text: log.append(f"[{prefix}] {text.rstrip()}"))
        try:
            player["dvd-device"] = mrl
            player["disc-menu"] = "no"
            player.command("loadfile", "dvd://", "replace")
            player.wait_until_playing(timeout=30)
            deadline = time.monotonic() + 20
            while (player.time_pos or 0) < 1.0:
                self.assertLess(time.monotonic(), deadline, "the disc never played a second")
                time.sleep(0.1)
            self.assertAlmostEqual(player.duration, 4.0, delta=0.5)
            self.assertGreater(player.audio_pts or 0, 0.5, "the disc's audio never played")  # video alone hid a broken disc
            self.assertFalse(any("Can't seek" in line for line in log), "a restarted DVD VM lost its stream")
        except BaseException:
            print("\n".join(log[-300:]), file=sys.stderr)  # what mpv saw, the only clue on a CI runner
            raise
        finally:
            player.terminate()
            proxy.close()
        return Origin.requests

    def test_a_throttled_remote_dvd_plays_and_reopens_from_disk(self):
        first = self.play()
        self.assertGreater(len(list(media.DISK.root.glob("??/*"))), 0)
        self.assertLess(self.play(), first)


class HostLimitTests(unittest.TestCase):
    def setUp(self):
        self.dir = Path(self.enterContext(tempfile.TemporaryDirectory()))
        media.DISK = DiskCache(self.dir / "blocks", 1 << 30)
        self.addCleanup(setattr, media, "DISK", None)
        saved = (dict(media.HOST_LIMITS), media._HOST_LOADED_FOR, media._HOST_AT)

        def restore():
            media.HOST_LIMITS.clear()
            media.HOST_LIMITS.update(saved[0])
            media._HOST_LOADED_FOR, media._HOST_AT = saved[1], saved[2]

        self.addCleanup(restore)
        media.HOST_LIMITS.clear()
        media._HOST_LOADED_FOR = None
        media._HOST_AT = 0.0

    def test_a_settled_limit_is_remembered_for_the_next_open_and_restart(self):
        cache = media.Blocks("https://cdn.example/disc.iso", size=1 << 20)
        self.assertEqual(cache._streams(), 3)
        cache._adapt(False)  # a throttle: 3 -> 1.5, learned as 1
        cache.close()
        opened = media.Blocks("https://cdn.example/other.iso", size=1 << 20)
        try:
            self.assertEqual(opened._streams(), 1)
        finally:
            opened.close()
        persisted = json.loads((self.dir / "hostlimits.json").read_text())
        self.assertEqual(persisted["cdn.example"], 1)
        media.HOST_LIMITS.clear()
        media._HOST_LOADED_FOR = None
        self.assertEqual(media._host_limit("cdn.example"), 1)


if __name__ == "__main__":
    unittest.main()
