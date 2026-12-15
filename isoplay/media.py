"""Locating, probing and streaming the thing the user asked to play. No Qt here."""
import base64
import datetime
import http.client
import io
import itertools
import json
import os
import random
import re
import socket
import sys
import threading
import time
import urllib.parse
import urllib.request
from collections import OrderedDict, deque
from concurrent.futures import Future, ThreadPoolExecutor
from email.utils import parsedate_to_datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import urllib3
import urllib3.connection

from isoplay import runtime  # noqa: F401 - sets SSL_CERT_FILE before any request
from isoplay import hddvd, webdav
from isoplay.diskcache import DiskCache
from isoplay.disc_image import (IMAGE_EXT, MEDIA_EXT, SYNC, _ExtentFile, _FileView, _Files, audio_cd, disc_kind, has_udf,
                                 iso_signature, natural, project_cd, project_iso9660, project_media, project_remote,
                                 project_zip, udf_only)

UA = "Mozilla/5.0 isoplay"


def trace(message):
    if os.environ.get("ISOPLAY_DEBUG"):  # read live: the app turns it on after import
        print(f"[isoplay] {message}", file=sys.stderr, flush=True)


def credentials(url):
    """Basic auth header for a https://user:pass@host link, which WebDAV shares tend to need.

    Derived from the live URL, so a redirect to another host drops them rather than leaking them.
    """
    parts = urllib.parse.urlsplit(url)
    if not parts.username:
        return {}
    raw = f"{urllib.parse.unquote(parts.username)}:{urllib.parse.unquote(parts.password or '')}"
    return {"Authorization": "Basic " + base64.b64encode(raw.encode()).decode()}


def bare(url):
    """The link without its user:pass, which goes in a header instead of the host name."""
    parts = urllib.parse.urlsplit(url)
    if not parts.username:
        return url
    host = parts.hostname + (f":{parts.port}" if parts.port else "")
    return urllib.parse.urlunsplit((parts.scheme, host, parts.path, parts.query, parts.fragment))


def is_url(src):
    return src.split("://", 1)[0].lower() in ("http", "https", "ftp")


BLOCK = 512 << 10
SERVE_CAP = 16 << 20  # most to answer one range with; players ask for the whole rest
SNIFF_DISC = 4 << 20  # how far in to look for BDMV/VIDEO_TS, independent of the block size
REDIRECTS = {301, 302, 303, 307, 308}
RETRY_STATUSES = {408, 425, 429, 500, 502, 503, 504}
BACKOFF = 0.5


class _Body(io.BytesIO):
    def __init__(self, status, headers, data):
        super().__init__(data)
        self.status, self.headers = status, headers


class _Retry(OSError):
    def __init__(self, message, after=None):
        super().__init__(message)
        self.after = after


_SHARED_POOLS, _SHARED_LOCK = {}, threading.Lock()


def _manager(url, timeout, shared=False):
    parts = urllib.parse.urlsplit(url)
    proxy = urllib.request.getproxies().get(parts.scheme)
    if proxy and urllib.request.proxy_bypass(parts.hostname):
        proxy = None
    ca_certs = os.environ.get("SSL_CERT_FILE")
    key = (parts.scheme, proxy, timeout, ca_certs)
    if shared:
        with _SHARED_LOCK:
            if key in _SHARED_POOLS:
                return _SHARED_POOLS[key]
    options = dict(maxsize=32, block=False, retries=False,
                   timeout=urllib3.Timeout(connect=15, read=timeout),
                   socket_options=urllib3.connection.HTTPConnection.default_socket_options
                   + [(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)],
                   headers={"User-Agent": UA, "Accept-Encoding": "identity"})
    if ca_certs:
        options["ca_certs"] = ca_certs
    manager = urllib3.ProxyManager(proxy, **options) if proxy else urllib3.PoolManager(**options)
    if shared:
        with _SHARED_LOCK:
            manager = _SHARED_POOLS.setdefault(key, manager)
    return manager


def _same_origin(url, origin):
    a, b = urllib.parse.urlsplit(url), urllib.parse.urlsplit(origin)
    ports = {"http": 80, "https": 443}
    return ((a.scheme.lower(), (a.hostname or "").lower(), a.port or ports.get(a.scheme.lower()))
            == (b.scheme.lower(), (b.hostname or "").lower(), b.port or ports.get(b.scheme.lower())))


def _retry_after(headers):
    value = headers.get("Retry-After")
    if not value:
        return None
    try:
        return min(30, max(0, int(value)))
    except ValueError:
        pass
    try:
        date = parsedate_to_datetime(value)
        if date.tzinfo is None:
            date = date.replace(tzinfo=datetime.timezone.utc)
        return min(30, max(0, date.timestamp() - time.time()))
    except (TypeError, ValueError, OverflowError):
        return None


def _sleep(attempt, after=None):
    if after is None:
        after = min(10, BACKOFF * 2 ** attempt) * (1 + random.random() * 0.25)
    time.sleep(after)


def _discard(response):
    try:
        response.close()
    except (OSError, http.client.HTTPException, urllib3.exceptions.HTTPError):
        pass


def _fetch(url, method, timeout, headers, body=None, limit=None):
    """Small requests share pools; unlike Upstream they do not remember redirects."""
    origin, current = url, url
    attempt = hops = 0
    while attempt < 4:
        sent = {"User-Agent": UA, "Accept-Encoding": "identity", **headers}
        if _same_origin(current, origin):
            sent.update(credentials(origin))
        response, release = None, False
        try:
            response = _manager(current, timeout, True).request(method, bare(current), body=body, headers=sent,
                                                               preload_content=False, retries=False, redirect=False)
            location = response.headers.get("Location")
            if response.status in REDIRECTS and location and hops < 5:
                current = urllib.parse.urljoin(current, location)
                hops += 1
                continue
            hops = 0
            if (response.status == 429 or response.status >= 500) and attempt < 3:
                after = _retry_after(response.headers)
                trace(f"{method} attempt {attempt + 1} failed: {response.status} {response.reason}")
                _discard(response)
                response = None
                _sleep(attempt, after)
                attempt += 1
                continue
            if response.status >= 300:
                return _Body(response.status, response.headers, b"")
            data = response.read() if limit is None else response.read(limit)
            release = limit is None
            return _Body(response.status, response.headers, data)
        except (urllib3.exceptions.HTTPError, http.client.HTTPException, OSError) as e:
            if response is not None:
                _discard(response)
                response = None
            if attempt == 3:
                raise
            trace(f"{method} attempt {attempt + 1} failed: {e!r}")
            _sleep(attempt)
            attempt += 1
        finally:
            if response is not None:
                if release:
                    response.release_conn()
                else:
                    _discard(response)


