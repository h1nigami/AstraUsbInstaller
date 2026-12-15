"""Automated regression tests for usb_monitor core logic.

Pure stdlib (unittest) so they run without pytest or a GUI/X11 display:

    python3 -m unittest discover -s tests -v
    python3 tests/test_usb_monitor.py
"""

import errno
import os
import sys
import time
import tempfile
import unittest
from datetime import datetime
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import usb_monitor as um


class FormatHelpersTest(unittest.TestCase):
    def test_format_size_units(self):
        self.assertEqual(um._format_size(0), "0.0 Б")
        self.assertEqual(um._format_size(512), "512.0 Б")
        self.assertEqual(um._format_size(1024), "1.0 КБ")
        self.assertEqual(um._format_size(1024 ** 2), "1.0 МБ")
        self.assertEqual(um._format_size(1024 ** 3), "1.0 ГБ")

    def test_format_time(self):
        self.assertEqual(um._format_time(0), "0:00")
        self.assertEqual(um._format_time(65), "1:05")
        self.assertEqual(um._format_time(3661), "1:01:01")


class FilterDateTest(unittest.TestCase):
    """Regression for the search date-filter separator bug.

    started_at is stored via datetime.isoformat() ('T' separator). The filter
    must use the same separator or the upper-bound comparison wrongly excludes
    same-day backups (space 0x20 sorts before 'T' 0x54).
    """

    def test_uses_T_separator(self):
        self.assertEqual(
            um.format_filter_dt("2026", "06", "30", "15", "00", "59"),
            "2026-06-30T15:00:59",
        )

    def test_same_day_backup_within_range(self):
        stored = datetime(2026, 6, 30, 10, 0, 0).isoformat()  # how the DB stores it
        dt_from = um.format_filter_dt("2026", "06", "29", "15", "00", "00")
        dt_to = um.format_filter_dt("2026", "06", "30", "15", "00", "59")
        # Lexicographic comparison is exactly what the SQL WHERE clause does.
        self.assertTrue(stored >= dt_from)
        self.assertTrue(stored <= dt_to, "same-day backup must fall inside the range")

    def test_backup_after_upper_bound_excluded(self):
        stored = datetime(2026, 6, 30, 20, 0, 0).isoformat()
        dt_to = um.format_filter_dt("2026", "06", "30", "15", "00", "59")
        self.assertFalse(stored <= dt_to)


class LsblkParseTest(unittest.TestCase):
    def test_usb_disk_with_partitions_not_duplicated(self):
        data = {"blockdevices": [
            {"name": "sda", "tran": "usb", "type": "disk", "children": [
                {"name": "sda1", "type": "part"},
                {"name": "sda2", "type": "part"},
            ]}
        ]}
        self.assertEqual(um._parse_lsblk_tree(data), {"sda1": None, "sda2": None})

    def test_usb_whole_disk_no_partitions(self):
        data = {"blockdevices": [
            {"name": "sdb", "tran": "usb", "type": "disk"}
        ]}
        self.assertEqual(um._parse_lsblk_tree(data), {"sdb": None})

    def test_non_usb_disk_ignored(self):
        data = {"blockdevices": [
            {"name": "nvme0n1", "tran": "nvme", "type": "disk", "children": [
                {"name": "nvme0n1p1", "type": "part"},
            ]}
        ]}
        self.assertEqual(um._parse_lsblk_tree(data), {})

    def test_usb_whole_disk_with_non_partition_child(self):
        # Whole-disk container (e.g. LUKS) — no partition table, child is not
        # a 'part'. The disk itself must still be returned (mountable target).
        data = {"blockdevices": [
            {"name": "sdd", "tran": "usb", "type": "disk", "children": [
                {"name": "sdd_crypt", "type": "crypt"},
            ]}
        ]}
        self.assertEqual(um._parse_lsblk_tree(data), {"sdd": None})

    def test_partition_inherits_usb_from_parent(self):
        # Some lsblk versions only set tran on the disk, not the partition.
        data = {"blockdevices": [
            {"name": "sdc", "tran": "usb", "type": "disk", "children": [
                {"name": "sdc1", "type": "part", "tran": None},
            ]}
        ]}
        self.assertEqual(um._parse_lsblk_tree(data), {"sdc1": None})

    def test_mountpoint_extracted_when_present(self):
        data = {"blockdevices": [
            {"name": "sda", "tran": "usb", "type": "disk", "children": [
                {"name": "sda1", "type": "part", "mountpoint": "/run/user/1000/media/USB"},
            ]}
        ]}
        self.assertEqual(um._parse_lsblk_tree(data), {"sda1": "/run/user/1000/media/USB"})


