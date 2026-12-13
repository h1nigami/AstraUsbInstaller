"""Пароли, сессии, блокировка подбора и проверка прав."""

import hashlib
import hmac
import secrets
import threading
import time

from web.models.user import PERMISSIONS
from web.repositories import audit, db, users
from web.services import Denied, Invalid

ITERATIONS = 200_000
SESSION_IDLE = 12 * 3600
FAILS_BEFORE_LOCK = 5
LOCK_STEPS = (60, 300, 900)
MIN_PASSWORD = 8


def hash_password(password):
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, ITERATIONS)
    return f"pbkdf2${ITERATIONS}${salt.hex()}${digest.hex()}"


def check_password(password, stored):
    try:
        _scheme, iterations, salt, digest = stored.split("$")
        actual = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), int(iterations))
    except (ValueError, AttributeError):
        return False
    return hmac.compare_digest(actual.hex(), digest)


def validate_password(password):
    if not isinstance(password, str) or len(password) < MIN_PASSWORD:
        raise Invalid(f"Пароль должен быть не короче {MIN_PASSWORD} символов")


DEFAULT_EXIT_PASSWORD = "exit"


def ensure_admin(conn, password):
    """Первый вход: admin со всеми правами и паролем выхода станции, смена обязательна.

    Панель открыта в интернет, поэтому слабый или заводской пароль выхода
    admin не получает: тогда первого пользователя заводят на станции.
    Возвращает True, если пользователи панели есть.
    """
    if users.count(conn):
        return True
    if not isinstance(password, str) or password == DEFAULT_EXIT_PASSWORD or len(password) < MIN_PASSWORD:
        return False
    users.create(conn, "admin", "Администратор", hash_password(password), set(PERMISSIONS), True)
    return True


def require(user, permission):
    if user is None or not user.active:
        raise Denied("Войдите заново")
    if user.must_change:
        raise Denied("Сначала смените пароль")
    if permission not in user.permissions:
        raise Denied("Недостаточно прав")


class Sessions:
    def __init__(self, clock=time.monotonic):
        self._clock = clock
        self._lock = threading.Lock()
        self._sessions = {}   # token -> [user_id, last_seen, password_hash]
        self._fails = {}      # "ip:..." / "login:..." -> [fails, level, locked_until, duration]

    def _locked(self, keys):
        now = self._clock()
        for key in keys:
            state = self._fails.get(key)
            if state and state[2] > now:
                return state[3]
        return 0

    def _fail(self, keys):
        for key in keys:
            state = self._fails.setdefault(key, [0, 0, 0, 0])
            state[0] += 1
            if state[0] >= FAILS_BEFORE_LOCK:
                state[3] = LOCK_STEPS[min(state[1], len(LOCK_STEPS) - 1)]
                state[2] = self._clock() + state[3]
                state[1] += 1
                state[0] = 0

    def login(self, conn, login, password, ip):
        keys = (f"ip:{ip}", f"login:{login}")
        with self._lock:
            locked = self._locked(keys)
            if locked:
                raise Invalid(f"Слишком много неудачных попыток. Вход заблокирован на {locked} с")
            user = users.by_login(conn, login)
            if not (user and user.active and check_password(password, user.password_hash)):
                self._fail(keys)
                audit.add(conn, login, ip, "login_failed")
                raise Invalid("Неверный логин или пароль")
            for key in keys:
                self._fails.pop(key, None)
            token = secrets.token_urlsafe(32)
            self._sessions[token] = [user.id, self._clock(), user.password_hash]
        audit.add(conn, login, ip, "login")
        return token, user

    def user(self, token):
        with self._lock:
            session = self._sessions.get(token)
            if not session or self._clock() - session[1] > SESSION_IDLE:
                self._sessions.pop(token, None)
                return None
            session[1] = self._clock()
        conn = db.connect()
        try:
            user = users.get(conn, session[0])
        finally:
            conn.close()
        # Клиент мог пропустить и сброс, и последующую смену временного пароля.
        if user is None or not user.active or user.password_hash != session[2]:
            self.logout(token)
            return None
        return user

    def renew(self, token, password_hash):
        """После смены пароля продолжает работу только сменивший его клиент."""
        with self._lock:
            session = self._sessions.pop(token, None)
            if not session:
                return ""
            token = secrets.token_urlsafe(32)
            self._sessions[token] = [session[0], self._clock(), password_hash]
            return token

    def revoke_all(self):
        with self._lock:
            self._sessions.clear()

    def logout(self, token):
        with self._lock:
            self._sessions.pop(token, None)
