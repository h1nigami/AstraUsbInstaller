"""HTTPS-сервер веб-панели: статика, JSON API, cookie-сессии.

Работает потоками внутри процесса станции. TLS-рукопожатие идёт в потоке
запроса, поэтому медленный клиент не задерживает приём остальных.
"""

import http.server
import json
import mimetypes
import os
import re
import shutil
import socket
import ssl
import threading
import traceback
import urllib.parse
from contextlib import ExitStack, contextmanager
from dataclasses import asdict

import usb_monitor
from web import tls
from web.models.user import PERMISSIONS
from web.repositories import db
from web.services import Denied, Invalid, archive, auth, audit, bays, devices, settings, staff, users

STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
LOGO = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "LOGO-1.png")
MAX_BODY = 1024 * 1024
CHUNK = 256 * 1024
SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Content-Security-Policy": ("default-src 'self'; img-src 'self' blob:; media-src 'self'; "
                                "style-src 'self'; script-src 'self'; frame-ancestors 'none'"),
}
RANGE_RE = re.compile(r"^bytes=(\d*)-(\d*)$")


class _Unauthorized(Exception):
    pass


@contextmanager
def _open_archive(panel, expected=None):
    # Удерживаем открытый каталог на время поиска или передачи файла.
    with ExitStack() as stack:
        try:
            directory = stack.enter_context(usb_monitor._maintenance_archive(panel.get_root(), expected))
        except OSError:
            raise Invalid("Архив недоступен или изменился. Обновите страницу и повторите выбор") from None
        yield directory


def _selected_archive(body):
    # None разрешает локальную операцию без выбора в браузере. Старый клиент
    # без идентификатора всегда получит отказ после проверки прав.
    return body.get("archive_id") or ""


@contextmanager
def _search_archive(panel, user):
    """Долгий поиск не блокирует смену диска. Устаревший результат отбрасываем."""
    auth.require(user, "view")
    with _open_archive(panel) as directory:
        token = usb_monitor.archive_token(directory)
        yield directory, token
        try:
            if token == usb_monitor.archive_token(panel.get_root()):
                return
        except OSError:
            pass
        raise Invalid("Архив изменился. Повторите поиск")


def _int(value, name):
    if type(value) is not int:
        raise Invalid(f"Неверное поле «{name}»")
    return value


def _device_id(value):
    # Старые клиенты отправляли числа. За пределами точности Number
    # принимаем только десятичные строки, как в ответах API.
    if type(value) is int and 0 < value < 2 ** 53:
        return value
    if isinstance(value, str):
        number = usb_monitor._positive_id(value)
        if number is not None:
            return number
    raise Invalid("Некорректный номер регистратора")


# --- обработчики API: (panel, handler, conn, user, данные) -> объект JSON ---------

def _me(p, h, conn, user, q):
    return {"user": user.public(), "permissions": PERMISSIONS}


def _bays(p, h, conn, user, q):
    auth.require(user, "view")
    try:
        with usb_monitor._maintenance_archive(p.get_root()) as directory:
            usage = shutil.disk_usage(directory)
            disk = {"free": usage.free, "total": usage.total}
    except (OSError, TypeError):
        disk = None
    count = settings.current()["bay_count"]
    states = p.bays_source() or []
    persons = dict(conn.execute("SELECT id, person FROM devices"))  # ФИО сотрудника, закреплённого за регистратором
    bays = [{**asdict(s), "device_id": str(s.device_id) if s.device_id is not None else None,
             "person": persons.get(s.device_id) or s.person} for s in states]
    return {"bays": bays, "count": max(count, len(states)), "disk": disk}


def _query(q):
    device = q.get("device_id", "")
    return archive.Query(text=q.get("text", ""), device_id=_device_id(device) if device else None,
                          person=q.get("person", ""), department=q.get("department", ""),
                          date_from=q.get("date_from", ""), date_to=q.get("date_to", ""),
                          kind=q.get("kind", ""), only_kept=q.get("only_kept") == "1")


