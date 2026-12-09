"""Tests for OS-facing helpers in usb_monitor.py, with subprocess/ctypes
mocked out so they run on any Linux dev box without real USB hardware."""

import os
import sys
import json
import subprocess
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import usb_monitor as um


def _cp(stdout="", returncode=0):
    return subprocess.CompletedProcess(args=[], returncode=returncode, stdout=stdout, stderr="")


class SerialLookupLinuxTest(unittest.TestCase):
    def test_udevadm_id_serial(self):
        with mock.patch.object(um.subprocess, "run", return_value=_cp("ID_SERIAL=ABC123\n")):
            self.assertEqual(um._get_device_serial_linux("sda1"), "ABC123")

    def test_udevadm_id_serial_short_fallback(self):
        with mock.patch.object(um.subprocess, "run", return_value=_cp("ID_SERIAL_SHORT=XYZ\n")):
            self.assertEqual(um._get_device_serial_linux("sda1"), "XYZ")

    def test_falls_back_to_lsblk_when_udevadm_fails(self):
        lsblk_out = json.dumps({"blockdevices": [
            {"name": "sda", "children": [{"name": "sda1", "serial": "LSBLKSER"}]}
        ]})

        def fake_run(cmd, **kwargs):
            if cmd[0] == "udevadm":
                raise subprocess.CalledProcessError(1, cmd)
            if cmd[0] == "lsblk":
                return _cp(lsblk_out)
            raise AssertionError(f"unexpected command {cmd}")

        with mock.patch.object(um.subprocess, "run", side_effect=fake_run):
            self.assertEqual(um._get_device_serial_linux("sda1"), "LSBLKSER")

    def test_falls_back_to_by_id_symlink(self):
        def fake_run(cmd, **kwargs):
            raise subprocess.CalledProcessError(1, cmd)

        with mock.patch.object(um.subprocess, "run", side_effect=fake_run), \
             mock.patch.object(um.os, "listdir", return_value=["usb-Vendor_Model_SERIALX"]), \
             mock.patch.object(um.os.path, "realpath", return_value="/dev/sda1"):
            self.assertEqual(um._get_device_serial_linux("sda1"), "usb-Vendor_Model_SERIALX")

    def test_returns_none_when_every_lookup_fails(self):
        def fake_run(cmd, **kwargs):
            raise subprocess.CalledProcessError(1, cmd)

        with mock.patch.object(um.subprocess, "run", side_effect=fake_run), \
             mock.patch.object(um.os, "listdir", side_effect=OSError):
            self.assertIsNone(um._get_device_serial_linux("sda1"))


class DriveLabelLinuxTest(unittest.TestCase):
    def test_finds_label_for_matching_mountpoint(self):
        lsblk_out = json.dumps({"blockdevices": [
            {"name": "sda", "children": [
                {"name": "sda1", "label": "MYLABEL", "mountpoint": "/mnt/usb_backup/sda1"}
            ]}
        ]})
        with mock.patch.object(um.subprocess, "run", return_value=_cp(lsblk_out)):
            self.assertEqual(um._get_drive_label_linux("/mnt/usb_backup/sda1"), "MYLABEL")

    def test_no_match_returns_empty_string(self):
        with mock.patch.object(um.subprocess, "run", side_effect=OSError):
            self.assertEqual(um._get_drive_label_linux("/mnt/usb_backup/sda1"), "")


class PartitionDiscoveryTest(unittest.TestCase):
    def test_get_lsblk_partitions_uses_parse_tree(self):
        data = {"blockdevices": [
            {"name": "sda", "tran": "usb", "type": "disk",
             "children": [{"name": "sda1", "type": "part"}]}
        ]}
        with mock.patch.object(um.subprocess, "run", return_value=_cp(json.dumps(data))):
            self.assertEqual(um._get_lsblk_partitions(), {"sda1": None})

    def test_get_lsblk_partitions_returns_none_on_error(self):
        with mock.patch.object(um.subprocess, "run", side_effect=OSError):
            self.assertIsNone(um._get_lsblk_partitions())

    def test_get_sys_block_partitions_swallows_errors(self):
        with mock.patch.object(um.os, "listdir", side_effect=OSError):
            self.assertIsNone(um._get_sys_block_partitions())

    def test_get_linux_partitions_prefers_lsblk(self):
        with mock.patch.object(um, "_get_lsblk_partitions", return_value={"sda1": None}), \
             mock.patch.object(um, "_get_sys_block_partitions", return_value={"sdb1": None}):
            self.assertEqual(um._get_linux_partitions(), {"sda1": None})

    def test_get_linux_partitions_falls_back_to_sys_block(self):
        with mock.patch.object(um, "_get_lsblk_partitions", return_value={}), \
             mock.patch.object(um, "_get_sys_block_partitions", return_value={"sdb1": None}):
            self.assertEqual(um._get_linux_partitions(), {"sdb1": None})


