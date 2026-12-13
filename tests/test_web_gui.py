"""Помощники вкладки «Веб-панель» и снимка гнёзд без создания окна."""

import os
import sys
import threading
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.test_web_repositories import WebDb
from web.repositories import db, devices, staff, users

try:
    import gui as gui_mod
    _HAS_TK = True
except Exception:
    gui_mod = None
    _HAS_TK = False


@unittest.skipUnless(_HAS_TK, "tkinter is not installed in this environment")
class WebGuiHelpersTest(unittest.TestCase):
    def test_bay_states_from_workers(self):
        ports = [{"device_id": 12}, {"device_id": None}, {"device_id": "identity:sdc"}]
        workers = {
            12: {"device": "12", "state_raw": "copying", "percent": 46, "message": "x", "devname": "sdb"},
            "identity:sdc": {"device": "", "state_raw": "identifying", "percent": 0, "message": "", "devname": "sdc"},
        }
        states = gui_mod._bay_states(ports, workers)
        self.assertEqual([(s.no, s.device_id, s.state) for s in states],
                         [(1, 12, "copying"), (3, None, "identifying")])
        self.assertEqual((states[0].percent, states[0].label), (46, "12"))


@unittest.skipUnless(_HAS_TK, "tkinter is not installed in this environment")
class WebTabTest(WebDb):
    def setUp(self):
        super().setUp()
        app = self.app = gui_mod.App.__new__(gui_mod.App)
        app.root = mock.Mock()
        app._web = mock.Mock()
        app._web_status = mock.Mock()
        app._web_db_ready = True
        app._web_lifecycle = threading.Lock()
        app._reset_in_progress = False
        app.stop_event = threading.Event()
        app._web_users_tree = mock.Mock()
        app._web_users_tree.get_children.return_value = ()
        app._web_users_tree.insert.return_value = "row"
        app._web_users_tree.selection.return_value = ("row",)
        app._web_tab = "web"
        app.nb = mock.Mock()
        app.nb.index.return_value = 4
        app.nb.select.return_value = "web"
        app._last_tab = app.public_tab_index = 0
        app._unlock_in_progress = False
        app.tabs_unlocked = True
        app._animate_tab_switch = mock.Mock()
        app._refresh_web_users()
        self.uid = users.create(self.conn, "ivan", "Иван", "hash", {"view", "delete"}, False)

    def test_opening_tab_loads_web_changes(self):
        self.app._on_tab_changed(None)
        self.assertEqual([u.login for u in self.app._web_users.values()], ["ivan"])

    def test_panel_waits_for_updater_before_migrating_notes(self):
        app = self.app
        app._web_db_ready = False
        self.conn.executescript("""
            DROP TABLE file_notes;
            CREATE TABLE file_notes (path TEXT PRIMARY KEY, comment TEXT, keep INTEGER,
                                     updated_by TEXT, updated_at TEXT);
            INSERT INTO file_notes VALUES ('Device1/a.mp4', 'Иван', 1, 'admin', 'x');
        """)
        with mock.patch.object(gui_mod, "_get_exit_password", return_value=None), \
             mock.patch.object(gui_mod.threading, "Thread") as thread:
            with gui_mod.usb_monitor.operation_guard(exclusive=True):
                app._prepare_web()
                app._start_web()
                thread.assert_not_called()
                self.assertFalse(app._web_db_ready)
                _, retry = app.root.after.call_args.args
            retry()
            self.assertTrue(app._web_db_ready)
            self.assertEqual([user.login for user in app._web_users.values()], ["ivan"])
            self.assertEqual(gui_mod.usb_monitor.kept_archive_keys(),
                             {gui_mod.usb_monitor._archive_key("Device1/a.mp4")})
            thread.return_value.start.assert_called_once()

    def test_failed_migration_does_not_start_server(self):
        self.app._web_db_ready = False
        with mock.patch.object(db, "migrate", side_effect=gui_mod.sqlite3.OperationalError("db unavailable")), \
             mock.patch.object(gui_mod.threading, "Thread") as thread:
            self.app._prepare_web()
            self.app._start_web()
            thread.assert_not_called()
        self.assertIn("db unavailable", self.app._web_status.set.call_args.args[0])

    def test_manual_person_change_breaks_only_the_old_assignment(self):
        self.add_device(25)
        employee = staff.create(self.conn, "Прежний", "123", "Смена")
        devices.assign(self.conn, 25, employee)
        app = self.app
        app.edit_dev_id = mock.Mock()
        app.edit_dev_id.get.return_value = "25"
        app.edit_person = mock.Mock()
        app._device_label = mock.Mock(return_value="25")
        app._get_db = db.connect
        app._refresh_devices = app._refresh_search_filters = mock.Mock()
        with mock.patch.object(gui_mod, "messagebox"):
            app.edit_person.get.return_value = "Прежний"
            app._assign_person()
            self.assertEqual(devices.list_all(self.conn)[0].employee_id, employee)
            app.edit_person.get.return_value = "Новый"
            app._assign_person()
        staff.update(self.conn, employee, "Другое ФИО", "123", "Смена")
        device, = devices.list_all(self.conn)
        self.assertEqual((device.person, device.employee_id), ("Новый", None))

    def test_unlocking_tab_loads_web_changes(self):
        self.app.tabs_unlocked = False
        self.app._prompt_unlock = mock.Mock(return_value=True)
        self.app._on_tab_changed(None)
        self.assertEqual([u.login for u in self.app._web_users.values()], ["ivan"])

    def test_editor_reloads_current_permissions(self):
        self.app._refresh_web_users()
        users.update(self.conn, self.uid, permissions={"view"})
        self.app._web_user_dialog = mock.Mock()
        self.app._edit_selected_web_user()
        self.assertEqual(self.app._web_user_dialog.call_args.args[0].permissions, {"view"})

    def test_broken_config_keeps_listener_closed_and_reports_reason(self):
        with open(gui_mod.usb_monitor._CONFIG_PATH, "w") as stream:
            stream.write("{broken")
        with mock.patch.object(gui_mod.threading, "Thread") as thread, \
             mock.patch.object(gui_mod.web_tls, "ensure_self_signed", return_value=("cert", "key")):
            self.app._start_web()
            thread.call_args.kwargs["target"]()
        self.app._web.restart.assert_not_called()
        self.app._web.stop.assert_called_once()
        self.assertIn("config.json", self.app.root.after.call_args.args[-1])

    def test_reset_stops_panel_before_clearing_data(self):
        self.app.workers_data = {}
        self.app._reset_status_var = mock.Mock()

        def reset(**kwargs):
            self.app._web.stop.assert_called_once()
            return dict(devices=0, backups=0, entries=0)

        with mock.patch.object(gui_mod.messagebox, "askyesno", return_value=True), \
             mock.patch.object(gui_mod, "factory_reset", side_effect=reset) as action, \
             mock.patch.object(gui_mod.threading, "Thread") as thread:
            self.app._confirm_factory_reset()
            thread.call_args.kwargs["target"]()
            action.assert_called_once()


class WebPackagingTest(unittest.TestCase):
    """Без web/ на станции `import gui` падает, и апдейтер откатывает релиз."""

    def read(self, *parts):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(root, *parts), encoding="utf-8") as f:
            return f.read()

    def test_installer_copies_web_and_private_cert_dir(self):
        text = self.read("install_native.sh")
        self.assertIn('cp -r "$SRC_DIR/web" "$APP_DIR/web"', text)
        self.assertIn('install -d -m 700 "$APP_DIR/data/web"', text)

    def test_release_archive_contains_web(self):
        text = self.read(".github", "workflows", "release.yml")
        self.assertRegex(text, r"main\.py gui\.py usb_monitor\.py updater\.py web")


if __name__ == "__main__":
    unittest.main()