def _search(p, h, conn, user, q):
    with _search_archive(p, user) as (directory, archive_id):
        files = archive.search_files(conn, user, directory, _query(q), cancelled=h.server.stopping.is_set)
    for f in files:
        del f["path"]
        f["device_id"] = str(f["device_id"])
    return {"files": files, "limit": 500, "archive_id": archive_id}


def _days(p, h, conn, user, q):
    with _search_archive(p, user) as (directory, _):
        return {"days": archive.day_counts(conn, user, directory, _query(q), cancelled=h.server.stopping.is_set)}


def _devices(p, h, conn, user, q):
    rows = devices.list_devices(conn, user)
    try:
        with _open_archive(p) as directory:
            archive_id = usb_monitor.archive_token(directory)
    except Invalid:
        archive_id = None
    return {"devices": [{**asdict(d), "id": str(d.id)} for d in rows],
            "staff": devices.assignment_options(conn, user), "archive_id": archive_id}


def _archive_filters(p, h, conn, user, q):
    rows = archive.filter_options(conn, user)
    return {"devices": [{"id": str(uid), "name": name, "person": person} for uid, name, person, _ in rows],
            "departments": sorted({department for _, _, _, department in rows if department})}


def _staff(p, h, conn, user, q):
    return {"staff": [asdict(e) for e in staff.list_staff(conn, user)],
            "departments": staff.departments(conn, user)}


def _audit(p, h, conn, user, q):
    entries = audit.find(conn, user, q.get("login"), q.get("since"), q.get("until"))
    return {"entries": [asdict(e) for e in entries]}


def _settings(p, h, conn, user, q):
    data = settings.read(user)
    data["addresses"] = p.addresses()
    data["running_port"] = p.port
    return data


def _users(p, h, conn, user, q):
    return {"users": [u.public() for u in users.list_users(conn, user)]}


def _login(p, h, conn, user, b):
    token, logged = p.sessions.login(conn, str(b.get("login", "")), str(b.get("password", "")), h.ip)
    h.new_cookie = token
    return {"user": logged.public()}


def _logout(p, h, conn, user, b):
    p.sessions.logout(h.token)
    h.new_cookie = ""
    return {}


def _password(p, h, conn, user, b):
    password_hash = users.change_own_password(conn, user, h.ip, b.get("old"), b.get("new"))
    h.new_cookie = p.sessions.renew(h.token, password_hash)
    return {}


def _comment(p, h, conn, user, b):
    archive.set_comment(conn, user, h.ip, p.get_root(), b.get("keys"), b.get("text"),
                        expected_archive=_selected_archive(b))
    return {}


def _keep(p, h, conn, user, b):
    archive.set_keep(conn, user, h.ip, p.get_root(), b.get("keys"), bool(b.get("keep")),
                     expected_archive=_selected_archive(b))
    return {}


def _delete(p, h, conn, user, b):
    return archive.delete(conn, user, h.ip, p.get_root(), b.get("keys"), expected_archive=_selected_archive(b))


def _rename(p, h, conn, user, b):
    devices.rename(conn, user, h.ip, _device_id(b.get("id")), b.get("name"))
    return {}


def _assign(p, h, conn, user, b):
    employee = b.get("employee_id")
    devices.assign(conn, user, h.ip, _device_id(b.get("id")),
                   None if employee is None else _int(employee, "employee_id"))
    return {}


def _clean(p, h, conn, user, b):
    deleted, freed = devices.clean_videos(conn, user, h.ip, _device_id(b.get("id")),
                                         expected_archive=_selected_archive(b))
    return {"deleted": deleted, "freed": freed}


def _staff_save(p, h, conn, user, b):
    fields = (b.get("full_name"), b.get("tab_no"), b.get("department"))
    if b.get("id") is None:
        return {"id": staff.create(conn, user, h.ip, *fields)}
    staff.update(conn, user, h.ip, _int(b.get("id"), "id"), *fields)
    return {}


def _staff_delete(p, h, conn, user, b):
    staff.delete(conn, user, h.ip, _int(b.get("id"), "id"))
    return {}


