"""Blocks kept on disk between plays, so reopening a disc skips the round trips its menus cost.

One file per block. Least recently used goes first once past the limit; a read touches the file.
"""
from contextlib import suppress
import hashlib
import os
import threading
from pathlib import Path

GB = 1 << 30


class DiskCache:
    def __init__(self, root, limit=2 * GB):
        self.root, self.limit = Path(root), limit
        self.lock = threading.Lock()
        self.generation = 0  # clear invalidates writes already in progress
        self.revision = 0  # invalidate timeline indexes after eviction or clear
        self.size = None  # counted on first write, so opening the app costs no scan

    @staticmethod
    def key(url, size, bs):
        return hashlib.sha1(f"{url}|{size}|{bs}".encode()).hexdigest()

    def _path(self, key, index):
        return self.root / key[:2] / f"{key}-{index}"

    def get(self, key, index):
        if not self.limit:
            return None
        path = self._path(key, index)
        try:
            data = path.read_bytes()
            os.utime(path)
            return data
        except OSError:
            return None

    def indexes(self, key):
        try:
            names = os.listdir(self.root / key[:2]) if self.limit else ()
        except OSError:
            return set()
        prefix = f"{key}-"
        return {int(n[len(prefix):]) for n in names if n.startswith(prefix) and n[len(prefix):].isdigit()}

    def has(self, key, index):
        return bool(self.limit) and self._path(key, index).is_file()

    def put(self, key, index, data):
        generation = self.generation
        if not self.limit or len(data) > self.limit:
            return False
        path = self._path(key, index)
        part = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.part")
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            part.write_bytes(data)
            with self.lock:
                if generation != self.generation or len(data) > self.limit:
                    return False
                if self.size is None:
                    self.size = self.used()
                try:
                    old_size = path.stat().st_size
                except FileNotFoundError:
                    old_size = 0
                os.replace(part, path)
                part = None
                self.size += len(data) - old_size
                if self.size > self.limit:
                    self._evict()
                    return path.is_file()
                return True
        except OSError:
            return False  # a full or read-only disk only costs the cache
        finally:
            if part is not None:
                with suppress(OSError):
                    part.unlink()

    def _files(self):
        for directory in self.root.glob("??"):
            with suppress(OSError):
                for path in directory.iterdir():
                    if not path.name.endswith(".part") and path.is_file():
                        yield path

    def used(self):
        total = 0
        for path in self._files() if self.root.is_dir() else ():
            try:
                total += path.stat().st_size
            except OSError:
                pass
        return total

    def _evict(self):
        """Down to 90% of the limit, oldest first, so the next writes don't each pay for a scan."""
        files = []
        for path in self._files():
            try:
                stat = path.stat()
            except OSError:
                continue  # removed meanwhile
            files.append((stat.st_mtime, stat.st_size, path))
        files.sort(key=lambda f: f[0])
        self.size = sum(size for _, size, _ in files)
        for _, size, path in files:
            if self.size <= self.limit * 0.9:
                break
            with suppress(OSError):
                path.unlink(missing_ok=True)
                self.size -= size
        self.revision += 1

    def set_limit(self, limit):
        with self.lock:
            self.limit = limit
            if self.size is None:
                self.size = self.used()
            if self.size > limit:
                self._evict()

    def clear(self):
        with self.lock:
            self.generation += 1
            self.size = 0
            for path in self._files():
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    with suppress(OSError):
                        self.size += path.stat().st_size
            self.revision += 1
