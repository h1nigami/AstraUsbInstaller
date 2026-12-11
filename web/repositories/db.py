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
        CREATE TABLE IF NOT EXISTS file_notes (
            path       TEXT PRIMARY KEY,
            comment    TEXT DEFAULT '',
            keep       INTEGER DEFAULT 0,
            updated_by TEXT DEFAULT '',
            updated_at TEXT DEFAULT ''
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