def _settings_save(p, h, conn, user, b):
    changes = b.get("changes")
    if isinstance(changes, dict) and ("web_cert" in changes or "web_key" in changes):
        cfg = settings.current()
        cert, key = changes.get("web_cert", cfg["web_cert"]), changes.get("web_key", cfg["web_key"])
        if cert or key:
            try:
                tls.make_context(cert, key)
            except (OSError, ssl.SSLError) as error:
                raise Invalid(f"Сертификат не подходит: {error}") from None
    changed = settings.write(conn, user, h.ip, changes)
    restart = bool(changed & {"web_port", "web_cert", "web_key", "web_enabled"})
    if changed and p.on_settings_changed:
        # Ответ должен уйти по старому соединению, применение (и перезапуск) — после.
        threading.Timer(0.5, p.on_settings_changed, args=(changed,)).start()
    return {"changed": sorted(changed), "restart": restart}


def _user_save(p, h, conn, user, b):
    perms = b.get("permissions")
    if not isinstance(perms, list):
        raise Invalid("Неверный список прав")
    if b.get("id") is None:
        return {"id": users.create_user(conn, user, h.ip, b.get("login"), b.get("full_name"),
                                        b.get("password"), perms)}
    users.update_user(conn, user, h.ip, _int(b.get("id"), "id"), b.get("full_name"), perms,
                      bool(b.get("active", True)), expected=b.get("expected") or {})
    return {}


def _user_reset(p, h, conn, user, b):
    users.reset_password(conn, user, h.ip, _int(b.get("id"), "id"), b.get("password"))
    return {}


GET = {"/api/me": _me, "/api/bays": _bays, "/api/search": _search, "/api/days": _days, "/api/devices": _devices,
       "/api/archive/filters": _archive_filters, "/api/staff": _staff,
       "/api/audit": _audit, "/api/settings": _settings, "/api/users": _users}
POST = {"/api/login": _login, "/api/logout": _logout, "/api/password": _password,
        "/api/notes/comment": _comment, "/api/notes/keep": _keep, "/api/delete": _delete,
        "/api/devices/rename": _rename, "/api/devices/assign": _assign, "/api/devices/clean": _clean,
        "/api/staff": _staff_save, "/api/staff/delete": _staff_delete, "/api/settings": _settings_save,
        "/api/users": _user_save, "/api/users/reset": _user_reset}
NO_SESSION = {"/api/login"}
MUST_CHANGE_ALLOWED = {"/api/me", "/api/password", "/api/logout"}