class MountUnmountTest(unittest.TestCase):
    def test_mount_vfat_uses_station_timezone_by_default(self):
        for minutes in (300, 420, -210, 0):
            with self.subTest(minutes=minutes), tempfile.TemporaryDirectory() as mb:
                now = datetime(2026, 12, 9, 12, tzinfo=timezone(timedelta(minutes=minutes)))
                with mock.patch.dict(os.environ), \
                     mock.patch.object(um, "datetime") as clock, \
                     mock.patch.object(um, "MOUNT_BASE", mb), \
                     mock.patch.object(um, "_load_config", return_value={}), \
                     mock.patch.object(um, "_find_existing_mount", return_value=None), \
                     mock.patch.object(um.subprocess, "run", side_effect=[_cp("vfat\n"), _cp()]) as run:
                    os.environ.pop("USB_FAT_TIME_OFFSET_MINUTES", None)
                    clock.now.return_value.astimezone.return_value = now
                    target = um._mount_device("sda1")

                self.assertEqual(target, os.path.join(mb, "sda1"))
                self.assertEqual(run.call_args.args[0], [
                    "mount", "-t", "vfat", "-o", f"time_offset={minutes}", "/dev/sda1", target,
                ])

    def test_mount_does_not_change_archive_time_by_default(self):
        for protection in ("uuid", "uuid_unreadable", "path", "unreadable", "legacy_unavailable"):
            with self.subTest(protection=protection), tempfile.TemporaryDirectory() as mb:
                target = os.path.join(mb, "sda1")
                cfg = {
                    "uuid": {"backup_dest": "/media/archive", "backup_fs_uuid": "1234-ABCD"},
                    "uuid_unreadable": {"backup_dest": "/media/archive", "backup_fs_uuid": "1234-ABCD"},
                    "path": {"backup_dest": os.path.join(target, "archive")},
                    "unreadable": {"_config_unreadable": True},
                    "legacy_unavailable": {"backup_dest": os.path.join(mb, "other", "archive")},
                }[protection]
                outputs = [_cp("vfat\n")]
                if protection == "uuid":
                    outputs.append(_cp("1234-ABCD\n"))
                elif protection == "uuid_unreadable":
                    outputs.append(_cp())
                outputs.append(_cp())
                with mock.patch.dict(os.environ, {"USB_FAT_TIME_OFFSET_MINUTES": "auto"}), \
                     mock.patch.object(um, "MOUNT_BASE", mb), \
                     mock.patch.object(um, "_load_config", return_value=cfg), \
                     mock.patch.object(um, "_archive_path_allowed", return_value=False), \
                     mock.patch.object(um, "_find_existing_mount", return_value=None), \
                     mock.patch.object(um.subprocess, "run", side_effect=outputs) as run:
                    self.assertEqual(um._mount_device("sda1"), target)

                mounts = [call.args[0] for call in run.call_args_list if call.args[0][0] == "mount"]
                self.assertEqual(mounts, [["mount", "/dev/sda1", target]])
                self.assertEqual(run.call_count, len(outputs))

    def test_auto_mode_retries_plain_mount_if_offset_is_rejected(self):
        with tempfile.TemporaryDirectory() as mb:
            target = os.path.join(mb, "sda1")
            def fake_run(cmd, **kwargs):
                if cmd[0] == "blkid":
                    return _cp("vfat\n")
                if "-o" in cmd:
                    raise subprocess.CalledProcessError(32, cmd, stderr="unknown mount option")
                return _cp()

            with mock.patch.dict(os.environ, {"USB_FAT_TIME_OFFSET_MINUTES": "auto"}), \
                 mock.patch.object(um, "MOUNT_BASE", mb), \
                 mock.patch.object(um, "_load_config", return_value={}), \
                 mock.patch.object(um, "_find_existing_mount", return_value=None), \
                 mock.patch.object(um.subprocess, "run", side_effect=fake_run) as run:
                self.assertEqual(um._mount_device("sda1"), target)

            mounts = [call.args[0] for call in run.call_args_list if call.args[0][0] == "mount"]
            self.assertEqual(len(mounts), 2)
            self.assertIn("-o", mounts[0])
            self.assertEqual(mounts[1], ["mount", "/dev/sda1", target])

    def test_auto_mode_does_not_retry_on_a_drive_claimed_after_plain_mount(self):
        with tempfile.TemporaryDirectory() as mb:
            foreign = os.path.join(mb, "desktop", "sda1")
            def fake_run(cmd, **kwargs):
                if cmd[0] == "blkid":
                    return _cp("vfat\n")
                raise subprocess.CalledProcessError(32, cmd, stderr="mount failed")

            with mock.patch.dict(os.environ, {"USB_FAT_TIME_OFFSET_MINUTES": "auto"}), \
                 mock.patch.object(um, "MOUNT_BASE", mb), \
                 mock.patch.object(um, "_load_config", return_value={}), \
                 mock.patch.object(um, "_find_existing_mount", side_effect=[None, None, foreign]), \
                 mock.patch.object(um.os.path, "ismount", side_effect=lambda path: path == foreign), \
                 mock.patch.object(um.subprocess, "run", side_effect=fake_run) as run:
                self.assertIsNone(um._mount_device("sda1"))

            self.assertEqual([call.args[0][0] for call in run.call_args_list], ["blkid", "mount", "mount"])

    def test_mount_device_success(self):
        with tempfile.TemporaryDirectory() as mb:
            with mock.patch.dict(os.environ, {"USB_FAT_TIME_OFFSET_MINUTES": ""}), \
                 mock.patch.object(um, "MOUNT_BASE", mb), \
                 mock.patch.object(um.subprocess, "run", return_value=_cp()) as run:
                mp = um._mount_device("sda1")
            self.assertEqual(mp, os.path.join(mb, "sda1"))
            self.assertEqual(run.call_args_list[0].args[0], ["mount", "/dev/sda1", mp])
            run.assert_called_once()

    def test_mount_vfat_applies_configured_file_time_offset(self):
        for minutes in (420, -210, 0):
            with self.subTest(minutes=minutes), tempfile.TemporaryDirectory() as mb:
                target = os.path.join(mb, "sda1")
                with mock.patch.dict(os.environ, {"USB_FAT_TIME_OFFSET_MINUTES": str(minutes)}), \
                     mock.patch.object(um, "MOUNT_BASE", mb), \
                     mock.patch.object(um, "_find_existing_mount", return_value=None), \
                     mock.patch.object(um.subprocess, "run", side_effect=[_cp("vfat\n"), _cp()]) as run:
                    self.assertEqual(um._mount_device("sda1"), target)

                mounts = [call.args[0] for call in run.call_args_list if call.args[0][0] == "mount"]
                self.assertEqual(mounts, [
                    ["mount", "-t", "vfat", "-o", f"time_offset={minutes}", "/dev/sda1", target],
                ])

    def test_invalid_fat_offset_does_not_prevent_mounting(self):
        for value in ("UTC+7", "1441"):
            with self.subTest(value=value), tempfile.TemporaryDirectory() as mb:
                with mock.patch.dict(os.environ, {"USB_FAT_TIME_OFFSET_MINUTES": value}), \
                     mock.patch.object(um, "MOUNT_BASE", mb), \
                     mock.patch.object(um.subprocess, "run", return_value=_cp()) as run:
                    mp = um._mount_device("sda1")
                self.assertEqual(mp, os.path.join(mb, "sda1"))
                self.assertEqual([call.args[0] for call in run.call_args_list], [["mount", "/dev/sda1", mp]])

    def test_mount_with_fat_offset_does_not_mount_a_drive_claimed_during_probe(self):
        with tempfile.TemporaryDirectory() as mb:
            foreign = os.path.join(mb, "desktop", "sda1")
            with mock.patch.dict(os.environ, {"USB_FAT_TIME_OFFSET_MINUTES": "420"}), \
                 mock.patch.object(um, "MOUNT_BASE", mb), \
                 mock.patch.object(um, "_find_existing_mount", return_value=foreign), \
                 mock.patch.object(um.os.path, "ismount", side_effect=lambda path: path == foreign), \
                 mock.patch.object(um.subprocess, "run", return_value=_cp("vfat\n")) as run:
                self.assertIsNone(um._mount_device("sda1"))
            self.assertEqual([call.args[0][0] for call in run.call_args_list], ["blkid"])

    def test_mount_device_falls_back_to_blkid_fstype(self):
        with tempfile.TemporaryDirectory() as mb:
            def fake_run(cmd, **kwargs):
                if cmd[0] == "mount" and "-t" not in cmd:
                    raise subprocess.CalledProcessError(1, cmd, stderr="wrong fs type")
                if cmd[0] == "blkid":
                    return _cp("exfat\n")
                if cmd[0] == "mount" and "-t" in cmd:
                    return _cp()
                raise AssertionError(f"unexpected command {cmd}")

            with mock.patch.dict(os.environ, {"USB_FAT_TIME_OFFSET_MINUTES": "420"}), \
                 mock.patch.object(um, "MOUNT_BASE", mb), \
                 mock.patch.object(um, "_find_existing_mount", return_value=None), \
                 mock.patch.object(um.subprocess, "run", side_effect=fake_run) as run:
                mp = um._mount_device("sda1")
            self.assertEqual(mp, os.path.join(mb, "sda1"))
            mounts = [call.args[0] for call in run.call_args_list if call.args[0][0] == "mount"]
            self.assertEqual(mounts, [
                ["mount", "/dev/sda1", mp],
                ["mount", "-t", "exfat", "/dev/sda1", mp],
            ])

    def test_mount_device_total_failure_returns_none(self):
        with tempfile.TemporaryDirectory() as mb:
            def fake_run(cmd, **kwargs):
                raise subprocess.CalledProcessError(1, cmd, stderr="no medium found")

            with mock.patch.dict(os.environ, {"USB_FAT_TIME_OFFSET_MINUTES": ""}), \
                 mock.patch.object(um, "MOUNT_BASE", mb), \
                 mock.patch.object(um.subprocess, "run", side_effect=fake_run):
                self.assertIsNone(um._mount_device("sda1"))

    def test_unmount_removes_dir_on_success(self):
        with tempfile.TemporaryDirectory() as base:
            mp = os.path.join(base, "mnt")
            os.makedirs(mp)
            with mock.patch.object(um.subprocess, "run", return_value=_cp()):
                um._unmount(mp)
            self.assertFalse(os.path.exists(mp))

    def test_unmount_swallows_errors(self):
        with mock.patch.object(um.subprocess, "run", side_effect=OSError):
            um._unmount("/nonexistent/path")  # must not raise