class ScanDriveTest(unittest.TestCase):
    def test_scan_skips_old_service_id_files(self):
        with tempfile.TemporaryDirectory() as d:
            with open(os.path.join(d, "a.txt"), "wb") as f:
                f.write(b"x" * 100)
            with open(os.path.join(d, ".astra_id"), "w") as f:
                f.write("5\n")
            with open(os.path.join(d, ".bestcam_id"), "w") as f:
                f.write("BCU-01-0001\n")
            total_files, total_bytes = um._scan_drive(d)
            self.assertEqual(total_files, 1)
            self.assertEqual(total_bytes, 100)


class CopyAndDeleteTest(unittest.TestCase):
    @mock.patch.object(um, "_require_archive_device", new=lambda device: None)
    def _copy(self, src, dst):
        return um._copy_files(src, dst, "20260630_120000", 1, 0, 0,
                              None, None, time.time())

    def test_copy_files_reports_backed_up_paths(self):
        with tempfile.TemporaryDirectory() as src, tempfile.TemporaryDirectory() as dst:
            f1 = os.path.join(src, "video.mp4")
            with open(f1, "wb") as f:
                f.write(b"data")
            with open(os.path.join(src, ".astra_id"), "w") as f:
                f.write("1\n")
            with open(os.path.join(src, ".bestcam_id"), "w") as f:
                f.write("BCU-01-0001\n")
            copied_files, copied_bytes, backed_up, failed = self._copy(src, dst)
            self.assertEqual(copied_files, 1)
            self.assertEqual(copied_bytes, 4)
            self.assertEqual(failed, 0)
            self.assertIn(f1, backed_up)
            self.assertTrue(os.path.exists(os.path.join(dst, "video.mp4")))
            self.assertFalse(os.path.exists(os.path.join(dst, ".astra_id")))
            self.assertFalse(os.path.exists(os.path.join(dst, ".bestcam_id")))

    def test_copied_video_keeps_recording_time(self):
        # Архив, поиск и панель показывают дату файла: это должна быть дата записи, а не копирования.
        with tempfile.TemporaryDirectory() as src, tempfile.TemporaryDirectory() as dst:
            recorded = datetime(2026, 11, 3, 14, 25, 7).timestamp()
            for name, data in (("DCIM/a.mp4", b"v1"), ("b.mp4", b"v1")):
                path = os.path.join(src, name)
                os.makedirs(os.path.dirname(path), exist_ok=True)
                with open(path, "wb") as f:
                    f.write(data)
                os.utime(path, (recorded, recorded))
            with open(os.path.join(dst, "b.mp4"), "wb") as f:
                f.write(b"old")  # Изменённый файл копируется под новым именем.
            self._copy(src, dst)
            copies = [os.path.join(dst, "DCIM", "a.mp4"), os.path.join(dst, "b_20260630_120000.mp4")]
            self.assertEqual([os.path.getmtime(p) for p in copies], [recorded, recorded])

    def test_identical_file_counts_as_backed_up(self):
        with tempfile.TemporaryDirectory() as src, tempfile.TemporaryDirectory() as dst:
            f1 = os.path.join(src, "clip.mov")
            with open(f1, "wb") as f:
                f.write(b"same")
            # First pass copies it.
            self._copy(src, dst)
            # Second pass: identical (size+mtime) -> skipped but still "backed up".
            copied_files, _bytes, backed_up, _failed = self._copy(src, dst)
            self.assertEqual(copied_files, 0)
            self.assertIn(f1, backed_up)

    def test_delete_source_videos_only_allowed(self):
        with tempfile.TemporaryDirectory() as src:
            ok = os.path.join(src, "ok.mp4")
            failed = os.path.join(src, "failed.mp4")
            photo = os.path.join(src, "keep.jpg")
            for p in (ok, failed, photo):
                with open(p, "wb") as f:
                    f.write(b"x")
            # Simulate: only `ok` was successfully backed up.
            deleted = um._delete_source_videos(src, allowed={ok})
            self.assertEqual(deleted, 1)
            self.assertFalse(os.path.exists(ok), "backed-up video should be removed")
            self.assertTrue(os.path.exists(failed), "un-backed-up video MUST be preserved")
            self.assertTrue(os.path.exists(photo), "non-video must never be touched")

    def test_failed_copy_video_is_preserved(self):
        """End-to-end: a video that fails to copy is not deleted from source."""
        with tempfile.TemporaryDirectory() as src, tempfile.TemporaryDirectory() as dst:
            good = os.path.join(src, "good.mp4")
            bad = os.path.join(src, "bad.mp4")
            with open(good, "wb") as f:
                f.write(b"good")
            with open(bad, "wb") as f:
                f.write(b"bad")

            real_copy = um._copy_archive_file

            def flaky_copy(s, d, *a, **kw):
                if os.path.basename(s) == "bad.mp4":
                    raise OSError("simulated copy failure")
                return real_copy(s, d, *a, **kw)

            with mock.patch.object(um, "_copy_archive_file", side_effect=flaky_copy):
                _cf, _cb, backed_up, failed = self._copy(src, dst)

            um._delete_source_videos(src, backed_up)
            # good was copied -> eligible for deletion; bad failed -> preserved.
            self.assertEqual(failed, 1, "the failed copy must be counted, not swallowed")
            self.assertNotIn(bad, backed_up)
            self.assertTrue(os.path.exists(bad), "failed-copy video must survive")
            self.assertFalse(os.path.exists(good), "successfully backed-up video is deleted")


