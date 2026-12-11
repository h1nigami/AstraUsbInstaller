from web.models.audit import AuditEntry
from web.repositories.db import now as _now


def add(conn, login, ip, action, target="", details=""):
    conn.execute("INSERT INTO audit (at, login, ip, action, target, details) VALUES (?, ?, ?, ?, ?, ?)",
                 (_now(), login, ip, action, target, details))
    conn.commit()


def find(conn, *, login=None, since=None, until=None, limit=500):
    sql, params = "SELECT id, at, login, ip, action, target, details FROM audit WHERE 1=1", []
    for clause, value in ((" AND login = ?", login), (" AND at >= ?", since), (" AND at <= ?", until)):
        if value:
            sql += clause
            params.append(value)
    sql += " ORDER BY at DESC, id DESC LIMIT ?"
    params.append(limit)
    return [AuditEntry(*row) for row in conn.execute(sql, params)]
