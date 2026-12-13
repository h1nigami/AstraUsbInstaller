"""HTTPS-сервер панели на порту 0: вход, права, Range, zip, параллельные клиенты."""

import http.client
import io
import json
import os
import shutil
import socket
import ssl
import sys
import tempfile
import threading
import time
import unittest
import zipfile
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import usb_monitor as um
from tests.test_web_repositories import WebDb
from web.models.bay import BayState
from web.services import auth

_CTX = ssl._create_unverified_context()


class Client:
    def __init__(self, port):
        self.port = port
        self.cookie = ""

    def request(self, method, path, body=None, headers=None, raw=False):
        conn = http.client.HTTPSConnection("127.0.0.1", self.port, context=_CTX, timeout=10)
        hdrs = {"X-Requested-With": "fetch", "Content-Type": "application/json"}
        if self.cookie:
            hdrs["Cookie"] = self.cookie
        hdrs.update(headers or {})
        conn.request(method, path, json.dumps(body).encode() if body is not None else None, hdrs)
        resp = conn.getresponse()
        try:
            data = resp.read()
        finally:
            conn.close()
        cookie = resp.getheader("Set-Cookie")
        if cookie:
            self.cookie = cookie.split(";")[0]
        return resp, (data if raw else (json.loads(data) if data else None))

    def get(self, path, **kw):
        return self.request("GET", path, **kw)

    def post(self, path, body, **kw):
        return self.request("POST", path, body, **kw)