if __name__ == "__main__":
    unittest.main(verbosity=2)


@mock.patch.object(um, "_require_archive_device", new=lambda device: None)
class BusResetTest(unittest.TestCase):
    """Хаб сбрасывает соседние порты при выдёргивании устройства, и ядро
    отдаёт ошибку ввода-вывода на каждом чтении. Молотить по всей карте в
    таком состоянии бессмысленно — надо быстро остановиться и сказать это."""

    def _card(self, root, count):
        os.makedirs(os.path.join(root, "DCIM"), exist_ok=True)
        names = []
        for i in range(count):
            path = os.path.join(root, "DCIM", f"A11_7_000_2026091812000{i}_000{i}.mp4")
            with open(path, "wb") as f:
                f.write(b"x" * 16)
            names.append(path)
        return names

    def _copy_with_failures(self, src, dst, failing):
        """failing(path) -> True, если чтение этого файла падает как при сбросе."""
        real_copy = um._copy_archive_file

        def fake_copy2(a, b, *args, **kwargs):
            if failing(a):
                raise OSError(errno.EIO, "Input/output error")
            return real_copy(a, b, *args, **kwargs)

        with mock.patch.object(um, "_copy_archive_file", fake_copy2):
            return um._copy_files(src, dst, "20260918_120000", 1, 0, 0,
                                  None, None, time.time())

    def test_device_lost_aborts_instead_of_grinding(self):
        with tempfile.TemporaryDirectory() as src, tempfile.TemporaryDirectory() as dst:
            self._card(src, 40)
            with self.assertRaises(um.DeviceLost):
                self._copy_with_failures(src, dst, lambda p: True)

    def test_single_bad_file_does_not_abort(self):
        with tempfile.TemporaryDirectory() as src, tempfile.TemporaryDirectory() as dst:
            self._card(src, 10)
            attempts = []

            def fail_fourth(path):
                # Порядок обхода каталога зависит от файловой системы.
                attempts.append(path)
                return len(attempts) == 4

            copied, _bytes, backed_up, failed = self._copy_with_failures(
                src, dst, fail_fourth)
            self.assertEqual(failed, 1, "один сбойный файл — не повод бросать карту")
            self.assertEqual(copied, 9)
            self.assertNotIn(attempts[3], backed_up, "несостоявшаяся копия не должна удаляться")


