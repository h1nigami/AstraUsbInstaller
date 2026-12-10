"""Циклическая запись: вытеснение самых старых видео при нехватке места."""

import contextlib
import io
import os
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import usb_monitor as um


def _video(path, size, mtime, ctime_ok=True):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(b"v" * size)
    os.utime(path, (mtime, mtime))


class ReclaimTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = tmp.name

    def _free(self, free_by_files):
        """disk_usage, у которого свободное место растёт с удалением файлов."""
        total = 1000
        def usage(_path):
            used = sum(os.path.getsize(os.path.join(r, n))
                       for r, _d, fs in os.walk(self.root) for n in fs)
            return mock.Mock(free=total - used)
        return usage

    def test_removes_oldest_across_devices_until_room(self):
        _video(os.path.join(self.root, "Device1", "a.mp4"), 300, 1000)
        _video(os.path.join(self.root, "Device2", "b.mp4"), 300, 2000)
        _video(os.path.join(self.root, "Device1", "c.mp4"), 300, 3000)
        with mock.patch.object(um.shutil, "disk_usage", self._free(None)), \
             contextlib.redirect_stdout(io.StringIO()):
            self.assertTrue(um.reclaim_space(self.root, 200, time.time() + 10))
        left = sorted(n for _r, _d, fs in os.walk(self.root) for n in fs)
        self.assertEqual(left, ["b.mp4", "c.mp4"])

    def test_keeps_files_of_current_session(self):
        _video(os.path.join(self.root, "Device1", "a.mp4"), 900, 1000)
        with mock.patch.object(um.shutil, "disk_usage", self._free(None)), \
             contextlib.redirect_stdout(io.StringIO()):
            self.assertFalse(um.reclaim_space(self.root, 500, time.time() - 100))
        self.assertTrue(os.path.exists(os.path.join(self.root, "Device1", "a.mp4")))

    def test_ignores_non_video_and_foreign_dirs(self):
        _video(os.path.join(self.root, "Device1", "notes.txt"), 900, 1000)
        _video(os.path.join(self.root, "Other", "x.mp4"), 50, 1000)
        with mock.patch.object(um.shutil, "disk_usage", self._free(None)), \
             contextlib.redirect_stdout(io.StringIO()):
            self.assertFalse(um.reclaim_space(self.root, 500, time.time() + 10))
        self.assertTrue(os.path.exists(os.path.join(self.root, "Device1", "notes.txt")))
        self.assertTrue(os.path.exists(os.path.join(self.root, "Other", "x.mp4")))


class CopyFilesCyclicTest(unittest.TestCase):
    def _copy(self, src, dst, cfg_settings, start=None):
        with mock.patch.object(um, "USE_RICH", False), mock.patch.object(um, "IS_TTY", False), \
             mock.patch.object(um, "_require_archive_device"), \
             mock.patch.object(um, "_cyclic_enabled", return_value=cfg_settings), \
             contextlib.redirect_stdout(io.StringIO()):
            return um._copy_files_open(src, dst, "20261210_100000", "ID 1", 1, 100, None, 0,
                                       start or time.time(), None)

    def test_enospc_when_nothing_to_reclaim_keeps_source(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        src, dst = os.path.join(tmp.name, "card"), os.path.join(tmp.name, "arch", "Device1")
        _video(os.path.join(src, "a.mp4"), 100, 1000)
        os.makedirs(dst)
        with mock.patch.object(um, "reclaim_space", return_value=False):
            _n, _b, backed_up, failed = self._copy(src, dst, True)
        self.assertEqual(failed, 1)
        self.assertEqual(backed_up, set())
        self.assertFalse(os.path.exists(os.path.join(dst, "a.mp4")))

    def test_cyclic_reclaims_before_copy(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        src, dst = os.path.join(tmp.name, "card"), os.path.join(tmp.name, "arch", "Device1")
        _video(os.path.join(src, "a.mp4"), 100, 1000)
        os.makedirs(dst)
        with mock.patch.object(um, "reclaim_space", return_value=True) as reclaim:
            _n, _b, backed_up, failed = self._copy(src, dst, True)
        self.assertEqual(failed, 0)
        reclaim.assert_called_once()
        self.assertEqual(reclaim.call_args[0][0], os.path.dirname(dst))
        self.assertTrue(os.path.exists(os.path.join(dst, "a.mp4")))


if __name__ == "__main__":
    unittest.main()
