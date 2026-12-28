"""Сервисы веб-панели: вход, права, пользователи, настройки, журнал."""

import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import usb_monitor as um
from tests.test_web_repositories import WebDb
from web.models.user import PERMISSIONS
from web.services import Denied, Invalid, auth, users, settings, staff, devices
from web.repositories import audit as audit_repo


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


class ServicesTest(WebDb):
    def setUp(self):
        super().setUp()
        self.clock = Clock()
        self.sessions = auth.Sessions(clock=self.clock)
        auth.ensure_admin(self.conn, "exitpass1")
        self.admin = self.login("admin", "exitpass1")
        self.change_password(self.admin, "exitpass1", "adminpass1")
        self.admin = self.sessions.user(self.token)

    def change_password(self, user, old, new):
        changed = users.change_own_password(self.conn, user, "ip", old, new)
        self.token = self.sessions.renew(self.token, changed)

    def login(self, name, password, ip="1.1.1.1"):
        self.token, user = self.sessions.login(self.conn, name, password, ip)
        return user

    def test_password_hash_roundtrip_and_salt(self):
        a, b = auth.hash_password("secret123"), auth.hash_password("secret123")
        self.assertNotEqual(a, b)
        self.assertTrue(auth.check_password("secret123", a))
        self.assertTrue(auth.check_password("secret123", b))
        self.assertFalse(auth.check_password("secret124", a))

    def test_ensure_admin_once(self):
        auth.ensure_admin(self.conn, "other")
        self.assertEqual([u.login for u in users.list_users(self.conn, self.admin)], ["admin"])

    def test_no_admin_from_weak_or_default_exit_password(self):
        # Панель смотрит в интернет: admin с паролем «exit» получил бы первый встречный.
        self.conn.execute("DELETE FROM web_users")
        self.conn.commit()
        for weak in ("exit", "short"):
            self.assertFalse(auth.ensure_admin(self.conn, weak))
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM web_users").fetchone()[0], 0)
        self.assertTrue(auth.ensure_admin(self.conn, "exitpass1"))

    def test_busy_port_is_not_saved(self):
        import socket
        busy = socket.socket()
        busy.bind(("", 0))
        busy.listen()
        self.addCleanup(busy.close)
        port = busy.getsockname()[1]
        with self.assertRaisesRegex(Invalid, "занят"):
            settings.write(self.conn, self.admin, "ip", {"web_port": port})
        self.assertNotEqual(settings.current()["web_port"], port)

    def test_lockout_escalates(self):
        for _ in range(5):
            with self.assertRaises(Invalid):
                self.sessions.login(self.conn, "admin", "wrong", "2.2.2.2")
        with self.assertRaisesRegex(Invalid, "60"):
            self.sessions.login(self.conn, "admin", "adminpass1", "2.2.2.2")
        self.clock.t += 61
        for _ in range(5):
            with self.assertRaises(Invalid):
                self.sessions.login(self.conn, "admin", "wrong", "2.2.2.2")
        with self.assertRaisesRegex(Invalid, "300"):
            self.sessions.login(self.conn, "admin", "adminpass1", "2.2.2.2")
        actions = [e.action for e in audit_repo.find(self.conn, login="admin")]
        self.assertIn("login_failed", actions)

    def test_must_change_blocks_everything_else(self):
        users.create_user(self.conn, self.admin, "ip", "ivan", "Иван", "startpass", {"view"})
        ivan = self.login("ivan", "startpass")
        with self.assertRaises(Denied):
            auth.require(ivan, "view")
        self.change_password(ivan, "startpass", "newpass12")
        auth.require(self.sessions.user(self.token), "view")

    def test_session_expires_after_12h_idle(self):
        self.clock.t += 12 * 3600 + 1
        self.assertIsNone(self.sessions.user(self.token))

    def test_password_from_stale_request_cannot_overwrite_admin_reset(self):
        users.reset_password(self.conn, self.admin, "local", self.admin.id, "temp-pass1")
        with self.assertRaises(Invalid):
            users.change_own_password(self.conn, self.admin, "ip", "adminpass1", "changed1")
        self.assertTrue(self.login("admin", "temp-pass1").must_change)

    def test_corrupt_config_disables_web_without_changing_first_start(self):
        self.assertTrue(settings.current()["web_enabled"])
        with open(um._CONFIG_PATH, "w") as config:
            config.write("{broken")
        self.assertFalse(settings.current()["web_enabled"])
        with open(um._CONFIG_PATH) as config:
            self.assertEqual(config.read(), "{broken")

    def test_malformed_web_flag_does_not_enable_panel(self):
        um.update_config({"web_enabled": "false"})
        self.assertIs(settings.current()["web_enabled"], False)

    def test_stale_station_form_cannot_restore_revoked_permissions(self):
        uid = users.create_user(self.conn, self.admin, "ip", "ivan", "Иван", "startpass", {"view", "delete"})
        user = next(u for u in users.list_users(self.conn, self.admin) if u.id == uid)
        users.update_user(self.conn, self.admin, "ip", uid, "Иван", {"view"}, True)
        with self.assertRaises(Invalid):
            users.update_user(self.conn, self.admin, "local", uid, "Иванов", user.permissions, True, user.public())
        refreshed = next(u for u in users.list_users(self.conn, self.admin) if u.id == uid)
        self.assertEqual(refreshed.permissions, {"view"})

    def test_disabled_user_session_dies(self):
        uid = users.create_user(self.conn, self.admin, "ip", "ivan", "Иван", "startpass", {"view"})
        self.login("ivan", "startpass")
        users.update_user(self.conn, self.admin, "ip", uid, "Иван", {"view"}, False)
        self.assertIsNone(self.sessions.user(self.token))

    def test_cannot_remove_own_users_right(self):
        with self.assertRaises(Invalid):
            users.update_user(self.conn, self.admin, "ip", self.admin.id, "", {"view"}, True)
        with self.assertRaises(Invalid):
            users.update_user(self.conn, self.admin, "ip", self.admin.id, "", set(PERMISSIONS), False)

    def test_unknown_permission_rejected(self):
        with self.assertRaises(Invalid):
            users.create_user(self.conn, self.admin, "ip", "ivan", "", "startpass", {"view", "root"})

    def test_short_password_rejected(self):
        with self.assertRaises(Invalid):
            users.create_user(self.conn, self.admin, "ip", "ivan", "", "1234567", {"view"})

    def test_external_address(self):
        for good in ("203.0.113.5", "cam.example.ru:8443", ""):
            settings.write(self.conn, self.admin, "ip", {"web_external": good})
        for bad in ("http://203.0.113.5", "a b", "cam.ru:99999", "cam.ru/panel"):
            with self.assertRaises(Invalid):
                settings.write(self.conn, self.admin, "ip", {"web_external": bad})

    def test_panel_urls(self):
        self.assertEqual(settings.panel_urls(["192.168.1.5"], 443, "203.0.113.5"),
                         ["https://203.0.113.5", "https://192.168.1.5"])
        self.assertEqual(settings.panel_urls(["192.168.1.5"], 8443, "cam.ru"),
                         ["https://cam.ru:8443", "https://192.168.1.5:8443"])
        self.assertEqual(settings.panel_urls([], 443, "cam.ru:9000"), ["https://cam.ru:9000"])
        self.assertEqual(settings.panel_urls(["192.168.1.5"], None, "cam.ru"), [])

    def test_user_without_right_is_denied(self):
        users.create_user(self.conn, self.admin, "ip", "ivan", "", "startpass", {"view"})
        ivan = self.login("ivan", "startpass")
        self.change_password(ivan, "startpass", "newpass12")
        ivan = self.sessions.user(self.token)
        with self.assertRaises(Denied):
            users.list_users(self.conn, ivan)

    def test_settings_rejects_backup_dest_and_bad_port(self):
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(um, "_CONFIG_PATH", os.path.join(tmp, "config.json")):
            for bad in ({"backup_dest": "/x"}, {"web_port": 0}, {"web_port": 70000}, {"web_port": "443"},
                        {"bay_count": 25}):
                with self.assertRaises(Invalid):
                    settings.write(self.conn, self.admin, "ip", bad)
            self.assertEqual(settings.write(self.conn, self.admin, "ip", {"bay_count": 24}), {"bay_count"})
            import socket
            with socket.socket() as probe:  # свободный порт: 8443 может быть занят запущенной станцией
                probe.bind(("", 0))
                port = probe.getsockname()[1]
            self.assertEqual(settings.write(self.conn, self.admin, "ip", {"web_port": port}), {"web_port"})
            self.assertEqual(settings.read(self.admin)["web_port"], port)

    def test_every_change_is_audited(self):
        before = len(audit_repo.find(self.conn))
        self.add_device(5)
        users.create_user(self.conn, self.admin, "9.9.9.9", "ivan", "", "startpass", {"view"})
        staff.create(self.conn, self.admin, "9.9.9.9", "Петров", "1", "Охрана")
        devices.rename(self.conn, self.admin, "9.9.9.9", 5, "Пятый")
        entries = audit_repo.find(self.conn)[:len(audit_repo.find(self.conn)) - before]
        self.assertEqual(len(entries), 3)
        self.assertTrue(all(e.ip == "9.9.9.9" and e.login == "admin" for e in entries))


if __name__ == "__main__":
    unittest.main()