@unittest.skipUnless(shutil.which("openssl"), "нужен openssl")
class ServerTest(WebDb):
    @classmethod
    def setUpClass(cls):
        from web import tls
        cls.certdir = tempfile.TemporaryDirectory()
        cls.cert, cls.key = tls.ensure_self_signed(cls.certdir.name)

    @classmethod
    def tearDownClass(cls):
        cls.certdir.cleanup()

    def setUp(self):
        super().setUp()
        from web.server import WebPanel
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = tmp.name
        um.update_config({"backup_dest": self.root})
        allowed = mock.patch.object(um, "_require_archive_device")
        allowed.start()
        self.addCleanup(allowed.stop)
        self.assertTrue(um.ensure_dest_marker(self.root))
        os.makedirs(os.path.join(self.root, "Device1"))
        with open(os.path.join(self.root, "Device1", "a.mp4"), "wb") as f:
            f.write(b"0123456789")
        with open(os.path.join(self.root, "Device1", "big.mp4"), "wb") as f:
            f.write(os.urandom(4 * 1024 * 1024))
        self.add_device(1, "Петров")
        auth.ensure_admin(self.conn, "exitpass1")
        self.panel = WebPanel(get_root=lambda: self.root,
                              bays_source=lambda: [BayState(1, 1, "1", "", "copying", 46, "", "sdb")])
        self.panel.start(0, self.cert, self.key, host="127.0.0.1")
        self.addCleanup(self.panel.stop)
        self.admin = self.logged_admin()

    def logged_admin(self):
        c = Client(self.panel.port)
        resp, body = c.post("/api/login", {"login": "admin", "password": "exitpass1"})
        self.assertEqual(resp.status, 200, body)
        resp, _ = c.post("/api/password", {"old": "exitpass1", "new": "adminpass1"})
        self.assertEqual(resp.status, 200)
        return c

    def user(self, perms):
        self.admin.post("/api/users", {"login": "ivan", "full_name": "", "password": "startpass",
                                       "permissions": perms})
        c = Client(self.panel.port)
        c.post("/api/login", {"login": "ivan", "password": "startpass"})
        c.post("/api/password", {"old": "startpass", "new": "newpass12"})
        return c

    def test_login_sets_secure_cookie(self):
        conn = http.client.HTTPSConnection("127.0.0.1", self.panel.port, context=_CTX)
        conn.request("POST", "/api/login", json.dumps({"login": "admin", "password": "adminpass1"}),
                     {"X-Requested-With": "fetch", "Content-Type": "application/json"})
        cookie = conn.getresponse().getheader("Set-Cookie")
        conn.close()
        for part in ("Secure", "HttpOnly", "SameSite=Strict"):
            self.assertIn(part, cookie)

    def test_old_browser_form_cannot_restore_user_access(self):
        self.user(["view", "delete"])
        second = Client(self.panel.port)
        self.assertEqual(second.post("/api/login", {"login": "admin", "password": "adminpass1"})[0].status, 200)

        def card(client):
            return next(u for u in client.get("/api/users")[1]["users"] if u["login"] == "ivan")

        original = card(self.admin)
        self.assertNotIn("password_hash", original)
        current = card(second)
        reduced = dict(current, active=False, permissions=["view"])
        self.assertEqual(second.post("/api/users", dict(reduced, expected=current))[0].status, 200)
        for changes in ({"expected": original}, {}):
            with self.subTest(changes=changes):
                stale = dict(original, full_name="Новое имя", **changes)
                self.assertEqual(self.admin.post("/api/users", stale)[0].status, 400)
                self.assertEqual(card(self.admin), reduced)
        updated = dict(reduced, full_name="Новое имя")
        self.assertEqual(self.admin.post("/api/users", dict(updated, expected=reduced))[0].status, 200)
        self.assertEqual(card(self.admin), updated)

    def test_api_without_session_is_401(self):
        resp, _ = Client(self.panel.port).get("/api/bays")
        self.assertEqual(resp.status, 401)

    def test_idle_session_cannot_survive_reset_and_password_change(self):
        previous = self.user(["view"])
        uid = previous.get("/api/me")[1]["user"]["id"]
        resp, _ = self.admin.post("/api/users/reset", {"id": uid, "password": "temp-pass"})
        self.assertEqual(resp.status, 200)
        current = Client(self.panel.port)
        self.assertEqual(current.post("/api/login", {"login": "ivan", "password": "temp-pass"})[0].status, 200)
        self.assertEqual(current.post("/api/password", {"old": "temp-pass", "new": "updated1"})[0].status, 200)
        self.assertEqual(current.get("/api/bays")[0].status, 200)
        self.assertEqual(previous.get("/api/bays")[0].status, 401)

    def test_password_change_only_continues_requesting_session(self):
        second = Client(self.panel.port)
        second.post("/api/login", {"login": "admin", "password": "adminpass1"})
        self.assertEqual(second.get("/api/bays")[0].status, 200)
        self.assertEqual(self.admin.post("/api/password", {"old": "adminpass1", "new": "changed1"})[0].status, 200)
        self.assertEqual(self.admin.get("/api/bays")[0].status, 200)
        self.assertEqual(second.get("/api/bays")[0].status, 401)

    def _persistent(self):
        conn = http.client.HTTPSConnection("127.0.0.1", self.panel.port, context=_CTX, timeout=3)
        self.addCleanup(conn.close)
        conn.request("GET", "/api/bays", headers={"Cookie": self.admin.cookie})
        resp = conn.getresponse()
        resp.read()
        self.assertEqual(resp.status, 200)
        self.assertIsNotNone(conn.sock)
        return conn

    def test_logout_cookie_applies_to_one_response(self):
        conn = self._persistent()
        conn.request("POST", "/api/logout", "{}", {"Cookie": self.admin.cookie,
                     "X-Requested-With": "fetch", "Content-Type": "application/json"})
        resp = conn.getresponse()
        resp.read()
        self.assertIn("Max-Age=0", resp.getheader("Set-Cookie"))
        conn.request("GET", "/app.css")
        resp = conn.getresponse()
        resp.read()
        self.assertIsNone(resp.getheader("Set-Cookie"))

    def _assert_closed(self, conn):
        try:
            conn.request("GET", "/api/bays", headers={"Cookie": self.admin.cookie})
            resp = conn.getresponse()
            resp.read()
        except TimeoutError:
            self.fail("Сервер оставил соединение открытым")
        except (ConnectionError, ssl.SSLError, http.client.RemoteDisconnected):
            return
        self.fail(f"Старое соединение приняло запрос, статус {resp.status}")

    def test_stop_closes_keepalive_and_clears_session(self):
        conn = self._persistent()
        self.panel.stop()
        self._assert_closed(conn)
        self.panel.start(0, self.cert, self.key, host="127.0.0.1")
        self.admin.port = self.panel.port
        self.assertEqual(self.admin.get("/api/bays")[0].status, 401)

    def test_port_change_closes_keepalive_but_preserves_login(self):
        self.panel._https.request_timeout = 5
        conn = self._persistent()
        started = time.monotonic()
        self.panel.restart(0, self.cert, self.key)
        self.assertLess(time.monotonic() - started, 3, "Смена порта ждала таймаут чтения")
        self._assert_closed(conn)
        self.admin.port = self.panel.port
        self.assertEqual(self.admin.get("/api/bays")[0].status, 200)

    def test_stop_waits_for_running_api_before_reset(self):
        from web import server
        entered, resume, stopped = threading.Event(), threading.Event(), threading.Event()

        def pending(panel, handler, conn, user, data):
            entered.set()
            resume.wait(5)
            conn.execute("UPDATE devices SET name = 'finished' WHERE id = 1")
            conn.commit()
            return {}

        def request():
            try:
                self.admin.post("/api/devices/rename", {})
            except (ConnectionError, ssl.SSLError, http.client.RemoteDisconnected):
                pass

        def stop():
            self.panel.stop()
            stopped.set()

        with mock.patch.dict(server.POST, {"/api/devices/rename": pending}):
            caller = threading.Thread(target=request)
            caller.start()
            self.assertTrue(entered.wait(3))
            closer = threading.Thread(target=stop)
            closer.start()
            try:
                self.assertFalse(stopped.wait(0.4))
            finally:
                resume.set()
                caller.join(5)
                closer.join(5)
            self.assertTrue(stopped.is_set())
            self.assertEqual(self.conn.execute("SELECT name FROM devices WHERE id = 1").fetchone()[0], "finished")

    def test_unfinished_handshake_cannot_hold_panel_open(self):
        raw = socket.create_connection(("127.0.0.1", self.panel.port), timeout=2)
        self.addCleanup(raw.close)
        # Второй запрос удостоверяет, что сервер уже принял первое соединение.
        self.assertEqual(self.admin.get("/api/bays")[0].status, 200)
        self.panel.stop()
        try:
            self.assertEqual(raw.recv(1), b"")
        except ConnectionResetError:
            pass

    def test_post_without_header_is_rejected(self):
        resp, _ = self.admin.post("/api/notes/keep", {"keys": ["Device1/a.mp4"], "keep": True},
                                  headers={"X-Requested-With": ""})
        self.assertEqual(resp.status, 403)

    def test_negative_content_length_is_rejected(self):
        # Иначе rfile.read(-1) читает до конца соединения и раздувает память станции.
        raw = _CTX.wrap_socket(socket.create_connection(("127.0.0.1", self.panel.port), timeout=5))
        raw.sendall(b"POST /api/logout HTTP/1.1\r\nHost: x\r\nX-Requested-With: fetch\r\n"
                    b"Content-Type: application/json\r\nContent-Length: -1\r\n\r\n{}")
        self.assertIn(b" 400 ", raw.recv(100))
        raw.close()

    def test_connections_are_capped(self):
        from web import server as server_mod
        self.assertEqual(server_mod._Redirect.timeout, 10)
        self.panel.stop()
        with mock.patch.object(server_mod._TLSServer, "MAX_CONNECTIONS", 1):
            self.panel.start(0, self.cert, self.key, host="127.0.0.1")
        held = socket.create_connection(("127.0.0.1", self.panel.port), timeout=5)
        self.addCleanup(held.close)
        extra = socket.create_connection(("127.0.0.1", self.panel.port), timeout=5)
        self.addCleanup(extra.close)
        self.assertEqual(extra.recv(10), b"")  # лишнее соединение сразу закрыто

    def test_disk_usage_requires_confirmed_destination(self):
        self.assertIsNotNone(self.admin.get("/api/bays")[1]["disk"])
        os.unlink(os.path.join(self.root, um.DEST_MARKER_FILE))
        self.assertIsNone(self.admin.get("/api/bays")[1]["disk"])
        self.assertIsNone(self.admin.get("/api/devices")[1]["archive_id"])
        self.assertEqual(self.admin.get("/api/search")[0].status, 400)

    def test_old_browser_selection_cannot_touch_new_archive(self):
        first = self.root
        old = self.admin.get("/api/search")[1].get("archive_id")
        devices = self.admin.get("/api/devices")[1]
        key = "Device1/a.mp4"
        second = tempfile.TemporaryDirectory()
        self.addCleanup(second.cleanup)
        self.root = second.name
        um.update_config({"backup_dest": self.root})
        self.assertTrue(um.ensure_dest_marker(self.root))
        os.mkdir(os.path.join(self.root, "Device1"))
        with open(os.path.join(self.root, key), "wb") as target:
            target.write(b"second")
        for path, body in (("/api/notes/comment", {"text": "Запись из первого архива"}),
                           ("/api/notes/keep", {"keep": True}),
                           ("/api/notes/keep", {"keep": False}),
                           ("/api/delete", {}), ("/api/devices/clean", {"id": "1"})):
            with self.subTest(path=path, body=body):
                token = devices.get("archive_id") if "id" in body else old
                resp, _ = self.admin.post(path, dict(body, keys=[key], archive_id=token))
                self.assertEqual(resp.status, 400)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM file_notes").fetchone()[0], 0)
        for folder in (first, self.root):
            self.assertTrue(os.path.isfile(os.path.join(folder, key)))
        self.assertEqual(self.admin.get(f"/api/file?key={key}&archive_id={old}", raw=True)[0].status, 400)
        self.assertEqual(self.admin.post("/api/zip", {"keys": [key], "archive_id": old}, raw=True)[0].status, 400)
        new = self.admin.get("/api/search")[1]["archive_id"]
        self.assertNotEqual(new, old)
        self.assertEqual(self.admin.get(f"/api/file?key={key}&archive_id={new}", raw=True)[1], b"second")
        self.assertEqual(self.admin.post("/api/delete", {"keys": [key], "archive_id": new})[1]["deleted"], 1)

    def test_missing_archive_id_never_authorizes_changes(self):
        key = "Device1/a.mp4"
        for params in ({}, {"archive_id": None}, {"archive_id": ""}):
            for path in ("/api/notes/keep", "/api/notes/comment", "/api/devices/clean", "/api/delete"):
                with self.subTest(params=params, path=path):
                    resp, _ = self.admin.post(path, dict(params, keys=[key], id="1"))
                    self.assertEqual(resp.status, 400)
        self.assertTrue(os.path.isfile(os.path.join(self.root, key)))
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM file_notes").fetchone()[0], 0)

    def test_switch_during_search_discards_result_from_previous_archive(self):
        from web.services import archive
        key = "Device1/a.mp4"
        before = self.admin.get("/api/search")[1]["archive_id"]
        resp, _ = self.admin.post("/api/notes/keep", {"keys": [key], "archive_id": before, "keep": True})
        self.assertEqual(resp.status, 200)
        original = archive._matches

        def switch_after_scan(*args):
            yield from original(*args)
            with um.operation_guard(exclusive=True):
                self.root = os.path.join(self.root, "second")
                os.makedirs(os.path.join(self.root, "Device1"))
                with open(os.path.join(self.root, key), "wb") as target:
                    target.write(b"other")
                um.update_config({"backup_dest": self.root})
                self.assertTrue(um.ensure_dest_marker(self.root))

        with mock.patch.object(archive, "_matches", switch_after_scan):
            resp, result = self.admin.get("/api/search?only_kept=1")
        self.assertEqual(resp.status, 400, result)
        self.assertEqual(self.admin.get("/api/search?only_kept=1")[1]["files"], [])
        current = self.admin.get("/api/search")[1]
        self.assertEqual([(r["key"], r["keep"]) for r in current["files"]], [(key, False)])
        resp, _ = self.admin.post("/api/notes/keep", {"keys": [key], "archive_id": current["archive_id"], "keep": True})
        self.assertEqual(resp.status, 200)
        archives = self.conn.execute("SELECT COUNT(DISTINCT archive_id) FROM file_notes WHERE keep=1")
        self.assertEqual(archives.fetchone()[0], 2)

    def test_bays_and_page(self):
        resp, body = self.admin.get("/api/bays")
        self.assertEqual((body["bays"][0]["percent"], body["bays"][0]["person"]), (46, "Петров"))
        resp, html = self.admin.get("/", raw=True)
        self.assertEqual(resp.status, 200)
        self.assertIn(b"<!doctype html>", html.lower())

    def test_view_only_user_cannot_download_or_delete(self):
        ivan = self.user(["view"])
        self.assertEqual(ivan.get("/api/file?key=Device1/a.mp4&download=1", raw=True)[0].status, 403)
        self.assertEqual(ivan.post("/api/delete", {"keys": ["Device1/a.mp4"]})[0].status, 403)
        self.assertEqual(ivan.get("/api/file?key=Device1/a.mp4", raw=True)[0].status, 200)
        self.assertEqual(ivan.get("/api/users")[0].status, 403)

    def test_staff_only_can_read_directory_without_archive_or_devices(self):
        user = self.user(["staff"])
        resp, _ = user.post("/api/staff", {"full_name": "Иван", "tab_no": "123", "department": "Тест"})
        self.assertEqual(resp.status, 200)
        resp, directory = user.get("/api/staff")
        self.assertEqual(resp.status, 200)
        self.assertEqual(directory["staff"][0]["tab_no"], "123")
        self.assertEqual(directory["departments"], ["Тест"])
        for path in ("/api/devices", "/api/search", "/api/archive/filters"):
            self.assertEqual(user.get(path)[0].status, 403)

    def test_device_manager_sees_assignment_options_without_staff_numbers(self):
        _, employee = self.admin.post("/api/staff", {"full_name": "Иван", "tab_no": "123", "department": "Тест"})
        manager = self.user(["devices"])
        resp, data = manager.get("/api/devices")
        self.assertEqual(resp.status, 200)
        self.assertEqual(data["staff"], [{"id": employee["id"], "full_name": "Иван", "department": "Тест"}])
        self.assertEqual(manager.get("/api/staff")[0].status, 403)
        self.assertEqual(manager.get("/api/search")[0].status, 403)
        self.assertEqual(manager.post("/api/devices/assign", {"id": "1", "employee_id": employee["id"]})[0].status, 200)
        self.assertEqual(manager.post("/api/devices/rename", {"id": 1, "name": "Первый"})[0].status, 200)
        self.assertEqual(manager.post("/api/devices/clean", {"id": "1"})[0].status, 403)

    def test_view_only_has_archive_filters_without_directory(self):
        self.admin.post("/api/staff", {"full_name": "Иван", "tab_no": "123", "department": "Чужое"})
        user = self.user(["view"])
        self.assertEqual(user.get("/api/devices")[0].status, 403)
        self.assertEqual(user.get("/api/staff")[0].status, 403)
        resp, data = user.get("/api/archive/filters")
        self.assertEqual(resp.status, 200)
        self.assertEqual(data, {"devices": [{"id": "1", "name": "", "person": "Петров"}], "departments": []})

    def test_adjacent_64bit_devices_keep_distinct_ids_through_cleanup(self):
        first, second = 9007199254740992, 9007199254740993
        for uid in (first, second):
            self.add_device(uid)
            folder = os.path.join(self.root, f"Device{uid}")
            os.mkdir(folder)
            with open(os.path.join(folder, "clip.mp4"), "wb") as out:
                out.write(b"clip")
        self.panel.bays_source = lambda: [BayState(1, second, str(second), "", "done", 100, "", "sdb")]
        self.assertEqual(self.admin.get("/api/bays")[1]["bays"][0]["device_id"], str(second))
        for path in ("/api/devices", "/api/archive/filters"):
            self.assertEqual([row["id"] for row in self.admin.get(path)[1]["devices"]],
                             ["1", "9007199254740992", "9007199254740993"])
        rows = self.admin.get("/api/search?device_id=9007199254740993")[1]["files"]
        self.assertEqual([r["device_id"] for r in rows], ["9007199254740993"])
        uid = rows[0]["device_id"]
        self.assertEqual(self.admin.post("/api/devices/rename", {"id": uid, "name": "Второй"})[0].status, 200)
        archive_id = self.admin.get("/api/devices")[1]["archive_id"]
        self.assertEqual(self.admin.post("/api/devices/clean", {"id": uid, "archive_id": archive_id})[1]["deleted"], 1)
        self.assertTrue(os.path.isfile(os.path.join(self.root, f"Device{first}", "clip.mp4")))
        self.assertFalse(os.path.exists(os.path.join(self.root, f"Device{second}", "clip.mp4")))

    def test_rejects_lossy_device_numbers_and_invalid_filters(self):
        self.add_device(9007199254740992)
        for value in (9007199254740992, True, 1.0, "0", "-1", "9223372036854775808", "1.5", "x"):
            self.assertEqual(self.admin.post("/api/devices/rename", {"id": value, "name": "X"})[0].status, 400)
        for query in ("abc", "-2", "0", "9223372036854775808"):
            for path in ("/api/search", "/api/days"):
                self.assertEqual(self.admin.get(f"{path}?device_id={query}")[0].status, 400)

    def test_range_requests(self):
        resp, data = self.admin.get("/api/file?key=Device1/a.mp4", headers={"Range": "bytes=2-"}, raw=True)
        self.assertEqual((resp.status, resp.getheader("Content-Range"), data), (206, "bytes 2-9/10", b"23456789"))
        resp, data = self.admin.get("/api/file?key=Device1/a.mp4", headers={"Range": "bytes=1-3"}, raw=True)
        self.assertEqual((resp.status, data), (206, b"123"))
        resp, _ = self.admin.get("/api/file?key=Device1/a.mp4", headers={"Range": "bytes=20-"}, raw=True)
        self.assertEqual(resp.status, 416)
        resp, _ = self.admin.get("/api/file?key=../x", raw=True)
        self.assertEqual(resp.status, 404)

    def test_download_uses_file_opened_before_response(self):
        from web.services import audit
        original = audit.record

        def cleanup(*args):
            try:
                os.remove(os.path.join(self.root, "Device1", "a.mp4"))
            except PermissionError:
                if os.name != "nt":
                    raise
            original(*args)

        with mock.patch.object(audit, "record", side_effect=cleanup) as recorded:
            resp, data = self.admin.get("/api/file?key=Device1/a.mp4&download=1", raw=True)
        recorded.assert_called_once()
        self.assertEqual((resp.status, data), (200, b"0123456789"))

    def test_zip_streams(self):
        keys = ["Device1/a.mp4", "Device1/big.mp4", "Device1/Пустой.txt"]
        with open(os.path.join(self.root, keys[-1]), "wb"):
            pass
        archive_id = self.admin.get("/api/search")[1]["archive_id"]
        resp, data = self.admin.post("/api/zip", {"keys": keys, "archive_id": archive_id}, raw=True)
        self.assertEqual(resp.status, 200)
        self.assertEqual(resp.getheader("Transfer-Encoding"), "chunked")
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            self.assertEqual(z.namelist(), keys)
            for key in keys:
                with open(os.path.join(self.root, key), "rb") as source:
                    self.assertEqual(z.read(key), source.read())

    def test_missing_second_file_breaks_transfer_instead_of_returning_partial_zip(self):
        from web.services import archive
        original = archive.zip_stream

        def remove_after_validation(root, keys, out):
            os.remove(os.path.join(self.root, "Device1", "big.mp4"))
            return original(root, keys, out)

        body = {"keys": ["Device1/a.mp4", "Device1/big.mp4"]}
        with mock.patch.object(archive, "zip_stream", side_effect=remove_after_validation):
            with self.assertRaises(http.client.IncompleteRead):
                self.admin.post("/api/zip", body, raw=True)

    def test_two_clients_in_parallel(self):
        errors = []

        def download():
            try:
                resp, data = self.admin.get("/api/file?key=Device1/big.mp4&download=1", raw=True)
                assert resp.status == 200 and len(data) == 4 * 1024 * 1024
            except Exception as e:  # noqa: BLE001 — собираем для проверки в основном потоке
                errors.append(e)

        def poll():
            try:
                for _ in range(20):
                    assert self.admin.get("/api/bays")[0].status == 200
            except Exception as e:  # noqa: BLE001
                errors.append(e)

        threads = [threading.Thread(target=f) for f in (download, download, poll)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(30)
        self.assertEqual(errors, [])

    def test_restart_on_busy_port_keeps_old(self):
        busy = socket.socket()
        busy.bind(("127.0.0.1", 0))
        busy.listen()
        self.addCleanup(busy.close)
        old = self.panel.port
        with self.assertRaises(OSError):
            self.panel.restart(busy.getsockname()[1], self.cert, self.key)
        self.assertEqual(self.panel.port, old)
        self.assertEqual(self.admin.get("/api/me")[0].status, 200)

    def test_bad_certificate_keeps_old(self):
        bad = os.path.join(self.root, "bad.pem")
        with open(bad, "w") as f:
            f.write("not a cert")
        with self.assertRaises((ssl.SSLError, OSError)):
            self.panel.restart(0, bad, bad)
        self.assertEqual(self.admin.get("/api/me")[0].status, 200)

    def test_security_headers_present(self):
        resp, _ = self.admin.get("/api/me")
        self.assertEqual(resp.getheader("X-Frame-Options"), "DENY")
        self.assertEqual(resp.getheader("X-Content-Type-Options"), "nosniff")
        self.assertIn("default-src 'self'", resp.getheader("Content-Security-Policy"))
        self.assertEqual(resp.getheader("Cache-Control"), "no-store")

    def test_keep_comment_and_delete_flow(self):
        selection = {"archive_id": self.admin.get("/api/search")[1]["archive_id"], "keys": ["Device1/a.mp4"]}
        self.admin.post("/api/notes/keep", dict(selection, keep=True))
        self.admin.post("/api/notes/comment", dict(selection, text="жалоба"))
        resp, body = self.admin.post("/api/delete", dict(selection, keys=["Device1/a.mp4", "Device1/big.mp4"]))
        self.assertEqual(body, {"deleted": 1, "kept": 1, "missing": 0, "failed": 0})
        _resp, found = self.admin.get("/api/search?text=a.mp4")
        self.assertEqual([(f["key"], f["keep"], f["comment"]) for f in found["files"]],
                         [("Device1/a.mp4", True, "жалоба")])
        _resp, log = self.admin.get("/api/audit")
        self.assertIn("delete", [e["action"] for e in log["entries"]])


if __name__ == "__main__":
    unittest.main()
