"""Present a disc buried in an ISO9660 image or a zip as something mpv can open.

libbluray reads UDF, not ISO9660 or zip, and libdvdread wants VIDEO_TS at the root, so
DVDs and Blu-rays are republished as UDF. Formats mpv plays but cannot navigate --
HD DVD, VCD, DVD-Audio, a plain rip of media files -- have their main title served as
itself instead. Either way only metadata is generated, in memory; the payload stays in
the upstream cache and is never copied.
"""
import bisect
import io
import os
import re
import struct
import sys
import threading
import urllib.parse
import zipfile
from concurrent.futures import ThreadPoolExecutor

import pycdlib

from isoplay import hddvd


class CacheFile(io.RawIOBase):
    """Seekable file interface used while reading filesystem metadata."""

    def __init__(self, cache):
        self.cache, self.pos = cache, 0

    def readable(self):
        return True

    def seekable(self):
        return True

    def tell(self):
        return self.pos

    def seek(self, offset, whence=0):
        pos = (0 if whence == 0 else self.pos if whence == 1 else self.cache.size) + offset
        if pos < 0 or whence not in (0, 1, 2):
            raise ValueError("invalid seek")
        self.pos = pos
        return pos

    def read(self, size=-1):
        if size < 0:
            size = self.cache.size - self.pos
        if size >= 1 << 20 and hasattr(self.cache, "prefetch"):
            self.cache.prefetch(self.pos)
        data = self.cache.read(self.pos, size)
        self.pos += len(data)
        return data