class _ChunkedWriter:
    """HTTP/1.1 для ZIP неизвестного размера. Последний блок отправляем только при успехе."""

    def __init__(self, stream):
        self.stream = stream

    def write(self, data):
        if data:
            self.stream.write(f"{len(data):X}\r\n".encode("ascii") + data + b"\r\n")
        return len(data)

    def flush(self):
        self.stream.flush()


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "BestCam"
    sys_version = ""

    @property
    def panel(self):
        return self.server.panel

    @property
    def ip(self):
        return self.client_address[0]

    def log_message(self, fmt, *args):
        pass  # действия пишутся в журнал панели, а не построчно в лог станции

    # --- ответы ----------------------------------------------------------------

    def _headers(self, status, ctype, length, extra=None):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        if length is not None:
            self.send_header("Content-Length", str(length))
        for name, value in SECURITY_HEADERS.items():
            self.send_header(name, value)
        for name, value in (extra or {}).items():
            self.send_header(name, value)
        cookie = getattr(self, "new_cookie", None)
        if cookie is not None:
            self.new_cookie = None
            self.send_header("Set-Cookie", f"sid={cookie}; Path=/; Secure; HttpOnly; SameSite=Strict"
                             + ("" if cookie else "; Max-Age=0"))
        self.end_headers()

    def _json(self, status, obj):
        data = json.dumps(obj, ensure_ascii=False).encode()
        self._headers(status, "application/json; charset=utf-8", len(data), {"Cache-Control": "no-store"})
        self.wfile.write(data)

    # --- разбор запроса --------------------------------------------------------

    def _route(self):
        url = urllib.parse.urlsplit(self.path)
        return url.path, dict(urllib.parse.parse_qsl(url.query))

    def _session(self):
        if self.server.stopping.is_set():
            raise _Unauthorized()
        self.token = ""
        for part in self.headers.get("Cookie", "").split(";"):
            name, _, value = part.strip().partition("=")
            if name == "sid":
                self.token = value
        return self.panel.sessions.user(self.token) if self.token else None

    def _call(self, func, path, data):
        user = self._session()
        if path not in NO_SESSION:
            if user is None:
                raise _Unauthorized()
            if user.must_change and path not in MUST_CHANGE_ALLOWED:
                raise Denied("Сначала смените пароль")
        conn = db.connect()
        try:
            return func(self.panel, self, conn, user, data)
        finally:
            conn.close()

    def _api(self, table, data_reader):
        path, query = self._route()
        func = table.get(path)
        if func is None:
            return self._json(404, {"error": "Не найдено"})
        try:
            data = data_reader(query)
            with self.server.api_call():
                result = self._call(func, path, data)
            if not self.server.stopping.is_set():
                self._json(200, result)
        except _Unauthorized:
            self._json(401, {"error": "Войдите заново"})
        except Denied as error:
            self._json(403, {"error": str(error) or "Недостаточно прав"})
        except Invalid as error:
            self._json(400, {"error": str(error)})
        except FileNotFoundError:
            self._json(404, {"error": "Файл не найден"})
        except Exception:  # noqa: BLE001 — подробности в лог станции, наружу общий текст
            print(f"Веб-панель: ошибка {self.command} {path}\n{traceback.format_exc()}", flush=True)
            self._json(500, {"error": "Внутренняя ошибка"})

    def _body(self, _query):
        if (self.headers.get("X-Requested-With") != "fetch"
                or not self.headers.get("Content-Type", "").startswith("application/json")):
            raise Denied("Запрос отклонён")
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = -1
        if not 0 <= length <= MAX_BODY:
            self.close_connection = True  # непрочитанное тело не должно стать следующим запросом
            raise Invalid("Неверная длина запроса")
        try:
            data = json.loads(self.rfile.read(length) or b"{}")
        except ValueError:
            raise Invalid("Неверный JSON") from None
        if not isinstance(data, dict):
            raise Invalid("Неверный JSON")
        return data

    # --- HTTP-методы -----------------------------------------------------------

    def do_GET(self):
        path, query = self._route()
        if path == "/api/file":
            return self._file(query)
        if path.startswith("/api/"):
            return self._api(GET, lambda q: q)
        self._static(path)

    def do_POST(self):
        path, _query = self._route()
        if path == "/api/zip":
            return self._zip()
        self._api(POST, self._body)

    # --- статика и файлы архива -----------------------------------------------

    def _static(self, path):
        if path == "/logo.png":
            full = LOGO
        else:
            name = "index.html" if path in ("/", "/index.html") else path.lstrip("/")
            full = os.path.realpath(os.path.join(STATIC_DIR, name))
            if not full.startswith(os.path.realpath(STATIC_DIR) + os.sep):
                full = ""
        if not full or not os.path.isfile(full):
            return self._json(404, {"error": "Не найдено"})
        with open(full, "rb") as f:
            data = f.read()
        ctype = mimetypes.guess_type(full)[0] or "application/octet-stream"
        if full.endswith(".js"):
            ctype = "text/javascript"
        if ctype.startswith("text/"):
            ctype += "; charset=utf-8"
        self._headers(200, ctype, len(data), {"Cache-Control": "no-cache"})
        self.wfile.write(data)

    def _file(self, query):
        key, download = query.get("key", ""), query.get("download") == "1"
        try:
            user = self._session()
            if user is None:
                raise _Unauthorized()
            playable = os.path.splitext(key)[1].lower() in archive.PLAYABLE
            auth.require(user, "download" if download or not playable else "view")
            with _open_archive(self.panel, query.get("archive_id")) as directory:
                path = archive.resolve(directory, key)
                with open(path, "rb") as source:
                    return self._send_file(user, source, key, download or not playable)
        except _Unauthorized:
            return self._json(401, {"error": "Войдите заново"})
        except Denied as error:
            return self._json(403, {"error": str(error)})
        except Invalid as error:
            return self._json(400, {"error": str(error)})
        except (FileNotFoundError, TypeError):
            return self._json(404, {"error": "Файл не найден"})

    def _send_file(self, user, source, key, download):
        size = os.fstat(source.fileno()).st_size
        start, end, status = 0, size - 1, 200
        match = RANGE_RE.match(self.headers.get("Range", ""))
        if match and (match.group(1) or match.group(2)):
            if match.group(1):
                start = int(match.group(1))
                end = min(int(match.group(2)), size - 1) if match.group(2) else size - 1
            else:
                start = max(size - int(match.group(2)), 0)
            if start >= size or start > end:
                self._headers(416, "text/plain", 0, {"Content-Range": f"bytes */{size}"})
                return
            status = 206
        if start == 0:  # перемотка видео даёт много запросов — в журнал только первый
            conn = db.connect()
            try:
                audit.record(conn, user.login, self.ip, "download" if download else "view_file", key)
            finally:
                conn.close()
        extra = {"Accept-Ranges": "bytes", "Cache-Control": "no-store"}
        if status == 206:
            extra["Content-Range"] = f"bytes {start}-{end}/{size}"
        if download:
            name = urllib.parse.quote(os.path.basename(key))
            extra["Content-Disposition"] = f"attachment; filename*=UTF-8''{name}"
        ctype = mimetypes.guess_type(key)[0] or "application/octet-stream"
        source.seek(start)
        self._headers(status, ctype, end - start + 1, extra)
        left = end - start + 1
        while left > 0:
            chunk = source.read(min(CHUNK, left))
            if not chunk:
                self.close_connection = True
                break
            self.wfile.write(chunk)
            left -= len(chunk)

    def _zip(self):
        try:
            data = self._body({})
            user = self._session()
            if user is None:
                raise _Unauthorized()
            auth.require(user, "download")
            keys = data.get("keys")
            if not isinstance(keys, list) or not keys:
                raise Invalid("Не выбраны файлы")
            with _open_archive(self.panel, data.get("archive_id")) as root:
                for key in keys:
                    archive.resolve(root, key)
                return self._send_zip(user, root, keys)
        except _Unauthorized:
            return self._json(401, {"error": "Войдите заново"})
        except Denied as error:
            return self._json(403, {"error": str(error)})
        except Invalid as error:
            return self._json(400, {"error": str(error)})
        except (FileNotFoundError, TypeError):
            return self._json(404, {"error": "Файл не найден"})

    def _send_zip(self, user, root, keys):
        conn = db.connect()
        try:
            audit.record(conn, user.login, self.ip, "zip", ", ".join(keys[:20]), f"файлов: {len(keys)}")
        finally:
            conn.close()
        self.close_connection = True
        self._headers(200, "application/zip", None, {
            "Content-Disposition": "attachment; filename=\"bestcam.zip\"",
            "Cache-Control": "no-store", "Connection": "close", "Transfer-Encoding": "chunked"})
        try:
            archive.zip_stream(root, keys, _ChunkedWriter(self.wfile))
        except OSError as error:
            # Заголовки уже ушли. Обрыв потока сообщает браузеру, что ZIP неполный.
            print(f"Веб-панель: передача ZIP прервана: {error}", flush=True)
            return
        self.wfile.write(b"0\r\n\r\n")


