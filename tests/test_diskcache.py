"""Blocks kept on disk between plays."""
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from isoplay import media
from isoplay.diskcache import DiskCache


class Upstream:
    throttles, closed = 0, False

    def __init__(self):
        self.calls = 0

    def get(self, start, end):
        self.calls += 1
        return media._Body(206, {}, bytes([start % 251]) * (end - start + 1))

    def close(self):
        pass


K = DiskCache.key("http://host/disc.iso", 100, 4)


class DiskCacheTests(unittest.TestCase):
    def setUp(self):
        self.root = self.enterContext(tempfile.TemporaryDirectory())

    def test_blocks_round_trip_and_the_oldest_go_first_past_the_limit(self):
        cache = DiskCache(self.root, limit=10)
        cache.put(K, 0, b"aaaa")
        cache.put(K, 1, b"bbbb")
        old = time.time() - 60
        os.utime(cache._path(K, 0), (old, old))
        cache.put(K, 2, b"cccc")  # 12 bytes: over, so down to 90%
        self.assertIsNone(cache.get(K, 0))
        self.assertEqual(cache.get(K, 2), b"cccc")
        self.assertLessEqual(cache.used(), 10)

    def test_shrinking_before_any_write_still_frees_the_disk(self):
        DiskCache(self.root, limit=1 << 20).put(K, 0, b"x" * 1000)
        fresh = DiskCache(self.root, limit=1 << 20)  # a new launch: nothing counted yet
        fresh.set_limit(0)
        self.assertEqual(fresh.used(), 0)

    def test_off_and_clear_leave_nothing(self):
        cache = DiskCache(self.root, limit=1 << 20)
        cache.put(K, 0, b"data")
        cache.clear()
        self.assertEqual(cache.used(), 0)
        cache.set_limit(0)
        cache.put(K, 0, b"data")
        self.assertIsNone(cache.get(K, 0))

    def test_replacements_only_count_the_new_bytes(self):
        cache = DiskCache(self.root, limit=10)
        cache.put(K, 0, b"aaaa")
        cache.put(K, 1, b"bbbb")
        cache.put(K, 1, b"ccccc")
        self.assertEqual(cache.size, 9)
        self.assertEqual(cache.used(), 9)
        self.assertEqual(cache.get(K, 0), b"aaaa")

    def test_failed_commit_cleans_staging_and_preserves_old_block(self):
        cache = DiskCache(self.root)
        cache.put(K, 0, b"old")
        with patch("isoplay.diskcache.os.replace", side_effect=OSError("disk full")):
            self.assertFalse(cache.put(K, 0, b"new"))
        self.assertEqual(cache.get(K, 0), b"old")
        self.assertFalse(list(Path(self.root).rglob("*.part")))

    def test_clear_during_write_cannot_repopulate_cache(self):
        cache = DiskCache(self.root)
        write = Path.write_bytes

        def clear_after_write(path, data):
            write(path, data)
            cache.clear()

        with patch.object(Path, "write_bytes", clear_after_write):
            self.assertFalse(cache.put(K, 0, b"data"))
        self.assertEqual(cache.used(), 0)
        self.assertFalse(list(Path(self.root).rglob("*.part")))

    def test_short_cached_block_refetches_and_last_block_can_be_short(self):
        cache = DiskCache(self.root)
        upstream = Upstream()
        with patch.object(media, "DISK", cache):
            blocks = media.Blocks("http://host/disc.iso", size=10, bs=4, upstream=upstream)
            self.addCleanup(blocks.close)
            cache.put(blocks.disk_key, 0, b"")
            cache.put(blocks.disk_key, 1, b"xx")
            cache.put(blocks.disk_key, 2, b"ok")
            self.assertEqual(blocks.read(0, 4), bytes(4))
            self.assertEqual(blocks.read(5, 5), bytes([4]) * 3 + b"ok")
            self.assertEqual(upstream.calls, 2)
            self.assertEqual(blocks.on_disk(), {0, 1, 2})
            cache.clear()
            self.assertEqual(blocks.on_disk(), set())
            self.assertEqual(blocks.read(8, 20), b"ok")
            self.assertEqual(blocks.read(10, 1), b"")
            self.assertEqual(upstream.calls, 2)

    def test_a_reopened_file_reads_menu_runs_but_not_a_film(self):
        media.DISK = DiskCache(self.root, limit=1 << 30)
        self.addCleanup(setattr, media, "DISK", None)
        mib = 1 << 20
        blocks = media.Blocks("http://host/disc.iso", size=256 * mib, upstream=Upstream(), bs=mib, ahead=64)
        data = blocks.read(0, mib)
        for i in range(1, 48):  # a reader streaming on in order, read-ahead behind it
            blocks.prefetch(i * mib)
            blocks.block(i).result()
        blocks.pool.shutdown(wait=True)
        blocks.close()
        again = Upstream()
        reopened = media.Blocks("http://host/disc.iso", size=256 * mib, upstream=again, bs=mib)
        self.addCleanup(reopened.close)
        self.assertEqual(reopened.read(0, mib), data)
        self.assertEqual(again.calls, 0)
        key = reopened.disk_key
        self.assertTrue(all(media.DISK.has(key, i) for i in range(media.KEEP_RUN // mib)))  # a menu clip's run
        self.assertFalse(any(media.DISK.has(key, i) for i in range(48, 64)))  # a film's read-ahead stays in RAM


if __name__ == "__main__":
    unittest.main()