class Upstream:
    """Keep-alive connections to a remote disc image, shared across a WebDAV share."""

    def __init__(self, url, timeout=30, share=None):
        if urllib.parse.urlsplit(url).scheme not in ("http", "https"):
            raise OSError("only http and https disc images can be streamed")
        self.origin, self.url, self.timeout = url, url, timeout
        self.pool, self.own_pool = (share.pool, False) if share else (_manager(url, timeout), True)
        self.lock, self.responses = threading.Lock(), set()
        self.throttles, self.closed = 0, False
        self.validator, self._validator_set = None, False
        self._redirected = False

    def _track(self, response):
        with self.lock:
            if self.closed:
                raise OSError("the stream was closed")
            self.responses.add(response)

    def _finish(self, response, release=False):
        with self.lock:
            self.responses.discard(response)
        if release:
            try:
                response.release_conn()
            except (OSError, http.client.HTTPException, urllib3.exceptions.HTTPError):
                pass
        else:
            _discard(response)

    def _check_validator(self, headers):
        etag = (headers.get("ETag") or "").strip()
        validator = etag if etag and etag[:2].upper() != "W/" else (headers.get("Last-Modified") or None)
        with self.lock:
            if not self._validator_set:
                self.validator, self._validator_set = validator, True
            elif self.validator and validator and validator != self.validator:
                raise OSError("The file changed on the server while it was playing")

    def get(self, start, end):
        """One byte range, read in full so the connection is ready for the next block."""
        data = bytearray()
        attempt = hops = 0
        refreshed = False
        while attempt < 6:
            if self.closed:  # read-ahead still queued when playback stopped; don't keep retrying it
                raise OSError("the stream was closed")
            range_start = start + len(data)
            url, redirected = self.url, self._redirected
            headers = {"Range": f"bytes={range_start}-{end}", "User-Agent": UA, "Accept-Encoding": "identity"}
            if _same_origin(url, self.origin):
                headers.update(credentials(self.origin))
            if self.validator:
                headers["If-Range"] = self.validator
            response, release = None, False
            try:
                try:
                    response = self.pool.request("GET", bare(url), headers=headers, preload_content=False,
                                                 retries=False, redirect=False)
                except (urllib3.exceptions.HTTPError, http.client.HTTPException, OSError) as e:
                    if self.closed:
                        raise OSError("the stream was closed") from None
                    raise _Retry(repr(e)) from e
                self._track(response)
                location = response.headers.get("Location")
                if response.status in REDIRECTS and location:
                    if hops == 5:
                        raise OSError("the server kept redirecting the disc image")
                    self.url = urllib.parse.urljoin(url, location)
                    self._redirected = True
                    hops += 1
                    continue
                hops = 0
                if response.status in (401, 403, 404, 410) and redirected and not refreshed:
                    self.url, self._redirected, refreshed = self.origin, False, True
                    continue
                if response.status in (429, 503):
                    with self.lock:
                        self.throttles += 1
                if response.status in RETRY_STATUSES:
                    raise _Retry(f"the server answered {response.status} {response.reason}",
                                 _retry_after(response.headers))
                if response.status >= 400:
                    raise OSError(f"the server answered {response.status} {response.reason}")
                if response.status in (200, 206):
                    self._check_validator(response.headers)
                if response.status == 200 and range_start:
                    if "If-Range" in headers:
                        raise OSError("The file changed on the server while it was playing")
                    raise OSError("That server ignores Range requests, so it can't be streamed")
                if response.status == 206:
                    found = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+|\*)",
                                         (response.headers.get("Content-Range") or "").strip())
                    if (not found or int(found[1]) != range_start or int(found[2]) < int(found[1])
                            or int(found[2]) > end):
                        raise _Retry(f"bad Content-Range: {response.headers.get('Content-Range')!r}")
                wanted = end - start + 1
                while len(data) < wanted:
                    try:
                        chunk = response.read(wanted - len(data))
                    except (urllib3.exceptions.HTTPError, http.client.HTTPException, OSError) as e:
                        # read() raises before returning the bytes it already buffered; ask for
                        # less until the ask fits what is held, and resume from there.
                        n = wanted - len(data)
                        while n:
                            try:
                                more = response.read(n)
                            except Exception:  # noqa: BLE001 - the connection is spent either way
                                n //= 2
                                continue
                            if not more:
                                break
                            data.extend(more)
                            n = min(n, wanted - len(data))
                        if self.closed:
                            raise OSError("the stream was closed") from None
                        raise _Retry(repr(e)) from e
                    if self.closed:
                        raise OSError("the stream was closed")
                    if not chunk:
                        if response.status == 200:
                            break
                        raise _Retry(f"short body after {len(data)} bytes")
                    data.extend(chunk)
                release = response.status == 206
                return _Body(response.status, response.headers, data)
            except _Retry as e:
                if response is not None:
                    self._finish(response)
                    response = None
                if self.closed:
                    raise OSError("the stream was closed") from None
                if attempt == 5:
                    raise OSError(str(e)) from None
                trace(f"upstream {start}-{end} attempt {attempt + 1} failed: {e}")
                _sleep(attempt, e.after)
                attempt += 1
                hops = 0
            finally:
                if response is not None:
                    self._finish(response, release)

    def close(self):
        with self.lock:
            self.closed = True
            responses = list(self.responses)
        for response in responses:
            try:
                response.shutdown()
                sock = getattr(response.connection, "sock", None)
                if sys.platform == "win32" and sock:  # Windows' SHUT_RD leaves a blocked recv waiting; closing the handle wakes it
                    socket.close(sock.detach())
            except (OSError, http.client.HTTPException, urllib3.exceptions.HTTPError):
                pass
        if self.own_pool:
            self.pool.clear()


class Served:
    """Whatever `view` projects, offered to mpv at a loopback URL."""

    size = 0  # only the raw-image path reads this; a view carries its own length

    def _serve(self):
        self.view = None
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _endpoint(self))
        self.server.daemon_threads = True
        self.server.handle_error = lambda *a: None  # players drop connections on every seek
        threading.Thread(target=self.server.serve_forever, args=(0.05,), daemon=True).start()  # shutdown waits a poll
        self.mrl = f"http://127.0.0.1:{self.server.server_port}/disc.iso"

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        if self.view:
            self.view.close()


class Memory:
    """Blocks held in RAM, least recently used dropped once past `limit` bytes. A share's files
    share one, so its budget holds whichever stream is playing rather than every file it touched."""

    def __init__(self, limit):
        self.limit, self.size, self.items, self.lock = limit, 0, OrderedDict(), threading.Lock()

    def __contains__(self, key):
        return key in self.items

    def get(self, key):
        with self.lock:
            data = self.items.get(key)
            if data is not None:
                self.items.move_to_end(key)
            return data

    def put(self, key, data):
        with self.lock:
            old = self.items.pop(key, None)
            self.size += len(data) - (len(old) if old is not None else 0)
            self.items[key] = data
            while self.size > self.limit and len(self.items) > 1:
                self.size -= len(self.items.popitem(last=False)[1])


