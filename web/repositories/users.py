from web.models.user import User
from web.repositories.db import now

_COLS = "id, login, full_name, permissions, active, must_change, password_hash"


def _user(row):
    if row is None:
        return None
    return User(row["id"], row["login"], row["full_name"],
                frozenset(p for p in row["permissions"].split(",") if p),
                bool(row["active"]), bool(row["must_change"]), row["password_hash"])


def list_all(conn):
    return [_user(r) for r in conn.execute(f"SELECT {_COLS} FROM web_users ORDER BY login")]


def get(conn, user_id):
    return _user(conn.execute(f"SELECT {_COLS} FROM web_users WHERE id = ?", (user_id,)).fetchone())


def by_login(conn, login):
    return _user(conn.execute(f"SELECT {_COLS} FROM web_users WHERE login = ?", (login,)).fetchone())


def create(conn, login, full_name, password_hash, permissions, must_change):
    cur = conn.execute(
        "INSERT INTO web_users (login, full_name, password_hash, permissions, must_change, created_at)"
        " VALUES (?, ?, ?, ?, ?, ?)",
        (login, full_name, password_hash, ",".join(sorted(permissions)), int(must_change), now()))
    conn.commit()
    return cur.lastrowid


def update(conn, user_id, *, full_name=None, permissions=None, active=None):
    if full_name is not None:
        conn.execute("UPDATE web_users SET full_name = ? WHERE id = ?", (full_name, user_id))
    if permissions is not None:
        conn.execute("UPDATE web_users SET permissions = ? WHERE id = ?",
                     (",".join(sorted(permissions)), user_id))
    if active is not None:
        conn.execute("UPDATE web_users SET active = ? WHERE id = ?", (int(active), user_id))
    conn.commit()


def set_password(conn, user_id, password_hash, must_change, previous=None):
    with conn:
        changed = conn.execute(
            "UPDATE web_users SET password_hash = ?, must_change = ? WHERE id = ?"
            " AND (? IS NULL OR (active = 1 AND password_hash = ?))",
            (password_hash, int(must_change), user_id, previous, previous))
        return changed.rowcount == 1


def count(conn):
    return conn.execute("SELECT COUNT(*) FROM web_users").fetchone()[0]
