"""Архив веб-панели: поиск, проверка путей, стирание с отметками, zip, гнёзда."""

import io
import os
import sys
import tempfile
import types
import unittest
import zipfile
from unittest import mock
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import usb_monitor as um
from tests.test_web_repositories import WebDb
from web.models.bay import BayState
from web.models.user import PERMISSIONS, User
from web.repositories import file_notes, staff
from web.services import Denied, archive, bays

ADMIN = User(1, "admin", "", frozenset(PERMISSIONS), True, False)
VIEWER = User(2, "ivan", "", frozenset({"view"}), True, False)


def _touch(path, when, size=10):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(b"x" * size)
    ts = when.timestamp()
    os.utime(path, (ts, ts))


class ArchiveTest(WebDb):
    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = os.path.join(tmp.name, "arch")
        self.outside = os.path.join(tmp.name, "secret.txt")
        with open(self.outside, "w") as f:
            f.write("секрет")
        self.add_device(1, "Петров А.С.")
        self.add_device(2, "Сидорова Е.В.")
        emp = staff.create(self.conn, "Петров А.С.", "1", "Охрана")
        self.conn.execute("UPDATE devices SET employee_id = ? WHERE id = 1", (emp,))
        self.conn.commit()
        _touch(os.path.join(self.root, "Device1", "a.mp4"), datetime(2026, 12, 10, 8, 15))
        _touch(os.path.join(self.root, "Device1", "sub", "b.jpg"), datetime(2026, 12, 10, 9, 0))
        _touch(os.path.join(self.root, "Device1", "c.avi"), datetime(2026, 12, 12, 9, 0))
        _touch(os.path.join(self.root, "Device2", "d.mp4"), datetime(2026, 12, 10, 10, 0))
        allowed = mock.patch.object(um, "_require_archive_device")
        allowed.start()
        self.addCleanup(allowed.stop)
        self.assertTrue(um.ensure_dest_marker(self.root))
        um.update_config({"backup_dest": self.root})

    def keys(self, results):
        return sorted(r["key"] for r in results)

    def test_station_search_finds_what_panel_finds(self):
        try:
            import gui
        except Exception:
            self.skipTest("tkinter is not installed in this environment")
        got = {}
        fake = types.SimpleNamespace(
            _get_db=um._connect, _search_gen=1, _apply_search_results=None,
            root=types.SimpleNamespace(after=lambda _ms, _fn, results, _gen: got.update(r=results)))
        params = {"dt_from": "", "dt_to": "", "dev_id": 1, "person": "", "filetype": "Все", "filename": ""}
        gui.App._search_worker(fake, params, 1)
        web = archive.search_files(self.conn, ADMIN, self.root, archive.Query(device_id=1))
        self.assertEqual([r["path"] for r in got["r"]], [r["path"] for r in web])
        self.assertEqual(len(web), 3)

    def test_recording_time_comes_from_recorder_file_name(self):
        # Скопировали 14 декабря, а записан ролик 3 ноября: так и сказано в имени файла.
        name = "A11_0000002_000001_20261103142507_0001.mp4"
        _touch(os.path.join(self.root, "Device2", "DCIM", name), datetime(2026, 12, 14, 9, 0))
        q = archive.Query(date_from="2026-11-03", date_to="2026-11-03")
        found = archive.search_files(self.conn, ADMIN, self.root, q)
        self.assertEqual([(r["filename"], r["mtime"]) for r in found], [(name, "2026-11-03T14:25:07")])
        self.assertEqual(archive.search_files(
            self.conn, ADMIN, self.root, archive.Query(date_from="2026-12-14", date_to="2026-12-14")), [])

    def test_search_matches_gui_rules(self):
        q = archive.Query(date_from="2026-12-10", date_to="2026-12-10")
        self.assertEqual(self.keys(archive.search_files(self.conn, ADMIN, self.root, q)),
                         ["Device1/a.mp4", "Device1/sub/b.jpg", "Device2/d.mp4"])
        q = archive.Query(kind="Фото")
        self.assertEqual(self.keys(archive.search_files(self.conn, ADMIN, self.root, q)), ["Device1/sub/b.jpg"])
        q = archive.Query(text="петров")
        self.assertEqual(len(archive.search_files(self.conn, ADMIN, self.root, q)), 3)
        newest = archive.search_files(self.conn, ADMIN, self.root, archive.Query(), limit=2)
        self.assertEqual([r["key"] for r in newest], ["Device1/c.avi", "Device2/d.mp4"])
        first = archive.search_files(self.conn, ADMIN, self.root, archive.Query(text="a.mp4"))[0]
        self.assertEqual((first["person"], first["playable"], first["keep"]), ("Петров А.С.", True, False))

    def test_search_by_department_and_only_kept(self):
        q = archive.Query(department="Охрана")
        self.assertEqual(len(archive.search_files(self.conn, ADMIN, self.root, q)), 3)
        file_notes.set_keep(self.conn, ["Device2/d.mp4"], True, "admin")
        file_notes.set_comment(self.conn, ["Device2/d.mp4"], "жалоба", "admin")
        found = archive.search_files(self.conn, ADMIN, self.root, archive.Query(only_kept=True))
        self.assertEqual([(r["key"], r["keep"], r["comment"]) for r in found], [("Device2/d.mp4", True, "жалоба")])

    def test_resolve_rejects_escape(self):
        try:
            os.symlink(self.outside, os.path.join(self.root, "Device1", "link.mp4"))
        except OSError:
            pass  # Windows без прав разработчика
        bad = ["../secret.txt", "Device1/../../secret.txt", self.outside, "Device0/a.mp4",
               "Devicex/a.mp4", "Device1", "Device1/nope.mp4", "Device1//a.mp4", ""]
        if os.path.islink(os.path.join(self.root, "Device1", "link.mp4")):
            bad.append("Device1/link.mp4")
        for key in bad:
            with self.subTest(key=key), self.assertRaises(FileNotFoundError):
                archive.resolve(self.root, key)
        self.assertEqual(archive.resolve(self.root, "Device1/sub/b.jpg"),
                         os.path.realpath(os.path.join(self.root, "Device1", "sub", "b.jpg")))

    def test_delete_skips_kept_and_active_session(self):
        file_notes.set_keep(self.conn, ["Device1/a.mp4"], True, "admin")
        session = set()
        um._protect(session, "Device1/c.avi")
        self.addCleanup(um.release_protected, session)
        result = archive.delete(self.conn, ADMIN, "ip", self.root,
                                ["Device1/a.mp4", "Device1/c.avi", "Device2/d.mp4", "Device2/zzz.mp4"])
        self.assertEqual(result, {"deleted": 1, "kept": 2, "missing": 1, "failed": 0})
        self.assertTrue(os.path.exists(os.path.join(self.root, "Device1", "a.mp4")))
        self.assertFalse(os.path.exists(os.path.join(self.root, "Device2", "d.mp4")))

    def test_day_counts_follow_filters(self):
        q = archive.Query(date_from="2026-12-01", date_to="2026-12-31")
        self.assertEqual(archive.day_counts(self.conn, ADMIN, self.root, q), {"2026-12-10": 3, "2026-12-12": 1})
        q = archive.Query(date_from="2026-12-01", date_to="2026-12-31", device_id=2)
        self.assertEqual(archive.day_counts(self.conn, ADMIN, self.root, q), {"2026-12-10": 1})

    def test_delete_failure_keeps_audit(self):
        real_remove = os.remove

        def remove(path):
            if path.endswith("a.mp4"):
                raise PermissionError("read-only")
            real_remove(path)

        with mock.patch.object(archive.os, "remove", remove):
            result = archive.delete(self.conn, ADMIN, "ip", self.root, ["Device1/a.mp4", "Device2/d.mp4"])
        self.assertEqual((result["deleted"], result["failed"]), (1, 1))
        row = self.conn.execute("SELECT target, details FROM audit WHERE action = 'delete'").fetchone()
        self.assertIn("Device2/d.mp4", row[0])
        self.assertIn("ошибка 1", row[1])

    def test_resolve_requires_exact_case(self):
        # На FAT/exFAT «A.MP4» открыл бы a.mp4 в обход ключа отметки «не стирать».
        with self.assertRaises(FileNotFoundError):
            archive.resolve(self.root, "Device1/A.MP4")
        with self.assertRaises(FileNotFoundError):
            archive.resolve(self.root, "device1/a.mp4")

    def test_viewer_cannot_delete_or_mark(self):
        for call in (lambda: archive.delete(self.conn, VIEWER, "ip", self.root, ["Device2/d.mp4"]),
                     lambda: archive.set_keep(self.conn, VIEWER, "ip", self.root, ["Device2/d.mp4"], True),
                     lambda: archive.set_comment(self.conn, VIEWER, "ip", self.root, ["Device2/d.mp4"], "x")):
            with self.assertRaises(Denied):
                call()

    def test_zip_contains_selected_files(self):
        out = io.BytesIO()
        archive.zip_stream(self.root, ["Device1/a.mp4", "Device1/sub/b.jpg"], out)
        with zipfile.ZipFile(io.BytesIO(out.getvalue())) as z:
            self.assertEqual(sorted(z.namelist()), ["Device1/a.mp4", "Device1/sub/b.jpg"])


class BaysTest(unittest.TestCase):
    def test_snapshot_is_a_copy(self):
        states = [BayState(1, 7, "7", "Петров", "copying", 46, "", "sdb")]
        bays.publish(states)
        states.append(None)
        self.assertEqual(len(bays.snapshot()), 1)
        self.assertEqual(bays.snapshot()[0].percent, 46)


if __name__ == "__main__":
    unittest.main()
