"""Socket-free regressions for ISO9660 Blu-ray streaming and the HTTP view."""
import io
import os
import struct
import tempfile
import unittest
import zipfile
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from email.message import Message
from unittest.mock import Mock, patch
from types import SimpleNamespace

import pycdlib

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from isoplay import disc_image, media
from isoplay.app import Player
from isoplay.disc_image import CacheFile, project_iso9660, project_media, project_zip
from PySide6.QtWidgets import QApplication, QMenu


class FileCache:
    def __init__(self, fp):
        self.fp = fp
        self.size = fp.seek(0, 2)
        self.reads = []

    def read(self, pos, size):
        self.reads.append((pos, size))
        self.fp.seek(pos)
        return self.fp.read(size)


class FixtureISO(pycdlib.PyCdlib):
    """Write large media as a sparse file so tests never copy gigabytes."""

    def _output_file_data(self, outfp, blocksize, ino):
        length = ino.get_data_length()
        if length < 1 << 20:
            yield from super()._output_file_data(outfp, blocksize, ino)
            return
        start = ino.extent_location() * 2048
        for offset, data in ((0, b"START"), (4294965246, b"BOUNDARY"), (length - 3, b"END")):
            outfp.seek(start + offset)
            outfp.write(data)
        outfp.seek(start + ((length + 2047) // 2048) * 2048)
        yield length


def fixture(large=False, udf=False, nested=True):
    iso = FixtureISO()
    iso.new(interchange_level=3, udf="2.60" if udf else None)
    def directory(path):
        iso.add_directory(iso_path=path, **({"udf_path": path} if udf else {}))
    def file(path, data, length=None):
        iso.add_fp(io.BytesIO(data), len(data) if length is None else length, iso_path=path,
                   **({"udf_path": path.split(";")[0]} if udf else {}))
    for root, size in (("/BONUS", 20), ("/FEATURE", (5 << 30) + 37 if large else 100)) if nested else (("", 100),):
        if root:
            directory(root)
        directory(root + "/BDMV")
        directory(root + "/BDMV/STREAM")
        file(root + "/BDMV/INDEX.BDMV;1", b"INDX0200" + root.encode())
        file(root + "/BDMV/STREAM/00001.M2TS;1", bytes(size) if size < 1000 else b"", size)
    fp = tempfile.TemporaryFile()
    iso.write_fp(fp)
    iso.close()
    return fp


def iso_fixture(files):
    """An ISO9660 image holding exactly the given {path: payload}."""
    iso = pycdlib.PyCdlib()
    iso.new(interchange_level=3)
    for path, data in files.items():
        parent = path.rpartition("/")[0]
        if parent and parent not in [d for d, _, _ in iso.walk(iso_path="/")]:
            iso.add_directory(iso_path=parent)
        iso.add_fp(io.BytesIO(data), len(data), iso_path=path + ";1")
    fp = tempfile.TemporaryFile()
    iso.write_fp(fp)
    iso.close()
    return fp


def zip_fixture(names, compress=zipfile.ZIP_STORED):
    fp = tempfile.TemporaryFile()
    with zipfile.ZipFile(fp, "w", compress) as z:
        for name in names:
            z.writestr(name, b"\0" * 4096)
    return fp


class Server:
    """Stand in for the loopback server so the suite stays socket-free."""
    server_port = 12345
    def __init__(self, *args): pass
    def serve_forever(self): pass
    def shutdown(self): pass
    def server_close(self): pass


class ZipProjectionTests(unittest.TestCase):
    DVD = ["Movie Rip/VIDEO_TS.IFO", "Movie Rip/VTS_01_0.IFO", "Movie Rip/VTS_01_1.VOB", "Movie Rip/notes.txt"]

    def test_loose_dvd_files_are_republished_under_video_ts(self):
        with zip_fixture(self.DVD) as fp:
            view = project_zip(FileCache(fp))
        self.assertEqual(view.kind, "dvd")
        self.assertEqual(view.disc_root, "Movie Rip")
        self.assertEqual(sorted(next(view.udf.walk(udf_path="/VIDEO_TS"))[2]),
                         ["VIDEO_TS.IFO", "VTS_01_0.IFO", "VTS_01_1.VOB"])  # notes.txt left out

    def test_payload_is_read_straight_from_the_archive(self):
        with zip_fixture(["Rip/VIDEO_TS.IFO", "Rip/VTS_01_1.VOB"]) as fp:
            cache = FileCache(fp)
            view = project_zip(cache)
            fp.seek(0)
            raw = fp.read()
            # Every byte the image serves for a file must be the archive's own bytes, uncopied.
            for start, length, _ in view.files:
                self.assertEqual(view.read(start, length), b"\0" * 4096)
            self.assertLess(view.size, len(raw) + (1 << 20))

    def test_a_compressed_disc_is_refused_rather_than_half_played(self):
        with zip_fixture(self.DVD, zipfile.ZIP_DEFLATED) as fp:
            with self.assertRaises(OSError) as caught:
                project_zip(FileCache(fp))
        self.assertIn("compressed", str(caught.exception))

    def test_a_zip_of_loose_media_plays_its_biggest_file(self):
        with zip_fixture(["holiday/notes.txt", "holiday/clip.mp4"]) as fp:
            view = project_zip(FileCache(fp))
            self.addCleanup(view.close)
            self.assertEqual((view.name, view.kind, view.size), ("clip.mp4", None, 4096))
            self.assertEqual(view.read(0, 4096), b"\0" * 4096)

    def test_a_zip_with_nothing_playable_is_refused(self):
        with zip_fixture(["holiday/notes.txt"]) as fp:
            with self.assertRaises(OSError) as caught:
                project_zip(FileCache(fp))
        self.assertIn("No playable media", str(caught.exception))

    def test_a_compressed_video_says_so_rather_than_claiming_there_is_none(self):
        with zip_fixture(["holiday/clip.mp4"], zipfile.ZIP_DEFLATED) as fp:
            with self.assertRaises(OSError) as caught:
                project_zip(FileCache(fp))
        self.assertIn("compressed", str(caught.exception))


def raw_cd(cooked):
    """A cooked (2048-byte sector) image as a raw MODE2 track: sync, header and subheader around each sector."""
    data = cooked.read() if hasattr(cooked, "read") else cooked
    return b"".join(disc_image.SYNC + bytes([0, 2, 0, 2]) + bytes(8) + data[i:i + 2048].ljust(2048, b"\0") + bytes(280)
                    for i in range(0, len(data), 2048))


def mpeg_sector(pts):
    """A raw Form 2 sector holding an MPEG-2 video packet shown at `pts` (90 kHz)."""
    times = bytes([0x21 | (pts >> 30 & 7) << 1, pts >> 22 & 255, (pts >> 15 & 127) << 1 | 1, pts >> 7 & 255,
                   (pts & 127) << 1 | 1])
    packet = b"\0\0\1\xba" + bytes(10) + b"\0\0\1\xe0\x07\xec\x81\x80\x05" + times
    return disc_image.SYNC + bytes([0, 0, 0, 2]) + bytes(8) + packet.ljust(2324, b"\0") + bytes(4)


class CDImageTests(unittest.TestCase):
    """BIN/CUE CDs: a Video CD's MPEG track plays raw, a Photo CD becomes a slideshow."""

    @staticmethod
    def cd_g(packs, start=2):
        """The .cdg stream a CD+G audio CD's view serves for its R-W `packs`, its timeline `start` sectors in."""
        sectors, swap = len(packs) // 96, {1: 18, 18: 1, 2: 5, 5: 2, 3: 23, 23: 3}
        disc = bytearray(len(packs))  # as written: symbol i a pack late per i % 8, three pairs swapped
        for k in range(sectors * 4):
            for i in range(24):
                if k + swap.get(i, i) % 8 < sectors * 4:
                    disc[(k + swap.get(i, i) % 8) * 24 + swap.get(i, i)] = packs[k * 24 + i]
        sub = bytearray()  # CloneCD: per sector, the P to W channels 12 bytes each, R-W the symbols' bits
        for s in range(sectors):
            symbols = disc[s * 96:s * 96 + 96]
            sub += bytes(24) + b"".join(
                bytes(sum((symbols[b * 8 + i] >> (5 - ch) & 1) << (7 - i) for i in range(8)) for b in range(12))
                for ch in range(6))
        cue = b'FILE "a.img" BINARY\n  TRACK 01 AUDIO\n    INDEX 1 00:00:%02d\n' % start
        view = disc_image.audio_cd("a.cue", cue, {"a.img": disc_image._Bytes(bytes(sectors * 2352))},
                                   disc_image._Bytes(bytes(sub)))
        return view.route("/" + view.graphics)

    def test_a_cd_g_discs_subchannel_is_served_as_its_graphics(self):
        sectors, start = 12, 2
        packs = bytes((i * 7 + j) % 64 if j else 0 for i in range(sectors * 4) for j in range(24))  # no commands
        graphics = self.cd_g(packs, start)
        live = (sectors * 4 - 8) * 24  # the last 7 packs' later symbols are past the disc's end
        self.assertEqual(graphics.read(0, live - start * 96), packs[start * 96:live])
        self.assertEqual(graphics.read(5, 61), packs[start * 96 + 5:start * 96 + 66])

    def test_tiles_on_channels_cd_g_players_hide_are_left_out(self):
        tile = bytes([9, 6, 0, 0, 0, 1, 5, 3] + [0x3F] * 12 + [0] * 4)
        second = bytes([9, 6, 0, 0, 0, 0x21, 9, 3] + [0x3F] * 12 + [0] * 4)  # channel 2: CD+EG's second frame
        fifth = bytes([9, 38, 0, 0, 0x10, 1, 9, 3] + [0x3F] * 12 + [0] * 4)  # an XOR tile on channel 4
        packs = bytearray(12 * 96)
        packs[192:192 + 72] = tile + second + fifth
        self.assertEqual(self.cd_g(bytes(packs)).read(0, 72), tile + bytes(48))

    def test_photo_cd_pictures_are_listed_and_served_whole(self):
        picture = bytes(range(256)) * 20  # spans three sectors
        with iso_fixture({"/PHOTO_CD/INFO.PCD": b"info", "/PHOTO_CD/IMAGES/IMG0001.PCD": picture}) as fp:
            fp.seek(0)
            raw = raw_cd(fp)
        view = disc_image.project_cd({"disc.bin": FileCache(io.BytesIO(raw))})
        self.assertIsInstance(view, disc_image.Slideshow)
        self.assertEqual(view.badge, "photocd")
        view.base = "http://127.0.0.1:1"
        listed = view.route("/list.txt")
        self.assertEqual(listed.read(0, listed.size), b"http://127.0.0.1:1/IMG0001.pcd\n")
        served = view.route("/IMG0001.pcd")
        self.assertEqual(served.read(0, served.size), picture)

    def test_photo_cd_pictures_are_found_in_a_tree_pycdlib_refuses(self):
        picture = bytes(range(256)) * 20
        with iso_fixture({"/PHOTO_CD/INFO.PCD": b"info", "/PHOTO_CD/IMAGES/IMG0001.PCD": picture}) as fp:
            fp.seek(0)
            raw = raw_cd(fp)
        refused = pycdlib.pycdlibexception.PyCdlibInvalidInput("Failed adding duplicate name to parent")
        music = bytes(range(256)) * 2352
        with patch.object(disc_image, "_walk_iso9660", side_effect=refused):
            view = disc_image.project_cd({"t1.bin": FileCache(io.BytesIO(raw)), "t2.bin": FileCache(io.BytesIO(music))})
        self.assertEqual(list(view.images), ["IMG0001.pcd"])
        served = view.route("/IMG0001.pcd")
        self.assertEqual(served.read(0, served.size), picture)
        self.assertEqual(view.locate("http://h"), "edl://!new_stream;%23%mf://@http://h/list.txt;!new_stream;%18%http://h/audio.wav;")
        wav = view.route("/audio.wav")
        self.assertEqual((wav.read(0, 4), wav.read(44, wav.size)), (b"RIFF", music))

    def test_photo_cd_in_one_bin_plays_the_audio_its_cue_sheet_places(self):
        pictures = {f"/PHOTO_CD/IMAGES/IMG000{i}.PCD": b"pic" for i in (1, 2)}
        with iso_fixture({"/PHOTO_CD/INFO.PCD": b"info", **pictures}) as fp:
            fp.seek(0)
            data = raw_cd(fp)
        music = bytes(range(252)) * (176400 * 18 // 252)  # 18 s of CD audio
        frames = len(data) // 2352
        cue = (b'FILE "disc.bin" BINARY\n  TRACK 01 MODE2/2352\n    INDEX 01 00:00:00\n'
               b'  TRACK 02 AUDIO\n    INDEX 00 %02d:%02d:%02d\n    INDEX 1 %02d:%02d:%02d\n'
               % (frames // 4500, frames // 75 % 60, frames % 75, (frames + 150) // 4500, (frames + 150) // 75 % 60, frames % 75))
        view = disc_image.project_cd({"disc.bin": FileCache(io.BytesIO(data + bytes(150 * 2352) + music))}, cue)
        wav = view.route("/audio.wav")
        self.assertEqual(wav.read(44, wav.size), music)  # the 2 s pregap left out
        self.assertEqual((view.fps, view.chapters), (1 / 9, [0, 9]))  # the two pictures spread over the music

    def test_video_cd_plays_its_mpeg_track_not_its_data_track(self):
        with iso_fixture({"/VCD/INFO.VCD": b"VIDEO_CD"}) as fp:
            fp.seek(0)
            data = raw_cd(fp)
        movie = raw_cd(b"\0\0\1\xba" * 4096)  # MPEG packs, no filesystem
        view = disc_image.project_cd({"t1.bin": FileCache(io.BytesIO(data)), "t2.bin": FileCache(io.BytesIO(movie))})
        self.assertEqual((view.name, view.size), ("t2.bin", len(movie)))

    @staticmethod
    def video_cd(*entries):
        """A Video CD's data track (ISO9660 marker, ENTRIES.VCD at sector 151) of 160 sectors, then
        MPEG tracks of 200; entries: (track, sector) entry points."""
        bcd = lambda n: n // 10 * 16 + n % 10  # noqa: E731
        listing = b"ENTRYVCD\x01\x01" + len(entries).to_bytes(2, "big") + b"".join(
            bytes([bcd(t), bcd((lba + 150) // 4500), bcd((lba + 150) // 75 % 60), bcd((lba + 150) % 75)]) for t, lba in entries)
        cooked = bytearray(160 * 2048)
        cooked[16 * 2048:16 * 2048 + 6] = b"\x01CD001"
        cooked[151 * 2048:151 * 2048 + len(listing)] = listing
        movie = raw_cd(b"\0\0\1\xba" * 512 * 200)
        tracks = {"t1.bin": raw_cd(bytes(cooked))}
        tracks.update({f"t{t}.bin": movie for t in sorted({t for t, _ in entries})})
        return {name: FileCache(io.BytesIO(data)) for name, data in tracks.items()}

    def test_video_cd_entry_points_are_its_chapters(self):
        tracks = self.video_cd((2, 160), (2, 175), (2, 190))
        tracks["Disc 2 (Track 1).bin"] = FileCache(io.BytesIO(bytes(2352 * 10)))  # a zip holding the next disc too
        view = disc_image.project_cd(tracks)
        self.assertEqual(view.name, "Track 02.mpg")
        self.assertEqual(view.size, 200 * 2352)  # from its first entry to the end of its own .bin
        self.assertEqual(view.chapters, [0, 0.2, 0.4])  # 75 sectors a second
        self.assertEqual(view.badge, "vcd")

    def test_video_cd_tracks_play_in_turn(self):
        view = disc_image.project_cd(self.video_cd((2, 160), (2, 235), (3, 360)))
        self.assertEqual(view.locate("http://h"),  # each track's length: the timeline's, whatever its timestamps say
                         "edl://%23%http://h/Track%2002.mpg,length=0.667;%23%http://h/Track%2003.mpg,length=0.667")
        self.assertEqual(view.route("/Track%2002.mpg").size, 200 * 2352)
        self.assertEqual(view.chapters, [0, 1, (200 - 150) / 75])  # the next track's pregap left out

    def test_video_cd_chapters_use_their_presentation_times_when_the_bitrate_varies(self):
        bcd = lambda n: n // 10 * 16 + n % 10  # noqa: E731
        msf = lambda lba: bytes([bcd((lba + 150) // 4500), bcd((lba + 150) // 75 % 60), bcd((lba + 150) % 75)])  # noqa: E731
        entries = (160, 310, 460)
        listing = b"ENTRYVCD\x01\x01\x00\x03" + b"".join(bytes([bcd(2)]) + msf(lba) for lba in entries)
        cooked = bytearray(160 * 2048)
        cooked[16 * 2048:16 * 2048 + 6] = b"\x01CD001"
        cooked[151 * 2048:151 * 2048 + len(listing)] = listing
        # 600 movie sectors: the first 300 play at ten a second, the rest at one a second
        movie = b"".join(mpeg_sector(i * 9000 if i < 300 else 300 * 9000 + (i - 300) * 90000) for i in range(600))
        view = disc_image.project_cd({"disc.bin": FileCache(io.BytesIO(raw_cd(bytes(cooked)) + movie))})
        self.assertEqual(view.chapters, [0, 15, 30])  # by presentation time, not by sector
        restarted = b"".join(mpeg_sector(i % 300 * 9000) for i in range(600))  # a clip whose times begin again
        view = disc_image.project_cd({"disc.bin": FileCache(io.BytesIO(raw_cd(bytes(cooked)) + restarted))})
        self.assertEqual(view.chapters, sorted(view.chapters))  # by sector then, still in order

    def test_a_cvd_tracks_subtitles_are_harvested_as_ass(self):
        def pts_bytes(pts):  # a PES timestamp, as mpeg_sector writes it
            return bytes([0x21 | (pts >> 30 & 7) << 1, pts >> 22 & 255, (pts >> 15 & 127) << 1 | 1, pts >> 7 & 255,
                          (pts & 127) << 1 | 1])

        bcd = lambda n: n // 10 * 16 + n % 10  # noqa: E731
        msf = lambda lba: bytes([bcd((lba + 150) // 4500), bcd((lba + 150) // 75 % 60), bcd((lba + 150) % 75)])  # noqa: E731
        listing = b"ENTRYVCD\x01\x01\x00\x01" + bytes([bcd(2)]) + msf(160)
        cooked = bytearray(160 * 2048)
        cooked[16 * 2048:16 * 2048 + 6] = b"\x01CD001"
        cooked[151 * 2048:151 * 2048 + len(listing)] = listing
        rows = ([1, 1, 0, 0, 1, 0, 0, 0], [0, 1, 1, 0, 0, 1, 1, 0],
                [1, 0, 0, 0, 0, 0, 1, 1], [0, 0, 1, 1, 1, 1, 0, 0])
        def encode(rows_):  # OGT RLE for one field: 2 bits per pixel, lines padded to a byte
            out = bytearray()
            for row in rows_:
                byte = 0
                for i, v in enumerate(row):
                    byte |= v << (6 - 2 * (i % 4))
                    if i % 4 == 3:
                        out.append(byte)
                        byte = 0
                if len(row) % 4:
                    out.append(byte)
            return bytes(out)
        fields = [encode(rows[0::2]), encode(rows[1::2])]
        palette = bytes([0, 128, 128, 0, 200, 128, 90, 255, 0, 128, 128, 255, 0, 128, 128, 255])
        header = struct.pack(">HBBIHHHH", 0, 8, 0, 180000, 10, 20, 8, 4) + palette + bytes([0]) + struct.pack(">H", len(fields[0]))
        # size field counts everything after its own 4 bytes; the header above is 35 bytes with the size field
        body = struct.pack(">H", 35 - 4 + len(fields[0]) + len(fields[1])) + header[2:] + fields[0] + fields[1]
        payload = bytes([0x70, 0, 0x80, 0, 0]) + body
        pes = b"\x00\x00\x01\xbd" + struct.pack(">H", 3 + 5 + len(payload)) + b"\x81\x80\x05" + pts_bytes(180000) + payload
        bd_sector = disc_image.SYNC + bytes([0, 0, 0, 2]) + bytes(8) + pes.ljust(2324, b"\0") + bytes(4)
        movie = [mpeg_sector(i * 600) for i in range(300)]
        movie[150] = bd_sector
        view = disc_image.project_cd({"disc.bin": FileCache(io.BytesIO(raw_cd(bytes(cooked)) + b"".join(movie)))})
        self.assertEqual(view.subtitles, ["subtitles.ass"])
        ass = view.route("/subtitles.ass").read(0, 10 ** 6).decode()
        self.assertIn("Dialogue: 0,0:00:02.00,0:00:04.00", ass)
        self.assertIn("\\1c&H", ass)
        self.assertEqual(view.name, "Track 02.mpg")

    def test_a_cvd_plays_its_tracks_from_where_its_sheet_puts_them_at_their_own_rate(self):
        bcd = lambda n: n // 10 * 16 + n % 10  # noqa: E731
        msf = lambda lba: bytes([bcd((lba + 150) // 4500), bcd((lba + 150) // 75 % 60), bcd((lba + 150) % 75)])  # noqa: E731
        # as ENTRIES has it, without the pregaps: track 2 at 160, track 3 (and 1 s into it) 300 sectors early
        listing = b"ENTRYVCD\x01\x01\x00\x03" + b"".join(bytes([bcd(t)]) + msf(lba) for t, lba in ((2, 160), (3, 610), (3, 760)))
        cooked = bytearray(160 * 2048)
        cooked[16 * 2048:16 * 2048 + 6] = b"\x01CD001"
        cooked[151 * 2048:151 * 2048 + len(listing)] = listing
        song = b"".join(mpeg_sector(i * 600) for i in range(300))  # 300 sectors at 150 a second
        gap, repeat = raw_cd(bytes(150 * 2048)), song[-150 * 2352:]
        disc = raw_cd(bytes(cooked)) + gap + song + repeat + gap + song + repeat
        cue = b'FILE "disc.bin" BINARY\n  TRACK 01 MODE2/2352\n    INDEX 01 00:00:00\n' \
              b'  TRACK 02 MODE2/2352\n    INDEX 01 00:04:10\n  TRACK 03 MODE2/2352\n    INDEX 01 00:12:10\n'
        view = disc_image.project_cd({"disc.bin": FileCache(io.BytesIO(disc))}, cue)
        self.assertEqual(view.route("/Track%2002.mpg").size, 2352 * 300)  # the repeat after it left out
        self.assertEqual(view.route("/Track%2003.mpg").read(0, 2352 * 300), song)
        for got, want in zip([*view.lengths.values(), *view.chapters], [2, 2, 0, 2, 3]):  # the video's first to last time
            self.assertAlmostEqual(got, want, delta=0.01)

    def test_a_cd_i_karaoke_disc_plays_each_mpeg_track_its_sheet_places(self):
        with iso_fixture({"/MPEGAV/MUSIC01.DAT": b"one", "/MPEGAV/MUSIC02.DAT": b"two",
                          "/CDI/KARAOKE.APP": b"app"}) as fp:
            fp.seek(0)
            data = raw_cd(fp)
        song = b"".join(mpeg_sector(i * 600) for i in range(300))  # 300 sectors at 150 a second
        gap = raw_cd(bytes(150 * 2048))  # each MPEG track's pregap, as its sheet's INDEX 00 holds
        tracks = {"t1.bin": data, "t2.bin": gap + song, "t3.bin": gap + song}
        cue = b'FILE "t1.bin" BINARY\n  TRACK 01 MODE2/2352\n    INDEX 01 00:00:00\n' \
              b'FILE "t2.bin" BINARY\n  TRACK 02 MODE2/2352\n    INDEX 00 00:00:00\n    INDEX 01 00:02:00\n' \
              b'FILE "t3.bin" BINARY\n  TRACK 03 MODE2/2352\n    INDEX 00 00:00:00\n    INDEX 01 00:02:00\n'
        view = disc_image.project_cd({n: FileCache(io.BytesIO(d)) for n, d in tracks.items()}, cue)
        self.assertEqual(view.route("/Track%2002.mpg").size, 2352 * 450)  # to the next track's start; its length leaves the pregap out
        self.assertEqual(view.route("/Track%2003.mpg").read(0, 2352 * 300), song)  # its pregap left out
        for got, want in zip([*view.lengths.values(), *view.chapters], [1.993, 1.993, 0, 1.993]):
            self.assertAlmostEqual(got, want, delta=0.01)
        self.assertEqual(view.locate("http://h"),
                         "edl://%23%http://h/Track%2002.mpg,length=1.993;%23%http://h/Track%2003.mpg,length=1.993")
        whole = b"".join(tracks.values())  # the same disc ripped to one .bin
        first = len(data) // 2352
        sheet = ('FILE "disc.bin" BINARY\n  TRACK 01 MODE2/2352\n    INDEX 01 00:00:00\n' + "".join(
            f"  TRACK {n:02} MODE2/2352\n    INDEX 01 {at // 4500:02}:{at // 75 % 60:02}:{at % 75:02}\n"
            for n, at in ((2, first + 150), (3, first + 600)))).encode()
        view = disc_image.project_cd({"disc.bin": FileCache(io.BytesIO(whole))}, sheet)
        self.assertEqual(view.route("/Track%2003.mpg").read(0, 2352 * 300), song)

    def test_a_video_header_at_a_sectors_end_is_not_read_past_it(self):
        payload = bytearray(2324)
        payload[2300:2304], payload[2306:2322], payload[2322] = b"\0\0\1\xe0", b"\xff" * 16, 0x40
        self.assertEqual(disc_image._video_pts(bytes(24) + bytes(payload) + bytes(4)), [])

    def test_an_audio_cd_is_not_mistaken_for_either(self):
        self.assertIsNone(disc_image.project_cd({"track.bin": FileCache(io.BytesIO(bytes(2352 * 20)))}))

    def test_a_zipped_audio_cd_serves_its_cue_with_names_mpv_can_fetch(self):
        fp = tempfile.TemporaryFile()
        with zipfile.ZipFile(fp, "w") as z:
            z.writestr("Album/Album.cue", 'FILE "Album (Track 1).bin" BINARY\r\n  TRACK 01 AUDIO\r\n    INDEX 01 00:00:00\r\n')
            z.writestr("Album/Album (Track 1).bin", bytes(2352 * 4))
        with fp:
            view = project_zip(FileCache(fp))
            self.assertEqual((view.name, view.badge), ("Album.cue", "audiocd"))
            cue = view.route("/Album.cue")
            self.assertIn(b'FILE "Album%20%28Track%201%29.bin.wav" WAVE\r\n', cue.read(0, cue.size))
            wav = view.route("/Album%20%28Track%201%29.bin.wav")
            self.assertEqual(wav.size, 44 + 2352 * 4)
            self.assertEqual(wav.read(0, 12), b"RIFF" + (36 + 2352 * 4).to_bytes(4, "little") + b"WAVE")
            self.assertEqual(wav.read(44, 2352 * 4), bytes(2352 * 4))  # the PCM itself, untouched

    def test_a_local_audio_cd_is_served_as_its_cue(self):
        with tempfile.TemporaryDirectory() as d:
            album = os.path.join(d, "Album")
            os.mkdir(album)
            with open(os.path.join(album, "Album.cue"), "w") as f:
                f.write('FILE "Album (Track 1).bin" BINARY\n  TRACK 01 AUDIO\n    INDEX 01 00:00:00\n')
            with open(os.path.join(album, "Album (Track 1).bin"), "wb") as f:
                f.write(bytes(2352 * 4))
            with patch.object(media, "ThreadingHTTPServer", Server):
                for opened in (album, os.path.join(album, "Album (Track 1).bin")):
                    mrl, _, served, _, _ = media.prepare(opened)
                    self.addCleanup(served.close)
                    self.assertEqual(mrl, "http://127.0.0.1:12345/Album.cue")

    def test_a_svcd_release_folder_offers_its_discs_not_its_trailer(self):
        with tempfile.TemporaryDirectory() as d:
            payload = b""
            for cache in self.video_cd((2, 160), (2, 175)).values():
                cache.fp.seek(0)
                payload += cache.fp.read()
            sheet = ('FILE "disc.bin" BINARY\n  TRACK 01 MODE2/2352\n    INDEX 01 00:00:00\n'
                     '  TRACK 02 MODE2/2352\n    INDEX 01 00:02:10\n')
            for cd in ("CD1", "CD2"):
                os.mkdir(os.path.join(d, cd))
                with open(os.path.join(d, cd, "disc.bin"), "wb") as f:
                    f.write(payload)
                with open(os.path.join(d, cd, "disc.cue.txt"), "w") as f:
                    f.write(sheet)
            os.mkdir(os.path.join(d, "Sample"))
            with open(os.path.join(d, "Sample", "sample.mpg"), "wb") as f:
                f.write(b"clip")
            with open(os.path.join(d, "trailer.avi"), "wb") as f:
                f.write(b"clip")
            with patch.object(media, "ThreadingHTTPServer", Server):
                for opened, root in ((d, os.path.join(d, "CD1")), (d, os.path.join(d, "CD2")),
                                     (os.path.join(d, "CD1", "disc.cue.txt"), None),
                                     (os.path.join(d, "CD1", "disc.bin"), None)):
                    mrl, _, served, discs, chosen = media.prepare(opened, disc_root=root)
                    self.addCleanup(served.close)
                    self.assertEqual(mrl, "http://127.0.0.1:12345/Track%2002.mpg")
                    self.assertEqual(chosen, root)
                    if root:
                        self.assertEqual(discs, (os.path.join(d, "CD1"), os.path.join(d, "CD2")))

    def test_an_mp3_with_a_cdg_beside_it_is_served_with_its_pictures(self):
        with tempfile.TemporaryDirectory() as d:
            song, pictures = Path(d) / "song.mp3", Path(d) / "song.cdg"
            song.write_bytes(b"mp3-bytes")
            pictures.write_bytes(b"cdg-bytes")
            with patch.object(media, "ThreadingHTTPServer", Server):
                for opened in (str(song), d):
                    mrl, _, served, _, _ = media.prepare(opened)
                    self.addCleanup(served.close)
                    self.assertEqual(mrl, "http://127.0.0.1:12345/song.mp3")
                    self.assertEqual(served.view.graphics, "graphics.cdg")
                    self.assertEqual(served.view.route("/graphics.cdg").read(0, 9), b"cdg-bytes")
                    self.assertEqual(served.view.route("/song.mp3").read(0, 9), b"mp3-bytes")

    def test_a_folder_of_loose_media_plays_in_turn(self):
        with tempfile.TemporaryDirectory() as d:
            for name in ("b.mp4", "a.mp4"):
                (Path(d) / name).write_bytes(b"media-" + name.encode())
            with patch.object(media, "ThreadingHTTPServer", Server):
                mrl, _, served, _, _ = media.prepare(d)
                self.addCleanup(served.close)
                self.assertTrue(mrl.startswith("edl://"))
                self.assertLess(mrl.index("a.mp4"), mrl.index("b.mp4"))
                self.assertEqual(served.view.route("/a.mp4").read(0, 11), b"media-a.mp4")

    def test_a_folder_of_nested_loose_media_plays_in_turn(self):
        with tempfile.TemporaryDirectory() as d:
            for rel in ("b.mp4", "a.mp4"):
                (Path(d) / rel).write_bytes(b"media-" + rel.encode())
            sub = Path(d) / "sub"
            sub.mkdir()
            (sub / "c.flac").write_bytes(b"media-c.flac")
            with patch.object(media, "ThreadingHTTPServer", Server):
                mrl, _, served, _, _ = media.prepare(d)
                self.addCleanup(served.close)
                self.assertTrue(mrl.startswith("edl://"))
                self.assertLess(mrl.index("a.mp4"), mrl.index("b.mp4"))
                self.assertLess(mrl.index("b.mp4"), mrl.index("c.flac"))
                self.assertEqual(served.view.route("/c.flac").read(0, 12), b"media-c.flac")

    def test_a_folder_with_repeated_names_plays_each_by_its_path(self):
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "track.mp4").write_bytes(b"top")
            sub = Path(d) / "sub"
            sub.mkdir()
            (sub / "track.mp4").write_bytes(b"nested!")
            with patch.object(media, "ThreadingHTTPServer", Server):
                mrl, _, served, _, _ = media.prepare(d)
                self.addCleanup(served.close)
                self.assertTrue(mrl.startswith("edl://"))
                self.assertIn("sub/track.mp4", mrl)
                self.assertEqual(served.view.route("/track.mp4").read(0, 3), b"top")
                self.assertEqual(served.view.route("/sub/track.mp4").read(0, 7), b"nested!")

    def test_a_folder_holding_a_disc_image_opens_the_image(self):
        fixture = Path(__file__).parent / "fixtures" / "tiny-dvd.iso"
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "tiny-dvd.iso").write_bytes(fixture.read_bytes())
            (Path(d) / "notes.txt").write_text("a rip, zipped or not")
            with patch.object(media, "ThreadingHTTPServer", Server):
                mrl, kind, served, _, _ = media.prepare(d)
                if served:
                    self.addCleanup(served.close)
                self.assertEqual(kind, "dvd")

    def test_a_stray_img_beside_loose_media_does_not_hijack_the_folder(self):
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "a.mp4").write_bytes(b"first")
            (Path(d) / "b.mp4").write_bytes(b"second")
            (Path(d) / "floppy.img").write_bytes(b"not a disc image at all")
            with patch.object(media, "ThreadingHTTPServer", Server):
                mrl, _, served, _, _ = media.prepare(d)
                self.addCleanup(served.close)
                self.assertTrue(mrl.startswith("edl://"))
                self.assertIn("a.mp4", mrl)
                self.assertNotIn("floppy", mrl)

    def test_a_cue_over_loose_audio_files_is_handed_to_mpv_as_it_lies(self):
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "album.flac").write_bytes(b"flac")
            cue = Path(d) / "album.cue"
            cue.write_text('FILE "album.flac" FLAC\n  TRACK 01 AUDIO\n    INDEX 01 00:00:00\n')
            self.assertEqual(media.prepare(str(cue)), (str(cue), None, None, (), None))
            self.assertEqual(media.prepare(d)[0], str(cue))

    def test_a_zipped_mp3g_pair_and_a_zipped_album_cue_are_served_by_name(self):
        fp = tempfile.TemporaryFile()
        with zipfile.ZipFile(fp, "w") as z:
            z.writestr("song.mp3", b"mp3-bytes")
            z.writestr("song.cdg", b"cdg-bytes")
        with fp:
            view = project_zip(FileCache(fp))
            self.assertEqual(view.graphics, "graphics.cdg")
            self.assertEqual(view.route("/graphics.cdg").read(0, 9), b"cdg-bytes")
        fp = tempfile.TemporaryFile()
        with zipfile.ZipFile(fp, "w") as z:
            z.writestr("album/album.cue", 'FILE "album.flac" FLAC\n  TRACK 01 AUDIO\n    INDEX 01 00:00:00\n')
            z.writestr("album/album.flac", b"flac-bytes")
        with fp:
            view = project_zip(FileCache(fp))
            self.assertEqual(view.name, "album.cue")
            self.assertEqual(view.route("/album.flac").read(0, 10), b"flac-bytes")

    def test_a_zipped_pack_of_loose_media_plays_in_turn(self):
        fp = tempfile.TemporaryFile()
        with zipfile.ZipFile(fp, "w") as z:
            z.writestr("pack/sub/03 - Third.flac", b"third-track")
            z.writestr("pack/02 - Second.mp4", b"second-video")
            z.writestr("pack/thumb.jpg", b"cover")
            z.writestr("pack/01 - First.mp4", b"first-video")
        with fp:
            view = project_zip(FileCache(fp))
            self.assertIsNone(view.name)  # the lot in turn, not the largest alone
            located = view.locate("http://h")
            self.assertLess(located.index("01"), located.index("02"))
            self.assertLess(located.index("02"), located.index("03"))
            self.assertEqual(view.route("/03%20-%20Third.flac").read(0, 11), b"third-track")

    def test_a_zipped_pack_with_repeated_names_plays_each_by_its_path(self):
        fp = tempfile.TemporaryFile()
        with zipfile.ZipFile(fp, "w") as z:
            z.writestr("cd1/track.mp4", b"small")
            z.writestr("cd2/track.mp4", b"a much larger second track")
        with fp:
            view = project_zip(FileCache(fp))
            self.assertIsNone(view.name)
            located = view.locate("http://h")
            self.assertLess(located.index("cd1/track.mp4"), located.index("cd2/track.mp4"))
            self.assertEqual(view.route("/cd1/track.mp4").read(0, 5), b"small")
            self.assertEqual(view.route("/cd2/track.mp4").read(0, 26), b"a much larger second track")

    def test_a_zipped_audio_cd_with_a_renamed_sheet_serves_its_cue(self):
        fp = tempfile.TemporaryFile()
        with zipfile.ZipFile(fp, "w") as z:
            z.writestr("Album/Album.cue.txt", 'FILE "Album (Track 1).bin" BINARY\r\n  TRACK 01 AUDIO\r\n    INDEX 01 00:00:00\r\n')
            z.writestr("Album/Album (Track 1).bin", bytes(2352 * 4))
        with fp:
            view = project_zip(FileCache(fp))
            self.assertEqual((view.name, view.badge), ("Album.cue.txt", "audiocd"))
            self.assertEqual(view.route("/Album.cue.txt").read(0, 11), b'FILE "Album')

    def test_a_sheet_naming_its_bin_in_another_encoding_opens_the_bin_beside_it(self):
        with tempfile.TemporaryDirectory() as d:
            with open(os.path.join(d, "爱多.cue"), "wb") as f:
                f.write('FILE "爱多.bin" BINARY\n  TRACK 01 AUDIO\n    INDEX 01 00:00:00\n'.encode("gbk"))
            with open(os.path.join(d, "爱多.bin"), "wb") as f:
                f.write(bytes(2352 * 4))
            self.assertEqual(media._cue_tracks(media.Path(d) / "爱多.cue"), [media.Path(d) / "爱多.bin"])
            os.rename(os.path.join(d, "爱多.cue"), os.path.join(d, "爱多.cue.txt"))  # as some releases rename it
            self.assertEqual(media._cue_tracks(media.Path(d) / "爱多.cue.txt"), [media.Path(d) / "爱多.bin"])

    def test_a_clonecd_rip_opens_with_its_graphics_and_a_disc_image_with_a_sheet_stays_one(self):
        with tempfile.TemporaryDirectory() as d:
            cue = 'FILE "{}" BINARY\n  TRACK 01 AUDIO\n    INDEX 1 00:00:00\n'
            with open(os.path.join(d, "CD.cue"), "w") as f:
                f.write(cue.format("CD.img"))
            with open(os.path.join(d, "CD.img"), "wb") as f:
                f.write(bytes(2352 * 4))
            with open(os.path.join(d, "CD.sub"), "wb") as f:
                f.write(bytes(96 * 4))
            with patch.object(media, "ThreadingHTTPServer", Server):
                for opened in ("", "CD.cue", "CD.img"):
                    mrl, _, served, _, _ = media.prepare(os.path.join(d, opened))
                    self.addCleanup(served.close)
                    self.assertEqual((mrl, served.view.graphics), ("http://127.0.0.1:12345/CD.cue", "graphics.cdg"))
            with iso_fixture({"/README.TXT": b"hi"}) as fp, open(os.path.join(d, "CD.img"), "wb") as f:
                fp.seek(0)
                f.write(fp.read())
            self.assertEqual(media.prepare(os.path.join(d, "CD.img"))[0], os.path.join(d, "CD.img"))
            with open(os.path.join(d, "CD.cue"), "w") as f:
                f.write(cue.format("gone.img"))
            os.remove(os.path.join(d, "CD.img"))
            with self.assertRaises(OSError):
                media.prepare(d)


class TitleLiftTests(unittest.TestCase):
    """Formats mpv plays but cannot navigate: the main title is served as itself."""

    def test_hd_dvd_joins_its_own_evo_set_only(self):
        with iso_fixture({"/HVDVD_TS/HV000M01.EVO": b"trailer",
                          "/HVDVD_TS/HV001M01.EVO": b"feature-one" * 40,
                          "/HVDVD_TS/HV001M02.EVO": b"feature-two" * 10,
                          "/HVDVD_TS/HV001I01.IFO": b"ifo"}) as fp:
            view = project_media(FileCache(fp))
            self.addCleanup(view.close)
            self.assertEqual(view.name, "HV001M01.evo")  # HV000M01 is a different title
            self.assertEqual(view.read(0, view.size), b"feature-one" * 40 + b"feature-two" * 10)

    def test_a_sacd_images_dsd_track_is_lifted_as_its_main_title(self):
        with iso_fixture({"/SACD/STEREO.DFF": b"dsd" * 100, "/SACD/TOC.TOC": b"toc"}) as fp:
            view = project_media(FileCache(fp))
            self.addCleanup(view.close)
            self.assertEqual((view.name, view.read(0, view.size)), ("STEREO.dff", b"dsd" * 100))

    def test_video_cd_concatenates_its_sequences(self):
        with iso_fixture({"/MPEGAV/AVSEQ01.DAT": b"one", "/MPEGAV/AVSEQ02.DAT": b"two"}) as fp:
            view = project_media(FileCache(fp))
            self.addCleanup(view.close)
            self.assertEqual((view.name, view.read(0, view.size)), ("AVSEQ01.dat", b"onetwo"))

    def test_an_image_with_nothing_playable_is_left_to_mpv(self):
        with iso_fixture({"/README.TXT": b"nothing here"}) as fp:
            self.assertIsNone(project_media(FileCache(fp)))

    def _local(self, name, fp):
        path = os.path.join(self.enterContext(tempfile.TemporaryDirectory()), name)
        fp.seek(0)
        with open(path, "wb") as out:
            out.write(fp.read())
        with patch.object(media, "ThreadingHTTPServer", Server):
            result = media.prepare(path)
        self.addCleanup(result[2].close)
        return result

    def test_a_local_zip_no_longer_has_to_be_extracted(self):
        with zip_fixture(["Rip/VIDEO_TS.IFO", "Rip/VTS_01_1.VOB"]) as fp:
            mrl, kind, _, _, root = self._local("rip.zip", fp)
        self.assertEqual((kind, root), ("dvd", "Rip"))
        self.assertEqual(mrl, "http://127.0.0.1:12345/disc.iso")

    def test_a_local_iso9660_bluray_gets_its_menus_like_a_linked_one(self):
        with fixture(nested=False) as fp:
            mrl, kind, proxy, _, _ = self._local("movie.iso", fp)
        self.assertEqual((kind, mrl), ("bluray", "http://127.0.0.1:12345/disc.iso"))
        projected = pycdlib.PyCdlib()
        projected.open_fp(CacheFile(proxy.view))
        self.addCleanup(projected.close)
        self.assertTrue(projected.has_udf())  # libbluray can read this, the file on disk it cannot

    def test_a_lifted_title_keeps_its_name_so_mpv_picks_the_demuxer(self):
        with iso_fixture({"/HVDVD_TS/HV001M01.EVO": b"feature"}) as fp:
            mrl, kind, proxy, _, _ = self._local("movie.iso", fp)
        self.assertEqual((kind, mrl), (None, "http://127.0.0.1:12345/HV001M01.evo"))
        self.assertEqual(proxy.view.read(0, 7), b"feature")

    def test_every_disc_in_the_archive_is_offered(self):
        with zip_fixture(["A/VIDEO_TS.IFO", "A/VTS_01_1.VOB", "B/BDMV/index.bdmv",
                          "B/BDMV/STREAM/00001.m2ts"]) as fp:
            view = project_zip(FileCache(fp))
        self.assertEqual(view.discs, ("A", "B"))
        with zip_fixture(["A/VIDEO_TS.IFO", "B/BDMV/index.bdmv"]) as fp:
            picked = project_zip(FileCache(fp), root="B")
        self.assertEqual((picked.kind, picked.disc_root), ("bluray", "B"))

    def test_a_zip_holding_the_disc_in_rar_parts_is_refused_not_played_as_its_sample(self):
        with zip_fixture(["Movie/movie.rar", "Movie/movie.r00", "Movie/Sample/sample.m2ts"]) as fp:
            with self.assertRaisesRegex(OSError, "RAR"):
                project_zip(FileCache(fp))


class NestedImageTests(unittest.TestCase):
    """A release that ships the disc as an image inside the archive still gets its engine."""

    def zipped(self, name, fp):
        fp.seek(0)
        payload = fp.read()
        outer = tempfile.TemporaryFile()
        with zipfile.ZipFile(outer, "w", zipfile.ZIP_STORED) as z:
            z.writestr("readme.nfo", b"release notes")
            z.writestr(name, payload)
        return outer

    def test_a_bluray_iso_inside_a_zip_is_republished_as_udf(self):
        with fixture(nested=False) as inner, self.zipped("Movie/movie.iso", inner) as fp:
            view = project_zip(FileCache(fp))
            self.addCleanup(view.close)
            self.assertEqual(view.kind, "bluray")
            projected = pycdlib.PyCdlib()
            projected.open_fp(CacheFile(view))
            self.addCleanup(projected.close)
            self.assertIsNotNone(projected.get_record(udf_path="/BDMV/index.bdmv"))

    def test_disc_images_and_folders_in_a_zip_are_all_offered(self):
        with fixture(nested=False) as inner:
            inner.seek(0)
            payload = inner.read()
        outer = tempfile.TemporaryFile()
        self.addCleanup(outer.close)
        with zipfile.ZipFile(outer, "w", zipfile.ZIP_STORED) as z:
            z.writestr("Extras/BDMV/index.bdmv", b"")
            z.writestr("Movie/movie.iso", payload)
            z.writestr("Sample/sample.m2ts", b"clip")
        view = project_zip(FileCache(outer), root="Movie/movie.iso")
        self.addCleanup(view.close)
        self.assertEqual(view.discs, ("Extras", "Movie/movie.iso"))
        self.assertEqual((view.kind, view.disc_root), ("bluray", "Movie/movie.iso"))
        self.assertEqual(project_zip(FileCache(outer), root="Extras").disc_root, "Extras")

    def test_a_udf_only_image_is_a_bluray_even_when_bdmv_lies_deep(self):
        image = bytearray(5 << 20)
        image[32769:32774] = b"BEA01"
        outer = tempfile.TemporaryFile()
        self.addCleanup(outer.close)
        with zipfile.ZipFile(outer, "w", zipfile.ZIP_STORED) as z:
            z.writestr("Movie/MOVIE.iso", bytes(image))
            z.writestr("Sample/sample.m2ts", b"clip")
        view = project_zip(FileCache(outer))
        self.assertEqual((view.kind, view.disc_root), ("bluray", "Movie/MOVIE.iso"))

    def test_a_udf_image_inside_a_zip_is_served_whole_so_its_menus_survive(self):
        with fixture(nested=False, udf=True) as inner, self.zipped("movie.iso", inner) as fp:
            inner.seek(0)
            raw = inner.read()
            view = project_zip(FileCache(fp))
            self.addCleanup(view.close)
            self.assertEqual((view.kind, view.name, view.size), ("bluray", "movie.iso", len(raw)))
            self.assertEqual(view.read(0, len(raw)), raw)

    def test_an_image_of_something_unnavigable_still_lifts_its_title(self):
        with iso_fixture({"/HVDVD_TS/HV001M01.EVO": b"feature"}) as inner, \
                self.zipped("hd.iso", inner) as fp:
            view = project_zip(FileCache(fp))
            self.addCleanup(view.close)
            self.assertEqual((view.kind, view.name), (None, "HV001M01.evo"))
            self.assertEqual(view.read(0, 7), b"feature")


class ProjectionTests(unittest.TestCase):
    def test_a_lifted_title_reports_the_blocks_on_disk_as_fractions(self):
        cache = SimpleNamespace(size=100, bs=10, on_disk=lambda: {2, 3, 7})
        title = disc_image._FileView(disc_image._ExtentFile(cache, [(25, 30), (60, 20)]), "t.evo")
        self.assertEqual(title.disk_fractions(), [(0.0, 0.3), (0.8, 1.0)])

    def test_a_share_file_title_reports_its_blocks_on_disk_as_fractions(self):
        cache = SimpleNamespace(bs=10, on_disk=lambda: {2, 3, 7})
        title = disc_image._FileView(SimpleNamespace(size=100, cache=cache), "t.mkv")  # a share file: no extents
        self.assertEqual(title.disk_fractions(), [(0.2, 0.4), (0.7, 0.8)])

    def test_opening_menu_only_for_multiple_discs(self):
        for roots in (("/FEATURE", "/BONUS"), ("",), None):
            with self.subTest(roots=roots):
                proxy = SimpleNamespace(view=object()) if roots else None
                player = SimpleNamespace(token=1, ask_disc=True, current="image.iso", use_menus=True,
                                         chooser=Mock(), stack=Mock(), engine=Mock(), settings=Mock(), resume=lambda: {},
                                         remember=Mock(), flash=Mock(), menu_btn=Mock(), act_discmenu=Mock(), act_topmenu=Mock(),
                                         apply_fit=Mock(), seek=Mock())
                result = ("http://127.0.0.1/disc.iso", "bluray" if roots else None, proxy,
                          roots or (), roots[0] if roots else None)
                Player.start(player, 1, result)
                if roots and len(roots) > 1:
                    player.engine.open.assert_not_called()
                    player.chooser.set_discs.assert_called_once_with(roots)
                    player.stack.setCurrentWidget.assert_called_once_with(player.chooser)
                    self.assertEqual(player.pending_disc, (1, result))
                    player.play = Mock()
                    Player.choose_disc(player, "/BONUS")
                    player.play.assert_called_once_with("image.iso", menus=True, disc_root="/BONUS")
                else:
                    player.chooser.set_discs.assert_not_called()
                    player.engine.open.assert_called_once()

    def test_choosing_default_disc_starts_without_asking_again(self):
        result = ("http://127.0.0.1/disc.iso", "bluray", None, ("/FEATURE",), "/FEATURE")
        player = SimpleNamespace(pending_disc=(1, result), disc_root="/FEATURE", stack=Mock(),
                                 video=object(), start=Mock(), play=Mock())
        Player.choose_disc(player, "/FEATURE")
        player.start.assert_called_once_with(1, result)
        player.play.assert_not_called()
        self.assertIsNone(player.pending_disc)

    def test_select_bonus_disc_and_return_to_feature(self):
        with fixture() as fp:
            cache = FileCache(fp)
            for root, contents in ((None, b"INDX0200/FEATURE"),
                                   ("/BONUS", b"INDX0200/BONUS"),
                                   ("/FEATURE", b"INDX0200/FEATURE")):
                view = project_iso9660(cache, root=root)
                try:
                    self.assertEqual(view.discs, ("/FEATURE", "/BONUS"))
                    self.assertEqual(view.disc_root, root if root is not None else "/FEATURE")
                    iso = pycdlib.PyCdlib()
                    iso.open_fp(CacheFile(view))
                    try:
                        with iso.open_file_from_iso(udf_path="/BDMV/index.bdmv") as index:
                            self.assertEqual(index.read(), contents)
                    finally:
                        iso.close()
                finally:
                    view.close()

    def test_invalid_disc_selection_does_not_silently_play_feature(self):
        with fixture() as fp:
            with self.assertRaisesRegex(ValueError, "disc folder"):
                project_iso9660(FileCache(fp), root="/MISSING")

    def test_main_title_fallback_keeps_selected_disc(self):
        calls = []
        class Playback:
            current = "https://example.com/container.iso"
            disc_root = "/BONUS"
            use_menus = True
            def play(self, src, **options):
                calls.append((src, options))
        player = Playback()
        Player.replay_main(player)
        self.assertEqual(calls, [(player.current, {"menus": False, "disc_root": "/BONUS"})])

    def test_disc_menu_action_switches_to_bonus(self):
        _app = QApplication.instance() or QApplication([])
        menu = QMenu()
        calls = []
        player = SimpleNamespace(
            discs=("/THE_ODYSSEY", "/SPECIAL_FEATURES"), disc_root="/THE_ODYSSEY", current="https://example.com/container.iso", use_menus=True,
            play=lambda src, **options: calls.append((src, options)),
        )
        player.switch_disc = lambda root: Player.switch_disc(player, root)
        Player.add_disc_choices(player, menu)
        choices = menu.actions()[0].menu()
        self.assertEqual(choices.title(), "Discs in This Image")
        self.assertEqual([a.text() for a in choices.actions()], ["The Odyssey", "Special Features"])
        self.assertTrue(choices.actions()[0].isChecked())
        choices.actions()[1].trigger()
        self.assertEqual(calls, [(player.current, {"menus": True, "disc_root": "/SPECIAL_FEATURES"})])
        menu.close()

    def test_nested_feature_and_multi_extent_payload(self):
        with fixture(large=True) as fp:
            cache = FileCache(fp)
            view = project_iso9660(cache)
            self.addCleanup(view.close)
            # Building the view must only read the container's metadata.
            self.assertLess(sum(n for _, n in cache.reads), 1 << 20)
            projected = pycdlib.PyCdlib()
            projected.open_fp(CacheFile(view))
            self.addCleanup(projected.close)
            with projected.open_file_from_iso(udf_path="/BDMV/index.bdmv") as index:
                self.assertEqual(index.read(), b"INDX0200/FEATURE")
            record = projected.get_record(udf_path="/BDMV/STREAM/00001.m2ts")
            self.assertEqual(record.get_data_length(), (5 << 30) + 37)
            with projected.open_file_from_iso(udf_path="/BDMV/STREAM/00001.m2ts") as video:
                self.assertEqual(video.read(5), b"START")
                video.seek(4294965246)
                self.assertEqual(video.read(8), b"BOUNDARY")
                video.seek(-3, 2)
                self.assertEqual(video.read(), b"END")
            # Exercise concurrent seeks at the server's positional-read seam.
            with ThreadPoolExecutor(4) as pool:
                self.assertTrue(all(pool.map(lambda _: view.read(32768, 6) == b"\x01CD001", range(16))))

    def test_root_disc(self):
        with fixture(nested=False) as fp:
            view = project_iso9660(FileCache(fp))
            self.addCleanup(view.close)
            iso = pycdlib.PyCdlib()
            iso.open_fp(CacheFile(view))
            self.addCleanup(iso.close)
            self.assertTrue(iso.has_udf())
            self.assertIsNotNone(iso.get_record(udf_path="/BDMV/index.bdmv"))

    def test_iso9660_only_dvd_is_republished_as_udf(self):
        with iso_fixture({"/VIDEO_TS/VIDEO_TS.IFO": b"DVDVIDEO-VMG", "/VIDEO_TS/VTS_01_1.VOB": b"\0\0\1\xba"}) as fp:
            view = project_iso9660(FileCache(fp))
            self.addCleanup(view.close)
            self.assertEqual(view.kind, "dvd")
            iso = pycdlib.PyCdlib()
            iso.open_fp(CacheFile(view))
            self.addCleanup(iso.close)
            with iso.open_file_from_iso(udf_path="/VIDEO_TS/VIDEO_TS.IFO") as ifo:  # upper case, as libdvdread asks
                self.assertEqual(ifo.read(), b"DVDVIDEO-VMG")

    def test_a_path_table_past_the_sniffed_bytes_still_names_the_disc(self):
        head = bytearray(4 << 20)
        head[32768:32774] = b"\x01CD001"
        head[32768 + 132:32768 + 136] = (10).to_bytes(4, "little")
        head[32768 + 140:32768 + 144] = (3000).to_bytes(4, "little")  # sector 3000: past these 4 MiB
        read = Mock(return_value=b"\x08\0\x12\0\0\0\1\0VIDEO_TS")
        self.assertEqual(disc_image.disc_kind(bytes(head), read), "dvd")
        read.assert_called_once_with(3000 * 2048, 10)

    def test_udf_passthrough(self):
        with fixture(udf=True) as fp:
            self.assertIsNone(project_iso9660(FileCache(fp)))

    def test_prepare_and_http_ranges_use_projected_size(self):
        class Response(io.BytesIO):
            status = 206
        with fixture() as fp:
            fp.seek(0)
            data = fp.read()
            def get(cache, start, end):
                response = Response(data[start:end + 1])
                response.headers = {"Content-Range": f"bytes {start}-{end}/{len(data)}"}
                return response
            with patch.object(media, "ThreadingHTTPServer", Server), patch.object(media.RangeCache, "_get", get), \
                    patch.object(media, "probe", lambda url: ("disc", None)):
                _, kind, cache, _, _ = media.prepare("https://example.com/container.iso")
            try:
                self.assertEqual(kind, "bluray")
                self.assertIsNotNone(cache.view)
                size = cache.view.size
                self.assertNotEqual(size, cache.size)
                handler = media._endpoint(cache)
                for command, rng in (("GET", "bytes=32768-32775"), ("GET", "bytes=-40"),
                                     ("HEAD", None), ("GET", f"bytes={size}-")):
                    h = handler.__new__(handler)
                    h.headers = Message()
                    if rng:
                        h.headers["Range"] = rng
                    h.command, h.request_version, h.requestline = command, "HTTP/1.1", ""
                    h.wfile = io.BytesIO()
                    getattr(h, "do_" + command)()
                    headers, body = h.wfile.getvalue().split(b"\r\n\r\n", 1)
                    if rng == "bytes=32768-32775":
                        self.assertIn(f"Content-Range: bytes 32768-32775/{size}".encode(), headers)
                        self.assertEqual(body, cache.view.read(32768, 8))
                    elif rng == "bytes=-40":
                        self.assertEqual(body, cache.view.read(size - 40, 40))
                    elif command == "HEAD":
                        self.assertIn(f"Content-Length: {size}".encode(), headers)
                        self.assertEqual(body, b"")
                    else:
                        self.assertIn(b"416", headers)
            finally:
                cache.close()


if __name__ == "__main__":
    unittest.main()
