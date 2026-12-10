"""Циклическая запись: вытеснение самых старых видео при нехватке места."""

import contextlib
import errno
import io
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import usb_monitor as um


def _video(path, size, mtime):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(b"v" * size)
    os.utime(path, (mtime, mtime))


def _files(root):
    return sorted(os.path.relpath(os.path.join(r, n), root).replace(os.sep, "/")
                  for r, _d, fs in os.walk(root) for n in fs)


class _Archive(unittest.TestCase):
    """Временный архив и disk_usage, у которого свободно total - занятое в архиве."""

    total = 1000

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp.name
        self.root = os.path.join(tmp.name, "arch")
        os.makedirs(self.root)
        for patcher in (mock.patch.object(um.shutil, "disk_usage", self._usage),
                        mock.patch.object(um, "CYCLIC_RESERVE_BYTES", 0),
                        mock.patch.object(um, "_require_archive_device"),
                        mock.patch.object(um, "USE_RICH", False),
                        mock.patch.object(um, "IS_TTY", False),
                        contextlib.redirect_stdout(io.StringIO())):
            patcher.__enter__()
            self.addCleanup(patcher.__exit__, None, None, None)

    def _usage(self, _path):
        return mock.Mock(free=self.total - sum(
            os.path.getsize(os.path.join(r, n)) for r, _d, fs in os.walk(self.root) for n in fs))

    def _copy(self, src, protected):
        if protected is not None:
            self.addCleanup(um.release_protected, protected)
        return um._copy_files(src, os.path.join(self.root, "Device1"), "20261210_100000",
                              "ID 1", 1, 100, None, 0, 0, None, protected=protected)


class ReclaimTest(_Archive):
    def test_removes_oldest_across_devices_until_room(self):
        _video(os.path.join(self.root, "Device1", "a.mp4"), 300, 1000)
        _video(os.path.join(self.root, "Device2", "b.mp4"), 300, 2000)
        _video(os.path.join(self.root, "Device1", "c.mp4"), 300, 3000)
        self.assertTrue(um.reclaim_space(self.root, 200))
        self.assertEqual(_files(self.root), ["Device1/c.mp4", "Device2/b.mp4"])

    def test_keeps_files_protected_by_active_sessions(self):
        _video(os.path.join(self.root, "Device1", "a.mp4"), 900, 1000)
        session = set()
        um._protect(session, os.path.join("Device1", "a.mp4"))
        self.assertFalse(um.reclaim_space(self.root, 500))
        self.assertEqual(_files(self.root), ["Device1/a.mp4"])
        um.release_protected(session)
        self.assertTrue(um.reclaim_space(self.root, 500))
        self.assertEqual(_files(self.root), [])

    def test_ignores_non_video_and_foreign_dirs(self):
        _video(os.path.join(self.root, "Device1", "notes.txt"), 900, 1000)
        _video(os.path.join(self.root, "Other", "x.mp4"), 50, 1000)
        self.assertFalse(um.reclaim_space(self.root, 500))
        self.assertEqual(_files(self.root), ["Device1/notes.txt", "Other/x.mp4"])

    def test_stops_by_freed_size_when_disk_usage_lags(self):
        # btrfs и снимки освобождают место с задержкой: disk_usage не меняется.
        for i in range(3):
            _video(os.path.join(self.root, "Device1", f"{i}.mp4"), 300, 1000 + i)
        with mock.patch.object(um.shutil, "disk_usage", return_value=mock.Mock(free=0)):
            um.reclaim_space(self.root, 200)
        self.assertEqual(_files(self.root), ["Device1/1.mp4", "Device1/2.mp4"])

    def test_reserve_not_required_when_nothing_to_evict(self):
        with mock.patch.object(um, "CYCLIC_RESERVE_BYTES", 200):
            um._ensure_room(self.root, 100)  # свободно 1000, вытеснять нечего
        self.total = 50
        with self.assertRaises(OSError):
            um._ensure_room(self.root, 100)


class CopyFilesCyclicTest(_Archive):
    def test_copies_through_opened_archive_directory(self):
        _video(os.path.join(self.tmp, "card", "a.mp4"), 100, 1000)
        _n, _b, backed_up, failed = self._copy(os.path.join(self.tmp, "card"), set())
        self.assertEqual(failed, 0)
        self.assertEqual(len(backed_up), 1)
        self.assertEqual(_files(self.root), ["Device1/a.mp4"])

    def test_already_archived_file_is_not_evicted_in_same_session(self):
        self.total = 900  # под B места нет, A старше old
        card = os.path.join(self.tmp, "card")
        _video(os.path.join(card, "A.mp4"), 400, 1000)
        _video(os.path.join(self.root, "Device1", "A.mp4"), 400, 1000)
        _video(os.path.join(self.root, "Device2", "old.mp4"), 300, 2000)
        _video(os.path.join(card, "sub", "B.mp4"), 300, 5000)
        protected = set()
        _n, _b, backed_up, failed = self._copy(card, protected)
        self.assertEqual(failed, 0)
        self.assertEqual(len(backed_up), 2)
        self.assertEqual(_files(self.root), ["Device1/A.mp4", "Device1/sub/B.mp4"])
        um.release_protected(protected)
        self.assertEqual(dict(um._cyclic_protected), {})

    def test_enospc_when_nothing_to_reclaim_keeps_source(self):
        self.total = 50
        _video(os.path.join(self.tmp, "card", "a.mp4"), 100, 1000)
        _n, _b, backed_up, failed = self._copy(os.path.join(self.tmp, "card"), set())
        self.assertEqual((failed, backed_up), (1, set()))
        self.assertEqual(_files(self.root), [])

    def test_retries_after_enospc_while_writing(self):
        _video(os.path.join(self.tmp, "card", "a.mp4"), 100, 1000)
        real = um._copy_archive_file
        calls = []

        def flaky(src, dst):
            calls.append(dst)
            if len(calls) == 1:
                raise OSError(errno.ENOSPC, "соседнее гнездо заняло место")
            real(src, dst)

        with mock.patch.object(um, "_copy_archive_file", side_effect=flaky):
            _n, _b, _backed_up, failed = self._copy(os.path.join(self.tmp, "card"), set())
        self.assertEqual((failed, len(calls)), (0, 2))

    def test_cyclic_off_without_protected_set(self):
        self.total = 50
        _video(os.path.join(self.tmp, "card", "a.mp4"), 10, 1000)
        _video(os.path.join(self.root, "Device2", "old.mp4"), 30, 1)
        with mock.patch.object(um, "_cyclic_enabled", return_value=True):
            _n, _b, _backed_up, failed = self._copy(os.path.join(self.tmp, "card"), None)
        self.assertEqual(failed, 0)
        self.assertIn("Device2/old.mp4", _files(self.root))


if __name__ == "__main__":
    unittest.main()
