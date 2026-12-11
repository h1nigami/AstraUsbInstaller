"""Отпускание регистратора с шины после копирования."""
import os
import tempfile
import unittest

import usb_monitor as um

C = ":" if os.name != "nt" else "_"  # в Windows двоеточие в имени папки запрещено


def _fake_sys(root, partitions=("sdb1",)):
    """Дерево /sys: хаб 1-1, регистратор 1-1.2, диск sdb с разделами."""
    usb = os.path.join(root, "devices", "usb1", "1-1", "1-1.2")
    disk = os.path.join(usb, f"1-1.2{C}1.0", "host3", f"target3{C}0{C}0", f"3{C}0{C}0{C}0", "block", "sdb")
    for name in partitions:
        os.makedirs(os.path.join(disk, name))
    for path in (os.path.join(root, "devices", "usb1", "1-1"), usb):
        for attr, value in (("idVendor", "abcd"), ("authorized", "1")):
            with open(os.path.join(path, attr), "w") as f:
                f.write(value + "\n")
    with open(os.path.join(usb, f"1-1.2{C}1.0", "authorized"), "w") as f:
        f.write("1\n")
    return usb, disk


class ReleaseTest(unittest.TestCase):
    def test_usb_device_dir_is_nearest_usb_device(self):
        with tempfile.TemporaryDirectory() as root:
            usb, disk = _fake_sys(root)
            self.assertEqual(um._usb_device_dir(os.path.join(disk, "sdb1")), usb)
            self.assertIsNone(um._usb_device_dir(os.path.join(root, "devices", "pci0", "sda")))

    def test_usb_device_dir_stops_at_filesystem_root(self):
        # На Windows корень диска — свой же родитель; подъём не должен зациклиться.
        with tempfile.TemporaryDirectory() as root:
            self.assertIsNone(um._usb_device_dir(os.path.join(root, "a", "b")))

    def test_release_deauthorizes_recorder(self):
        with tempfile.TemporaryDirectory() as root:
            usb, disk = _fake_sys(root)
            self.assertEqual(um._release_usb(os.path.join(disk, "sdb1")), usb)
            with open(os.path.join(usb, "authorized")) as f:
                self.assertEqual(f.read().strip(), "0")
            self.assertEqual(um._pulled({"usb:1-1.2": usb}), [])

    def test_disk_with_two_partitions_is_kept(self):
        with tempfile.TemporaryDirectory() as root:
            usb, disk = _fake_sys(root, ("sdb1", "sdb2"))
            self.assertIsNone(um._release_usb(os.path.join(disk, "sdb1")))
            with open(os.path.join(usb, "authorized")) as f:
                self.assertEqual(f.read().strip(), "1")

    def test_pulled_when_dir_gone_or_reauthorized(self):
        with tempfile.TemporaryDirectory() as root:
            usb, disk = _fake_sys(root)
            um._release_usb(os.path.join(disk, "sdb1"))
            gone = os.path.join(root, "devices", "usb1", "1-1", "1-1.3")
            self.assertEqual(um._pulled({"a": usb, "b": gone}), ["b"])
            with open(os.path.join(usb, "authorized"), "w") as f:
                f.write("1\n")  # хаб сбросил порт, регистратор вернулся сам
            self.assertEqual(um._pulled({"a": usb}), ["a"])


if __name__ == "__main__":
    unittest.main()


class ReleasedInMonitorTest(unittest.TestCase):
    def test_released_recorder_tile_waits_for_physical_pull(self):
        import queue
        import shutil
        import threading
        from concurrent.futures import Future
        from unittest import mock

        stop, tick, q = threading.Event(), [0], queue.Queue()
        with tempfile.TemporaryDirectory() as root:
            usb = os.path.join(root, "1-1.2")
            os.makedirs(usb)
            with open(os.path.join(usb, "authorized"), "w") as f:
                f.write("0")

            def submit(executor, dev, *args):
                future = Future()
                future.set_result(None)
                return future

            def sleep(interval):
                tick[0] += 1
                if tick[0] == 1:
                    um._released["sdb1"] = usb  # воркер закончил и отпустил регистратор
                if tick[0] == 4:
                    shutil.rmtree(usb)  # оператор вынул регистратор
                if tick[0] == 6:
                    stop.set()

            parts = lambda: {"sdb1": None, "sdc1": None} if tick[0] < 1 else {"sdc1": None}
            with mock.patch.object(um.platform, "system", return_value="Linux"), \
                 mock.patch.object(um, "_init_db"), \
                 mock.patch.object(um, "_config_backup_dest", return_value=None), \
                 mock.patch.object(um, "get_dest_base", return_value=root), \
                 mock.patch.object(um, "MOUNT_BASE", root), \
                 mock.patch.object(um, "_get_filesystem_uuid", return_value=None), \
                 mock.patch.object(um, "_cleanup_dead_mounts"), \
                 mock.patch.object(um, "_get_linux_partitions", side_effect=parts), \
                 mock.patch.object(um, "_make_submit_fn", return_value=submit), \
                 mock.patch.object(um.time, "sleep", side_effect=sleep):
                um.monitor_usb(stop_event=stop, progress_queue=q)

        removed = [item[1] for item in list(q.queue) if item[0] == "_removed_"]
        self.assertEqual(removed, ["usb:1-1.2"], "плитку гасит только физическое извлечение")
        self.assertEqual(um._released, {})
