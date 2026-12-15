"""Архив для панели: поиск, проверка путей из запросов, отметки, стирание, zip."""

import heapq
import os
import stat
import zipfile
from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime

import usb_monitor
from usb_monitor import DOC_EXTS, IMAGE_EXTS, VIDEO_EXTS, _archive_key, _positive_id
from web.repositories import audit, file_notes
from web.services import Invalid, auth

PLAYABLE = {".mp4", ".webm", ".jpg", ".jpeg", ".png", ".gif", ".webp"}
KINDS = {"Видео": VIDEO_EXTS, "Фото": IMAGE_EXTS, "Документы": DOC_EXTS}
MAX_COMMENT = 500


@dataclass
class Query:
    text: str = ""
    device_id: int = None
    person: str = ""
    department: str = ""
    date_from: str = ""
    date_to: str = ""
    kind: str = ""
    only_kept: bool = False


def _bound(value, end):
    if not value:
        return ""
    return value + ("T23:59:59" if end else "T00:00:00") if len(value) == 10 else value


def _devices(conn):
    rows = conn.execute("""SELECT d.id, d.name, d.person, COALESCE(e.department, '')
                           FROM devices d LEFT JOIN employees e ON e.id = d.employee_id ORDER BY d.id""")
    return {row[0]: row for row in rows}


def filter_options(conn, actor):
    auth.require(actor, "view")
    return _devices(conn).values()


def _matches(conn, root, q, cancelled):
    """Файлы текущего архива, подходящие под фильтры; обход прерывается по ``cancelled``."""
    exts = KINDS.get(q.kind)
    date_from, date_to = _bound(q.date_from, False), _bound(q.date_to, True)
    text = q.text.strip().lower()
    kept = file_notes.kept_paths(conn) if q.only_kept else None
    devices = _devices(conn)
    # ponytail: полный обход архива на каждый запрос; индекс файлов в БД, если станет медленно.
    for path in usb_monitor._device_archive_paths(root, q.device_id):
        device_id = _positive_id(os.path.basename(path)[6:])
        _id, name, person, department = devices.get(device_id, (device_id, "", "", ""))
        if q.person and person != q.person or q.department and department != q.department:
            continue
        label = usb_monitor._short_device_label(device_id, name)
        for current, dirs, files in os.walk(path):
            if cancelled():
                return
            dirs[:] = [d for d in dirs if not os.path.islink(os.path.join(current, d))]
            for filename in files:
                ext = os.path.splitext(filename)[1].lower()
                if exts is not None and ext not in exts:
                    continue
                full = os.path.join(current, filename)
                key = os.path.relpath(full, root).replace(os.sep, "/")
                if kept is not None and _archive_key(key) not in kept:
                    continue
                if text and text not in filename.lower() and text not in person.lower() \
                        and text not in label.lower():
                    continue
                try:
                    info = os.stat(full, follow_symlinks=False)
                except OSError:
                    continue
                if not stat.S_ISREG(info.st_mode):
                    continue
                # Время записи регистратор пишет в имя файла. Время изменения
                # остаётся запасным вариантом для файлов с другими именами.
                when = usb_monitor.recording_time(filename) or datetime.fromtimestamp(info.st_mtime)
                iso = when.isoformat(timespec="seconds")
                if date_from and iso < date_from or date_to and iso > date_to:
                    continue
                yield {"key": key, "path": full, "filename": filename, "ext": ext,
                       "size": info.st_size, "mtime": iso, "device_id": device_id,
                       "device": label, "person": person, "playable": ext in PLAYABLE}


def day_counts(conn, actor, root, q, cancelled=lambda: False):
    """Сколько файлов под фильтрами записано в каждый день: {"ГГГГ-ММ-ДД": N}."""
    auth.require(actor, "view")
    return dict(Counter(r["mtime"][:10] for r in _matches(conn, root, q, cancelled)))


def search_files(conn, actor, root, q, limit=500, cancelled=lambda: False):
    """Файлы текущего архива по фильтрам, новые сверху, не больше ``limit``."""
    auth.require(actor, "view")
    found = heapq.nlargest(limit, _matches(conn, root, q, cancelled), key=lambda r: r["mtime"])
    if cancelled():
        return []
    notes = file_notes.get_many(conn, [r["key"] for r in found])
    for r in found:
        note = notes.get(_archive_key(r["key"]))
        r["comment"], r["keep"] = (note.comment, note.keep) if note else ("", False)
    return found


