"""Репозитории веб-панели на временной базе."""

import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import usb_monitor as um


class WebDb(unittest.TestCase):
    """Временная devices.db со схемой станции и таблицами панели."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for name, value in (("DB_PATH", os.path.join(tmp.name, "devices.db")),
                            ("_CONFIG_PATH", os.path.join(tmp.name, "config.json"))):
            patcher = mock.patch.object(um, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        um._init_db().close()
        from web.repositories import db
        self.conn = db.connect()
        self.addCleanup(self.conn.close)
        db.migrate(self.conn)

    def test_config_is_isolated(self):
        # Настройки из тестов не должны попадать в data/config.json разработчика или станции.
        self.assertNotEqual(os.path.dirname(um._CONFIG_PATH),
                            os.path.join(os.path.dirname(os.path.abspath(um.__file__)), "data"))

    def add_device(self, device_id, person=""):
        self.conn.execute(
            "INSERT INTO devices (id, serial, person, first_seen, last_seen) VALUES (?, ?, ?, 'x', 'x')",
            (device_id, f"S{device_id}", person))
        self.conn.commit()


class RepositoriesTest(WebDb):
    def test_migrate_is_idempotent(self):
        from web.repositories import db
        db.migrate(self.conn)
        columns = {row[1] for row in self.conn.execute("PRAGMA table_info(devices)")}
        self.assertIn("employee_id", columns)

    def test_user_roundtrip(self):
        from web.repositories import users
        users.create(self.conn, "ivan", "Иванов И.И.", "hash", {"view", "download"}, True)
        user = users.by_login(self.conn, "ivan")
        self.assertEqual(user.permissions, frozenset({"view", "download"}))
        self.assertTrue(user.must_change)
        self.assertTrue(user.active)
        self.assertEqual(users.count(self.conn), 1)

    def test_keep_and_comment_are_per_file(self):
        from web.repositories import file_notes
        file_notes.set_keep(self.conn, ["Device1/a.mp4"], True, "ivan")
        file_notes.set_comment(self.conn, ["Device1/a.mp4", "Device1/b.mp4"], "x", "ivan")
        self.assertEqual(file_notes.kept_paths(self.conn), {um._archive_key("Device1/a.mp4")})
        notes = file_notes.get_many(self.conn, ["Device1/a.mp4", "Device1/b.mp4"])
        b = notes[um._archive_key("Device1/b.mp4")]
        self.assertFalse(b.keep)
        self.assertEqual(b.comment, "x")
        file_notes.forget(self.conn, ["Device1/a.mp4"])
        self.assertEqual(file_notes.kept_paths(self.conn), set())

    def test_assign_employee_writes_person(self):
        from web.repositories import devices, staff
        self.add_device(7)
        emp = staff.create(self.conn, "Петров А.С.", "123", "Охрана")
        devices.assign(self.conn, 7, emp)
        device = devices.list_all(self.conn)[0]
        self.assertEqual((device.person, device.employee_id), ("Петров А.С.", emp))
        staff.delete(self.conn, emp)
        device = devices.list_all(self.conn)[0]
        self.assertEqual((device.person, device.employee_id), ("Петров А.С.", None))
        self.assertEqual(staff.departments(self.conn), [])

    def test_audit_newest_first_and_filters(self):
        from web.repositories import audit
        with mock.patch("web.repositories.audit._now", side_effect=["2026-12-01T10:00:00",
                                                                    "2026-12-02T10:00:00",
                                                                    "2026-12-03T10:00:00"]):
            audit.add(self.conn, "a", "1.1.1.1", "login")
            audit.add(self.conn, "b", "1.1.1.2", "login")
            audit.add(self.conn, "a", "1.1.1.1", "delete", "Device1/a.mp4")
        own = audit.find(self.conn, login="a")
        self.assertEqual([e.action for e in own], ["delete", "login"])
        self.assertEqual([e.login for e in audit.find(self.conn, since="2026-12-02T00:00:00")], ["a", "b"])


if __name__ == "__main__":
    unittest.main()
