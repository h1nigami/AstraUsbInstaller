"""Отметку «не стирать» соблюдают циклическая запись и автоочистка ядра."""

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
from tests.test_web_repositories import WebDb


def _video(path, size, mtime):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(b"v" * size)
    os.utime(path, (mtime, mtime))


class KeepCoreTest(WebDb):
    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = tmp.name
        with open(os.path.join(self.root, um.DEST_MARKER_FILE), "w"):
            pass
        for patcher in (mock.patch.object(um, "_require_archive_device"),
                        mock.patch.object(um, "CYCLIC_RESERVE_BYTES", 0),
                        contextlib.redirect_stdout(io.StringIO())):
            patcher.__enter__()
            self.addCleanup(patcher.__exit__, None, None, None)

    def keep(self, key):
        from web.repositories import file_notes
        file_notes.set_keep(self.conn, [key], True, "test")

    def test_reclaim_skips_kept(self):
        _video(os.path.join(self.root, "Device1", "a.mp4"), 600, 1000)
        _video(os.path.join(self.root, "Device1", "b.mp4"), 300, 2000)
        self.keep("Device1/a.mp4")

        def usage(_path):
            used = sum(os.path.getsize(os.path.join(r, n)) for r, _d, fs in os.walk(self.root) for n in fs)
            return mock.Mock(free=1000 - used)

        with mock.patch.object(um.shutil, "disk_usage", usage):
            um.reclaim_space(self.root, 300)
        self.assertTrue(os.path.exists(os.path.join(self.root, "Device1", "a.mp4")))
        self.assertFalse(os.path.exists(os.path.join(self.root, "Device1", "b.mp4")))

    def test_cleanup_skips_kept(self):
        old = time.time() - 40 * 86400
        _video(os.path.join(self.root, "Device1", "sub", "a.mp4"), 10, old)
        _video(os.path.join(self.root, "Device1", "b.mp4"), 10, old)
        self.keep("Device1/sub/a.mp4")
        deleted, _freed = um.cleanup_old_backup_videos(self.root, older_than_days=30)
        self.assertEqual(deleted, 1)
        self.assertTrue(os.path.exists(os.path.join(self.root, "Device1", "sub", "a.mp4")))

    def test_unreadable_notes_stop_reclaim(self):
        # Отметки не прочитать — ничего не стираем, файл считается не поместившимся.
        _video(os.path.join(self.root, "Device1", "a.mp4"), 600, 1000)
        self.keep("Device1/a.mp4")
        locked = mock.patch.object(um, "_connect", side_effect=um.sqlite3.OperationalError("database is locked"))
        with locked, mock.patch.object(um.shutil, "disk_usage", return_value=mock.Mock(free=0)):
            with self.assertRaises(OSError):
                um.kept_archive_keys()
            self.assertFalse(um.reclaim_space(self.root, 300))
        self.assertTrue(os.path.exists(os.path.join(self.root, "Device1", "a.mp4")))

    def test_missing_table_means_nothing_kept(self):
        self.conn.execute("DROP TABLE file_notes")
        self.conn.commit()
        self.assertEqual(um.kept_archive_keys(), set())


if __name__ == "__main__":
    unittest.main()