class _MetadataImage(io.RawIOBase):
    """Sparse output: metadata pages live in RAM; file contents remain references."""

    def __init__(self):
        self.pos = self.size = 0
        self.pages, self.files = {}, []
        self.lock = threading.Lock()

    def writable(self):
        return True

    def seekable(self):
        return True

    def tell(self):
        return self.pos

    def seek(self, offset, whence=0):
        self.pos = (0 if whence == 0 else self.pos if whence == 1 else self.size) + offset
        return self.pos

    def write(self, data):
        n = len(data)
        while data:
            page, off = divmod(self.pos, 2048)
            count = min(len(data), 2048 - off)
            self.pages.setdefault(page, bytearray(2048))[off:off + count] = data[:count]
            if len(self.pages) > 8192:
                raise OSError("disc filesystem metadata exceeds 16 MiB")
            self.pos += count
            data = data[count:]
        self.size = max(self.size, self.pos)
        return n

    def read(self, pos, size):
        end = min(pos + size, self.size)
        out = bytearray(max(0, end - pos))
        # Files never overlap metadata pages, and pread keeps no cursor, so readers
        # do not have to queue behind each other's network fetches.
        i = max(0, bisect.bisect_right(self.starts, pos) - 1)
        spans = []
        for start, length, fp in self.files[i:]:
            if start >= end:
                break
            a, b = max(pos, start), min(end, start + length)
            if a < b:
                spans.append((start, a, b, fp))
                if hasattr(fp, "want"):
                    fp.want(a - start, b - a)  # a disc's small files sit together; fetch them at once
        for start, a, b, fp in spans:
            data = fp.pread(a - start, b - a)
            if len(data) != b - a:
                raise OSError("short read in disc file")
            out[a - pos:b - pos] = data
        for page in range(pos // 2048, (end + 2047) // 2048):
            data = self.pages.get(page)
            if data is not None:
                a, b = max(pos, page * 2048), min(end, (page + 1) * 2048)
                out[a - pos:b - pos] = data[a - page * 2048:b - page * 2048]
        return bytes(out)

    def close(self):
        with self.lock:
            for fp in getattr(self, "handles", ()):
                fp.close()
            if hasattr(self, "udf"):
                self.udf.close()
        super().close()


class _MappedUDF(pycdlib.PyCdlib):
    # This is the only private pycdlib hook. Pin its version and exercise the
    # resulting image with both pycdlib and mpv when upgrading the dependency.
    def _output_file_data(self, outfp, blocksize, ino):
        start = ino.extent_location() * self.logical_block_size
        length = ino.get_data_length()
        outfp.files.append((start, length, ino.data_fp))
        outfp.seek(start + ((length + 2047) // 2048) * 2048)
        outfp.size = max(outfp.size, outfp.tell())
        yield length


class _ExtentFile(io.RawIOBase):
    """One file of the source image, as one or more (offset, length) spans of it."""

    def __init__(self, cache, spans):
        self.cache, self.pos = cache, 0
        self.parts, self.starts, self.size = [], [], 0
        for offset, length in spans:
            if offset < 0 or offset + length > cache.size:
                raise OSError("disc file extends beyond the image")
            self.starts.append(self.size)
            self.parts.append((offset, length))
            self.size += length

    def readable(self):
        return True

    def seekable(self):
        return True

    def tell(self):
        return self.pos

    def seek(self, offset, whence=0):
        self.pos = (0 if whence == 0 else self.pos if whence == 1 else self.size) + offset
        return self.pos

    def pread(self, pos, size):
        """Read without touching the cursor, so concurrent readers need no lock."""
        size = min(size, self.size - pos)
        out = bytearray()
        while size > 0:
            i = bisect.bisect_right(self.starts, pos) - 1
            offset, length = self.parts[i]
            within = pos - self.starts[i]
            count = min(size, length - within)
            # A read of a whole block is playback streaming through, not a probe: keep blocks in flight.
            if hasattr(self.cache, "prefetch") and count >= getattr(self.cache, "bs", 1 << 20):
                self.cache.prefetch(offset + within)
            data = self.cache.read(offset + within, count)
            if len(data) != count:
                raise OSError("short read in disc extent")
            out += data
            pos += count
            size -= count
        return bytes(out)

    def read(self, size=-1):
        data = self.pread(self.pos, self.size - self.pos if size < 0 else size)
        self.pos += len(data)
        return data


def iso_signature(data):
    """ISO 9660 (CD001) or UDF (BEA01) volume descriptor at sector 16: DVD5/9, BD25/50/66/100."""
    return data[32769:32774] in (b"CD001", b"BEA01")


def has_udf(data):
    return any(data[s * 2048 + 1:s * 2048 + 6] in (b"BEA01", b"NSR02", b"NSR03") for s in range(16, 32))


def udf_only(data):
    """No ISO9660 bridge, which DVD-Video always has: a Blu-ray or an HD DVD, wherever its BDMV lies."""
    return data[32769:32774] == b"BEA01"


def disc_kind(data, read=None):
    """bluray, dvd or None from an image's first bytes; `read(pos, size)` lets it look up the ISO9660 path table,
    which some images keep at their end, past the bytes sniffed."""
    if b"BDMV" in data:
        return "bluray"
    if b"VIDEO_TS" in data:
        return "dvd"
    if read and data[32769:32774] == b"CD001":
        size, where = struct.unpack_from("<I4xI", data, 32768 + 132)
        if where * 2048 + size > len(data) and size <= 1 << 20:
            return disc_kind(read(where * 2048, size))
    return None


class _FileView(io.RawIOBase):
    """One title lifted out of an image and served as itself, for what mpv can't navigate."""

    def __init__(self, fp, name):
        self.fp, self.size, self.name = fp, fp.size, name
        self.discs, self.disc_root, self.kind = (), None, None

    def read(self, pos, size):
        return self.fp.pread(pos, size)

    def disk_fractions(self):
        # ponytail: byte fractions stand in for time, so variable bitrate shades slightly off
        cache = getattr(self.fp, "cache", None)
        cache = getattr(cache, "cache", cache)  # a share file has its own block cache
        if not hasattr(cache, "on_disk") or not self.size:
            return []
        saved, bs, out = sorted(cache.on_disk()), cache.bs, []
        spans = zip(self.fp.starts, self.fp.parts) if hasattr(self.fp, "starts") else [(0, (0, self.fp.size))]
        for start, (offset, length) in spans:
            lo, hi = bisect.bisect_left(saved, offset // bs), bisect.bisect_right(saved, (offset + length - 1) // bs)
            for i in saved[lo:hi]:
                a = start + max(i * bs, offset) - offset
                b = start + min((i + 1) * bs, offset + length) - offset
                if out and out[-1][1] >= a:
                    out[-1][1] = b
                else:
                    out.append([a, b])
        return [(a / self.size, b / self.size) for a, b in out]

    def close(self):
        self.fp.close()
        super().close()


MEDIA_EXT = {".mkv", ".mp4", ".m4v", ".avi", ".mov", ".webm", ".ts", ".m2ts", ".mts", ".wmv", ".flv",
             ".mpg", ".mpeg", ".vob", ".evo", ".dat", ".aob", ".mka", ".mp3", ".flac", ".ogg", ".opus",
             ".wav", ".m4a", ".ac3", ".dts", ".aiff", ".wv", ".ape", ".dsf", ".dff"}
NUMBERED = re.compile(r"(.*?)(\d+)(\.[^.]+)")


def natural(name):
    """Sort key putting "Track 2" before "Track 10"."""
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", str(name))]


def _ext(path):
    stem, dot, ext = path.rpartition("/")[2].rpartition(".")
    return "." + ext.lower() if dot else ""


def _main_title(files):
    """(name, spans) of the largest playable file plus its numbered continuations.

    VOB, EVO and DAT sets split one title across siblings that differ only in a
    fixed-width trailing number, so the biggest file alone is never the title.
    """
    playable = {path: spans for path, spans in files.items() if _ext(path) in MEDIA_EXT}
    if not playable:
        return None, None
    size = lambda path: sum(length for _, length in playable[path])  # noqa: E731
    main = max(playable, key=lambda path: (size(path), path))
    parent, _, name = main.rpartition("/")
    match = NUMBERED.fullmatch(name)
    if not match:
        return name, playable[main]
    sequel = re.compile(re.escape(match[1]) + r"\d{%d}" % len(match[2]) + re.escape(match[3]), re.I)
    group = sorted(p for p in playable
                   if p.rpartition("/")[0] == parent and sequel.fullmatch(p.rpartition("/")[2]))
    spans = []
    for path in group:
        spans += playable[path]
    return group[0].rpartition("/")[2], spans


def _title_view(cache, files):
    name, spans = _main_title(files)
    return _FileView(_ExtentFile(cache, spans), name) if spans else None


def _walk_iso9660(cache, skip_udf=False):
    """({path: [(offset, length)]}, directories) for the ISO9660 tree, or (None, None) for UDF."""
    original = pycdlib.PyCdlib()
    original.open_fp(CacheFile(cache))
    try:
        if skip_udf and original.has_udf():
            return None, None
        directories, files = [], {}
        todo = [("", original.get_record(iso_path="/"))]
        while todo:
            path, directory = todo.pop()
            directories.append(path)
            for record in directory.children:
                if record.is_dot() or record.is_dotdot() or record.is_symlink():
                    continue
                name = record.file_identifier().decode("ascii", "replace").split(";", 1)[0]
                if record.rock_ridge is not None:
                    name = record.rock_ridge.name().decode("utf-8")
                elif not record.is_dir():
                    stem, dot, ext = name.rpartition(".")
                    name = stem + dot + ext.lower() if dot else name
                    name = {"INDEX.bdmv": "index.bdmv", "MOVIEOBJ.bdmv": "MovieObject.bdmv",
                            "MOVIEOBJECT.bdmv": "MovieObject.bdmv"}.get(name, name)
                child = path + "/" + name
                if record.is_dir():
                    todo.append((child, record))
                else:
                    files.setdefault(child, []).append((record.extent_location() * 2048, record.data_length))
        return files, directories
    finally:
        original.close()


IMAGE_EXT = {".iso", ".img", ".udf"}


def _nested_image(cache, files):
    """The biggest disc image stored inside the archive, routed to the engine that can navigate it.

    An image served as itself keeps its menus: libdvdread reads ISO9660 and libbluray reads
    UDF straight off the stream. Only what neither can navigate is rewritten.
    """
    images = {path: spans for path, spans in files.items() if _ext(path) in IMAGE_EXT}
    if not images:
        return None
    path = max(images, key=lambda p: (sum(length for _, length in images[p]), p))
    inner = _FileView(_ExtentFile(cache, images[path]), path.rpartition("/")[2])
    head = inner.read(0, 4 << 20)
    if not iso_signature(head):
        return None
    inner.kind = disc_kind(head, inner.read)
    if inner.kind is None and udf_only(head) and hddvd.probe(inner) not in (1, 2):
        inner.kind = "bluray"
    if inner.kind in ("bluray", "dvd") and not has_udf(head):
        return project_iso9660(inner)  # libbluray and libdvdread can't read ISO9660; republish it as UDF
    return project_media(inner) if inner.kind is None else inner


def project_media(cache):
    """The main title of an image mpv plays but can't navigate: HD DVD, VCD, DVD-Audio, data rips."""
    try:
        files, _ = _walk_iso9660(cache)
    except Exception:
        return None  # not a tree pycdlib can read; let mpv try the image itself
    return _title_view(cache, files)


def project_iso9660(cache, root=None):
    """Return a UDF view for an ISO9660-only Blu-ray or DVD (libbluray and libdvdread read only UDF), or None.

    Default to the disc with the most stream data; root selects a different
    disc folder. Expose all choices on the view. No media payload is fetched.
    """
    try:
        files, directories = _walk_iso9660(cache, skip_udf=True)
    except pycdlib.pycdlibexception.PyCdlibException:
        return None  # a tree pycdlib won't read: the image is opened as it is
    if files is None:
        return None
    streams = {path: _ExtentFile(cache, spans) for path, spans in files.items()}
    candidates, kinds = {}, {}
    for path, fp in streams.items():
        parent, _, name = path.rpartition("/")
        for folder, ext, kind in (("/BDMV/STREAM", ".M2TS", "bluray"), ("/VIDEO_TS", ".VOB", "dvd")):
            if parent.upper().endswith(folder) and name.upper().endswith(ext):
                disc_root = parent[:-len(folder)]
                candidates[disc_root] = candidates.get(disc_root, 0) + fp.size
                kinds[disc_root] = kind
    if not candidates:
        return None
    discs = tuple(sorted(candidates, key=lambda path: (-candidates[path], path)))
    if root is None:
        root = discs[0]
    elif root not in candidates:
        raise ValueError("The selected disc folder is not in this image")
    kind = kinds[root]
    name = str.upper if kind == "dvd" else str  # the walk lowercases extensions; DVD players look for VIDEO_TS.IFO
    inside = {name(path[len(root):]): fp for path, fp in streams.items() if path.startswith(root + "/")}
    return _build_udf(inside, [name(p[len(root):]) for p in directories if p.startswith(root + "/")],
                      discs, root, kind)


def _build_udf(streams, directories, discs, root, kind):
    udf = _MappedUDF()
    udf.new(interchange_level=3, udf="2.60", vol_ident="ISOPLAY")
    for path in sorted(directories, key=lambda p: (p.count("/"), p)):
        udf.add_directory(udf_path=path)
    handles = []
    for path, fp in sorted(streams.items()):
        handles.append(fp)
        udf.add_fp(fp, fp.size, udf_path=path)
    view = _MetadataImage()
    udf.write_fp(view)
    view.files.sort(key=lambda entry: entry[0])
    view.starts = [entry[0] for entry in view.files]
    view.udf, view.handles = udf, handles
    view.discs, view.disc_root, view.kind = discs, root, kind
    return view


SECTOR, SYNC = 2352, b"\x00" + b"\xff" * 10 + b"\x00"


class _Part:
    """Bytes [offset, offset + size) of a cache, read by position as a cache is."""

    def __init__(self, cache, offset, size):
        self.cache, self.offset, self.size = cache, offset, size

    def read(self, pos, size):
        return self.cache.read(self.offset + pos, max(0, min(size, self.size - pos)))


class _Cooked:
    """The 2048-byte user data of a raw (2352-byte sector) MODE1 or MODE2 track, laid out as an ISO image."""

    def __init__(self, raw, mode):
        self.raw, self.skip, self.size = raw, 16 if mode == 1 else 24, raw.size // SECTOR * 2048

    def read(self, pos, size):
        size = max(0, min(size, self.size - pos))
        if not size:
            return b""
        first, count = pos // 2048, (pos + size - 1) // 2048 - pos // 2048 + 1
        raw = self.raw.read(first * SECTOR, count * SECTOR)
        data = b"".join(raw[i * SECTOR + self.skip:i * SECTOR + self.skip + 2048] for i in range(count))
        return data[pos - first * 2048:][:size]


def _data_mode(raw):
    """The sector mode of a raw track holding an ISO9660 filesystem, else None (an MPEG or audio track)."""
    head = raw.read(0, 17 * SECTOR)
    if head[:12] != SYNC or head[15] not in (1, 2):
        return None
    skip = 16 if head[15] == 1 else 24
    return head[15] if head[16 * SECTOR + skip + 1:][:5] == b"CD001" else None


class _Bytes:
    def __init__(self, data):
        self.data, self.size = data, len(data)

    def read(self, pos, size):
        return self.data[pos:pos + size]


class Slideshow:
    """A Photo CD's pictures, which mpv's mf demuxer plays from a list of their URLs."""

    kind, discs, disc_root, base, badge = None, (), None, "", "photocd"

    def __init__(self, images, audio=None):
        self.images, self.audio = images, audio  # audio: the disc's CD audio tracks end to end, raw PCM
        # ponytail: the pictures spread evenly over the music (5 s each at least); a Portfolio disc's own timing
        # is in PLAYLIST.PCD, a Kodak format nobody has documented
        each = max(5, audio.size / 176400 / len(images)) if audio else 5
        self.fps = 1 / each  # mpv's mf-fps
        self.chapters = [i * each for i in range(len(images))]

    def locate(self, base):
        self.base = base
        if not self.audio:
            return f"mf://@{base}/list.txt"
        urls = (f"mf://@{base}/list.txt", f"{base}/audio.wav")  # the pictures with the disc's music under them
        return "edl://" + "".join(f"!new_stream;%{len(u)}%{u};" for u in urls)

    def route(self, path):
        name = path.lstrip("/")
        if name == "list.txt":
            return _Bytes("".join(f"{self.base}/{n}\n" for n in self.images).encode())
        if name == "audio.wav" and self.audio:
            return _wav(self.audio, name)
        return _FileView(self.images[name], name) if name in self.images else None

    def close(self):
        pass


class _Files:
    """Files served by name, mpv opening `name`: an audio CD's CUE sheet, a Video CD's MPEG tracks."""

    kind, discs, disc_root, chapters, graphics, lengths = None, (), None, (), None, {}
    subtitles, subs = (), {}  # served by name beside the files, but not among them (an EDL would play them)

    def __init__(self, name, files):
        self.name, self.files = name, files

    def locate(self, base):
        self.base = base
        if self.name:
            return f"{base}/{urllib.parse.quote(self.name)}"
        urls = ((f"{base}/{urllib.parse.quote(n)}", self.lengths.get(n)) for n in self.files)  # MPEG tracks in turn
        # EDL's length-prefixed quoting; a length the timeline (and so the chapters) keeps to, whatever the stream says
        return "edl://" + ";".join(f"%{len(u)}%{u}" + (f",length={s:.3f}" if s else "") for u, s in urls)

    def route(self, path):
        key = urllib.parse.unquote(path.lstrip("/"))
        return self.files.get(key) or self.subs.get(key)

    def close(self):
        pass


def _wav(raw, name):
    """CD audio (raw 44.1 kHz stereo PCM) served as a WAV: a header before the untouched samples."""
    header = b"RIFF" + struct.pack("<I4s4sIHHIIHH4sI", 36 + raw.size, b"WAVE", b"fmt ", 16, 1, 2, 44100, 176400, 4, 16,
                                   b"data", raw.size)
    return _FileView(_ExtentFile(_Concat([_Bytes(header), raw]), [(0, 44 + raw.size)]), name)


_CDG_BITS = [[sum((v >> (7 - b) & 1) << (5 - ch) << 8 * (7 - b) for b in range(8)) for v in range(256)] for ch in range(6)]
_CDG_SWAP = {1: 18, 18: 1, 2: 5, 5: 2, 3: 23, 23: 3}


class CdGraphics:
    """A CD+G disc's pictures and lyrics as a .cdg stream, made from a CloneCD .sub (96 bytes a sector, the
    P to W subchannels 12 each). A sector's R-W bits are 4 packs of 24 six-bit symbols, which the disc
    interleaves: symbol i arrives i % 8 packs late, and symbols 1/18, 2/5 and 3/23 trade places. A tile's
    two colour bytes carry a channel in their top bits (CD+EG draws its second frame on channel 2); CD+G
    players show channels 0 and 1 only, but FFmpeg draws them all, so tiles on the others are left out."""

    def __init__(self, sub, start):
        self.sub, self.start = sub, start * 96  # start: the sector mpv's CUE timeline begins at
        self.size = sub.size - self.start

    def read(self, pos, size):
        size = min(size, self.size - pos)
        if size <= 0:
            return b""
        first, last = (self.start + pos) // 24, (self.start + pos + size + 23) // 24
        top = first // 4
        raw = self.sub.read(top * 96, ((last + 10) // 4 - top) * 96)  # 7 packs more: the interleave's reach
        packs = bytearray(len(raw))
        for at in range(0, len(raw) - 95, 96):
            x = 0
            for ch, bits in enumerate(_CDG_BITS):
                y = 0
                for v in raw[at + 24 + 12 * ch:at + 36 + 12 * ch]:
                    y = y << 64 | bits[v]
                x |= y
            packs[at:at + 96] = x.to_bytes(96, "big")
        out, skip = bytearray((last - first) * 24), (first - top * 4) * 24
        for i in range(24):
            src = _CDG_SWAP.get(i, i)
            column = packs[skip + src % 8 * 24 + src::24][:last - first]
            out[i:i + len(column) * 24:24] = column
        for at in range(0, len(out) - 23, 24):  # tile blocks (normal, XOR) on a channel above 1: its bits 3-2
            # are the background colour byte's 5-4, its bit 1 the foreground's bit 5
            if out[at] & 0x3F == 9 and out[at + 1] & 0x3F in (6, 38) and (out[at + 4] & 0x30 or out[at + 5] & 0x20):
                out[at:at + 24] = bytes(24)
        lo = (self.start + pos) % 24
        return bytes(out[lo:lo + size])


def audio_cd(name, cue, tracks, sub=None):
    """An audio CD's CUE sheet (`name`, its bytes) served with its tracks ({file name: cache} of raw PCM), or None.

    mpv's CUE demuxer would take a .bin raw only if no demuxer claims it, and FFmpeg's BinText one claims
    most: each track is served as a WAV instead (a header before the untouched PCM), the sheet naming those.
    `sub`, a one-file rip's CloneCD subchannel, adds the disc's CD+G graphics as a video track.
    """
    if b"AUDIO" not in cue.upper():
        return None
    files = {}

    def wav(m):
        source = m[2].decode("utf-8", "replace").replace("\\", "/").rpartition("/")[2]
        if source not in tracks:
            return m[0]
        files[source + ".wav"] = _wav(tracks[source], source + ".wav")
        # mpv puts the name into the track's URL as written: spaces and brackets must arrive escaped
        return b'%sFILE "%s.wav" WAVE%s' % (m[1], urllib.parse.quote(source).encode(), m[3])

    sheet = re.sub(rb'^(\s*)FILE\s+"?(.+?)"?\s+\w+(\s*)$', wav, cue, flags=re.M | re.I)
    files[name] = _Bytes(sheet)
    view = _Files(name, files)
    view.badge = "audiocd"
    start = re.search(rb"INDEX\s+0?1\s+(\d+):(\d+):(\d+)", cue, re.I)
    if sub and len(tracks) == 1 and start and sub.size == next(iter(tracks.values())).size // 2352 * 96:
        view.graphics = "graphics.cdg"  # mpv's CUE timeline starts at track 1's INDEX 01, so the pictures do too
        files[view.graphics] = CdGraphics(sub, (int(start[1]) * 60 + int(start[2])) * 75 + int(start[3]))
    return view


def _audio_cd(cache, spans):
    """An audio CD among a zip's stored entries: its CUE sheet with the files beside it, or None."""
    for cue, (offset, size) in spans.items():
        if _ext(cue) == ".cue" or cue.lower().endswith(".cue.txt"):
            folder, _, name = cue.rpartition("/")
            tracks = {n.rpartition("/")[2]: _Part(cache, *span) for n, span in spans.items() if n.rpartition("/")[0] == folder}
            view = audio_cd(name, cache.read(offset, size), tracks)
            if view:
                return view
    return None


class _Concat:
    """Caches end to end, read by position: a CD's .bin files, which in order tile the whole disc."""

    def __init__(self, parts):
        self.parts, self.starts, self.size = parts, [], 0
        for part in parts:
            self.starts.append(self.size)
            self.size += part.size

    def read(self, pos, size):
        out = bytearray()
        size = max(0, min(size, self.size - pos))
        while size > 0:
            i = bisect.bisect_right(self.starts, pos) - 1
            data = self.parts[i].read(pos - self.starts[i], min(size, self.parts[i].size - (pos - self.starts[i])))
            if not data:
                break
            out += data
            pos += len(data)
            size -= len(data)
        return bytes(out)


def _entries(data):
    """{track: [disc sector]} of a Video CD's entry points (ENTRIES.VCD, ENTRIES.SVD): absolute BCD m:s:f each."""
    bcd = lambda b: (b >> 4) * 10 + (b & 15)  # noqa: E731
    out = {}
    for i in range(min(struct.unpack(">H", data[10:12])[0], (len(data) - 12) // 4)):
        track, m, s, f = data[12 + 4 * i:16 + 4 * i]
        out.setdefault(bcd(track), []).append((bcd(m) * 60 + bcd(s)) * 75 + bcd(f) - 150)
    return out


def _video_pts(sector):
    """The presentation times (90 kHz) of the video packets in a raw Form 2 sector, MPEG-1 (VCD) or MPEG-2."""
    data, out = sector[24:24 + 2324], []
    i = data.find(b"\0\0\1\xe0")
    while 0 <= i <= len(data) - 32:  # room for the longest MPEG-1 header: 16 stuffing, 2 buffer size, 5 times
        j = i + 6
        if data[j] >> 6 == 2:  # MPEG-2: flags, then the times after the header length
            t = data[j + 3:j + 8] if data[j + 1] & 0x80 else None
        else:  # MPEG-1: stuffing and a buffer size before them
            while j < i + 22 and data[j] == 0xFF:
                j += 1
            j += 2 if data[j] >> 6 == 1 else 0
            t = data[j:j + 5] if data[j] >> 5 == 1 else None
        if t:
            out.append((t[0] >> 1 & 7) << 30 | t[1] << 22 | t[2] >> 1 << 15 | t[3] << 7 | t[4] >> 1)
        i = data.find(b"\0\0\1\xe0", i + 4)
    return out


def _track_seconds(disc, first, played):
    """How long the MPEG track in disc sectors [first, played) plays: its video's first to last presentation time,
    read off a few hundred sectors at each end; at a Video CD's 75 sectors a second if it shows none there."""
    def times(start, count):
        data = disc.read(start * SECTOR, count * SECTOR)
        return [t for at in range(0, len(data) - SECTOR + 1, SECTOR) for t in _video_pts(data[at:at + SECTOR])]
    count = min(300, played - first)
    head, tail, end = times(first, count)[:16], [], played  # pictures come out of order: the earliest of a few
    while not tail and end - count >= first and played - end < 10 * count:  # the end may hold only subtitles
        tail, end = times(end - count, count)[-16:], end - count
    seconds = (max(tail) - min(head)) % (1 << 33) / 90000 if head and tail else 0  # a clock may start just under 0
    return seconds if seconds > 1 else (played - first) / 75


def _first_video_pts(disc, sector, count=30):
    """The first video presentation time at or after a disc sector, within a few sectors, or None."""
    data = disc.read(sector * SECTOR, count * SECTOR)
    for at in range(0, len(data) - SECTOR + 1, SECTOR):
        if times := _video_pts(data[at:at + SECTOR]):
            return times[0]
    return None


def _pes_pts(b):
    """A PES timestamp from its 5 bytes, where the marker bits are intact, else None."""
    if len(b) < 5 or (b[0] & 0xC1) != 0x01 or not b[2] & 1 or not b[4] & 1:
        return None
    return (b[0] & 0x0E) << 29 | b[1] << 22 | (b[2] & 0xFE) << 14 | b[3] << 7 | b[4] >> 1


def _ogt_packets(disc, first, stop):
    """Private-stream-1 subtitle packets (payloads, with PTS) in disc sectors [first, stop).

    CVD and SVCD subtitles ride in 0xBD packets whose payload starts 0x70; most of a film has none, so the
    scan gives up once 16 MiB of payload has shown no packet at all."""
    packets, buf, scan, pos, end = [], bytearray(), 0, first * SECTOR, stop * SECTOR
    while pos < end:
        chunk = disc.read(pos, SECTOR * 512)
        if not chunk:
            break
        pos += len(chunk)
        for i in range(0, len(chunk) - SECTOR + 1, SECTOR):
            buf += chunk[i + 24:i + 24 + 2324]
        while True:
            j = buf.find(b"\x00\x00\x01\xbd", scan)
            if j < 0:
                scan = max(0, len(buf) - 3)
                break
            if len(buf) < j + 9:
                scan = j
                break
            total = 6 + struct.unpack_from(">H", buf, j + 4)[0]
            if len(buf) < j + total:
                scan = j
                if pos >= end:
                    scan = len(buf)
                break
            packet = bytes(buf[j:j + total])
            if (packet[6] & 0xC0) == 0x80 and len(packet) > 9 + packet[8]:
                payload = packet[9 + packet[8]:]
                if payload[:1] == b"\x70":
                    packets.append((_pes_pts(packet[9:14]) if packet[7] & 0x80 else None, payload))
            scan = j + total
        if scan > 1 << 20:
            del buf[:scan]
            scan = 0
        if not packets and pos - first * SECTOR > 16 << 20:
            break
    return packets


def _take_bits(body, bp, count):
    """The next `count` bits of body at bit position bp (zero past the end), and the new position."""
    v, total = 0, len(body) * 8
    for _ in range(count):
        v = v << 1 | ((body[bp // 8] >> (7 - bp % 8)) & 1) if bp < total else v << 1
        bp += 1
    return v, bp


def _ogt_image(body):
    """One OGT subtitle image: (duration90k, x, y, w, h, palette, pixels), palette entries (Y, Cr, Cb, T)."""
    if len(body) < 35:
        return None
    options, off = body[2], 4
    duration = 0
    if options & 8:
        if len(body) < off + 4:
            return None
        duration, off = struct.unpack_from(">I", body, off)[0], off + 4
    if len(body) < off + 8:
        return None
    x, y, w, h = struct.unpack_from(">HHHH", body, off)
    off += 8
    if len(body) < off + 18 or not (0 < w <= 720 and 0 < h <= 576):
        return None
    palette = [tuple(body[off + 4 * k:off + 4 * k + 4]) for k in range(4)]
    off += 16
    cmd, off = body[off], off + 1
    if cmd:
        off += 4
    if len(body) < off + 2:
        return None
    second, off = struct.unpack_from(">H", body, off)[0], off + 2
    pixels = bytearray(w * h)
    for field in (0, 1):  # even rows first, then the odd ones at their own offset
        bitpos = (off + (second if field else 0)) * 8
        for row in range(field, h, 2):
            col = 0
            while col < w:
                if bitpos >= len(body) * 8:
                    col = w
                    break
                v, bitpos = _take_bits(body, bitpos, 2)
                if v == 0:
                    count, bitpos = _take_bits(body, bitpos, 2)
                    if count:
                        n = min(count + 1, w - col)
                        col += n
                        continue
                pixels[row * w + col], col = v, col + 1
            bitpos = (bitpos + 7) // 8 * 8
    return duration, x, y, w, h, palette, pixels


def _ogt_ass(channels, height):
    """ASS text per subtitle channel: each image drawn as merged rectangles in its palette colors."""
    def rgb(palette_entry):
        Y, Cr, Cb, _ = palette_entry
        Y, Cb, Cr = (Y - 16) * 255 / 219, Cb - 128, Cr - 128
        return tuple(max(0, min(255, round(c))) for c in (1.164 * Y + 1.596 * Cr, 1.164 * Y - 0.813 * Cr - 0.391 * Cb,
                                                           1.164 * Y + 2.018 * Cb))

    def when(seconds):
        h, rest = divmod(seconds, 3600)
        m, s = divmod(rest, 60)
        return f"{int(h)}:{int(m):02d}:{s:05.2f}"

    out = {}
    for channel, events in channels.items():
        events.sort()
        lines = []
        for i, (start, duration, x, y, w, h, palette, pixels) in enumerate(events):
            end = start / 90000 + duration / 90000 if duration else (events[i + 1][0] / 90000 if i + 1 < len(events) else start / 90000 + 3)
            rects, groups = {}, {}
            for row in range(h):
                runs, col = [], 0
                while col < w:
                    idx, nxt = pixels[row * w + col], col + 1
                    while nxt < w and pixels[row * w + nxt] == idx:
                        nxt += 1
                    if palette[idx][3]:
                        runs.append((col, nxt, idx))
                    col = nxt
                for key in [k for k in rects if k not in runs]:
                    x0, x1, idx = key
                    groups.setdefault(idx, []).append((x0, rects.pop(key), x1, y + row))
                for key in runs:
                    rects.setdefault(key, y + row)
            for (x0, x1, idx), y0 in rects.items():
                groups.setdefault(idx, []).append((x0, y0, x1, y + h))
            for layer, idx in enumerate(sorted(groups)):  # one event per color: libass carries drawing origins across blocks in an event
                r, g, b = rgb(palette[idx])
                draw = "".join(f"m {x + a} {b} l {x + c} {b} l {x + c} {d} l {x + a} {d} "
                               for a, b, c, d in groups[idx])
                text = "{\\an7\\pos(0,0)\\p1\\1c&H%02X%02X%02X&\\1a&H%02X&}" % (b, g, r, 255 - palette[idx][3]) + draw + "{\\p0}"
                lines.append(f"Dialogue: {layer},{when(start / 90000)},{when(end)},Default,,0,0,0,,{text}")
        out[channel] = (("[Script Info]\nScriptType: v4.00+\nPlayResX: 720\nPlayResY: %d\n\n[V4+ Styles]\n"
                         "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
                         "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, "
                         "Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
                         "Style: Default,Arial,20,&HFFFFFF,&HFFFFFF,&H000000,&H000000,0,0,0,0,100,100,0,0,1,0,0,7,0,0,0,1\n\n"
                         "[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n") % height
                        + "\n".join(lines) + "\n").encode()
    return out


def _ogt_tracks(disc, firsts, stops, starts):
    """ASS subtitle files ({name: bytes}) for a Video CD's tracks, or {} where the disc has none to serve.

    Scanning a whole track to harvest its packets is only done for a disc on local disk."""
    if not all(hasattr(part, "fp") for part in disc.parts):
        return {}
    channels, height = {}, 576
    try:
        head = disc.read(firsts[0][1] * SECTOR, SECTOR * 300)
        payload = b"".join(head[i + 24:i + 24 + 2324] for i in range(0, len(head) - SECTOR + 1, SECTOR))
        if (at := payload.find(b"\x00\x00\x01\xb3")) >= 0 and at + 7 <= len(payload):
            height = ((payload[at + 5] & 0xF) << 8) | payload[at + 6] or height
        for (_, first), (stop, played), offset in zip(firsts, stops, starts):
            packets = _ogt_packets(disc, first, stop)
            if not packets:
                continue
            base = None
            data = disc.read(first * SECTOR, min(played - first, 300) * SECTOR)
            for at in range(0, len(data) - SECTOR + 1, SECTOR):
                if times := _video_pts(data[at:at + SECTOR]):
                    base = min(times) if base is None else min(base, min(times))
            current = {}
            for pts, payload in packets:
                if len(payload) < 5:
                    continue
                channel = payload[1] & 0xF
                complete, no = bool(payload[2] & 0x80), payload[2] & 0x7F
                if no == 0:
                    current[channel] = [pts, bytearray(payload[5:])]
                elif channel in current:
                    current[channel][1] += payload[5:]
                else:
                    continue
                if complete and channel in current:
                    start90, body = current.pop(channel)
                    if start90 is not None and base is not None and (parsed := _ogt_image(bytes(body))):
                        duration, x, y, w, h, palette, pixels = parsed
                        at = offset * 90000 + (start90 - base)
                        channels.setdefault(channel, []).append((at, duration, x, y, w, h, palette, pixels))
    except Exception:
        return {}
    if not channels:
        return {}
    ass = _ogt_ass(channels, height)
    return {f"subtitles{'' if len(ass) == 1 else channel}.ass": _Bytes(text) for channel, text in ass.items()}


def _video_cd(disc, entries, starts):
    """A Video CD's (SVCD's, CVD's) MPEG tracks, from the first entry point of each to the next track's, played in turn;
    its entry points are its chapters, timed by their own video presentation times where they show any.

    `starts` ({track: disc sector}, from a CUE sheet) moves a track's entry points with it where they disagree: some
    CVDs' ENTRIES leave out the 2 s pregap before each track, so each would start in the last one's end. Those discs
    fill the sectors from where ENTRIES put the next track to its pregap with a repeat of a track's last second."""
    told = {track: min(lbas) for track, lbas in entries.items()}
    entries = {track: [lba + starts[track] - told[track] for lba in lbas] if track in starts else lbas
               for track, lbas in entries.items()}
    firsts = sorted((track, min(lbas)) for track, lbas in entries.items())
    last = bisect.bisect_right(disc.starts, firsts[-1][1] * SECTOR) - 1
    end = (disc.starts[last] + disc.parts[last].size) // SECTOR  # the last track's .bin: a zip may hold the next disc's
    stops = []  # (served to, played to): the next track's start, less its pregap, or the repeat before it
    for (_, first), (track, following) in zip(firsts, firsts[1:]):
        stop = min(following, told[track]) if told[track] > first else following
        stops.append((stop, max(first + 1, min(stop, following - 150))))
    stops.append((end, max(firsts[-1][1] + 1, end - 150)))
    files = {f"Track {track:02}.mpg": _FileView(_ExtentFile(disc, [(first * SECTOR, (stop - first) * SECTOR)]),
                                                f"Track {track:02}.mpg") for (track, first), (stop, _) in zip(firsts, stops)}
    view = _Files(None, files) if len(files) > 1 else next(iter(files.values()))
    # mpv is given each track's length, so the timeline and the chapters agree: a stray timestamp can put FFmpeg's
    # guess hours out. An SVCD's bitrate varies, so a track's entry points are placed by their own presentation
    # times; a track showing none there falls back to the sectors a second it plays at.
    lengths = [_track_seconds(disc, first, played) for (_, first), (_, played) in zip(firsts, stops)]
    starts = [sum(lengths[:i]) for i in range(len(firsts))]
    if len(files) > 1:
        view.lengths = dict(zip(files, lengths))
    view.badge = "vcd"
    view.chapters = []
    for (track, first), start, length, (_, played) in zip(firsts, starts, lengths, stops):
        points = sorted(entries[track])
        shown = [_first_video_pts(disc, lba) for lba in points]
        if shown[0] is not None and all(t is not None for t in shown):
            times = [(t - shown[0]) % (1 << 33) / 90000 for t in shown]
            if times == sorted(times) and times[-1] <= length:  # a stray or reset timestamp would misplace them
                view.chapters += [start + t for t in times]
                continue
        rate = (played - first) / length
        view.chapters += [start + (lba - first) / rate for lba in points]
    if subs := _ogt_tracks(disc, firsts, stops, starts):
        if not isinstance(view, _Files):
            wrapped = _Files(view.name, {view.name: view})
            wrapped.badge, wrapped.chapters = "vcd", view.chapters
            view = wrapped
        view.subs = subs
        view.subtitles = list(subs)
    return view


def _iso_dir(cooked, extent, length):
    """{NAME: (extent, length, is_dir)} of one ISO9660 directory, its records read straight off the disc."""
    data, out, i = cooked.read(extent * 2048, length), {}, 0
    while i < len(data):
        if not data[i]:
            i = (i // 2048 + 1) * 2048  # records never cross a sector: the rest of this one is padding
            continue
        rec = data[i:i + data[i]]
        name = rec[33:33 + rec[32]].decode("ascii", "replace").split(";", 1)[0]
        out.setdefault(name.upper(), (*struct.unpack_from("<I4xI", rec, 2), bool(rec[25] & 2)))
        i += data[i]
    return out


def _photo_cd_files(cooked):
    """{path: [(offset, length)]} of /PHOTO_CD/IMAGES, for a tree pycdlib refuses (a Portfolio disc's CD-i bridge)."""
    extent, length = struct.unpack_from("<I4xI", cooked.read(16 * 2048, 2048), 156 + 2)
    for name in ("PHOTO_CD", "IMAGES"):
        found = _iso_dir(cooked, extent, length).get(name)
        if not found or not found[2]:
            return {}
        extent, length, _ = found
    return {f"/PHOTO_CD/IMAGES/{n.rpartition('.')[0]}{_ext(n)}": [(e * 2048, size)]
            for n, (e, size, is_dir) in _iso_dir(cooked, extent, length).items() if not is_dir}


def _cue_sheet(cue, tracks):
    """The [track, file, kind, INDEX 01 byte in that file] a CUE sheet lists, and `tracks` ({file name: cache}) by
    bare name. A sheet naming its one file in another encoding (GBK, Shift-JIS) means the one file there is."""
    named = {name.rpartition("/")[2]: cache for name, cache in tracks.items()}
    rows, file = [], None
    for line in cue.decode("utf-8", "replace").splitlines():
        if m := re.match(r'\s*FILE\s+"?(.+?)"?\s+\w+\s*$', line, re.I):
            file = m[1].replace("\\", "/").rpartition("/")[2]
            file = next(iter(named)) if file not in named and len(named) == 1 else file
        elif m := re.match(r"\s*TRACK\s+(\d+)\s+(\S+)", line, re.I):
            rows.append([int(m[1]), file, m[2].upper(), None])
        elif (m := re.match(r"\s*INDEX\s+0?1\s+(\d+):(\d+):(\d+)", line, re.I)) and rows:
            rows[-1][3] = ((int(m[1]) * 60 + int(m[2])) * 75 + int(m[3])) * SECTOR
    return rows, named


def _cue_audio(cue, tracks):
    """The AUDIO tracks a CUE sheet lists, as parts of `tracks` ({file name: cache}): one .bin may hold them all."""
    rows, named = _cue_sheet(cue, tracks)
    parts = []
    for i, (_, file, kind, start) in enumerate(rows):
        if kind != "AUDIO" or start is None or file not in named:
            continue
        end = rows[i + 1][3] if i + 1 < len(rows) and rows[i + 1][1] == file else named[file].size
        parts.append(_Part(named[file], start, (end or named[file].size) - start))
    return parts


def _cue_starts(cue, tracks):
    """{track: disc sector} of each track's INDEX 01, by its CUE sheet, `tracks` laid end to end."""
    rows, named = _cue_sheet(cue, tracks)
    at, offset = {}, 0
    for name, cache in named.items():
        at[name], offset = offset, offset + cache.size
    return {track: (at[file] + start) // SECTOR for track, file, _, start in rows if file in at and start is not None}


def _cue_mpeg_entries(cue, tracks, disc):
    """Entry points ({track: [disc sector]}) of a CD's MPEG tracks as its CUE sheet places them: its tracks that are
    neither audio nor a filesystem, judged by their own sectors (one .bin may hold the whole disc)."""
    kinds = {track: kind for track, _, kind, _ in _cue_sheet(cue, tracks)[0]}
    return {track: [at] for track, at in _cue_starts(cue, tracks).items()
            if kinds[track] != "AUDIO" and not _data_mode(_Part(disc, at * SECTOR, disc.size - at * SECTOR))}


def project_cd(tracks, cue=b""):
    """A CD kept as raw track images (BIN/CUE): {name: cache} of its .bin files, in disc order, and its CUE sheet.

    A Video CD plays its MPEG tracks with its entry points as chapters; a disc with no ENTRIES (a CD-i
    karaoke disc) plays each MPEG track its CUE sheet places, in turn; a Photo CD is a Slideshow of its
    pictures, with its CD audio under them; any other CD with an MPEG track plays its biggest. None for anything else.
    """
    disc = _Concat(list(tracks.values()))
    mode = _data_mode(disc)
    if mode:
        cooked = _Cooked(disc, mode)
        entries = cooked.read(151 * 2048, 2048)  # ENTRIES.VCD (.SVD) has a fixed sector, after INFO.VCD's 150
        if entries[:8] in (b"ENTRYVCD", b"ENTRYSVD") and (found := _entries(entries)):
            return _video_cd(disc, found, _cue_starts(cue, tracks) if cue else {})
        if cue and (found := _cue_mpeg_entries(cue, tracks, disc)):
            view = _video_cd(disc, found, _cue_starts(cue, tracks))
            if isinstance(view, _Files):  # the last track plays to the disc's end, not 150 sectors short of it
                track = max(found)
                view.lengths[f"Track {track:02}.mpg"] = _track_seconds(disc, found[track][0], disc.size // SECTOR)
            return view
        try:
            files, _ = _walk_iso9660(cooked)
        except pycdlib.pycdlibexception.PyCdlibException:
            files = _photo_cd_files(cooked)  # a CD-i bridge tree pycdlib won't take
        images = sorted(p for p in files if p.upper().startswith("/PHOTO_CD/IMAGES/") and _ext(p) == ".pcd")
        if images:
            # a Portfolio disc's music and narration; without a sheet, the .bin files that aren't data
            audio = _cue_audio(cue, tracks) if cue else [raw for raw in tracks.values() if raw.read(0, 12) != SYNC]
            return Slideshow({p.rpartition("/")[2]: _ExtentFile(cooked, files[p]) for p in images}, audio and _Concat(audio))
    movies = [name for name, raw in tracks.items() if raw.read(0, 12) == SYNC and not _data_mode(raw)]
    if movies:
        name = max(movies, key=lambda n: (tracks[n].size, n))
        view = _FileView(_ExtentFile(tracks[name], [(0, tracks[name].size)]), name.rpartition("/")[2])
        view.badge = "vcd"
        return view
    return None


DVD_EXT = (".IFO", ".BUP", ".VOB")


HEADER_SPAN = 1 << 20  # headers this close share one read; small disc files sit together


def _stored(info):
    return not info.is_dir() and info.compress_type == zipfile.ZIP_STORED and not info.flag_bits & 0x1


def _stored_spans(cache, infos):
    """(offset, length) of each uncompressed entry's payload, from its local header.

    Each read is a round trip on a link, so headers within a block of each other are fetched
    as one range, the ranges in parallel, and with `peek` without the cache block around them.
    """
    infos = sorted((info for info in infos if _stored(info)), key=lambda info: info.header_offset)
    groups = []
    for info in infos:
        if groups and info.header_offset + 30 - groups[-1][0] <= HEADER_SPAN:
            groups[-1][1].append(info)
        else:
            groups.append((info.header_offset, [info]))
    peek = getattr(cache, "peek", cache.read)
    spans = {}
    with ThreadPoolExecutor(6) as pool:  # CDNs answer 429 well before 16 at once
        reads = pool.map(lambda g: peek(g[0], g[1][-1].header_offset + 30 - g[0]), groups)
        for (start, group), data in zip(groups, reads):
            for info in group:
                head = data[info.header_offset - start:info.header_offset - start + 30]
                if head[:4] != b"PK\x03\x04":
                    continue
                name_len, extra_len = struct.unpack("<HH", head[26:30])
                spans[info.filename] = (info.header_offset + 30 + name_len + extra_len, info.file_size)
    return spans


def _zip_discs(names):
    """{root: (kind, {path in the image: entry name})}. DVDs move to /VIDEO_TS, the only place
    libdvdread looks, whatever folder they were zipped in."""
    found = {}
    for name in names:
        low = name.lower()
        if low.endswith("bdmv/index.bdmv"):
            root = name[:-len("BDMV/index.bdmv")].rstrip("/")
            prefix = root + "/" if root else ""
            found[root] = ("bluray", {"/" + n[len(prefix):]: n for n in names
                                      if n.startswith(prefix) and not n.endswith("/")})
        elif low.endswith("video_ts.ifo"):
            root = name.rpartition("/")[0]
            prefix = root + "/" if root else ""
            found[root] = ("dvd", {"/VIDEO_TS/" + n[len(prefix):].upper(): n for n in names
                                   if n.startswith(prefix) and "/" not in n[len(prefix):]
                                   and n.upper().endswith(DVD_EXT)})
    return found


def _assemble(found, root, discs, open_stream):
    """Project one disc of {root: (kind, {path in the image: source})} as a UDF view."""
    kind, layout = found[root]
    streams = {path: open_stream(source) for path, source in layout.items()}
    directories = set()
    for path in streams:
        parent = path.rpartition("/")[0]
        while parent:
            directories.add(parent)
            parent = parent.rpartition("/")[0]
    return _build_udf(streams, sorted(directories), discs, root, kind)


def project_remote(files, root=None):
    """A disc folder on a remote share, as a UDF view; its files stay where they are.

    files is {path on the share: an open seekable reader}. With no disc folder on it,
    the largest playable file is served as itself, as for a zip.
    """
    found = _zip_discs(files)
    if not found:
        name = max((p for p in files if _ext(p) in MEDIA_EXT),
                   key=lambda p: (files[p].size, p), default=None)
        if name is None:
            raise OSError("No playable media on that share")
        return _FileView(files[name], name.rpartition("/")[2])
    discs = tuple(sorted(found))
    if root is None:
        root = max(discs, key=lambda d: sum(files[n].size for n in found[d][1].values()))
    elif root not in found:
        raise ValueError("The selected disc folder is not on this share")
    return _assemble(found, root, discs, files.__getitem__)


def project_zip(cache, root=None):
    """Present a disc folder or disc image stored inside a zip, without unpacking it.

    Every disc folder and image in it is a choice. A zip holding none falls back to its main title,
    served as itself, unless the disc is packed in archives inside it: a sample beside them is not the film.
    """
    with zipfile.ZipFile(CacheFile(cache)) as archive:
        infos = {info.filename: info for info in archive.infolist()}
    if os.environ.get("ISOPLAY_DEBUG"):
        for info in infos.values():
            print(f"[isoplay] zip entry {info.filename} {info.file_size} compress={info.compress_type}",
                  file=sys.stderr, flush=True)
    names = list(infos)
    found = _zip_discs(names)
    images = [name for name in names if _ext(name) in IMAGE_EXT and not infos[name].is_dir()]
    discs = tuple(sorted(found)) + tuple(sorted(images))
    if not discs:
        if any(re.fullmatch(r"\.(rar|7z|r\d\d|\d\d\d)", _ext(name)) for name in names):
            raise OSError("That zip holds the disc in RAR or 7z archives, which isoplay can't open. Extract them first")
        spans = _stored_spans(cache, infos.values())
        bins = {name: _Part(cache, *spans[name]) for name in sorted(spans, key=natural) if _ext(name) == ".bin"}
        cue_name = next((name for name, span in sorted(spans.items())
                         if _ext(name) == ".cue" or name.lower().endswith(".cue.txt")), None)
        cue = cache.read(*spans[cue_name]) if cue_name else b""
        if cue_name and not bins:  # a sheet over loose audio files: serve the sheet and the files it names
            refs = re.findall(r'^\s*FILE\s+"?(.+?)"?\s+\w+\s*$', cue.decode("utf-8", "replace"), re.M | re.I)
            by_base = {name.rpartition("/")[2]: span for name, span in spans.items()}
            if refs and all(ref.rpartition("/")[2] in by_base for ref in refs) \
                    and not any(_ext(ref) in (".bin", ".img") for ref in refs):
                cue_base = cue_name.rpartition("/")[2]
                files = {cue_base: _Bytes(cue), **{ref.rpartition("/")[2]: _FileView(_ExtentFile(cache, [by_base[ref.rpartition("/")[2]]]),
                                                                                      ref.rpartition("/")[2]) for ref in refs}}
                return _Files(cue_base, files)
        view = (project_cd(bins, cue) if bins else None) or _audio_cd(cache, spans)
        if not view and not bins:  # loose media (an album, a pack of clips): the lot, in turn, a section each
            loose = [n for n in sorted(spans, key=natural) if _ext(n) in MEDIA_EXT]
            if len(loose) > 1 and len(loose) == sum(1 for n in names if _ext(n) in MEDIA_EXT):
                counts = {}
                for n in loose:  # a repeated name is served by its path, as a folder's are by theirs
                    base = n.rpartition("/")[2]
                    counts[base] = counts.get(base, 0) + 1
                served = [n if counts[n.rpartition("/")[2]] > 1 else n.rpartition("/")[2] for n in loose]
                return _Files(None, {key: _FileView(_ExtentFile(cache, [spans[n]]), key)
                                     for n, key in zip(loose, served)})
        view = view or _title_view(cache, {name: [span] for name, span in spans.items()})
        if view:
            if _ext(view.name) == ".mp3":  # MP3+G: its .cdg beside it is the picture track
                stem = view.name.rpartition(".")[0].lower()
                cdg = next((span for name, span in spans.items()
                            if name.rpartition("/")[2].lower() == stem + ".cdg"), None)
                if cdg:
                    wrapped = _Files(view.name, {view.name: view,
                                                 "graphics.cdg": _FileView(_ExtentFile(cache, [cdg]), "graphics.cdg")})
                    wrapped.graphics = "graphics.cdg"
                    return wrapped
            return view
        if any(_ext(name) in MEDIA_EXT | {".bin"} for name in names):
            raise OSError("That zip is compressed, so it can't be streamed. Extract it first")
        raise OSError("No playable media in that zip")
    if root is None:
        root = max(discs, key=lambda d: infos[d].file_size if d in infos else sum(
            infos[n].file_size for n in found[d][1].values() if _stored(infos[n])))
    elif root not in discs:
        raise ValueError("The selected disc folder is not in this image")
    if root not in found:
        spans = _stored_spans(cache, [infos[root]])
        if root not in spans:
            raise OSError("That zip is compressed, so the disc can't be streamed. Extract it first")
        view = _nested_image(cache, {root: [spans[root]]})
        if view is None:
            raise OSError("That disc image isn't one isoplay can read")
        view.discs, view.disc_root = discs, root
        return view
    spans = _stored_spans(cache, [infos[n] for n in found[root][1].values()])  # only the disc being opened
    if any(name not in spans for name in found[root][1].values()):
        raise OSError("That zip is compressed, so the disc can't be streamed. Extract it first")
    return _assemble(found, root, discs, lambda name: _ExtentFile(cache, [spans[name]]))