DISK = None  # a DiskCache the app sets up; blocks a reader asked for outlive the play in it
TAGS = itertools.count()
HOST_LIMITS = {}  # hostname -> settled connection limit, remembered across plays and restarts
_HOST_LOCK = threading.Lock()
_HOST_AT = 0.0
_HOST_LOADED_FOR = None  # the limits file the in-memory map was loaded from


def _host_limits_path():
    return DISK.root.parent / "hostlimits.json" if DISK is not None else None


def _load_host_limits():
    global _HOST_LOADED_FOR
    path = _host_limits_path()
    if path is None:
        return
    with _HOST_LOCK:
        if _HOST_LOADED_FOR == path:
            return
        _HOST_LOADED_FOR = path
        HOST_LIMITS.clear()
        try:
            data = json.loads(path.read_text())
            if isinstance(data, dict):
                HOST_LIMITS.update({str(h): int(v) for h, v in data.items()
                                    if isinstance(v, (int, float)) and v >= 1})
        except Exception:  # noqa: BLE001 - a missing/corrupt file just re-learns
            pass


def _host_limit(host):
    if _host_limits_path() is None:
        return None
    _load_host_limits()
    with _HOST_LOCK:
        return HOST_LIMITS.get(host)


def _learn_host(host, limit, force=False):
    if not host or limit < 1 or _host_limits_path() is None:
        return
    global _HOST_AT
    _load_host_limits()
    with _HOST_LOCK:
        HOST_LIMITS[host] = int(limit)
        now = time.monotonic()
        if not force and now - _HOST_AT < 10:
            return
        _HOST_AT = now
        data = dict(HOST_LIMITS)
    path = _host_limits_path()
    if path is None:
        return
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + f".{threading.get_ident()}.part")
        tmp.write_text(json.dumps(data))
        os.replace(tmp, path)
    except OSError:
        pass
RATE_WINDOW = 20  # seconds of fetches the arrival rate is measured over
KEEP = 256 << 20  # RAM for one link's blocks, or for all of a share's together: the window and behind it
RUN = 4 << 20  # read-ahead is fetched this much per request; each request costs ~1 s before any data
# How far read-ahead runs past the player: ~20 s of UHD. mpv's own readahead is shorter so a
# start or seek is quick; this one fills in the background while it plays.
AHEAD = 160 << 20
RUN_SECS = 4  # transfer one read-ahead request should carry: requests stay mostly transfer
# rather than waiting for the first byte, while a slow host keeps small runs a seek can abandon
KEEP_RUN = 32 << 20  # read-ahead kept on disk from the start of each in-order run; past it, a film plays


