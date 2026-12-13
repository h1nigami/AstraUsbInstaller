"""Комментарии и «не стирать» по файлам архива; путь — ключ DeviceN/... ядра."""

from usb_monitor import _archive_key, archive_note_id
from web.models.file_note import FileNote
from web.repositories.db import now


def _keys(paths):
    return [_archive_key(p) for p in paths]


def get_many(conn, paths):
    keys = _keys(paths)
    if not keys:
        return {}
    marks = ",".join("?" * len(keys))
    rows = conn.execute(f"SELECT path, comment, keep, updated_by, updated_at FROM file_notes"
                        f" WHERE archive_id = ? AND path IN ({marks})", [archive_note_id(), *keys])
    return {r[0]: FileNote(r[0], r[1], bool(r[2]), r[3], r[4]) for r in rows}


def _upsert(conn, paths, column, value, by):
    archive = archive_note_id()
    for key in _keys(paths):
        conn.execute(f"INSERT INTO file_notes (archive_id, path, {column}, updated_by, updated_at)"
                     f" VALUES (?, ?, ?, ?, ?) ON CONFLICT(archive_id, path) DO UPDATE SET {column} = excluded.{column},"
                     " updated_by = excluded.updated_by, updated_at = excluded.updated_at",
                     (archive, key, value, by, now()))
    conn.commit()


def set_comment(conn, paths, comment, by):
    _upsert(conn, paths, "comment", comment, by)


def set_keep(conn, paths, keep, by):
    _upsert(conn, paths, "keep", int(keep), by)


def kept_paths(conn):
    return {r[0] for r in conn.execute("SELECT path FROM file_notes WHERE archive_id = ? AND keep = 1",
                                       (archive_note_id(),))}


def forget(conn, paths):
    archive = archive_note_id()
    conn.executemany("DELETE FROM file_notes WHERE archive_id = ? AND path = ?",
                     ((archive, k) for k in _keys(paths)))
    conn.commit()