@mock.patch.object(um, "_require_archive_device", new=lambda device: None)
class SourceGoneTest(BusResetTest):
    """Выдернутый носитель даёт не ошибку ввода-вывода, а «нет такого файла»:
    точка монтирования пустеет. Перебирать после этого всю карту незачем."""

    def test_pulled_card_aborts(self):
        with tempfile.TemporaryDirectory() as src, tempfile.TemporaryDirectory() as dst:
            self._card(src, 30)
            dcim = os.path.join(src, "DCIM")
            state = {"n": 0}
            real_copy = um._copy_archive_file

            def fake_copy2(a, b, *args, **kwargs):
                state["n"] += 1
                if state["n"] <= 2:
                    return real_copy(a, b, *args, **kwargs)
                # Карту выдернули: точка монтирования опустела, и дальше
                # каждый файл отвечает «нет такого файла».
                if os.path.isdir(dcim):
                    um.shutil.rmtree(dcim)
                raise FileNotFoundError(errno.ENOENT, "No such file or directory", a)

            with mock.patch.object(um, "_copy_archive_file", fake_copy2):
                with self.assertRaises(um.DeviceLost):
                    um._copy_files(src, dst, "20260918_120000", 1, 0, 0,
                                   None, None, time.time())

    def test_card_lost_on_last_files_is_still_lost(self):
        # Хаб моргнул, когда оставалось меньше IO_ERRORS_TO_GIVE_UP файлов:
        # это тоже потеря карты, а не «не скопировано N файлов».
        with tempfile.TemporaryDirectory() as src, tempfile.TemporaryDirectory() as dst:
            self._card(src, 3)
            dcim = os.path.join(src, "DCIM")
            state = {"n": 0}
            real_copy = um._copy_archive_file

            def fake_copy2(a, b, *args, **kwargs):
                state["n"] += 1
                if state["n"] == 1:
                    return real_copy(a, b, *args, **kwargs)
                if os.path.isdir(dcim):
                    um.shutil.rmtree(dcim)
                raise OSError(errno.EIO, "Input/output error")

            with mock.patch.object(um, "_copy_archive_file", fake_copy2):
                with self.assertRaises(um.DeviceLost):
                    um._copy_files(src, dst, "20260918_120000", 1, 0, 0,
                                   None, None, time.time())

    def test_mixed_errors_after_bus_reset_mean_lost_card(self):
        # Так было на стенде: «ввод-вывод», «нет файла», «ввод-вывод», а каталог
        # мёртвой карты ещё читается из кэша. Ошибка не должна обнулить счёт.
        with tempfile.TemporaryDirectory() as src, tempfile.TemporaryDirectory() as dst:
            names = self._card(src, 4)
            state = {"n": 0}
            real_copy = um._copy_archive_file

            def fake_copy2(a, b, *args, **kwargs):
                state["n"] += 1
                if state["n"] == 1:
                    return real_copy(a, b, *args, **kwargs)
                if state["n"] == 3:
                    raise FileNotFoundError(errno.ENOENT, "No such file or directory", a)
                raise OSError(errno.EIO, "Input/output error")

            with mock.patch.object(um, "_copy_archive_file", fake_copy2):
                with self.assertRaises(um.DeviceLost):
                    um._copy_files(src, dst, "20260918_120000", 1, 0, 0,
                                   None, None, time.time())

    def test_missing_single_file_does_not_abort(self):
        with tempfile.TemporaryDirectory() as src, tempfile.TemporaryDirectory() as dst:
            names = self._card(src, 10)
            attempts = []
            real_copy = um._copy_archive_file

            def remove_last(source, target):
                attempts.append(source)
                if len(attempts) == len(names):
                    os.unlink(source)
                return real_copy(source, target)

            with mock.patch.object(um, "_copy_archive_file", remove_last):
                copied, _bytes, backed, failed = um._copy_files(
                    src, dst, "20260918_120000", 1, 0, 0, None, None, time.time())
            self.assertEqual(failed, 1, "пропавший файл при живой карте — не потеря носителя")
            self.assertEqual(copied, 9)
            self.assertEqual(backed, set(names) - {attempts[-1]})

    def test_io_error_on_last_read_still_signals_device_loss(self):
        with tempfile.TemporaryDirectory() as src, tempfile.TemporaryDirectory() as dst:
            names = self._card(src, 1)
            with self.assertRaises(um.DeviceLost):
                self._copy_with_failures(src, dst, lambda _path: True)
            self.assertTrue(os.path.isfile(names[0]))