class Blocks:
    """A block cache with parallel read-ahead over one remote file.

    libbluray/dvdnav seek constantly and each upstream request costs ~1 s, so menus need the cache;
    one upstream connection (~1.5 MB/s on worker hosts) is too slow for Blu-ray, so playback needs
    several requests in flight at once.

    Block size is a latency/throughput trade. Opening an encrypted DVD makes libdvdcss probe
    sectors scattered over the whole image, and each probe waits for a whole block: on a host
    that gives ~85 KB/s per connection a 4 MiB block is ~50 s of stall, a 512 KiB one ~7 s.
    So a block a reader waits on is fetched alone, while read-ahead goes out in RUN-sized
    requests, growing as the host proves faster (_tune_run): CDNs refuse a dozen connections
    at once (429, then connection refused), and a few large requests carry the same throughput
    as many small ones.
    """
    def __init__(self, url, keep=KEEP, ahead=None, size=None, pool=None, bs=None, upstream=None, background=None,
                 streams=32, memory=None):  # a ceiling; throttles set the real limit
        self.url, self.bs, self.streams = url, bs or BLOCK, streams
        self.memory = memory or Memory(keep)
        self.tag = next(TAGS)  # memory keys; keying by self would be a reference cycle
        # Requests in flight, found as TCP finds a window: one more per fetch until the first throttle or
        # failure (a host that caps each connection needs 6-8 for Blu-ray), then one more per round,
        # halved on each throttle or failure. One CDN refused a dozen; a share took 24. archive.org caps
        # each connection (~0.5 MB/s) but takes 32 at once, so it starts higher.
        host = urllib.parse.urlsplit(url).hostname or ""
        self.host = host
        archive = host == "archive.org" or host.endswith(".archive.org")
        # A host played before starts at its settled limit instead of re-learning from the floor.
        learned = _host_limit(host) if host else None
        start = min(learned, streams) if learned else min(8 if archive else 3, streams)
        self.limit, self.starved, self.slow_start = float(max(1, start)), False, learned is None
        self.ahead = AHEAD // self.bs if ahead is None else ahead  # in blocks
        self.run = max(1, RUN // self.bs)
        self.upstream = upstream or Upstream(url)
        self.pending, self.lock, self.requests = {}, threading.Lock(), 0
        self.streak = [-2, -2]  # first and last block of the reader's current in-order run
        self.arrivals = deque()  # (time, bytes) of the fetches in the last RATE_WINDOW
        self.warming = {}  # block -> (job, first, futures) still queued on a background pool
        self.background = background  # where read-ahead queues, if not behind readers in `pool`
        self.pool, self.own_pool = (pool, False) if pool else (ThreadPoolExecutor(streams + 2), True)
        self.size = self._size() if size is None else size  # a share already knows it
        validator = getattr(self.upstream, "validator", None)
        self.disk_key = DiskCache.key(bare(url) + (f"|{validator}" if validator else ""), self.size, self.bs)
        self.saved = None  # block indexes on disk, listed on first on_disk()
        self.saved_revision = -1

    def _streams(self):
        return int(self.limit)

    def _adapt(self, ok):
        changed = False
        with self.lock:
            if not ok:
                self.limit, self.slow_start = max(1.0, self.limit / 2), False
                changed = True
            elif self.starved:
                step = 1 if self.slow_start else 1 / self.limit
                self.limit, self.starved = min(float(self.streams), self.limit + step), False
                changed = True
        if changed:
            _learn_host(self.host, int(self.limit))

    def _tune_run(self):
        """Size read-ahead requests to the host: what one connection delivers in RUN_SECS, so each
        request is mostly transfer yet finishes soon. Learned like the connection count, from the
        fetches behind us."""
        with self.lock:
            now = time.monotonic()
            horizon = now - RATE_WINDOW
            while self.arrivals and self.arrivals[0][0] < horizon:
                self.arrivals.popleft()
            span = min(RATE_WINDOW, max(1.0, now - self.arrivals[0][0])) if self.arrivals else RATE_WINDOW
            rate = sum(size for _, size in self.arrivals) / span / self.limit
            self.run = max(1, min(32, int(rate * RUN_SECS / self.bs)))

    def _get(self, start, end):
        return self.upstream.get(start, end)

    def _size(self):
        with self._get(0, 0) as r:
            if r.status != 206:
                raise OSError("That server ignores Range requests, so it can't be streamed. "
                              "Download the file first")
            return int(r.headers["Content-Range"].rsplit("/", 1)[1])

    def _disk(self, i):
        """Block i from the disk cache into memory, if a past play left it there. Lock held."""
        data = DISK.get(self.disk_key, i) if DISK else None
        if data is not None:
            if len(data) != min(self.bs, self.size - i * self.bs):
                return None  # a partial block would leave read() looping at the same offset
            self.memory.put((self.tag, i), data)
        return data

    def _fetch(self, first, futures, store=True):
        start = first * self.bs
        end = min((first + len(futures)) * self.bs, self.size) - 1
        throttles = self.upstream.throttles
        try:
            # One attempt: Upstream.get already retries (resuming partial bodies) with backoff,
            # so retrying here too only triples how long a dead host keeps a reader waiting.
            with self._get(start, end) as r:
                data = r.read()
            if len(data) != end - start + 1:
                raise OSError(f"short read at block {first}")
            self._adapt(self.upstream.throttles == throttles)
            with self.lock:
                self.arrivals.append((time.monotonic(), len(data)))
            self._tune_run()
            parts = [data[k * self.bs:(k + 1) * self.bs] for k in range(len(futures))]
            for k, part in enumerate(parts):
                self.memory.put((self.tag, first + k), part)
                if store and DISK:  # what a reader asked for; read-ahead of a film would flush the menus
                    stored = DISK.put(self.disk_key, first + k, part)
                    if stored and self.saved is not None:
                        self.saved.add(first + k)
            for future, part in zip(futures, parts):
                future.set_result(part)
        except BaseException as e:
            self._adapt(False)
            for future in futures:
                if not future.done():
                    future.set_exception(e)
        finally:
            with self.lock:
                for k in range(len(futures)):
                    self.pending.pop(first + k, None)
                    self.warming.pop(first + k, None)
                self.requests -= 1

    def _queue(self, first, last, pool=None, store=True):
        """Fetch blocks [first, last) in one request. Lock held; none of them cached or pending."""
        futures = [Future() for _ in range(first, last)]
        for k, future in enumerate(futures):
            self.pending[first + k] = future
        self.requests += 1
        job = (pool or self.pool).submit(self._fetch, first, futures, store)
        if pool:
            for k in range(len(futures)):
                self.warming[first + k] = (job, first, futures)

    def _promote(self, i):
        """A reader needs block i, still queued behind background fetches: fetch it now instead."""
        entry = self.warming.get(i)
        if entry and entry[0].cancel():
            _, first, futures = entry
            for k in range(len(futures)):
                self.warming.pop(first + k, None)
            self.pool.submit(self._fetch, first, futures, True)

    def _queue_span(self, first, last, limit=None, pool=None, store=True):
        """Queue the missing blocks of [first, last) in runs, stopping at `limit` requests in flight."""
        with self.lock:
            i = first
            while i < last:
                if (self.tag, i) in self.memory or i in self.pending or self._disk(i) is not None:
                    i += 1
                    continue
                if limit is not None and self.requests >= limit:
                    self.starved = True
                    return
                j = i + 1
                while (j < min(last, i + self.run) and (self.tag, j) not in self.memory and j not in self.pending
                       and not (DISK and DISK.has(self.disk_key, j))):
                    j += 1
                self._queue(i, j, pool, store)
                i = j

    def block(self, i):
        with self.lock:
            data = self.memory.get((self.tag, i))
            if data is None and i not in self.pending:
                data = self._disk(i)
            if data is not None:
                f = Future()
                f.set_result(data)
                return f
            if i not in self.pending:
                self._queue(i, i + 1)
            else:
                self._promote(i)
            return self.pending[i]

    def rate(self):
        """Bytes a second arriving from the host lately."""
        with self.lock:
            while self.arrivals and self.arrivals[0][0] < time.monotonic() - RATE_WINDOW:
                self.arrivals.popleft()
            return sum(size for _, size in self.arrivals) / RATE_WINDOW

    def on_disk(self):
        if not DISK or not DISK.limit:
            return set()
        revision = DISK.revision
        if self.saved is None or self.saved_revision != revision:
            self.saved = DISK.indexes(self.disk_key)
            self.saved_revision = revision
        return self.saved.copy()

    def peek(self, pos, n):
        """A few bytes straight from upstream, without fetching or caching the block around them."""
        with self._get(pos, pos + n - 1) as r:
            return r.read()

    def want(self, pos, n, pool=None):
        """Queue the blocks under a span without waiting for them, on `pool` if given."""
        self._queue_span(pos // self.bs, (min(pos + n, self.size) + self.bs - 1) // self.bs, pool=pool)

    def read(self, pos, n):
        if pos < 0:
            raise ValueError("Negative read offset")
        if n <= 0 or pos >= self.size:
            return b""
        if pos // self.bs == (pos + n - 1) // self.bs:
            i, off = divmod(pos, self.bs)
            data = self.memory.get((self.tag, i))
            if data is None:
                data = self.block(i).result()
            return data[off:off + n]
        self.want(pos, n)  # queue the whole span before waiting on any of it
        out = bytearray()
        while n > 0 and pos < self.size:
            i, off = divmod(pos, self.bs)
            b = self.block(i).result()[off:off + n]
            if not b:
                raise OSError("Empty block before end of stream")
            out += b
            pos += len(b)
            n -= len(b)
        return bytes(out)

    def prefetch(self, pos):
        # The block a reader needs goes first and alone; read-ahead behind it never delays it.
        first = pos // self.bs
        self.block(first)
        # Read-ahead grows with how far the reader has gone on in order, so a probe or a menu clip
        # glanced at costs one run, not a window per file; playback reaches the full window in seconds.
        with self.lock:
            if not self.streak[0] <= first <= self.streak[1] + 1:
                self.streak = [first, first]
            self.streak[1] = max(self.streak[1], first)
            ahead = min(self.ahead, self.run + 2 * (first - self.streak[0]))
            kept = self.streak[0] + KEEP_RUN // self.bs  # the start of a run is a menu clip, or where a film resumes
        last = min(first + 1 + ahead, (self.size + self.bs - 1) // self.bs)
        if first + 1 < kept:
            self._queue_span(first + 1, min(last, kept), limit=self._streams() + 1, pool=self.background)
        self._queue_span(max(first + 1, kept), last, limit=self._streams() + 1, pool=self.background, store=False)

    def close(self):
        _learn_host(self.host, int(self.limit), force=True)
        if self.own_pool:
            self.pool.shutdown(wait=False, cancel_futures=True)
        with self.lock:
            for future in self.pending.values():  # a cancelled fetch would leave its readers waiting
                if not future.done():
                    future.set_exception(OSError("closed"))
        self.upstream.close()


class RangeCache(Blocks, Served):
    """A remote disc image, cached in blocks and served to mpv at a loopback URL."""

    def __init__(self, url, keep=KEEP, ahead=None, size=None):  # keep holds the whole read-ahead window
        super().__init__(url, keep, ahead, size)
        self._serve()

    def close(self):
        Served.close(self)
        Blocks.close(self)


def _endpoint(cache):
    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def _view(self):
            view = cache.view
            return view.route(self.path) if hasattr(view, "route") else view

        def _head(self):
            view = self._view()
            if hasattr(cache.view, "route") and view is None:
                self.send_error(404)
                return None
            size = view.size if view else cache.size
            start, end, partial = 0, size - 1, False
            m = re.fullmatch(r"bytes=(\d*)-(\d*)", self.headers.get("Range", "").strip())
            if m and (m[1] or m[2]):
                partial = True
                if m[1]:
                    start = int(m[1])
                    end = min(int(m[2]), end) if m[2] else end
                else:
                    start = max(0, size - int(m[2]))
            # A player asks for the rest of the disc, reads a little and seeks away. Answering in
            # full leaves a thread streaming gigabytes nobody reads, whose read-ahead then crowds
            # out the seek that follows -- which the player reports as a seek failure.
            if partial:  # a 200 must carry the whole entity, so only a range can be cut short
                end = min(end, start + SERVE_CAP - 1)
            if start >= size or end < start:
                trace(f"serve {self.headers.get('Range', '')} -> 416 (size {size})")
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return None
            trace(f"serve {self.headers.get('Range', 'whole file')} -> {206 if partial else 200} "
                  f"{start}-{end}/{size}")
            self.send_response(206 if partial else 200)
            if partial:
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            self.send_header("Content-Length", str(end - start + 1))
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Type", "application/octet-stream")
            self.end_headers()
            return start, end

        def do_HEAD(self):
            self._head()

        def do_GET(self):
            r = self._head()
            if not r:
                return
            pos, end = r
            first = pos // BLOCK
            view = self._view()
            try:
                while pos <= end:
                    if view:
                        chunk = view.read(pos, min(BLOCK, end - pos + 1))
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        pos += len(chunk)
                        continue
                    i, off = divmod(pos, BLOCK)
                    if i > first:  # reader is streaming, not probing: keep blocks in flight
                        cache.prefetch(pos)
                    chunk = cache.block(i).result()[off:off + end - pos + 1]
                    self.wfile.write(chunk)
                    pos += len(chunk)
            except (BrokenPipeError, ConnectionResetError):
                pass
            except Exception as e:
                trace(f"serving {self.headers.get('Range', 'whole file')} failed at {pos}: {e!r}")
                self.close_connection = True

    return H


class DiscFolder(Served):
    """A disc folder whose files are served one view at a time (HD DVD clips)."""

    def __init__(self, path):
        self.hd_source = str(path)
        self._serve()


class LocalFile:
    """A file on disk, read by position."""

    def __init__(self, path):
        self.fp = open(path, "rb")
        self.size = self.fp.seek(0, 2)
        self.lock = threading.Lock()

    def read(self, pos, size):
        with self.lock:
            self.fp.seek(pos)
            return self.fp.read(size)

    def close(self):
        self.fp.close()


class LocalImage(LocalFile, Served):
    """An image on disk, projected and served when mpv can't open it directly."""

    def __init__(self, path):
        self.hd_source = str(path)  # libhddvd reads a local image itself
        LocalFile.__init__(self, path)
        self._serve()

    def close(self):
        Served.close(self)
        LocalFile.close(self)


class LocalCD(Served):
    """A CD's raw track images (BIN/CUE) on disk, served as what project_cd makes of them."""

    def __init__(self, paths):
        self.tracks = {p.name: LocalFile(p) for p in paths}
        sub = paths[0].with_suffix(".sub") if len(paths) == 1 else None
        self.sub = LocalFile(sub) if sub and sub.is_file() else None  # a CloneCD rip's subchannel: CD+G graphics
        self._serve()

    def close(self):
        super().close()
        for track in (*self.tracks.values(), *([self.sub] if self.sub else [])):
            track.close()


class LocalFiles(Served):
    """Loose files on disk ({served name: path}), served by name for mpv to open in turn."""

    def __init__(self, files):
        self.tracks = {name: LocalFile(path) for name, path in files.items()}
        self._serve()

    def view_of(self, name):
        return _FileView(_ExtentFile(self.tracks[name], [(0, self.tracks[name].size)]), name)

    def close(self):
        super().close()
        for track in self.tracks.values():
            track.close()


# A share request waits ~0.5-1.3 s before its first byte, then runs at ~5 MB/s, so small
# blocks spend their connection waiting: 512 KiB gave 0.7 MB/s each, 2 MiB 1.4 and 8 MiB 3.
SHARE_BLOCK = 4 << 20
SHARE_AHEAD = 8  # read-ahead requests in flight per file, one per read-ahead connection
# 24 connections is the most a share gave before it throttled. They are split three ways so a
# reader never queues behind speculation: blocks a reader waits on, read-ahead, and the disc's
# small files fetched in advance. A queued speculative fetch a reader then needs is promoted.
SHARE_POOL = 8


class Share(Served):
    """A disc assembled from the separate files of a remote share.

    One pool of connections is shared by every file: a Blu-ray has a few hundred of them
    and a pool each would mean thousands of threads.
    """

    def __init__(self, files):
        self.pool, self.ahead, self.warm = (ThreadPoolExecutor(SHARE_POOL) for _ in range(3))
        self.hub, memory = Upstream(next(iter(files.values()))[0]), Memory(KEEP)
        self.streams = {path: RemoteFile(link, size, self.pool, Upstream(link, share=self.hub), self.ahead, memory)
                        for path, (link, size) in files.items()}
        self._serve()

    def rate(self):
        return sum(stream.cache.rate() for stream in self.streams.values())

    def close(self):
        super().close()
        for stream in self.streams.values():
            stream.close()
        self.hub.close()
        for pool in (self.pool, self.ahead, self.warm):
            pool.shutdown(wait=False, cancel_futures=True)


class RemoteFile(io.RawIOBase):
    """One file on a share, read through its own block cache off the share's connection pool."""

    def __init__(self, url, size, pool=None, upstream=None, background=None, memory=None):
        self.cache = Blocks(url, size=size, pool=pool, bs=SHARE_BLOCK, upstream=upstream, background=background,
                            streams=SHARE_AHEAD, memory=memory)
        self.size, self.pos = size, 0

    def readable(self):
        return True

    def seekable(self):
        return True

    def tell(self):
        return self.pos

    def seek(self, offset, whence=0):
        self.pos = (0 if whence == 0 else self.pos if whence == 1 else self.size) + offset
        return self.pos

    def want(self, pos, size, pool=None):
        self.cache.want(pos, size, pool)

    def pread(self, pos, size):
        size = min(size, self.size - pos)
        if size <= 0:
            return b""
        # Reads arrive a block at a time, so the next ones have to be in flight already.
        self.cache.prefetch(pos)
        return self.cache.read(pos, size)

    def read(self, size=-1):
        data = self.pread(self.pos, self.size - self.pos if size < 0 else size)
        self.pos += len(data)
        return data

    def close(self):
        self.cache.close()
        super().close()


class NeedsCredentials(OSError):
    """The share refused the listing until the link carries a user name and password."""


LISTING_TTL = 10 * 60  # a reopened share skips the PROPFIND walk while the listing is this fresh
_listings = {}  # bare folder URL -> (walked_at, {path: (url, size)}); keyed without user:pass
_listing_refresh, _listing_lock = set(), threading.Lock()


def _listing(url):
    """The share's listing, cached beside the blocks: reopening still pays no PROPFIND walk."""
    url = url if url.endswith("/") else url + "/"
    key = bare(url)
    with _listing_lock:
        hit = _listings.get(key)
        if hit and time.monotonic() - hit[0] < LISTING_TTL:
            if key not in _listing_refresh:  # serve the listing now, refresh it behind playback
                _listing_refresh.add(key)
                threading.Thread(target=_refresh_listing, args=(url, key), daemon=True).start()
            return hit[1]
    files = webdav.walk(url, propfind)
    with _listing_lock:
        _listings[key] = (time.monotonic(), files)
    return files


def _refresh_listing(url, key):
    try:
        files = webdav.walk(url, propfind)
    except OSError:
        pass  # the stale listing still opens; the next walk retries
    else:
        with _listing_lock:
            _listings[key] = (time.monotonic(), files)
    finally:
        with _listing_lock:
            _listing_refresh.discard(key)


def propfind(url):
    """One level of a WebDAV collection, as a Multi-Status body."""
    try:
        r = _fetch(url, "PROPFIND", 30, {"Depth": "1", "Content-Type": "text/xml; charset=utf-8"},
                   body=webdav.PROPS)
    except (urllib3.exceptions.HTTPError, http.client.HTTPException, OSError):
        raise OSError("Couldn't reach that share") from None
    if r.status in (401, 403):
        if urllib.parse.urlsplit(url).username:
            raise NeedsCredentials("That share rejected the user name and password in the link")
        raise NeedsCredentials("That share needs a user name and password in the link")
    if r.status in (405, 501):
        raise OSError("That link isn't a WebDAV share")
    if r.status >= 300:
        raise OSError(f"That share answered {r.status}")
    return r.read()


VIDEO_EXT = MEDIA_EXT | {".m3u8", ".mpd"}
DISC_EXT = {".iso", ".img", ".bin", ".cue", ".udf"}
ARCHIVE_EXT = {".rar", ".7z", ".tar", ".gz", ".bz2", ".xz", ".r00", ".001", ".part", ".torrent"}
KNOWN_EXT = VIDEO_EXT | DISC_EXT | ARCHIVE_EXT | {".zip"}
BARE_HOST = re.compile(r"[\w-]+(\.[\w-]+)+(/.*)?")
DEAD = {401, 402, 403, 404, 410, 451}  # the link is wrong; other 4xx may just be an unloved Range
SNIFF = 32776  # enough to reach the volume descriptor at sector 16
PLAIN = (None, None, (), None)  # kind, proxy, disc roots, chosen root: hand it straight to the player
UNSEEKABLE = set()  # links whose server answered a Range request with the whole file


def suffix(src):
    path = urllib.parse.urlparse(src).path if is_url(src) else src
    return Path(urllib.parse.unquote(path)).suffix.lower()


def normalize(src):
    """A bare host like google.com is a link with the scheme left off, not a missing file."""
    src = src.strip()
    if is_url(src) or Path(src).exists():
        return src
    if BARE_HOST.fullmatch(src) and ("/" in src or suffix(src) not in KNOWN_EXT):
        return "https://" + src
    return src


class WebPage(OSError):
    """The link answered with a page, not media; a share's index can look like this."""


def _not_a_page(headers, head=b""):
    if (headers.get_content_type() in ("text/html", "application/xhtml+xml")
            or head.lstrip()[:5].lower() in (b"<!doc", b"<html")):
        raise WebPage("That's a web page, not a video file")


def probe(url):
    """One ranged read: ("disc" | "zip" | None, size), sniffed because download links rarely have an
    extension. size is the total a ranged answer reports, so streaming needn't ask again; None if not."""
    try:
        r = _fetch(url, "GET", 20, {"Range": f"bytes=0-{SNIFF - 1}"}, limit=SNIFF)
    except (urllib3.exceptions.TimeoutError, TimeoutError):
        raise OSError("That server didn't respond") from None
    except (urllib3.exceptions.HTTPError, http.client.HTTPException, OSError):
        raise OSError("Couldn't reach that server") from None
    headers = http.client.HTTPMessage()
    for name, value in r.headers.items():
        headers[name] = value
    if r.status in DEAD or r.status >= 500:
        raise OSError("That link is no longer available")
    if r.status >= 300:
        _not_a_page(headers)  # a 416 on a web page still means the link is not a video
        return None, None  # the server dislikes the probe, not the link; let the player try
    if r.status not in (200, 206):
        return None, None
    head = r.read()
    _not_a_page(headers, head)
    if r.status == 200:
        UNSEEKABLE.add(url)
    total = (r.headers.get("Content-Range") or "").rpartition("/")[2]
    size = int(total) if r.status == 206 and total.isdigit() else None
    if head[:4] in (b"PK\x03\x04", b"PK\x05\x06"):
        return "zip", size
    for magic, name in ((b"Rar!", ".rar"), (b"7z\xbc\xaf", ".7z"), (b"\xfd7zXZ", ".xz")):
        if head.startswith(magic):
            raise OSError(f"isoplay can't open {name} archives")
    return ("disc" if iso_signature(head) else None), size


DEPTH = 2  # folders to descend looking for discs: a rip of several discs is rarely deeper


def disc_folders(path):
    """Every DVD or Blu-ray folder at or under path: {folder to hand mpv: kind}."""
    found, stack = {}, [(path, 0)]
    while stack:
        here, level = stack.pop()
        if (here / "BDMV").is_dir():
            found[here] = "bluray"
        elif (here / "VIDEO_TS").is_dir():
            found[here] = "dvd"
        elif level < DEPTH:
            stack += [(child, level + 1) for child in sorted(here.iterdir()) if child.is_dir()]
    return found


def _cue_files(folder):
    """A folder's CUE sheets, including a release's renamed .cue.txt beside its .bin."""
    return sorted([*folder.glob("*.cue"), *folder.glob("*.cue.txt")], key=natural)


def _cue_tracks(cue):
    """The .bin files a CUE sheet names, beside it. A sheet naming one file in another encoding (GBK, Shift-JIS)
    means the one sharing its name."""
    names = re.findall(r'^\s*FILE\s+"?(.+?)"?\s+BINARY\s*$', cue.read_text(errors="replace"), re.M | re.I)
    found = [cue.parent / name for name in names if (cue.parent / name).is_file()]
    stem = cue.name[:-len(".cue.txt")] if cue.name.lower().endswith(".cue.txt") else cue.stem
    twin = cue.parent / (stem + Path(names[0]).suffix) if len(names) == 1 and not found else None
    return [twin] if twin and twin.is_file() else found


def _cd(paths, cue=None):
    """A CD kept as .bin track images, served: its video, its photos, or its audio tracks as its CUE sheet lists them."""
    sheet = cue.read_bytes() if cue else b""
    view = _project(LocalCD(paths), lambda cd: project_cd(cd.tracks, sheet)
                    or (cue and audio_cd(cue.name, sheet, cd.tracks, cd.sub)) or None)
    if view is None:
        raise OSError("That CD image holds no Video CD, Photo CD or audio tracks")
    return view


def _mp3g(path):
    """An MP3+G pair on disk, served with its .cdg as the picture track, or None."""
    cdg = path.with_suffix(".cdg")
    if path.suffix.lower() != ".mp3" or not cdg.is_file():
        return None
    served = LocalFiles({path.name: path, "graphics.cdg": cdg})
    served.view = _Files(path.name, {name: served.view_of(name) for name in served.tracks})
    served.view.graphics = "graphics.cdg"
    return _streamed(served, None)


def _is_cd(folder):
    """A CD rip directly in folder: a CUE sheet naming tracks there, or raw .bin track images."""
    if any(_cue_tracks(cue) for cue in _cue_files(folder)):
        return True
    return any(f.is_file() and suffix(f.name) == ".bin" for f in folder.iterdir())


def _folder(path, disc_root):
    if path.name.upper() in ("BDMV", "VIDEO_TS", "HVDVD_TS"):
        path = path.parent  # the disc is the folder holding it
    if (path / "HVDVD_TS").is_dir() and hddvd.probe(path) in (1, 2):
        served = DiscFolder(path)
        return served.mrl, "hddvd", served, (), None
    discs = disc_folders(path)
    def _disc_image(f):
        # an .img is a disc only if it smells like one, or a cue beside it names it: a stray image
        # beside loose media must not hijack the folder the way a zip's disc entry would not
        if suffix(f.name) != ".img":
            return True
        with open(f, "rb") as fh:
            head = fh.read(32774)
        return iso_signature(head) or head[:12] == SYNC \
            or any(f.name in {t.name for t in _cue_tracks(c)} for c in _cue_files(path))

    images = sorted((f for f in path.iterdir() if f.is_file() and suffix(f.name) in IMAGE_EXT and _disc_image(f)),
                    key=natural)
    if not discs and not images:
        bins = sorted((f for f in path.iterdir() if f.is_file() and suffix(f.name) == ".bin"), key=natural)
        cues = _cue_files(path)
        if len(cues) > 1:  # several discs, each its own CUE sheet: a choice
            roots = tuple(str(c) for c in cues)
            root = disc_root if disc_root in roots else roots[0]
            return (*_cd(_cue_tracks(Path(root)), Path(root))[:3], roots, root)
        tracks = (_cue_tracks(cues[0]) if cues else []) or bins  # a CloneCD rip's sheet names its .img
        if tracks:
            return _cd(tracks, cues[0] if cues else None)
        if cues:  # a sheet over loose audio files (FLAC, WAV): mpv plays it as it lies, files beside it
            names = re.findall(r'^\s*FILE\s+"?(.+?)"?\s+\w+\s*$', cues[0].read_text(errors="replace"), re.M | re.I)
            if names and all((path / n).is_file() for n in names) and not any(suffix(n) in (".bin", ".img") for n in names):
                return (str(cues[0]), *PLAIN)
        subs = [child for child in sorted((f for f in path.iterdir() if f.is_dir()), key=natural) if _is_cd(child)]
        if subs:  # each disc its own folder here (CD1, CD2, ...), with its trailer or sample beside them: a choice
            roots = tuple(str(s) for s in subs)
            root = disc_root if disc_root in roots else roots[0]
            opened = _folder(Path(root), None)
            return (*opened[:3], roots, root) if len(roots) > 1 else opened
        videos = []
        for dirpath, dirs, files in os.walk(path):
            dirs[:] = sorted((d for d in dirs if not d.startswith(".")), key=natural)
            videos += [Path(dirpath, name) for name in files if suffix(name) in VIDEO_EXT and not name.startswith(".")]
        videos.sort(key=lambda f: natural(f.relative_to(path).as_posix()))
        # loose media anywhere under the folder: play them in turn, a section each
        if len(videos) == 1:
            return _mp3g(videos[0]) or (str(videos[0]), *PLAIN)
        if videos:  # loose media in a folder: play them in turn
            counts = {}
            for f in videos:  # a repeated name is served by its path, as a zip's are by theirs
                counts[f.name] = counts.get(f.name, 0) + 1
            served = LocalFiles({(f.name if counts[f.name] == 1 else f.relative_to(path).as_posix()): f
                                 for f in videos})
            served.view = _Files(None, {name: served.view_of(name) for name in served.tracks})
            return _streamed(served, None)
        raise OSError("No DVD or Blu-ray in that folder")
    roots = tuple(sorted([*(str(d) for d in discs), *(str(i) for i in images)]))
    if disc_root in roots:
        root = disc_root
    elif discs:
        root = roots[0]
    else:  # images only: the largest is the choice a zip of images defaults to
        root = str(max(images, key=lambda f: (f.stat().st_size, str(f))))
    if Path(root) in discs:
        return str(Path(root).absolute()), discs[Path(root)], None, roots, root
    opened = prepare(root)  # a disc image in the folder opens as the file itself would
    return (*opened[:3], roots, root)


def _streamed(proxy, kind):
    view = proxy.view
    if hasattr(view, "locate"):  # several files served: the view says what mpv opens first
        proxy.mrl = view.locate(proxy.mrl.rpartition("/")[0])
    elif view is not None and getattr(view, "name", None):
        # mpv picks its demuxer from the URL, so a lifted title keeps its own name
        proxy.mrl = proxy.mrl.rpartition("/")[0] + "/" + urllib.parse.quote(view.name)
    return proxy.mrl, kind, proxy, view.discs if view else (), view.disc_root if view else None


def _share(url, disc_root, progress=None):
    """A WebDAV collection: list it, project the disc on it, serve that."""
    if progress:
        progress("Listing the share")
    files = _listing(url)
    if not files:
        raise OSError("That share is empty")
    if progress:
        progress("Reading the disc")
    image = Share(files)
    try:
        image.view = project_remote(image.streams, root=disc_root)
    except Exception:
        image.close()
        raise
    # A BD-J menu reads its few hundred small files one round trip at a time; have them on hand.
    # Only those in the disc's folders: loose files beside them are a release's readme.
    root = image.view.disc_root
    prefix = root + "/" if root else ""
    for path, fp in image.streams.items() if root is not None else ():
        if fp.size <= SHARE_BLOCK and path.startswith(prefix) and "/" in path[len(prefix):]:
            fp.want(0, fp.size, image.warm)
    return _streamed(image, image.view.kind)


def _project(image, project, progress=None):
    """Serve image through project, or close it and give up so the caller can fall back."""
    if progress:
        progress("Reading the disc")
    try:
        image.view = project(image)
    except Exception:
        image.close()
        raise
    if image.view is None:
        image.close()
        return None
    return _streamed(image, image.view.kind)


def prepare(src, disc_root=None, progress=None):
    """How mpv should open src: (mrl, kind, Served | None, disc roots, chosen root). Blocks on I/O.

    progress, if given, hears where a slow open is: "Checking the link", "Listing the share",
    "Reading the disc". It is called from the caller's thread.
    """
    ext = suffix(src)
    if ext in ARCHIVE_EXT:
        raise OSError(f"isoplay can't open {ext} archives")
    if not is_url(src):
        p = Path(src)
        if not p.exists():
            raise OSError("That file isn't there any more")
        if p.is_dir():
            return _folder(p, disc_root)
        if ext == ".mp3" and (pair := _mp3g(p)):
            return pair
        if ext in VIDEO_EXT:
            return (src, *PLAIN)
        if ext == ".cue" or p.name.lower().endswith(".cue.txt"):
            tracks = _cue_tracks(p)
            return _cd(tracks, p) if tracks else (src, *PLAIN)  # a sheet over loose files: mpv plays it as it lies
        with open(p, "rb") as f:
            data = f.read(SNIFF_DISC)
            kind = disc_kind(data, lambda pos, size: os.pread(f.fileno(), size, pos))
        # a CD's raw tracks; an .img that is a disc image (ISO9660, UDF) opens as one, sheet or not
        raw = ext == ".bin" or (ext == ".img" and not iso_signature(data))
        cues = [c for c in _cue_files(p.parent) if p.name in {t.name for t in _cue_tracks(c)}] if raw else []
        if cues or data[:12] == SYNC:  # a CD track: the set its CUE sheet lists
            return _cd(_cue_tracks(cues[0]), cues[0]) if cues else _cd([p])
        if data[:4] in (b"PK\x03\x04", b"PK\x05\x06"):
            return _project(LocalImage(p), lambda image: project_zip(image, root=disc_root),
                            progress=progress)
        if not iso_signature(data):
            return (src, *PLAIN)
        # A DVD or Blu-ray already in UDF opens best straight off disk; the rest need projecting
        project = None
        if kind in ("bluray", "dvd") and not has_udf(data):
            project = lambda image: project_iso9660(image, root=disc_root)  # noqa: E731
        elif kind is None:  # HD DVD, VCD, DVD-Audio, a rip of loose files
            if hddvd.probe(p) in (1, 2):
                served = LocalImage(p)
                return served.mrl, "hddvd", served, (), None
            if udf_only(data):
                return src, "bluray", None, (), None
            project = project_media
        if project:
            lifted = _project(LocalImage(p), project, progress=progress)
            if lifted:
                return lifted
        return src, kind, None, (), None
    if src.endswith("/"):  # a collection, not a file: only a share walk can make sense of it
        return _share(src, disc_root, progress=progress)
    if progress:
        progress("Checking the link")
    try:
        found, size = probe(src)
    except WebPage as page:
        try:  # a share's own index page looks like one, so give it a listing before giving up
            return _share(src, disc_root, progress=progress)
        except NeedsCredentials:
            raise
        except OSError:
            raise page from None
    if not found:
        return (src, *PLAIN)
    if progress:
        progress("Reading the disc")
    proxy = RangeCache(src, size=size)
    try:
        if found == "zip":
            proxy.view = project_zip(proxy, root=disc_root)
            return _streamed(proxy, proxy.view.kind)
        proxy.run = 1  # the sniffed head, block by block in parallel: one 4 MiB request crawls on a capped connection
        data = proxy.read(0, SNIFF_DISC)
        kind = disc_kind(data, proxy.read)
        proxy.run = max(1, RUN // proxy.bs)
        if kind in ("bluray", "dvd") and not has_udf(data):
            proxy.view = project_iso9660(proxy, root=disc_root)
        elif kind is None:
            if hddvd.probe(proxy) in (1, 2):
                proxy.hd_source = proxy
                return proxy.mrl, "hddvd", proxy, (), None
            if udf_only(data):
                return _streamed(proxy, "bluray")
            proxy.view = project_media(proxy)
        return _streamed(proxy, kind)
    except Exception:
        proxy.close()
        raise


def fmt(ms):
    s = max(ms, 0) // 1000
    return f"{s // 3600}:{s // 60 % 60:02}:{s % 60:02}" if s >= 3600 else f"{s // 60}:{s % 60:02}"


def ago(ts, now=None):
    m = int(((now or time.time()) - ts) // 60)
    if m < 1:
        return "Just now"
    if m < 60:
        return f"{m} min ago"
    if m < 24 * 60:
        return f"{m // 60} h ago"
    if m < 48 * 60:
        return "Yesterday"
    return time.strftime("%-d %b" if sys.platform != "win32" else "%d %b", time.localtime(ts))


def display_name(src):
    if is_url(src):
        try:
            parsed = urllib.parse.urlsplit(src)
        except ValueError:
            return "Remote media"
        return urllib.parse.unquote(parsed.path.rstrip("/").rsplit("/", 1)[-1]) or parsed.hostname or "Remote media"
    return urllib.parse.unquote(src.rstrip("/").rsplit("/", 1)[-1].split("?")[0]) or src


def origin(src):
    if not is_url(src):
        return str(Path(src).parent)
    try:
        return urllib.parse.urlsplit(src).hostname or "Remote media"
    except ValueError:
        return "Remote media"
