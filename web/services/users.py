import re
import sqlite3

from web.models.user import PERMISSIONS
from web.repositories import audit, users as repo
from web.services import Invalid, auth

LOGIN_RE = re.compile(r"^[A-Za-z0-9._-]{2,32}$")


def _permissions(permissions):
    permissions = set(permissions)
    unknown = permissions - set(PERMISSIONS)
    if unknown:
        raise Invalid(f"Неизвестные права: {', '.join(sorted(unknown))}")
    return permissions


def list_users(conn, actor):
    auth.require(actor, "users")
    return repo.list_all(conn)


def create_user(conn, actor, ip, login, full_name, password, permissions):
    auth.require(actor, "users")
    if not isinstance(login, str) or not LOGIN_RE.match(login):
        raise Invalid("Логин: от 2 до 32 латинских букв, цифр, точек, дефисов или подчёркиваний")
    auth.validate_password(password)
    permissions = _permissions(permissions)
    try:
        user_id = repo.create(conn, login, str(full_name or ""), auth.hash_password(password), permissions, True)
    except sqlite3.IntegrityError:
        raise Invalid("Такой логин уже есть") from None
    audit.add(conn, actor.login, ip, "user_create", login, ",".join(sorted(permissions)))
    return user_id


def update_user(conn, actor, ip, user_id, full_name, permissions, active, expected=None):
    auth.require(actor, "users")
    permissions = _permissions(permissions)
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        target = repo.get(conn, user_id)
        if target is None:
            raise Invalid("Пользователь не найден")
        if expected is not None and target.public() != expected:
            raise Invalid("Данные пользователя изменились. Откройте карточку заново")
        if target.id == actor.id and ("users" not in permissions or not active):
            raise Invalid("Нельзя отключить себя или снять с себя право «Пользователи»")
        repo.update(conn, user_id, full_name=str(full_name or ""), permissions=permissions, active=bool(active))
    audit.add(conn, actor.login, ip, "user_update", target.login,
              f"{','.join(sorted(permissions))}; {'активен' if active else 'отключён'}")


def reset_password(conn, actor, ip, user_id, password):
    auth.require(actor, "users")
    auth.validate_password(password)
    target = repo.get(conn, user_id)
    if target is None:
        raise Invalid("Пользователь не найден")
    repo.set_password(conn, user_id, auth.hash_password(password), True)
    audit.add(conn, actor.login, ip, "password_reset", target.login)


def change_own_password(conn, actor, ip, old, new):
    if actor is None or not auth.check_password(old or "", actor.password_hash):
        raise Invalid("Текущий пароль указан неверно")
    auth.validate_password(new)
    if new == old:
        raise Invalid("Новый пароль должен отличаться от прежнего")
    password_hash = auth.hash_password(new)
    if not repo.set_password(conn, actor.id, password_hash, False, previous=actor.password_hash):
        raise Invalid("Данные учётной записи изменились. Войдите заново")
    audit.add(conn, actor.login, ip, "password_change", actor.login)
    return password_hash