class CardReturnTest(unittest.TestCase):
    """Карту сбросило шиной — воркер ждёт её возвращения и продолжает работу,
    а второй воркер на ту же карту не поднимается."""

    def setUp(self):
        um._awaiting_cards.clear()
        self.addCleanup(um._awaiting_cards.clear)

    def test_awaited_card_is_not_picked_up_twice(self):
        um._await_card_register("C23E-1A23", 60)
        self.assertTrue(um._card_is_awaited("C23E-1A23"))
        self.assertFalse(um._card_is_awaited("DFDD-190B"))

    def test_expired_wait_releases_card(self):
        um._await_card_register("C23E-1A23", 60)
        um._awaiting_cards["C23E-1A23"] = time.time() - 1
        self.assertFalse(um._card_is_awaited("C23E-1A23"), "просроченное ожидание не держит карту")
        self.assertNotIn("C23E-1A23", um._awaiting_cards)

    def test_card_without_uuid_is_never_awaited(self):
        um._await_card_register(None, 60)
        self.assertFalse(um._card_is_awaited(None))
        self.assertEqual(um._awaiting_cards, {})

    def test_wait_returns_new_devname_of_same_card(self):
        with mock.patch.object(um, "_get_linux_partitions", lambda: {"sdf": None, "sdg": None}), \
             mock.patch.object(um, "_get_filesystem_uuid",
                               lambda dev: "C23E-1A23" if dev == "/dev/sdg" else "OTHER"):
            self.assertEqual(um._wait_for_card("C23E-1A23", timeout=5), "sdg")

    def test_wait_gives_up_when_card_does_not_return(self):
        with mock.patch.object(um, "_get_linux_partitions", lambda: {}), \
             mock.patch.object(um, "_get_filesystem_uuid", lambda dev: None):
            self.assertIsNone(um._wait_for_card("C23E-1A23", timeout=0.1))


@mock.patch.object(um, "_require_archive_device", new=lambda device: None)
class SafeRemovalTest(unittest.TestCase):
    """Кнопка безопасного извлечения: копирование встаёт между файлами,
    начатый файл дописывается целиком, обрывков в архиве не остаётся."""

    def tearDown(self):
        um.set_safe_removal(False)

    def test_copying_stops_between_files(self):
        with tempfile.TemporaryDirectory() as src, tempfile.TemporaryDirectory() as dst:
            for i in range(6):
                with open(os.path.join(src, f"clip{i}.mp4"), "wb") as f:
                    f.write(b"x" * 8)
            real_copy = um._copy_archive_file
            done = {"n": 0}

            def fake_copy2(a, b, *args, **kwargs):
                done["n"] += 1
                if done["n"] == 2:
                    um.set_safe_removal(True)   # оператор нажал кнопку
                return real_copy(a, b, *args, **kwargs)

            with mock.patch.object(um, "_copy_archive_file", fake_copy2):
                copied, _bytes, backed_up, failed = um._copy_files(
                    src, dst, "20260918_120000", 1, 0, 0, None, None, time.time())

            self.assertEqual(failed, 0, "остановка — не отказ")
            self.assertEqual(copied, 2, "копирование встало сразу после текущего файла")
            self.assertEqual(len(backed_up), 2)
            for path in backed_up:
                name = os.path.basename(path)
                self.assertEqual(os.path.getsize(os.path.join(dst, name)), 8,
                                 "файл дописан целиком")

    def test_flag_is_off_by_default(self):
        self.assertFalse(um.safe_removal_active())