class _PanelServer(http.server.ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = os.name != "nt"

    def server_activate(self):
        self.stopping = threading.Event()
        self._connections = set()
        self._condition = threading.Condition()
        self._calls = 0
        super().server_activate()

    @contextmanager
    def api_call(self):
        with self._condition:
            if self.stopping.is_set():
                raise _Unauthorized()
            self._calls += 1
        try:
            yield
        finally:
            with self._condition:
                self._calls -= 1
                self._condition.notify_all()

    def finish_request(self, request, client_address):
        with self._condition:
            if self.stopping.is_set():
                return
            self._connections.add(request)
        try:
            if isinstance(request, ssl.SSLSocket):
                request.do_handshake()
            super().finish_request(request, client_address)
        finally:
            with self._condition:
                self._connections.discard(request)

    def shutdown(self):
        self.stopping.set()
        with self._condition:
            for connection in self._connections:
                try:
                    connection.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass  # Клиент уже отключился.
            # На Windows поток чтения может ждать таймаута даже после shutdown.
            # Перед сбросом базы достаточно завершить принятые операции API.
            self._condition.wait_for(lambda: self._calls == 0)
        super().shutdown()


class _TLSServer(_PanelServer):
    request_timeout = 60
    # Потоки живут в процессе, который копирует архив: медленные клиенты из
    # интернета не должны исчерпать их. Лишние соединения сразу закрываются.
    MAX_CONNECTIONS = 64

    def server_activate(self):
        self._slots = threading.BoundedSemaphore(self.MAX_CONNECTIONS)
        super().server_activate()

    def process_request(self, request, client_address):
        if not self._slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self._slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()

    def finish_request(self, request, client_address):
        request.settimeout(self.request_timeout)
        with self.ctx.wrap_socket(request, server_side=True, do_handshake_on_connect=False) as secure:
            super().finish_request(secure, client_address)

    def handle_error(self, request, client_address):
        pass  # обрывы и неудачные рукопожатия из интернета — обычное дело


class _Redirect(http.server.BaseHTTPRequestHandler):
    timeout = 10  # брошенные соединения на порту 80 не держат поток вечно
    def do_GET(self):
        host = self.headers.get("Host", "").split(":")[0] or "localhost"
        port = self.server.https_port
        self.send_response(301)
        self.send_header("Location", f"https://{host}{'' if port == 443 else f':{port}'}{self.path}")
        self.send_header("Content-Length", "0")
        self.end_headers()

    do_HEAD = do_POST = do_GET

    def log_message(self, fmt, *args):
        pass


class WebPanel:
    def __init__(self, get_root=usb_monitor.get_dest_base, bays_source=bays.snapshot, on_settings_changed=None):
        self.get_root = get_root
        self.bays_source = bays_source
        self.on_settings_changed = on_settings_changed
        self.sessions = auth.Sessions()
        self._https = None
        self._redirect = None
        self._last = None
        self._lock = threading.Lock()

    @property
    def port(self):
        return self._https.server_address[1] if self._https else None

    def _serve(self, server):
        threading.Thread(target=server.serve_forever, args=(0.1,), daemon=True, name="web-panel").start()
        return server

    def _bind(self, port, ctx, host):
        server = _TLSServer((host, port), Handler)
        server.ctx = ctx
        server.panel = self
        return server

    def _bind_redirect(self, host):
        try:
            redirect = _PanelServer((host, 80), _Redirect)
        except OSError as error:
            print(f"Веб-панель: перенаправление с порта 80 не запущено: {error}", flush=True)
            return None
        redirect.https_port = 443
        return self._serve(redirect)

    def start(self, port, cert, key, host=""):
        self.restart(port, cert, key, host)

    def restart(self, port, cert, key, host=None):
        """Поднять сервер на новом порту; при ошибке прежний продолжает работать."""
        with self._lock:
            if host is None:
                host = self._last[3] if self._last else ""
            ctx = tls.make_context(cert, key)  # плохой сертификат — до остановки прежнего
            same_port = self._https is not None and port == self.port
            if same_port:  # тот же порт не занять, пока он открыт: закрываем и при неудаче возвращаем
                self._close()
            try:
                new = self._bind(port, ctx, host)
            except OSError:
                if same_port and self._last:
                    self._https = self._serve(self._bind(self._last[0], tls.make_context(*self._last[1:3]),
                                                         self._last[3]))
                    self._redirect = self._bind_redirect(host) if self._last[0] == 443 else None
                raise
            self._close()
            self._https = self._serve(new)
            self._last = (port, cert, key, host)
            self._redirect = self._bind_redirect(host) if port == 443 else None
        print(f"Веб-панель запущена на порту {self.port}", flush=True)

    def _close(self):
        for server in (self._https, self._redirect):
            if server:
                server.shutdown()
                server.server_close()
        self._https = self._redirect = None

    def stop(self):
        with self._lock:
            self._close()
            self.sessions.revoke_all()

    def addresses(self):
        if not self.port:
            return []
        return settings.panel_urls(tls.local_ips(), self.port, settings.current()["web_external"])