def resolve(root, key):
    """Абсолютный путь файла ``DeviceN/...`` внутри архива или FileNotFoundError."""
    parts = key.split("/") if isinstance(key, str) and "\\" not in key else []
    if (len(parts) < 2 or any(p in ("", ".", "..") for p in parts)
            or not parts[0].startswith("Device") or _positive_id(parts[0][6:]) is None):
        raise FileNotFoundError(key)
    path = root
    for part in parts:
        # Имя должно совпасть буква в букву: на FAT/exFAT «A.MP4» открыл бы
        # a.mp4, а ключ отметки «не стирать» уже не совпал бы.
        try:
            if part not in os.listdir(path):
                raise FileNotFoundError(key)
        except OSError:
            raise FileNotFoundError(key) from None
        path = os.path.join(path, part)
        if os.path.islink(path):
            raise FileNotFoundError(key)
    real = os.path.realpath(path)
    base = os.path.realpath(os.path.join(root, parts[0]))
    if not real.startswith(base + os.sep):
        raise FileNotFoundError(key)
    try:
        info = os.stat(path, follow_symlinks=False)
        if not stat.S_ISREG(info.st_mode) or info.st_dev != os.stat(root).st_dev:
            raise FileNotFoundError(key)
    except OSError:
        raise FileNotFoundError(key) from None
    # При удалении root удерживает монтирование через /proc/self/fd/N.
    return os.path.abspath(path)


def _checked(root, keys):
    if not isinstance(keys, list) or not keys or not all(isinstance(k, str) for k in keys):
        raise Invalid("Не выбраны файлы")
    for key in keys:
        try:
            resolve(root, key)
        except FileNotFoundError:
            raise Invalid(f"Файл не найден: {key}") from None
    return keys


def _summary(keys):
    return ", ".join(keys[:20]) + (f" и ещё {len(keys) - 20}" if len(keys) > 20 else "")


@contextmanager
def _mutation(root, expected_archive, *, exclusive=False):
    """Копирование и обслуживание берут блокировки в этом же порядке."""
    try:
        with usb_monitor.operation_guard(exclusive=exclusive), usb_monitor._reclaim_lock:
            with usb_monitor._maintenance_archive(root, expected_archive) as directory:
                if not os.path.samefile(directory, usb_monitor.get_dest_base()):
                    raise Invalid("Папка архива изменилась. Повторите поиск")
                yield directory
    except OSError as error:
        if error.filename:
            raise Invalid("Архив недоступен. Проверьте подключение диска") from None
        raise Invalid(str(error)) from None


def set_comment(conn, actor, ip, root, keys, text, *, expected_archive=None):
    auth.require(actor, "comment")
    text = str(text or "").strip()
    if len(text) > MAX_COMMENT:
        raise Invalid(f"Комментарий длиннее {MAX_COMMENT} символов")
    with _mutation(root, expected_archive) as directory:
        keys = _checked(directory, keys)
        file_notes.set_comment(conn, keys, text, actor.login)
    audit.add(conn, actor.login, ip, "comment", _summary(keys), text)


def set_keep(conn, actor, ip, root, keys, keep, *, expected_archive=None):
    auth.require(actor, "keep")
    with _mutation(root, expected_archive) as directory:
        keys = _checked(directory, keys)
        file_notes.set_keep(conn, keys, bool(keep), actor.login)
    audit.add(conn, actor.login, ip, "keep" if keep else "unkeep", _summary(keys))


def delete(conn, actor, ip, root, keys, *, expected_archive=None):
    """Во время копирования удаление запрещено. Отмеченные файлы пропускаем."""
    auth.require(actor, "delete")
    if not isinstance(keys, list) or not all(isinstance(k, str) for k in keys):
        raise Invalid("Не выбраны файлы")
    result, removed = {"deleted": 0, "kept": 0, "missing": 0, "failed": 0}, []
    with _mutation(root, expected_archive, exclusive=True) as directory:
        kept = usb_monitor.kept_archive_keys() | set(usb_monitor._cyclic_protected)
        for key in keys:
            if _archive_key(key) in kept:
                result["kept"] += 1
                continue
            try:
                os.remove(resolve(directory, key))
            except FileNotFoundError:
                result["missing"] += 1
                continue
            except OSError as error:
                print(f"Веб-панель: не удалось стереть {key}: {error}", flush=True)
                result["failed"] += 1
                continue
            removed.append(key)
            result["deleted"] += 1
        if removed:
            file_notes.forget(conn, removed)
    audit.add(conn, actor.login, ip, "delete", _summary(removed),
              f"удалено {result['deleted']}, пропущено с отметкой {result['kept']}, "
              f"не найдено {result['missing']}, ошибка {result['failed']}")
    return result


def zip_stream(root, keys, out):
    with zipfile.ZipFile(out, "w", zipfile.ZIP_STORED) as z:
        for key in keys:
            z.write(resolve(root, key), key)
