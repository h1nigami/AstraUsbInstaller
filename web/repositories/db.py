"""Подключение к базе станции и таблицы веб-панели."""

import sqlite3
from datetime import datetime

import usb_monitor


def now():
    return datetime.now().isoformat(timespec="seconds")


def connect():
    conn = usb_monitor._connect()
    conn.row_factory = sqlite3.Row
    return conn


def _migrate_notes(conn):
    """Старые отметки относятся к выбранному на станции архиву."""
    if any(row[1] == "archive_id" for row in conn.execute("PRAGMA table_info(file_notes)")):
        return
    # До конца проверки установки возможен откат на версию с ON CONFLICT(path).
    # Установщик и апдейтер держат исключительную блокировку до принятия решения.
    with usb_monitor.operation_guard(), usb_monitor._reclaim_lock, conn:
        conn.execute("BEGIN IMMEDIATE")
        columns = {row[1] for row in conn.execute("PRAGMA table_info(file_notes)")}
        if "archive_id" in columns:
            return
        if columns:
            conn.execute("ALTER TABLE file_notes RENAME TO old_file_notes")
        conn.execute("""
            CREATE TABLE file_notes (
                archive_id TEXT NOT NULL,
                path       TEXT NOT NULL,
                comment    TEXT DEFAULT '',
                keep       INTEGER DEFAULT 0,
                updated_by TEXT DEFAULT '',
                updated_at TEXT DEFAULT '',
                PRIMARY KEY (archive_id, path)
            )
        """)
        if columns:
            archive = usb_monitor.archive_note_id()
            # Старый API принимал оба разделителя. При совпадении ключей
            # сохраняем защиту и последний непустой комментарий.
            rows = conn.execute("""SELECT path, comment, keep, updated_by, updated_at
                                   FROM old_file_notes ORDER BY updated_at""")
            conn.executemany("""
                INSERT INTO file_notes (archive_id, path, comment, keep, updated_by, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(archive_id, path) DO UPDATE SET
                    keep = MAX(file_notes.keep, excluded.keep),
                    comment = COALESCE(NULLIF(excluded.comment, ''), file_notes.comment),
                    updated_by = excluded.updated_by, updated_at = excluded.updated_at
            """, ((archive, usb_monitor._archive_key(row[0].replace("\\", "/")), *row[1:]) for row in rows))
            conn.execute("DROP TABLE old_file_notes")


def migrate(conn):
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS web_users (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            login         TEXT UNIQUE NOT NULL,
            full_name     TEXT DEFAULT '',
            password_hash TEXT NOT NULL,
            permissions   TEXT DEFAULT '',
            active        INTEGER DEFAULT 1,
            must_change   INTEGER DEFAULT 0,
            created_at    TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS employees (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            full_name  TEXT NOT NULL,
            tab_no     TEXT DEFAULT '',
            department TEXT DEFAULT ''
        );
        CREATE TABLE IF NOT EXISTS audit (
            id      INTEGER PRIMARY KEY AUTOINCREMENT,
            at      TEXT NOT NULL,
            login   TEXT DEFAULT '',
            ip      TEXT DEFAULT '',
            action  TEXT NOT NULL,
            target  TEXT DEFAULT '',
            details TEXT DEFAULT ''
        );
        CREATE INDEX IF NOT EXISTS audit_at ON audit(at);
    """)
    columns = {row[1] for row in conn.execute("PRAGMA table_info(devices)")}
    if "employee_id" not in columns:
        conn.execute("ALTER TABLE devices ADD COLUMN employee_id INTEGER")
    conn.commit()
    _migrate_notes(conn)