class ExistingMountReuseTest(unittest.TestCase):
    """The desktop auto-mounter and the app must never hold two concurrent
    read-write mounts of the same FAT/exFAT stick — that corrupts it (0 B,
    refuses to remount). These helpers let the app reuse the system's mount."""

    _PROC = ("/dev/sda1 / ext4 rw,relatime 0 0\n"
             "/dev/sdc1 /run/user/1000/media/My\\040A3 vfat rw,nosuid 0 0\n")

    def test_find_existing_mount_returns_system_mountpoint(self):
        with mock.patch("builtins.open", mock.mock_open(read_data=self._PROC)):
            # octal-escaped space in the mountpoint is decoded
            self.assertEqual(um._find_existing_mount("sdc1"),
                             "/run/user/1000/media/My A3")

    def test_find_existing_mount_none_when_not_mounted(self):
        with mock.patch("builtins.open", mock.mock_open(read_data=self._PROC)):
            self.assertIsNone(um._find_existing_mount("sdd1"))

    def test_find_existing_mount_swallows_missing_proc(self):
        with mock.patch("builtins.open", side_effect=OSError):
            self.assertIsNone(um._find_existing_mount("sdc1"))

    def test_is_own_mount(self):
        with mock.patch.object(um, "MOUNT_BASE", "/mnt/usb_backup"):
            self.assertTrue(um._is_own_mount("/mnt/usb_backup/sdc1"))
            self.assertFalse(um._is_own_mount("/run/user/1000/media/A3"))
            self.assertFalse(um._is_own_mount(None))

    def test_wait_returns_mount_as_soon_as_it_appears(self):
        with mock.patch.object(um, "_find_existing_mount", return_value="/run/user/1000/media/A3"), \
             mock.patch.object(um.os.path, "ismount", return_value=True):
            self.assertEqual(um._wait_for_system_mount("sdc1", 10),
                             "/run/user/1000/media/A3")

    def test_wait_times_out_to_none(self):
        with mock.patch.object(um, "_find_existing_mount", return_value=None):
            # timeout=0 → checks once and returns without sleeping
            self.assertIsNone(um._wait_for_system_mount("sdc1", 0))


@unittest.skipIf(sys.platform == "win32", "Проверка отсутствующего Windows API")
class WindowsFallbackTest(unittest.TestCase):
    """These helpers are only meaningful on Windows; on Linux ctypes.windll
    does not exist, exercising the except-branch fallback they ship for
    exactly that situation."""

    def test_get_removable_drives_is_empty_on_non_windows(self):
        self.assertEqual(um.get_removable_drives(), set())

    def test_get_device_serial_windows_fallback(self):
        self.assertEqual(um._get_device_serial_windows("E"), "WIN_E")

    def test_get_drive_label_windows_fallback(self):
        self.assertEqual(um.get_drive_label_windows("E"), "")


if __name__ == "__main__":
    unittest.main(verbosity=2)
