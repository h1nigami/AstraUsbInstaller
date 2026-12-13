"""Потеря копии, смена архива и гонки при установке отметок."""

import json
import os
from pathlib import Path
import queue
import sys
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from contextlib import closing
import unittest
import weakref
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import usb_monitor as um
from tests import test_copy_task_integration as copy_tests
from tests.test_web_archive import ADMIN
from tests import test_web_repositories as fixtures
from web.repositories import db, file_notes
from web.services import Invalid, archive


class ArchiveSafety(fixtures.WebDb):
    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "archive"
        self.root.mkdir()
        self.marker = self.root / um.DEST_MARKER_FILE
        self.marker.touch()
        self.key = "Device31/clip.mp4"
        self.file = self.root / self.key
        self.file.parent.mkdir()
        self.file.write_bytes(b"example")
        Path(um._CONFIG_PATH).write_text(json.dumps({"backup_dest": str(self.root)}), encoding="utf-8")
        for mocker in (patch.object(um, "_require_archive_device"),
                       patch.object(um, "_get_filesystem_uuid", return_value=None)):
            mocker.start()
            self.addCleanup(mocker.stop)

    def _delete(self, key):
        with closing(db.connect()) as conn:
            return archive.delete(conn, ADMIN, "test", str(self.root), [key])

    def _during_copy(self, cyclic, evict=False):
        """Пользователь удаляет свежую копию перед очисткой карты."""
        card = self.root.parent / "card"
        card.mkdir()
        original = card / "movie.mp4"
        original.write_bytes(b"new recording")
        helper = copy_tests.CopyTaskEndToEndTest()
        helper._id_log(str(card), 72)
        # _run из проекта подставляет этот путь вместо config.json.
        (self.root / "no_config.json").write_text(
            json.dumps({"cyclic_enabled": cyclic, "backup_dest": str(self.root)}), encoding="utf-8")
        key = "Device72/movie.mp4"
        stored = self.root / key
        events = queue.Queue()
        cleanup = um._delete_source_videos
        entered = []

        def before_source_cleanup(*args, **kwargs):
            self.assertEqual(stored.read_bytes(), original.read_bytes())
            entered.append(True)
            if evict:
                # На соседнем гнезде уже включили циклическую запись.
                with patch.object(um.shutil, "disk_usage") as usage:
                    usage.return_value.free = 0
                    um.reclaim_space(str(self.root), 100)
                return cleanup(*args, **kwargs)
            with ThreadPoolExecutor(1) as pool:
                try:
                    pool.submit(self._delete, key).result(timeout=5)
                except (Invalid, um.StationBusy):
                    pass
            return cleanup(*args, **kwargs)

        with patch.object(um, "_delete_source_videos", before_source_cleanup):
            helper._run(str(card), str(self.root), progress_queue=events)
        self.assertTrue(entered, "Копирование не дошло до очистки карты")
        last = list(events.queue)[-1][2]
        self.assertEqual(last, "done")
        self.assertTrue(stored.exists(), "Станция завершила копирование без записи в архиве")
        self.assertEqual(stored.read_bytes(), b"new recording")

    def test_copy_without_cyclic(self):
        self._during_copy(False)

    def test_copy_with_cyclic(self):
        self._during_copy(True)

    def test_reclaim_cannot_evict_non_cyclic_session(self):
        self._during_copy(False, evict=True)

    def test_timestamped_copy_evicted_before_protection_is_not_counted(self):
        card = self.root.parent / "card"
        card.mkdir()
        original = card / "clip.mp4"
        original.write_bytes(b"new recording")
        other = self.file.with_name("clip_20261210_135500.mp4")
        other.write_bytes(original.read_bytes())
        os.utime(other, (original.stat().st_mtime,) * 2)
        find = um._same_timestamped_copy
        protected = set()
        self.addCleanup(um.release_protected, protected)

        def evict(*args):
            name = find(*args)
            self.assertEqual(name, other.name)
            other.unlink()
            return name

        with patch.object(um, "_same_timestamped_copy", evict):
            _, _, saved, _ = um._copy_files(str(card), str(self.file.parent), "20261213_100000",
                                             "31", 1, 13, None, None, 0, protected=protected)
        if str(original) in saved:
            self.assertIn(original.read_bytes(), [p.read_bytes() for p in self.file.parent.iterdir()])

    def _mark_during_removal(self, remove):
        """Останавливаем удаление после чтения отметок, параллельно ставим новую."""
        snapshot = threading.Event()
        resume = threading.Event()
        real_read = um.kept_archive_keys

        def pause_reader(*args, **kwargs):
            result = real_read(*args, **kwargs)
            snapshot.set()
            self.assertTrue(resume.wait(10), "Проверка не возобновила удаление")
            return result

        def mark():
            with closing(db.connect()) as conn:
                try:
                    archive.set_keep(conn, ADMIN, "test", str(self.root), [self.key], True)
                except (Invalid, um.StationBusy, FileNotFoundError):
                    return False
                return True

        with patch.object(um, "kept_archive_keys", pause_reader), ThreadPoolExecutor(2) as pool:
            remover = pool.submit(remove)
            try:
                self.assertTrue(snapshot.wait(5), "Не достигнута точка чтения отметок")
                writer = pool.submit(mark)
                # Если обе операции защищены общим замком, даём первой завершиться.
                try:
                    writer.result(timeout=0.4)
                except TimeoutError:
                    pass
            finally:
                resume.set()
            remover.result(timeout=5)
            confirmed = writer.result(timeout=5)
        if confirmed:
            self.assertTrue(self.file.exists(), "После подтверждения «не стирать» файл исчез")
            self.assertIn(um._archive_key(self.key), real_read())

    def test_keep_while_web_deletes(self):
        self._mark_during_removal(lambda: self._delete(self.key))

    def test_keep_while_cleanup_runs(self):
        self._mark_during_removal(lambda: um.cleanup_old_backup_videos(
            str(self.root), older_than_days=None, device_id=31))

    def test_keep_while_reclaim_runs(self):
        with patch.object(um.shutil, "disk_usage") as usage:
            usage.return_value.free = 0
            self._mark_during_removal(lambda: um.reclaim_space(str(self.root), 2))

    def test_unconfirmed_disk(self):
        self.marker.unlink()
        self.assertFalse(um.dest_available())
        try:
            self._delete(self.key)
        except (Invalid, OSError):
            pass
        self.assertTrue(self.file.exists(), "Удаление с неподтверждённого диска")

    def test_no_old_comment_on_new_recording(self):
        archive.set_comment(self.conn, ADMIN, "test", str(self.root), [self.key], "Старая запись")
        um.cleanup_old_backup_videos(str(self.root), older_than_days=None, device_id=31)
        self.assertFalse(self.file.exists())
        self.file.write_bytes(b"another recording")
        row, = archive.search_files(self.conn, ADMIN, str(self.root), archive.Query())
        self.assertEqual(row["comment"], "", "У новой записи чужой комментарий")

    def test_wrong_disk_cannot_be_marked_or_deleted(self):
        with patch.object(um, "_dest_identity_matches", return_value=False):
            with self.assertRaises(Invalid):
                archive.set_keep(self.conn, ADMIN, "test", str(self.root), [self.key], True)
            with self.assertRaises(Invalid):
                self._delete(self.key)
        self.assertTrue(self.file.exists())
        self.assertEqual(um.kept_archive_keys(), set())

    def test_backslash_cannot_create_a_second_key(self):
        alias = self.key.replace("/", "\\")
        with self.assertRaises(Invalid):
            archive.set_keep(self.conn, ADMIN, "test", str(self.root), [alias], True)
        archive.set_keep(self.conn, ADMIN, "test", str(self.root), [self.key], True)
        self._delete(alias)
        self.assertTrue(self.file.exists())

    def test_reclaim_removes_only_notes_for_deleted_files(self):
        other = "Device31/other.mp4"
        (self.root / other).write_bytes(b"another")
        archive.set_comment(self.conn, ADMIN, "ip", str(self.root), [self.key, other], "Запись")
        archive.set_keep(self.conn, ADMIN, "ip", str(self.root), [other], True)
        with patch.object(um.shutil, "disk_usage") as usage:
            usage.return_value.free = 0
            um.reclaim_space(str(self.root), 2)
        self.assertFalse(self.file.exists())
        self.assertEqual(list(file_notes.get_many(self.conn, [self.key, other])),
                         [um._archive_key(other)])

    def test_notes_follow_disk_and_folder_across_remount(self):
        def configure(uuid, folder, mount="/mnt/old"):
            um.update_config({"backup_fs_uuid": uuid, "backup_mount_relpath": folder,
                              "backup_dest": mount + "/" + folder})

        configure("A", "cam")
        file_notes.set_keep(self.conn, [self.key], True, "test")
        file_notes.set_comment(self.conn, [self.key], "Первая запись", "test")
        for uuid, folder in (("B", "cam"), ("A", "other")):
            configure(uuid, folder)
            self.assertEqual(file_notes.get_many(self.conn, [self.key]), {})
            self.assertEqual(um.kept_archive_keys(), set())
            file_notes.set_comment(self.conn, [self.key], "Другая запись", "test")
        configure("A", "cam", "/mnt/new")
        self.assertEqual(um.kept_archive_keys(), {um._archive_key(self.key)})
        note = file_notes.get_many(self.conn, [self.key])[um._archive_key(self.key)]
        self.assertEqual((note.comment, note.keep), ("Первая запись", True))

    def _legacy_notes(self):
        self.conn.executescript("""
            DROP TABLE file_notes;
            CREATE TABLE file_notes (path TEXT PRIMARY KEY, comment TEXT DEFAULT '', keep INTEGER DEFAULT 0,
                                     updated_by TEXT DEFAULT '', updated_at TEXT DEFAULT '');
        """)
        self.conn.execute("INSERT INTO file_notes VALUES (?, 'До обновления', 1, 'admin', 'x')",
                          (um._archive_key(self.key),))
        self.conn.commit()

    def test_update_lock_keeps_old_upsert_working_until_install_succeeds(self):
        self._legacy_notes()
        with um.operation_guard(exclusive=True):
            with self.assertRaises(um.StationBusy):
                db.migrate(self.conn)
            # Именно так прежняя версия записывает комментарий при откате.
            self.conn.execute("""INSERT INTO file_notes (path, comment, updated_by, updated_at)
                                 VALUES (?, 'После отката', 'admin', 'y')
                                 ON CONFLICT(path) DO UPDATE SET comment = excluded.comment""",
                              (um._archive_key(self.key),))
            self.conn.commit()
        db.migrate(self.conn)
        note, = file_notes.get_many(self.conn, [self.key]).values()
        self.assertEqual((note.comment, note.keep), ("После отката", True))

    def test_failed_legacy_migration_leaves_original_table_intact(self):
        self._legacy_notes()
        with patch.object(um, "archive_note_id", side_effect=um.sqlite3.OperationalError("config")):
            with self.assertRaises(um.sqlite3.OperationalError):
                db.migrate(self.conn)
        self.assertEqual(tuple(self.conn.execute("SELECT comment, keep FROM file_notes").fetchone()),
                         ("До обновления", 1))
        db.migrate(self.conn)
        self.assertEqual(um.kept_archive_keys(), {um._archive_key(self.key)})

    def test_upgrade_preserves_legacy_notes(self):
        self._legacy_notes()
        self.conn.execute("INSERT INTO file_notes VALUES (?, 'Карта', 1, 'admin', 'x')",
                          (r"Device31\other.mp4",))
        self.conn.execute("INSERT INTO file_notes VALUES (?, 'Позже', 0, 'admin', 'y')",
                          ("Device31/other.mp4",))
        self.conn.commit()
        self.assertIn(um._archive_key(self.key), um.kept_archive_keys())
        db.migrate(self.conn)
        db.migrate(self.conn)
        note = file_notes.get_many(self.conn, [self.key])[um._archive_key(self.key)]
        self.assertEqual((note.comment, note.keep), ("До обновления", True))
        self.assertIn(um._archive_key("Device31/other.mp4"), um.kept_archive_keys())
        other, = file_notes.get_many(self.conn, ["Device31/other.mp4"]).values()
        self.assertEqual((other.comment, other.keep), ("Позже", True))
        um.update_config({"backup_fs_uuid": "another"})
        self.assertEqual(um.kept_archive_keys(), set())

    def test_learning_uuid_does_not_hide_kept_files(self):
        file_notes.set_keep(self.conn, [self.key], True, "test")
        config = {"backup_dest": str(self.root), "backup_fs_uuid": "A", "backup_mount_relpath": "cam"}
        with patch.object(um, "describe_dest_path", return_value=config):
            self.assertTrue(um.remember_configured_dest(str(self.root)))
        self.assertEqual(um._load_config()["backup_fs_uuid"], "A")
        self.assertIn(um._archive_key(self.key), um.kept_archive_keys())

    def test_failed_config_write_keeps_marks_with_original_archive(self):
        file_notes.set_keep(self.conn, [self.key], True, "test")
        config = {"backup_dest": str(self.root), "backup_fs_uuid": "A", "backup_mount_relpath": "cam"}
        with patch.object(um, "describe_dest_path", return_value=config), \
             patch.object(um, "update_config", return_value=False):
            self.assertFalse(um.remember_configured_dest(str(self.root)))
        self.assertIn(um._archive_key(self.key), um.kept_archive_keys())

    def test_learned_uuid_survives_incomplete_refresh(self):
        um.update_config({"backup_fs_uuid": "A", "backup_mount_relpath": "cam"})
        file_notes.set_keep(self.conn, [self.key], True, "test")
        with patch.object(um, "_dest_identity_matches", return_value=True), \
             patch.object(um, "describe_dest_path", return_value={"backup_dest": str(self.root)}):
            um.remember_configured_dest(str(self.root))
        self.assertEqual(um._load_config().get("backup_fs_uuid"), "A")
        self.assertIn(um._archive_key(self.key), um.kept_archive_keys())

    def test_limited_search_does_not_hold_all_matches(self):
        class Row(dict):
            pass

        pending = weakref.WeakValueDictionary()

        def matches(*args):
            for index in range(3000):
                row = Row(key=str(index), mtime=f"{index // 2:04d}")
                pending[index] = row
                yield row
            self.assertLess(len(pending), 100, "Поиск сохранил весь архив до сортировки")

        with patch.object(archive, "_matches", matches):
            rows = archive.search_files(self.conn, ADMIN, str(self.root), archive.Query(), limit=3)
        self.assertEqual([r["key"] for r in rows], ["2998", "2999", "2996"])


if __name__ == "__main__":
    unittest.main()
