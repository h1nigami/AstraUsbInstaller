import os
import sys
import usb_monitor
import platform
import queue
import re
import shutil
import sqlite3
import ssl
import subprocess
import time
import threading
import traceback
import tkinter as tk
from contextlib import closing
from tkinter import ttk, messagebox, simpledialog, filedialog
from datetime import datetime, timedelta

from usb_monitor import monitor_usb, DB_PATH, _init_db, DEST_BASE, get_dest_base, ensure_dest_marker, describe_dest_path, VIDEO_EXTS, cleanup_old_backup_videos, _format_size, _friendly_device_label, _short_device_label, format_filter_dt, read_version, touch_copying_marker, factory_reset, export_logs, update_log_location, set_offline_hold, _get_linux_partitions, _mount_device, _unmount, _is_dest_path, get_removable_drives
from usb_monitor import _archive_path_allowed, _copy_archive_file, _log_once, dest_available
import updater

from usb_monitor import IMAGE_EXTS, DOC_EXTS
from web import tls as web_tls
from web.models.bay import BayState
from web.models.user import PERMISSIONS, User
from web.repositories import db as web_db
from web.server import WebPanel
from web.services import Denied as WebDenied, Invalid as WebInvalid
from web.services import audit as web_audit, auth as web_auth, bays as web_bays, settings as web_settings
from web.services import users as web_users

try:
    from PIL import Image, ImageTk as _ImageTk
    _HAVE_PIL = True
except ImportError:
    _HAVE_PIL = False

POLL_MS = 200
MAX_BAY_COUNT = 12
# Сколько плитка ждёт возвращения устройства, прежде чем погаснуть.
# Фиксированный срок тут не работает: после сбоя шины карты возвращаются
# кто через десять секунд, кто через минуту — станция успевает опознать их
# только по очереди. Поэтому основной признак другой: пока идёт опознание,
# карты ещё едут и плитки держатся. Сроки ниже — только границы.
DETACH_GRACE_PULLED = 5    # опознавать некого, карту просто вынули
DETACH_GRACE_MAX = 150     # потолок, чтобы плитка не висела вечно
# Сколько плитка соседа, пропавшего посреди работы, держит прежний вид.
# Хаб сбрасывает порт на несколько секунд, и серая плитка выглядела бы миганием.
DETACH_QUIET = 15
_QUIET_STATES = ("scanning", "copying")
_SHOWN_KEYS = ("state", "progress", "percent", "files", "size", "message")
CONFIG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "config.json")


CONFIG_ERROR = "Настройки недоступны. Восстановите config.json через администратора станции."


def _load_config():
    return usb_monitor._load_config(path=CONFIG_PATH)


def _save_config(cfg):
    return usb_monitor._save_config(cfg, path=CONFIG_PATH)


def _update_config(updates, remove_keys=()):
    return usb_monitor.update_config(updates, remove_keys=remove_keys, path=CONFIG_PATH)


def _get_exit_password():
    cfg = _load_config()
    if cfg.get("_config_unreadable"):
        return None
    pw = cfg.get("exit_password")
    if pw:
        return pw
    default = os.environ.get("APP_EXIT_PASSWORD", "exit")
    if not _update_config({"exit_password": default}):
        return None
    return default


def _set_exit_password(new_pw):
    return _update_config({"exit_password": new_pw})


def _detached_too_long(workers_data, now, pulled_grace=None, max_grace=None):
    """Номера устройств, чьи плитки пора погасить.

    Чистая функция ради тестов без окна. Пока станция кого-то опознаёт,
    карты после сбоя шины ещё возвращаются — плитки держим, сколько бы это
    ни заняло, но не дольше потолка. Опознавать некого: карту просто вынули,
    и держать серую плитку незачем — оператор сам её достал.
    """
    quick = DETACH_GRACE_PULLED if pulled_grace is None else pulled_grace
    ceiling = DETACH_GRACE_MAX if max_grace is None else max_grace
    returning = any(data.get("state_raw") == "identifying"
                    for data in workers_data.values())
    gone = []
    for did, data in workers_data.items():
        since = data.get("detached_at")
        if not since or data.get("quiet_raw"):
            continue
        waited = now - since
        if waited > ceiling or (not returning and waited > quick):
            gone.append(did)
    return gone


def _go_quiet(row, previous):
    """Устройство пропало посреди работы: плитке оставить прежний вид. True, если оставили."""
    raw = previous.get("quiet_raw") or previous.get("state_raw")
    if raw not in _QUIET_STATES:
        return False
    row.update({key: previous[key] for key in _SHOWN_KEYS if key in previous})
    row["quiet_raw"] = raw
    return True


def _reveal_detached(workers_data, now, quiet=None):
    """Номера плиток, чьё устройство не вернулось за DETACH_QUIET: они сереют."""
    quiet = DETACH_QUIET if quiet is None else quiet
    shown = []
    for did, data in workers_data.items():
        if data.get("quiet_raw") and now - data["detached_at"] >= quiet:
            data.pop("quiet_raw")
            data["state"] = "Переподключение"
            data["message"] = "Устройство переподключается..."
            data["detached_at"] = now  # дальше обычный отсчёт до погасания
            shown.append(did)
    return shown


def _tile_rows(workers_data):
    """Плитки к показу. Пока сосед возвращается, его опознание не занимает свободное гнездо."""
    if any(data.get("quiet_raw") for data in workers_data.values()):
        return {did: data for did, data in workers_data.items()
                if data.get("state_raw") != "identifying"}
    return workers_data


def _usb_port(devname):
    """Порт USB регистратора (например, 1-8.2.2) по имени устройства, или None."""
    if not devname:
        return None
    if devname.startswith("usb:"):  # регистратор уже отпущен с шины
        return devname[4:]
    usb = usb_monitor._usb_device_dir(os.path.realpath(f"/sys/class/block/{devname}"))
    return os.path.basename(usb) if usb else None


def _pick_bay(port, bay_ports, used, count):
    """Индекс гнезда для новой плитки: своё по привязке порта, иначе первое свободное
    из незакреплённых, иначе любое свободное. None, если свободных нет."""
    bay = bay_ports.get(port) if port else None
    if bay and 1 <= bay <= count and bay - 1 not in used:
        return bay - 1
    reserved = {n - 1 for n in bay_ports.values()}
    free = [i for i in range(count) if i not in used]
    return next((i for i in free if i not in reserved), free[0] if free else None)


def _bind_bay(bay_ports, port, bay):
    """Закрепить порт за гнездом (bay=None — отвязать). У гнезда один порт."""
    bound = {p: n for p, n in bay_ports.items() if p != port and n != bay}
    if bay:
        bound[port] = bay
    return bound


def _get_bay_ports(cfg):
    ports = cfg.get("bay_ports")
    if not isinstance(ports, dict):
        return {}
    return {p: n for p, n in ports.items() if isinstance(p, str) and type(n) is int and n > 0}


def _get_bay_count(cfg):
    count = cfg.get("bay_count", 10)
    return count if type(count) is int and 1 <= count <= MAX_BAY_COUNT else 10


def _archive_disk_usage():
    """Место на диске архива или None, пока диск не подключён."""
    # Без проверки диска disk_usage посчитал бы место на системном разделе.
    if not dest_available():
        return None
    return shutil.disk_usage(get_dest_base())


def _is_busy(workers_data):
    """True while any tracked device is scanning or copying.

    Tests the raw state ("scanning"/"copying"), not the localized display
    string — renaming a label must not silently disable the updater's busy
    marker.
    """
    return any(d.get("state_raw") in ("scanning", "copying") for d in workers_data.values())


UPDATE_SERVICE = "astra-usb-update.service"
UPDATE_STARTED = "Проверка обновления запущена"
NO_NETWORK = "Нет подключения к интернету"


# Действия со станции пишутся в журнал панели от этого имени.
STATION_USER = User(0, "станция", "Станция", frozenset(PERMISSIONS), True, False)
WEB_CERT_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "web")
WEB_KEYS = {"web_enabled", "web_port", "web_cert", "web_key"}


def _bay_states(ports, workers_data):
    """Снимок плиток станции для веб-панели: номер гнезда = номер плитки."""
    states = []
    for no, port in enumerate(ports, 1):
        did = port.get("device_id")
        data = workers_data.get(did) if did is not None else None
        if not data:
            continue
        states.append(BayState(no, did if isinstance(did, int) else None, str(data.get("device", "")),
                               "", data.get("quiet_raw") or data.get("state_raw", ""), int(data.get("percent", 0)),
                               str(data.get("message", "")), str(data.get("devname", ""))))
    return states


def _start_update_service(runner=subprocess.run, network_check=updater.has_network,
                          require_network=True):
    """Пнуть внешний юнит проверки обновлений (oneshot, вне сервиса GUI).

    Саму установку GUI не выполняет: установщик в конце перезапускает сервис
    приложения и убил бы себя посреди подмены файлов. Сеть проверяется здесь
    же: без неё сам updater.py молча завершится успешно, а кнопка показала бы
    «Проверка обновления запущена». Архиву с флешки сеть
    не нужна (require_network=False): он уже в спуле, и отказ «нет сети»
    стирал бы его на станции без интернета. Возвращает текст статуса.
    """
    if require_network and not network_check():
        return NO_NETWORK
    try:
        # --no-block: ждать конца проверки незачем, а установка с флешки идёт
        # минутами. Блокирующий вызов морозил окно и по таймауту считался
        # отказом, после чего спул стирался прямо под работающей службой.
        result = runner(["systemctl", "start", UPDATE_SERVICE, "--no-block"], timeout=60)
    except FileNotFoundError:
        return "Проверка недоступна: нет systemd"
    except (OSError, subprocess.SubprocessError) as e:
        return f"Не удалось запустить проверку: {e}"
    if result.returncode != 0:
        return "Не удалось запустить проверку обновлений"
    return UPDATE_STARTED


class App:
    def __init__(self):
        self.root = tk.Tk()
        self.root.title("BestCam USB Backup Manager")
        self.root.attributes("-fullscreen", True)
        self.root.bind("<Escape>", lambda e: None)
        self.root.configure(bg="#0f172a")

        self.C = {
            "bg_app":      "#0f172a",
            "bg_panel":    "#1e293b",
            "bg_surface":  "#334155",
            "fg_main":     "#f1f5f9",
            "fg_muted":    "#94a3b8",
            "accent":      "#2563eb",
            "accent_warn": "#d97706",
            "accent_ok":   "#16a34a",
            "border":      "#475569",
            "brand":       "#38bdf8",
        }
        self.tabs_unlocked = False
        self._unlock_in_progress = False
        self._last_tab = 0
        self.public_tab_index = 0

        cfg = _load_config()
        self._bay_count = _get_bay_count(cfg)
        self._bay_ports = _get_bay_ports(cfg)
        self._lock_timeout = int(cfg.get("lock_timeout_minutes", 10)) * 60
        self._last_activity = time.time()
        self._cleanup_enabled = bool(cfg.get("auto_cleanup_enabled", False))
        self._cleanup_days = int(cfg.get("auto_cleanup_days", 30))

        self.mon_status = tk.StringVar(value="Мониторинг: запуск...")

        self.progress_queue = queue.Queue()
        self.stop_event = threading.Event()
        self.monitor_thread = None
        self.workers_data = {}
        self.port_assignment = {}
        self._offline_wait = False
        self._offline_dlg = None
        self._update_watch_generation = 0
        self._search_results = []
        self._search_gen = 0

        conn = _init_db()
        conn.close()

        self._web = WebPanel(on_settings_changed=lambda changed: self.root.after(0, self._on_web_settings, changed))
        self._web_lifecycle = threading.Lock()
        self._reset_in_progress = False
        self._web_db_ready = False
        self._web_status = tk.StringVar(value="Веб-панель: запуск...")

        self._build_ui()
        self.root.bind_all("<Button>", self._touch_activity, add=True)
        self.root.bind_all("<Key>", self._touch_activity, add=True)
        self._poll_queue()
        self._prepare_web()
        self._start_monitor()
        self._start_update_status_watch()
        self._check_lock_timeout()
        if self._cleanup_enabled:
            threading.Thread(target=self._run_startup_cleanup, daemon=True).start()

    def _setup_styles(self):
        C = self.C
        s = ttk.Style(self.root)
        s.theme_use("clam")
        s.configure("TNotebook", background=C["bg_app"], borderwidth=0)
        s.configure("TNotebook.Tab", font=("Segoe UI", 13, "bold"), padding=[22, 10],
                    background=C["bg_panel"], foreground=C["fg_muted"], borderwidth=0)
        s.map("TNotebook.Tab",
              background=[("selected", C["accent"])],
              foreground=[("selected", "#ffffff")])
        s.configure("TFrame", background=C["bg_app"])
        s.configure("TLabel", background=C["bg_app"], foreground=C["fg_main"], font=("Segoe UI", 11))
        # Виджеты внутри карточек (TLabelframe на bg_panel): глобальные
        # TFrame/TLabel на bg_app давали тёмные полосы и пятна на карточках.
        s.configure("Panel.TFrame", background=C["bg_panel"])
        s.configure("Panel.TLabel", background=C["bg_panel"], foreground=C["fg_main"], font=("Segoe UI", 11))
        s.configure("TCheckbutton", background=C["bg_panel"], foreground=C["fg_main"], font=("Segoe UI", 11))
        s.map("TCheckbutton", background=[("active", C["bg_panel"])])
        s.configure("TLabelframe", background=C["bg_panel"], foreground=C["brand"],
                    bordercolor=C["border"], font=("Segoe UI", 12, "bold"))
        s.configure("TLabelframe.Label", background=C["bg_panel"], foreground=C["brand"])
        s.configure("TButton", font=("Segoe UI", 11, "bold"), padding=[14, 8],
                    background=C["accent"], foreground="#ffffff", borderwidth=0)
        s.map("TButton", background=[("active", "#1d4ed8"), ("pressed", "#1e40af")])
        s.configure("Danger.TButton", font=("Segoe UI", 11, "bold"), padding=[14, 8],
                    background="#dc2626", foreground="#ffffff", borderwidth=0)
        s.map("Danger.TButton", background=[("active", "#b91c1c"), ("pressed", "#991b1b")])
        s.configure("Treeview", font=("Segoe UI", 11), rowheight=30,
                    background=C["bg_surface"], fieldbackground=C["bg_surface"],
                    foreground=C["fg_main"], borderwidth=0)
        s.configure("Treeview.Heading", font=("Segoe UI", 11, "bold"),
                    background=C["bg_panel"], foreground=C["brand"], padding=[6, 8])
        s.map("Treeview", background=[("selected", C["accent"])], foreground=[("selected", "#ffffff")])
        s.configure("TEntry", fieldbackground=C["bg_surface"], foreground=C["fg_main"],
                    bordercolor=C["border"], insertcolor=C["fg_main"], padding=4)
        s.configure("TCombobox", fieldbackground=C["bg_surface"], background=C["bg_surface"],
                    foreground=C["fg_main"], arrowcolor=C["fg_main"], padding=4)
        # Readonly-комбобоксы (все фильтры и даты) clam иначе рисует светлыми
        # цветами темы: белые буквы на белом. Прибиваем состояния к тёмным.
        s.map("TCombobox",
              fieldbackground=[("readonly", C["bg_surface"]), ("disabled", C["bg_surface"])],
              background=[("readonly", C["bg_surface"])],
              foreground=[("readonly", C["fg_main"]), ("disabled", C["fg_muted"])],
              arrowcolor=[("readonly", C["fg_main"]), ("disabled", C["fg_muted"])],
              selectbackground=[("readonly", C["accent"])],
              selectforeground=[("readonly", "#ffffff")])
        # Крупные комбобоксы даты/времени в поиске: на маленьком экране
        # станции мелкие виджеты плохо нажимаются.
        s.configure("Big.TCombobox", font=("Segoe UI", 14), padding=[6, 8])

    def _build_header(self):
        C = self.C
        hdr = tk.Frame(self.root, bg=C["bg_panel"], height=80)
        hdr.pack(fill="x", side="top")
        hdr.pack_propagate(False)

        _logo_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "LOGO-1.png")
        try:
            self._logo_img = tk.PhotoImage(file=_logo_path).subsample(3)
            logo = tk.Label(hdr, image=self._logo_img, bg=C["bg_app"])
        except tk.TclError:
            logo = tk.Label(hdr, text="[LOGO]", width=7, height=3,
                            font=("Segoe UI", 12, "bold"),
                            fg=C["brand"], bg=C["bg_app"],
                            relief="solid", bd=1)
        logo.pack(side="left", padx=16, pady=10)

        box = tk.Frame(hdr, bg=C["bg_panel"])
        box.pack(side="left", padx=10)
        tk.Label(box, text="BestCam", font=("Segoe UI", 20, "bold"),
                 fg=C["brand"], bg=C["bg_panel"]).pack(anchor="w")
        tk.Label(box, text=f"USB Backup Manager · {self._version_text()}", font=("Segoe UI", 12),
                 fg=C["fg_muted"], bg=C["bg_panel"]).pack(anchor="w")

        # Кнопка выхода (защищена паролем). В полноэкранном режиме у окна нет
        # системной кнопки закрытия, поэтому это единственный видимый способ выйти.
        ttk.Button(hdr, text="⏻ Выход", style="Danger.TButton",
                   command=self._on_close).pack(side="right", padx=16, pady=20)

        tk.Frame(self.root, bg=C["brand"], height=2).pack(fill="x")

    def _build_statusbar(self):
        C = self.C
        bar = tk.Frame(self.root, bg=C["bg_panel"], height=28)
        bar.pack(fill="x", side="bottom")
        bar.pack_propagate(False)
        tk.Label(bar, text="© BestCam", font=("Segoe UI", 10),
                 fg=C["fg_muted"], bg=C["bg_panel"]).pack(side="left", padx=12)
        tk.Label(bar, textvariable=self.mon_status, font=("Segoe UI", 10),
                 fg=C["brand"], bg=C["bg_panel"]).pack(side="right", padx=12)

    def _build_ui(self):
        self._setup_styles()
        self._build_header()
        self._build_statusbar()
        self.nb = ttk.Notebook(self.root)
        self.nb.pack(fill="both", expand=True)
        self._build_workers_tab(self.nb)
        self._build_search_tab(self.nb)
        self._build_devices_tab(self.nb)
        self._build_settings_tab(self.nb)
        self._build_web_tab(self.nb)
        self.nb.bind("<<NotebookTabChanged>>", self._on_tab_changed)

    def _prompt_unlock(self):
        result = {"ok": False}
        C = self.C
        dlg = tk.Toplevel(self.root)
        dlg.title("Доступ к разделу")
        dlg.configure(bg=C["bg_panel"])
        sw = self.root.winfo_screenwidth()
        sh = self.root.winfo_screenheight()
        w, h = sw // 2, sh // 2
        x, y = (sw - w) // 2, (sh - h) // 2
        dlg.geometry(f"{w}x{h}+{x}+{y}")
        dlg.resizable(False, False)
        dlg.transient(self.root)
        dlg.wait_visibility(dlg)
        dlg.grab_set()

        tk.Label(dlg, text="Доступ к разделу защищён.",
                 font=("Segoe UI", 20, "bold"),
                 fg=C["fg_main"], bg=C["bg_panel"]).pack(pady=(h // 6, 8))
        tk.Label(dlg, text="Введите пароль:",
                 font=("Segoe UI", 14),
                 fg=C["fg_muted"], bg=C["bg_panel"]).pack()
        pw_var = tk.StringVar()
        pw_entry = ttk.Entry(dlg, textvariable=pw_var, show="*",
                             width=w // 14, font=("Segoe UI", 14))
        pw_entry.pack(pady=16, ipadx=8, ipady=6)
        pw_entry.focus_set()
        err_var = tk.StringVar()
        tk.Label(dlg, textvariable=err_var, font=("Segoe UI", 12),
                 fg="#f87171", bg=C["bg_panel"]).pack()

        def confirm():
            expected = _get_exit_password()
            if expected is None:
                err_var.set(CONFIG_ERROR)
                return
            if pw_var.get().strip() == expected:
                result["ok"] = True
                dlg.destroy()
            else:
                err_var.set("Неверный пароль")

        ttk.Button(dlg, text="Войти", command=confirm).pack(pady=20)
        pw_entry.bind("<Return>", lambda e: confirm())
        dlg.bind("<Escape>", lambda e: dlg.destroy())
        dlg.protocol("WM_DELETE_WINDOW", dlg.destroy)
        dlg.wait_window()
        return result["ok"]

    def _animate_tab_switch(self):
        # Мягкий fade поверх содержимого новой вкладки (~120 мс).
        # Tk не умеет прозрачность виджетов, поэтому шагаем фоном
        # оверлея от панели к фону вкладки и убираем его.
        try:
            frame = self.nb.nametowidget(self.nb.select())
        except (tk.TclError, KeyError):
            return
        try:
            overlay = tk.Frame(frame, bg=self.C["bg_panel"])
            overlay.place(relx=0, rely=0, relwidth=1, relheight=1)
        except tk.TclError:
            return
        colors = ["#1a2436", "#141d2e", self.C["bg_app"]]

        def _step(i):
            try:
                if i < len(colors):
                    overlay.configure(bg=colors[i])
                    self.root.after(40, lambda: _step(i + 1))
                else:
                    overlay.destroy()
            except tk.TclError:
                pass

        _step(0)

    def _on_tab_changed(self, _event):
        if self._unlock_in_progress:
            return
        idx = self.nb.index(self.nb.select())
        if idx == self.public_tab_index or self.tabs_unlocked:
            self._last_activity = time.time()
            if idx != self._last_tab:
                self._animate_tab_switch()
            if idx == self.nb.index(self._web_tab):
                self._refresh_web_users()
            self._last_tab = idx
            return
        self._unlock_in_progress = True
        try:
            self.nb.select(self._last_tab)
            if self._prompt_unlock():
                self.tabs_unlocked = True
                self._last_activity = time.time()
                self.nb.select(idx)
                self._last_tab = idx
                if idx == self.nb.index(self._web_tab):
                    self._refresh_web_users()
        finally:
            self._unlock_in_progress = False

    def _touch_activity(self, _event=None):
        self._last_activity = time.time()

    def _check_lock_timeout(self):
        try:
            if self.tabs_unlocked and self._lock_timeout > 0:
                if time.time() - self._last_activity > self._lock_timeout:
                    self.tabs_unlocked = False
                    if self.nb.index(self.nb.select()) != self.public_tab_index:
                        self.nb.select(self.public_tab_index)
                        self._last_tab = self.public_tab_index
            self.root.after(30_000, self._check_lock_timeout)
        except tk.TclError:
            pass

    def _build_search_tab(self, nb):
        f = ttk.Frame(nb)
        nb.add(f, text="Поиск")

        top = ttk.Frame(f)
        top.pack(fill="x", padx=5, pady=5)

        days = [f"{d:02d}" for d in range(1, 32)]
        months = [f"{m:02d}" for m in range(1, 13)]
        years = [str(y) for y in range(2020, 2036)]
        hours = [f"{h:02d}" for h in range(0, 24)]
        minutes = [f"{m:02d}" for m in range(0, 60)]

        # Row 0-1: date range, "from" and "to" on separate rows: enlarged
        # touch-friendly combos don't fit side by side on 1024px screens.
        ttk.Label(top, text="От:").grid(row=0, column=0, padx=2, sticky="w")
        dt_from_frame = ttk.Frame(top)
        dt_from_frame.grid(row=0, column=1, columnspan=3, padx=2, sticky="w")
        self._from_day = ttk.Combobox(dt_from_frame, values=days, width=5, state="readonly", style="Big.TCombobox")
        self._from_day.pack(side="left")
        ttk.Label(dt_from_frame, text=".").pack(side="left")
        self._from_mon = ttk.Combobox(dt_from_frame, values=months, width=5, state="readonly", style="Big.TCombobox")
        self._from_mon.pack(side="left")
        ttk.Label(dt_from_frame, text=".").pack(side="left")
        self._from_year = ttk.Combobox(dt_from_frame, values=years, width=7, state="readonly", style="Big.TCombobox")
        self._from_year.pack(side="left")
        ttk.Label(dt_from_frame, text="  ").pack(side="left")
        self._from_hour = ttk.Combobox(dt_from_frame, values=hours, width=5, state="readonly", style="Big.TCombobox")
        self._from_hour.pack(side="left")
        ttk.Label(dt_from_frame, text=":").pack(side="left")
        self._from_min = ttk.Combobox(dt_from_frame, values=minutes, width=5, state="readonly", style="Big.TCombobox")
        self._from_min.pack(side="left")

        ttk.Label(top, text="До:").grid(row=1, column=0, padx=2, pady=(5, 0), sticky="w")
        dt_to_frame = ttk.Frame(top)
        dt_to_frame.grid(row=1, column=1, columnspan=3, padx=2, pady=(5, 0), sticky="w")
        self._to_day = ttk.Combobox(dt_to_frame, values=days, width=5, state="readonly", style="Big.TCombobox")
        self._to_day.pack(side="left")
        ttk.Label(dt_to_frame, text=".").pack(side="left")
        self._to_mon = ttk.Combobox(dt_to_frame, values=months, width=5, state="readonly", style="Big.TCombobox")
        self._to_mon.pack(side="left")
        ttk.Label(dt_to_frame, text=".").pack(side="left")
        self._to_year = ttk.Combobox(dt_to_frame, values=years, width=7, state="readonly", style="Big.TCombobox")
        self._to_year.pack(side="left")
        ttk.Label(dt_to_frame, text="  ").pack(side="left")
        self._to_hour = ttk.Combobox(dt_to_frame, values=hours, width=5, state="readonly", style="Big.TCombobox")
        self._to_hour.pack(side="left")
        ttk.Label(dt_to_frame, text=":").pack(side="left")
        self._to_min = ttk.Combobox(dt_to_frame, values=minutes, width=5, state="readonly", style="Big.TCombobox")
        self._to_min.pack(side="left")

        # Row 2: device / person / file type / filename
        ttk.Label(top, text="Устройство:").grid(row=2, column=0, padx=2, pady=(5, 0), sticky="w")
        self.search_device = ttk.Combobox(top, width=14, state="readonly")
        self.search_device.grid(row=2, column=1, padx=2, pady=(5, 0), sticky="w")

        ttk.Label(top, text="Человек:").grid(row=2, column=2, padx=(10, 2), pady=(5, 0), sticky="w")
        self.search_person = ttk.Combobox(top, width=14, state="readonly")
        self.search_person.grid(row=2, column=3, padx=2, pady=(5, 0), sticky="w")

        # Row 3: file type / filename / buttons
        ttk.Label(top, text="Тип файла:").grid(row=3, column=0, padx=2, pady=(5, 0), sticky="w")
        self.search_filetype = ttk.Combobox(
            top, width=14, state="readonly",
            values=["Все", "Фото", "Видео", "Документы"],
        )
        self.search_filetype.set("Все")
        self.search_filetype.grid(row=3, column=1, padx=2, pady=(5, 0), sticky="w")

        ttk.Label(top, text="Имя файла:").grid(row=3, column=2, padx=(10, 2), pady=(5, 0), sticky="w")
        self.search_filename_var = tk.StringVar()
        ttk.Entry(top, textvariable=self.search_filename_var, width=20).grid(
            row=3, column=3, padx=2, pady=(5, 0), sticky="w")

        # Кнопки отдельной строкой, а не пятой колонкой: на экране 1024 пикселя
        # пятая колонка не помещалась и «Сброс» с «Выгрузить» уезжали за край.
        btn_frame = ttk.Frame(top)
        btn_frame.grid(row=4, column=0, columnspan=4, padx=2, pady=(8, 0), sticky="w")
        ttk.Button(btn_frame, text="Найти", command=self._do_search).pack(side="left", padx=2)
        ttk.Button(btn_frame, text="Сброс", command=self._reset_search).pack(side="left", padx=2)
        self._export_btn = ttk.Button(btn_frame, text="Выгрузить (0)", command=self._export_found_files, state="disabled")
        self._export_btn.pack(side="left", padx=2)

        # Status label for search progress
        self._search_status_var = tk.StringVar(value="")
        ttk.Label(f, textvariable=self._search_status_var, foreground=self.C["brand"],
                  font=("Segoe UI", 10)).pack(anchor="w", padx=8)

        cols = ("datetime", "device", "person", "filename", "ext", "size", "path")
        # height=5 — это минимум, а не фактический размер: таблица упакована с
        # expand=True и занимает весь остаток вкладки. Прежние 16 строк задирали
        # требуемую высоту так, что кнопки и статус уходили за нижний край.
        self.search_tree = ttk.Treeview(f, columns=cols, show="headings", height=5)
        headings = {
            "datetime": "Дата изм.", "device": "Устройство", "person": "Человек",
            "filename": "Файл", "ext": "Тип", "size": "Размер", "path": "Путь",
        }
        col_widths = {"datetime": 140, "device": 160, "person": 130,
                      "filename": 200, "ext": 60, "size": 80, "path": 320}
        for c in cols:
            self.search_tree.heading(c, text=headings[c])
            self.search_tree.column(c, width=col_widths[c])
        vsb = ttk.Scrollbar(f, orient="vertical", command=self.search_tree.yview)
        self.search_tree.configure(yscrollcommand=vsb.set)
        self.search_tree.pack(fill="both", expand=True, padx=5, pady=(0, 5), side="left")
        vsb.pack(fill="y", pady=(0, 5), side="right")

        self.search_tree.bind("<Double-1>", self._on_search_dblclick)
        self.search_tree.bind("<<TreeviewSelect>>", lambda _e: self._update_export_btn())

        self._device_filter_ids = {}
        self._reset_search_dates()
        self._refresh_search_filters()

    def _reset_search_dates(self):
        now = datetime.now()
        dt_from = now - timedelta(hours=24)
        self._from_day.set(f"{dt_from.day:02d}")
        self._from_mon.set(f"{dt_from.month:02d}")
        self._from_year.set(str(dt_from.year))
        self._from_hour.set(f"{dt_from.hour:02d}")
        self._from_min.set(f"{dt_from.minute:02d}")
        self._to_day.set(f"{now.day:02d}")
        self._to_mon.set(f"{now.month:02d}")
        self._to_year.set(str(now.year))
        self._to_hour.set(f"{now.hour:02d}")
        self._to_min.set(f"{now.minute:02d}")

    def _get_dt_from(self):
        try:
            return format_filter_dt(self._from_year.get(), self._from_mon.get(),
                                    self._from_day.get(), self._from_hour.get(),
                                    self._from_min.get(), "00")
        except (tk.TclError, ValueError):
            return ""

    def _get_dt_to(self):
        try:
            return format_filter_dt(self._to_year.get(), self._to_mon.get(),
                                    self._to_day.get(), self._to_hour.get(),
                                    self._to_min.get(), "59")
        except (tk.TclError, ValueError):
            return ""

    def _build_devices_tab(self, nb):
        f = ttk.Frame(nb)
        nb.add(f, text="Устройства")

        cols = ("id", "serial", "label", "name", "person", "first_seen", "last_seen")
        self.dev_tree = ttk.Treeview(f, columns=cols, show="headings", height=5)
        headings = {"id": "ID", "serial": "Серийный", "label": "Метка", "name": "Имя",
                    "person": "Человек", "first_seen": "Впервые", "last_seen": "Последний раз"}
        dev_col_widths = {"id": 90, "serial": 200, "label": 150, "name": 150, "person": 150,
                          "first_seen": 160, "last_seen": 160}
        for c in cols:
            self.dev_tree.heading(c, text=headings[c])
            self.dev_tree.column(c, width=dev_col_widths[c])

        # Панель с кнопками пакуется раньше таблицы и прижата к низу: pack
        # отдаёт место в порядке упаковки, поэтому при нехватке высоты
        # ужимается таблица, а кнопки остаются на экране.
        edit_frame = ttk.Frame(f)
        edit_frame.pack(side="bottom", fill="x", padx=5, pady=(0, 5))
        self.dev_tree.pack(fill="both", expand=True, padx=5, pady=5)
        # Два ряда, а не один: в ширину 800 весь набор полей и кнопок не
        # помещался, и «Назначить» уезжала за край.
        row1 = ttk.Frame(edit_frame)
        row1.pack(fill="x")
        ttk.Label(row1, text="Номер устройства:").pack(side="left", padx=2)
        self.edit_dev_id = ttk.Entry(row1, width=6)
        self.edit_dev_id.pack(side="left", padx=2)
        ttk.Label(row1, text="Имя:").pack(side="left", padx=2)
        self.edit_name = ttk.Entry(row1, width=20)
        self.edit_name.pack(side="left", padx=2)
        ttk.Button(row1, text="Переименовать", command=self._rename_device).pack(side="left", padx=4)

        row2 = ttk.Frame(edit_frame)
        row2.pack(fill="x", pady=(6, 0))
        ttk.Label(row2, text="Человек:").pack(side="left", padx=2)
        self.edit_person = ttk.Entry(row2, width=20)
        self.edit_person.pack(side="left", padx=2)
        ttk.Button(row2, text="Назначить", command=self._assign_person).pack(side="left", padx=4)
        ttk.Button(row2, text="Очистить видео", command=self._clean_device_videos, style="Danger.TButton").pack(side="left", padx=2)
        ttk.Button(row2, text="Обновить список", command=self._refresh_devices).pack(side="left", padx=4)

        self.dev_tree.bind("<<TreeviewSelect>>", self._on_device_select)
        self._refresh_devices()

    def _build_workers_tab(self, nb):
        self._workers_tab = ttk.Frame(nb)
        nb.add(self._workers_tab, text="Загрузка")
        self._disk_usage = None
        self._build_ports()
        self._refresh_disk_space()

    def _refresh_disk_space(self):
        try:
            self._disk_usage = _archive_disk_usage()
        except OSError:
            self._disk_usage = None
        self._show_disk_space()
        self.root.after(10000, self._refresh_disk_space)

    def _show_disk_space(self):
        u = self._disk_usage
        if not u or not u.total:
            self._disk_free.configure(text="не подключён", fg=self.C["accent_warn"])
            self._disk_info.configure(text="")
        else:
            used = 1 - u.free / u.total
            self._disk_free.configure(text=f"{_format_size(u.free)} свободно", fg=self.C["fg_main"])
            self._disk_info.configure(text=f"из {_format_size(u.total)}  ·  занято {used:.0%}")
        self._draw_disk_bar()

    def _draw_disk_bar(self):
        bar, u = self._disk_bar, self._disk_usage
        bar.delete("all")
        if u and u.total:
            color = self.C["accent_warn"] if u.free / u.total < 0.1 else self.C["accent_ok"]
            bar.create_rectangle(0, 0, bar.winfo_width() * (1 - u.free / u.total),
                                 bar.winfo_height(), fill=color, width=0)

    def _build_ports(self):
        for child in self._workers_tab.winfo_children():
            child.destroy()
        self.ports = []
        self.port_assignment.clear()
        C = self.C
        disk = tk.Frame(self._workers_tab, bg=C["bg_panel"],
                        highlightbackground=C["border"], highlightthickness=1)
        disk.pack(fill="x", padx=20, pady=(12, 0))
        caption = tk.Frame(disk, bg=C["bg_panel"])
        caption.pack(side="left", padx=(16, 0), pady=8)
        tk.Label(caption, text="ДИСК АРХИВА", font=("Segoe UI", 9, "bold"),
                 fg=C["fg_muted"], bg=C["bg_panel"]).pack(anchor="w")
        self._disk_free = tk.Label(caption, font=("Segoe UI", 16, "bold"), bg=C["bg_panel"])
        self._disk_free.pack(anchor="w")
        self._disk_info = tk.Label(disk, font=("Segoe UI", 12), fg=C["fg_muted"], bg=C["bg_panel"])
        self._disk_info.pack(side="right", padx=16)
        self._disk_bar = tk.Canvas(disk, height=12, bg=C["bg_surface"], highlightthickness=0)
        self._disk_bar.pack(side="left", fill="x", expand=True, padx=24)
        self._disk_bar.bind("<Configure>", lambda _e: self._draw_disk_bar())
        self._show_disk_space()
        self._overflow_status = tk.StringVar(self.root)
        overflow = ttk.Label(self._workers_tab, textvariable=self._overflow_status,
                             foreground=self.C["accent_warn"], wraplength=960)

        grid = ttk.Frame(self._workers_tab)
        grid.pack(fill="both", expand=True, padx=14, pady=(8, 10))

        # Предупреждение занимает строку только когда есть что сказать:
        # пустая строка отнимала высоту у плиток.
        def show_overflow(*_):
            if self._overflow_status.get():
                overflow.pack(fill="x", padx=20, before=grid)
            else:
                overflow.pack_forget()
        self._overflow_status.trace_add("write", show_overflow)

        cols = min(self._bay_count, 4)
        for i in range(self._bay_count):
            r, c = divmod(i, cols)
            cell = tk.Frame(grid, bg=self.C["border"], bd=0)
            cell.grid(row=r, column=c, padx=6, pady=6, sticky="nsew")
            grid.columnconfigure(c, weight=1, uniform="port")
            grid.rowconfigure(r, weight=1, uniform="port")

            inner = tk.Frame(cell, bg=self.C["bg_panel"], bd=0)
            inner.pack(fill="both", expand=True, padx=1, pady=1)

            # Тот же номер гнезда видят пользователи веб-панели.
            title = tk.Label(inner, text=f"Гнездо {i + 1}", font=("Segoe UI", 10, "bold"), anchor="w",
                             fg=self.C["fg_muted"], bg="#162033")
            title.pack(fill="x", ipadx=8, ipady=2)

            preview = tk.Label(inner, text="Простой", font=("Segoe UI", 18, "bold"),
                               fg="white", bg=self.C["accent"])
            preview.pack(fill="both", expand=True)

            status = tk.Label(inner, text="Нет передачи данных", font=("Segoe UI", 11),
                              fg=self.C["fg_main"], bg=self.C["bg_panel"])
            status.pack(fill="x", ipady=8)

            # Нажатие на плитку: указать, в каком разъёме корпуса стоит регистратор.
            for widget in (title, preview, status):
                widget.bind("<Button-1>", lambda _e, bay=i: self._choose_bay(bay))
            self.ports.append({"frame": cell, "preview": preview, "status": status, "device_id": None})

        self._refresh_workers()

    def _choose_bay(self, index):
        """Спросить, какой это разъём на корпусе, и закрепить за ним порт регистратора."""
        did = self.ports[index]["device_id"]
        port = self.workers_data.get(did, {}).get("port") if did is not None else None
        if not port:
            return
        if not self.tabs_unlocked:
            if not self._prompt_unlock():
                return
            self.tabs_unlocked = True
        self._last_activity = time.time()
        C = self.C
        dlg = tk.Toplevel(self.root)
        dlg.title("Разъём регистратора")
        dlg.configure(bg=C["bg_panel"])
        dlg.transient(self.root)
        dlg.wait_visibility(dlg)
        dlg.grab_set()
        tk.Label(dlg, text=f"В каком разъёме на корпусе стоит регистратор {self.workers_data[did]['device']}?",
                 font=("Segoe UI", 16, "bold"), fg=C["fg_main"], bg=C["bg_panel"],
                 wraplength=640).pack(padx=24, pady=(20, 6))
        tk.Label(dlg, text="Станция запомнит разъём, и регистратор из него всегда будет в этом гнезде.",
                 font=("Segoe UI", 11), fg=C["fg_muted"], bg=C["bg_panel"]).pack(padx=24)
        grid = tk.Frame(dlg, bg=C["bg_panel"])
        grid.pack(padx=24, pady=16)

        def bind(bay):
            ports = _bind_bay(self._bay_ports, port, bay)
            if not _update_config({"bay_ports": ports}):
                messagebox.showerror("Ошибка", CONFIG_ERROR, parent=dlg)
                return
            self._bay_ports = ports
            # Плитка переезжает в своё гнездо, а стоявшая там без привязки — в свободное.
            occupant = next((d for d, i in self.port_assignment.items() if bay and i == bay - 1), None)
            for moved in {did, occupant} - {None}:
                self.port_assignment.pop(moved, None)
            dlg.destroy()
            self._refresh_workers()

        for n in range(1, len(self.ports) + 1):
            ttk.Button(grid, text=str(n), width=4, command=lambda n=n: bind(n)).grid(
                row=(n - 1) // 6, column=(n - 1) % 6, padx=4, pady=4, ipady=8)
        buttons = tk.Frame(dlg, bg=C["bg_panel"])
        buttons.pack(pady=(0, 20))
        if port in self._bay_ports:
            ttk.Button(buttons, text="Отвязать разъём", command=lambda: bind(None)).pack(side="left", padx=6)
        ttk.Button(buttons, text="Отмена", command=dlg.destroy).pack(side="left", padx=6)
        dlg.bind("<Escape>", lambda _e: dlg.destroy())

    def _build_settings_tab(self, nb):
        tab = ttk.Frame(nb)
        nb.add(tab, text="Настройки")
        canvas = tk.Canvas(tab, bg=self.C["bg_app"], highlightthickness=0, height=1)
        scrollbar = ttk.Scrollbar(tab, orient="vertical", command=canvas.yview)
        scrollbar.pack(side="right", fill="y")
        canvas.configure(yscrollcommand=scrollbar.set)
        canvas.pack(fill="both", expand=True)
        f = ttk.Frame(canvas)
        window = canvas.create_window(0, 0, window=f, anchor="nw")
        f.bind("<Configure>", lambda event: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.bind("<Configure>", lambda event: canvas.itemconfigure(window, width=event.width))

        # Две колонки с прокруткой, чтобы все настройки были доступны
        # на небольшом экране станции.
        f.columnconfigure(0, weight=1, uniform="settings")
        f.columnconfigure(1, weight=1, uniform="settings")
        left = ttk.Frame(f)
        left.grid(row=0, column=0, sticky="nsew")
        right = ttk.Frame(f)
        right.grid(row=0, column=1, sticky="nsew")

        folder_frame = ttk.LabelFrame(left, text="Папка для резервных копий", padding=10)
        folder_frame.pack(fill="x", padx=10, pady=5)

        ttk.Label(folder_frame, text="Текущая папка:", style="Panel.TLabel").pack(anchor="w")
        self.backup_dest_var = tk.StringVar(value=get_dest_base())
        ttk.Label(folder_frame, textvariable=self.backup_dest_var,
                  foreground=self.C["brand"], wraplength=420,
                  font=("Segoe UI", 11), style="Panel.TLabel").pack(anchor="w", pady=(2, 8))
        ttk.Button(folder_frame, text="Выбрать папку", command=self._change_backup_dest).pack(anchor="w")

        frame = ttk.LabelFrame(left, text="Защита выхода", padding=10)
        frame.pack(fill="x", padx=10, pady=5)

        ttk.Label(frame, text="Выход из программы защищён паролем.", style="Panel.TLabel").pack(anchor="w")
        self.pw_status = tk.StringVar()
        ttk.Label(frame, textvariable=self.pw_status, foreground="gray", style="Panel.TLabel").pack(anchor="w", pady=(0, 10))

        ttk.Button(frame, text="Сменить пароль", command=self._change_password).pack(anchor="w")

        self._refresh_pw_status()

        bays_frame = ttk.LabelFrame(left, text=f"Количество гнёзд (1-{MAX_BAY_COUNT})", padding=10)
        bays_frame.pack(fill="x", padx=10, pady=5)
        self._bay_count_var = tk.StringVar(value=str(self._bay_count))
        ttk.Spinbox(bays_frame, from_=1, to=MAX_BAY_COUNT, textvariable=self._bay_count_var,
                    width=6).pack(side="left")
        ttk.Button(bays_frame, text="Сохранить", command=self._save_bay_count).pack(side="left", padx=6)

        reset_frame = ttk.LabelFrame(right, text="Заводской сброс", padding=10)
        reset_frame.pack(fill="x", padx=10, pady=5)

        ttk.Label(reset_frame, text="Удаляет устройства, историю, архив, пароль и настройки.", style="Panel.TLabel").pack(anchor="w")
        self._reset_status_var = tk.StringVar(value="")
        ttk.Label(reset_frame, textvariable=self._reset_status_var,
                  foreground=self.C["fg_muted"], style="Panel.TLabel").pack(anchor="w", pady=(4, 8))
        ttk.Button(reset_frame, text="Сбросить до заводских", command=self._confirm_factory_reset).pack(anchor="w")

        lock_frame = ttk.LabelFrame(right, text="Автоблокировка разделов", padding=10)
        lock_frame.pack(fill="x", padx=10, pady=5)

        ttk.Label(lock_frame, text="Время до блокировки (минут, 0 — отключено):", style="Panel.TLabel").pack(anchor="w")
        self._timeout_var = tk.StringVar(value=str(int(self._lock_timeout / 60)))
        timeout_row = ttk.Frame(lock_frame, style="Panel.TFrame")
        timeout_row.pack(anchor="w", pady=(4, 0))
        ttk.Entry(timeout_row, textvariable=self._timeout_var, width=6).pack(side="left")
        ttk.Button(timeout_row, text="Сохранить", command=self._save_lock_timeout).pack(side="left", padx=6)
        self._timeout_status = tk.StringVar()
        ttk.Label(lock_frame, textvariable=self._timeout_status, foreground="gray", style="Panel.TLabel").pack(anchor="w", pady=(4, 0))
        self._refresh_timeout_status()

        cleanup_frame = ttk.LabelFrame(right, text="Автоочистка старых видео", padding=10)
        cleanup_frame.pack(fill="x", padx=10, pady=5)

        self._cleanup_enabled_var = tk.BooleanVar(value=self._cleanup_enabled)
        ttk.Checkbutton(
            cleanup_frame,
            text="Включить автоочистку при запуске",
            variable=self._cleanup_enabled_var,
        ).pack(anchor="w")

        days_row = ttk.Frame(cleanup_frame, style="Panel.TFrame")
        days_row.pack(anchor="w", pady=(6, 0))
        ttk.Label(days_row, text="Удалять видео старше (дней):", style="Panel.TLabel").pack(side="left")
        self._cleanup_days_var = tk.StringVar(value=str(self._cleanup_days))
        ttk.Entry(days_row, textvariable=self._cleanup_days_var, width=6).pack(side="left", padx=6)

        btn_row = ttk.Frame(cleanup_frame, style="Panel.TFrame")
        btn_row.pack(anchor="w", pady=(8, 0))
        ttk.Button(btn_row, text="Сохранить", command=self._save_cleanup_settings).pack(side="left")
        ttk.Button(btn_row, text="Запустить очистку сейчас", command=self._run_cleanup_now).pack(side="left", padx=8)

        self._cleanup_status_var = tk.StringVar(value="")
        ttk.Label(cleanup_frame, textvariable=self._cleanup_status_var,
                  foreground=self.C["fg_muted"], style="Panel.TLabel").pack(anchor="w", pady=(6, 0))

        cyc_cfg = _load_config()
        cyclic_frame = ttk.LabelFrame(right, text="Циклическая запись", padding=10)
        cyclic_frame.pack(fill="x", padx=10, pady=5)
        self._cyclic_var = tk.BooleanVar(value=bool(cyc_cfg.get("cyclic_enabled", False)))
        ttk.Checkbutton(cyclic_frame, text="Удалять старые при нехватке места",
                        variable=self._cyclic_var).pack(anchor="w")
        ttk.Label(cyclic_frame, text="Если на диске архива кончается место, удаляются самые старые видео.",
                  wraplength=320, justify="left", foreground=self.C["fg_muted"],
                  style="Panel.TLabel").pack(anchor="w", pady=(4, 0))
        ttk.Button(cyclic_frame, text="Сохранить", command=self._save_cyclic_settings).pack(anchor="w", pady=(6, 0))
        self._cyclic_status_var = tk.StringVar(value="")
        ttk.Label(cyclic_frame, textvariable=self._cyclic_status_var,
                  foreground=self.C["fg_muted"], style="Panel.TLabel").pack(anchor="w", pady=(6, 0))

        logs_frame = ttk.LabelFrame(right, text="Диагностика", padding=10)
        logs_frame.pack(fill="x", padx=10, pady=5)

        ttk.Label(logs_frame, text="Журнал, версия и сводка — без имён и людей.",
                  style="Panel.TLabel").pack(anchor="w")
        self._logs_status_var = tk.StringVar(value="")
        ttk.Label(logs_frame, textvariable=self._logs_status_var,
                  foreground=self.C["fg_muted"], style="Panel.TLabel").pack(anchor="w", pady=(4, 8))
        ttk.Button(logs_frame, text="Выгрузить логи", command=self._export_logs).pack(anchor="w")

        about = ttk.LabelFrame(left, text="О программе", padding=10)
        about.pack(fill="x", padx=10, pady=5)
        ttk.Label(about, text="BestCam USB Backup Manager", style="Panel.TLabel").pack(anchor="w")
        self._about_status_var = tk.StringVar(value="")
        ttk.Label(about, textvariable=self._about_status_var,
                  foreground=self.C["fg_muted"], style="Panel.TLabel", wraplength=360,
                  justify="left").pack(anchor="w", fill="x", pady=(6, 0))
        update_btns = ttk.Frame(about, style="Panel.TFrame")
        update_btns.pack(anchor="w", pady=(4, 0))
        ttk.Button(update_btns, text="Проверить обновления", command=self._force_update_check).pack(side="left")
        ttk.Button(update_btns, text="С флешки", command=self._start_offline_update).pack(side="left", padx=(8, 0))

    def _apply_update_status(self, generation, message):
        if generation == self._update_watch_generation:
            self._about_status_var.set(message)

    def _start_update_status_watch(self, start=False, require_network=True):
        self._update_watch_generation += 1
        threading.Thread(target=self._update_status_worker,
                         args=(self._update_watch_generation, start, require_network), daemon=True).start()

    def _update_status_worker(self, generation, start=False, require_network=True):
        def show(message):
            if self.stop_event.is_set() or generation != self._update_watch_generation:
                return
            try:
                self.root.after(0, self._apply_update_status, generation, message)
            except (tk.TclError, RuntimeError):
                pass

        previous = updater.read_update_status() if start else {}
        if self.stop_event.is_set() or generation != self._update_watch_generation:
            return
        if start:
            message = _start_update_service(require_network=require_network)
            if message != UPDATE_STARTED:
                if not require_network:
                    updater._clear_offline_spool()
                show(message)
                return
        deadline = time.monotonic() + 15
        observed = not start or previous.get("active", False)
        while not self.stop_event.is_set() and generation == self._update_watch_generation:
            status = updater.read_update_status()
            observed = (observed or status["active"] or
                        (status["started"] not in (None, "0") and status["started"] != previous.get("started")))
            if not status.get("available", True):
                show(status["message"])
                return
            if observed:
                show(status["message"])
                if not status["active"]:
                    return
            elif time.monotonic() >= deadline:
                show("Служба не начала новую проверку. " + status["message"])
                return
            else:
                show("Ожидание ответа службы обновления...")
            self.stop_event.wait(1)

    def _force_update_check(self):
        if _is_busy(self.workers_data):
            self._update_watch_generation += 1
            self._about_status_var.set("Дождитесь конца сканирования или копирования")
            return
        self._about_status_var.set("Запуск проверки...")
        self._start_update_status_watch(start=True)

    def _start_offline_update(self):
        # Режим обновления без интернета: блокируем программу и ждём флешку
        # с архивом релиза. Саму установку выполняет внешний сервис —
        # установщик перезапускает сервис приложения и убил бы GUI.
        if _is_busy(self.workers_data):
            self._about_status_var.set("Дождитесь конца сканирования или копирования")
            return
        C = self.C
        dlg = tk.Toplevel(self.root)
        dlg.title("Обновление с флешки")
        dlg.configure(bg=C["bg_app"])
        sw = self.root.winfo_screenwidth()
        sh = self.root.winfo_screenheight()
        dlg.geometry(f"{sw}x{sh}+0+0")
        dlg.resizable(False, False)
        dlg.transient(self.root)
        dlg.wait_visibility(dlg)
        dlg.grab_set()
        self._offline_status = tk.StringVar(value="Вставьте флешку с файлом обновления…")
        box = tk.Frame(dlg, bg=C["bg_app"])
        box.place(relx=0.5, rely=0.42, anchor="center")
        tk.Label(box, text="Обновление с флешки", font=("Segoe UI", 24, "bold"),
                 fg=C["fg_main"], bg=C["bg_app"]).pack(pady=(0, 12))
        tk.Label(box, text="Дождитесь флешки с обновлением — дальше всё само",
                 font=("Segoe UI", 14), fg=C["fg_muted"], bg=C["bg_app"]).pack(pady=8)
        tk.Label(box, textvariable=self._offline_status, font=("Segoe UI", 16, "bold"),
                 fg=C["brand"], bg=C["bg_app"], wraplength=sw - 100).pack(pady=20)
        ttk.Button(box, text="Отмена", command=self._cancel_offline_update).pack(pady=20)
        dlg.protocol("WM_DELETE_WINDOW", self._cancel_offline_update)
        if self._offline_wait:
            try:
                dlg.destroy()
            except tk.TclError:
                pass
            return
        self._offline_wait = True
        self._offline_dlg = dlg
        threading.Thread(target=self._offline_watch_worker, daemon=True).start()

    def _cancel_offline_update(self):
        self._offline_wait = False
        dlg, self._offline_dlg = self._offline_dlg, None
        if dlg is not None:
            try:
                dlg.destroy()
            except tk.TclError:
                pass

    def _monitor_uses_dev(self, devname):
        for key, data in self.workers_data.items():
            if key == f"identity:{devname}":
                return data.get("state_raw") in ("identifying", "scanning", "copying")
            if isinstance(data, dict) and data.get("devname") == devname:
                return data.get("state_raw") in ("identifying", "scanning", "copying")
        return False

    def _offline_roots(self):
        """[(devname, mountpoint|None)] съёмных носителей, кроме диска архива."""
        try:
            if platform.system() == "Windows":
                roots = [(letter, f"{letter}:\\")
                         for letter in sorted(get_removable_drives())]
            else:
                roots = list(_get_linux_partitions().items())
        except OSError as error:
            _log_once("offline_roots", f"Не удалось опросить носители для офлайн-обновления: {error}")
            return []
        _log_once("offline_roots", None)
        return [(dev, mp) for dev, mp in roots
                if not (mp and _is_dest_path(mp))]

    def _offline_watch_worker(self):
        current = read_version()
        current_tag = current[0] if current else None
        last_text = ""

        def say(text):
            nonlocal last_text
            if text != last_text:
                last_text = text
                try:
                    self._offline_status.set(text)
                except (tk.TclError, RuntimeError):
                    pass

        owned = {}  # devname -> mountpoint, примонтированные watcher'ом
        set_offline_hold(True)
        try:
            while self._offline_wait:
                roots = self._offline_roots()
                for dev in [d for d in owned if d not in dict(roots)]:
                    _unmount(owned.pop(dev))
                if not roots:
                    say("Вставьте флешку с файлом обновления…")
                for devname, mountpoint in sorted(roots):
                    if not self._offline_wait:
                        break
                    if self._monitor_uses_dev(devname):
                        continue
                    scan_mp = mountpoint
                    if scan_mp is None:
                        if platform.system() == "Windows":
                            continue
                        try:
                            scan_mp = _mount_device(devname)
                        except (OSError, subprocess.SubprocessError):
                            scan_mp = None
                        if not scan_mp:
                            continue
                        owned[devname] = scan_mp
                    found = updater.find_offline_archives(scan_mp)
                    if not found:
                        say("На подключённой флешке обновление не найдено")
                        continue
                    tag, tarball = found[0]
                    ok_tag, error = updater.check_offline_package(tarball)
                    if error:
                        say(f"Архив {tag}: {error}")
                        continue
                    if not updater.needs_update(current_tag, ok_tag):
                        say(f"Версия {ok_tag} уже установлена")
                        continue
                    staged, stage_error = updater.stage_offline_package(tarball)
                    if devname in owned:
                        _unmount(owned.pop(devname))
                    if stage_error:
                        say(stage_error)
                        continue
                    self._offline_wait = False
                    self.root.after(0, lambda: self._after_offline_kick(ok_tag))
                    return
                time.sleep(1.5)
        finally:
            set_offline_hold(False)
            for dev in list(owned):
                _unmount(owned.pop(dev))

    def _after_offline_kick(self, tag):
        dlg, self._offline_dlg = self._offline_dlg, None
        if dlg is not None:
            try:
                dlg.destroy()
            except tk.TclError:
                pass
        self._about_status_var.set(f"Запуск установки {tag} с флешки...")
        self._start_update_status_watch(start=True, require_network=False)

    def _version_text(self):
        v = read_version()
        if not v:
            return "Версия не определена"
        tag, date = v
        try:
            shown = datetime.strptime(date, "%Y-%m-%d").strftime("%d.%m.%y")
        except ValueError:
            return "Версия не определена"
        return f"Версия {tag.lstrip('v')} от {shown}"

    def _refresh_timeout_status(self):
        m = int(self._lock_timeout / 60)
        if m == 0:
            self._timeout_status.set("Автоблокировка отключена")
        else:
            self._timeout_status.set(f"Блокировка через {m} мин. бездействия")

    def _save_lock_timeout(self):
        try:
            minutes = int(self._timeout_var.get().strip())
            minutes = max(0, minutes)
        except ValueError:
            messagebox.showwarning("Ошибка", "Введите целое число минут")
            return
        if not _update_config({"lock_timeout_minutes": minutes}):
            messagebox.showerror("Ошибка", CONFIG_ERROR, parent=self.root)
            return
        self._lock_timeout = minutes * 60
        self._refresh_timeout_status()

    def _save_bay_count(self):
        try:
            count = int(self._bay_count_var.get().strip())
            if not 1 <= count <= MAX_BAY_COUNT:
                raise ValueError
        except ValueError:
            messagebox.showwarning("Ошибка", f"Введите целое число гнёзд от 1 до {MAX_BAY_COUNT}")
            return
        if count < len(self.workers_data):
            messagebox.showwarning(
                "Гнёзда заняты", "Сначала извлеките лишние регистраторы, затем уменьшите количество гнёзд.")
            return
        if not _update_config({"bay_count": count}):
            messagebox.showerror("Ошибка", CONFIG_ERROR, parent=self.root)
            return
        self._bay_count = count
        self._bay_count_var.set(str(count))
        self._build_ports()

    def _save_cyclic_settings(self):
        if not _update_config({"cyclic_enabled": self._cyclic_var.get()}):
            messagebox.showerror("Ошибка", CONFIG_ERROR, parent=self.root)
            return
        self._cyclic_status_var.set("Настройки сохранены")

    def _save_cleanup_settings(self):
        try:
            days = int(self._cleanup_days_var.get().strip())
            if days < 1:
                raise ValueError
        except ValueError:
            messagebox.showwarning("Ошибка", "Введите целое число дней (не менее 1)")
            return
        enabled = self._cleanup_enabled_var.get()
        if not _update_config({"auto_cleanup_enabled": enabled, "auto_cleanup_days": days}):
            messagebox.showerror("Ошибка", CONFIG_ERROR, parent=self.root)
            return
        self._cleanup_enabled = enabled
        self._cleanup_days = days
        self._cleanup_status_var.set("Настройки сохранены")

    def _run_startup_cleanup(self, attempts=60, pause=60, sleep=time.sleep):
        # Автоочистка запускается один раз, при старте, а ей нужна
        # эксклюзивная блокировка. В это же время выгружаются камеры,
        # оставленные в гнёздах, или ставится обновление, поэтому занятую
        # станцию пережидаем, а не отказываемся от очистки до перезапуска.
        for _ in range(attempts):
            if not self._cleanup_worker(self._cleanup_days, "Автоочистка при запуске: ",
                                        retry_busy=True):
                return
            sleep(pause)

    def _cleanup_worker(self, days, prefix="", retry_busy=False):
        """Очистить архив. True — станция занята и очистку стоит повторить."""
        busy = False
        try:
            deleted, freed = cleanup_old_backup_videos(older_than_days=days)
            msg = (f"Удалено {deleted} видео, освобождено {_format_size(freed)}"
                   if deleted else "Старых видео не найдено")
        except usb_monitor.StationBusy as error:
            busy = retry_busy
            msg = ("отложена до конца копирования" if busy
                   else f"Очистка не выполнена: {error}")
            print(f"Автоочистка архива: {msg}", flush=True)
        except OSError as error:
            msg = f"Очистка не выполнена: {error}"
            print(f"Автоочистка архива: {msg}", flush=True)
        try:
            self.root.after(0, self._cleanup_status_var.set, prefix + msg)
        except tk.TclError:
            pass
        return busy

    def _run_cleanup_now(self):
        try:
            days = int(self._cleanup_days_var.get().strip())
            if days < 1:
                raise ValueError
        except ValueError:
            messagebox.showwarning("Ошибка", "Введите целое число дней (не менее 1)")
            return
        self._cleanup_status_var.set("Очистка...")

        threading.Thread(target=self._cleanup_worker, args=(days,), daemon=True).start()

    def _export_logs(self):
        dest = filedialog.askdirectory(
            title="Куда сохранить логи",
            parent=self.root,
        )
        if not dest:
            return
        self._logs_status_var.set("Сбор логов...")

        def _do():
            try:
                exported = export_logs(dest)
                msg = f"Готово: {os.path.basename(exported)}"
            except OSError as e:
                msg = f"Ошибка: {e}"
            try:
                self.root.after(0, lambda: self._logs_status_var.set(msg))
            except tk.TclError:
                pass

        threading.Thread(target=_do, daemon=True).start()

    def _confirm_factory_reset(self):
        if self._reset_in_progress:
            return
        if _is_busy(self.workers_data):
            messagebox.showwarning(
                "Занято",
                "Дождитесь конца сканирования или копирования и повторите сброс.",
                parent=self.root)
            return
        if not messagebox.askyesno(
                "Заводской сброс",
                "Удалить устройства, историю выгрузок, файлы архива, отметки, сотрудников, "
                "пользователей панели, пароль и настройки?\n\n"
                "Журнал действий сохранится. Веб-панель будет выключена.\n\n"
                "Действие необратимо. После сброса программа перезапустится.",
                parent=self.root):
            return
        self._reset_in_progress = True
        self._reset_status_var.set("Сброс...")

        def _do():
            try:
                with self._web_lifecycle:
                    self._web.stop()
                    result = factory_reset(config_path=CONFIG_PATH)
            except (OSError, sqlite3.Error) as e:
                print(f"Заводской сброс не выполнен: {e}", flush=True)
                self.root.after(0, self._finish_factory_reset, None, str(e))
            else:
                print(f"Заводской сброс: устройств {result['devices']}, выгрузок {result['backups']}, "
                      f"записей архива {result['entries']}", flush=True)
                self.root.after(0, lambda: self._finish_factory_reset(result, None))

        threading.Thread(target=_do, daemon=True).start()

    def _finish_factory_reset(self, result, error):
        if error is not None:
            self._reset_in_progress = False
            self._start_web()
            self._reset_status_var.set("")
            messagebox.showerror("Ошибка", error, parent=self.root)
            return
        self._reset_status_var.set(
            f"Удалено: устройств {result['devices']}, "
            f"выгрузок {result['backups']}, записей архива {result['entries']}")
        messagebox.showinfo("Готово", "Настройки сброшены. Программа перезапускается.",
                            parent=self.root)
        self._restart_app()

    def _restart_app(self):
        try:
            main_py = os.path.join(os.path.dirname(os.path.abspath(__file__)), "main.py")
            os.execv(sys.executable, [sys.executable, main_py])
        except OSError as e:
            print(f"Не удалось перезапустить программу: {e}", flush=True)
            messagebox.showwarning("Перезапуск", "Закройте и запустите программу вручную.",
                                   parent=self.root)

    def _change_backup_dest(self):
        current = get_dest_base()
        new_path = filedialog.askdirectory(
            title="Выберите папку для резервных копий",
            initialdir=current if os.path.isdir(current) else os.path.expanduser("~"),
            parent=self.root,
        )
        if not new_path:
            return
        try:
            with usb_monitor.operation_guard(exclusive=True):
                if not ensure_dest_marker(new_path):
                    raise OSError(f"Папка недоступна для архива:\n{new_path}\n\n"
                                  "Выберите папку на отдельном подключённом диске. "
                                  "Запись архива на системный диск запрещена.")
                saved = _update_config(describe_dest_path(new_path), remove_keys=(
                    "backup_dest", "backup_mount_relpath", "backup_fs_uuid", "backup_device_serial"))
        except OSError as error:
            messagebox.showerror("Ошибка", str(error), parent=self.root)
            return
        if not saved:
            messagebox.showerror("Ошибка", CONFIG_ERROR, parent=self.root)
            return
        self.backup_dest_var.set(new_path)
        update_log_location()
        messagebox.showinfo("Готово", f"Папка для резервных копий изменена:\n{new_path}")

    def _refresh_pw_status(self):
        pw = _get_exit_password()
        if pw is None:
            self.pw_status.set(CONFIG_ERROR)
            return
        self.pw_status.set(f"Текущий пароль: {'*' * len(pw)} (длина {len(pw)} симв.)")

    def _change_password(self):
        old = _get_exit_password()
        if old is None:
            messagebox.showerror("Ошибка", CONFIG_ERROR, parent=self.root)
            return
        dlg = tk.Toplevel(self.root)
        dlg.title("Смена пароля")
        dlg.geometry("350x200")
        dlg.resizable(False, False)
        dlg.transient(self.root)
        dlg.wait_visibility(dlg)
        dlg.grab_set()

        ttk.Label(dlg, text="Старый пароль:").pack(pady=(10, 0))
        old_var = tk.StringVar()
        old_entry = ttk.Entry(dlg, textvariable=old_var, show="*", width=30)
        old_entry.pack(pady=5)
        old_entry.focus()

        ttk.Label(dlg, text="Новый пароль:").pack(pady=(5, 0))
        new_var = tk.StringVar()
        new_entry = ttk.Entry(dlg, textvariable=new_var, show="*", width=30)
        new_entry.pack(pady=5)

        err_var = tk.StringVar()
        ttk.Label(dlg, textvariable=err_var, foreground="red").pack()

        def submit():
            if old_var.get().strip() != old:
                err_var.set("Неверный старый пароль")
                return
            if not new_var.get().strip():
                err_var.set("Новый пароль не может быть пустым")
                return
            if not _set_exit_password(new_var.get().strip()):
                err_var.set(CONFIG_ERROR)
                return
            self._refresh_pw_status()
            dlg.destroy()
            messagebox.showinfo("Готово", "Пароль изменён")

        ttk.Button(dlg, text="Сохранить", command=submit).pack(pady=10)

    def _on_close(self):
        C = self.C
        dlg = tk.Toplevel(self.root)
        dlg.title("Подтверждение выхода")
        dlg.configure(bg=C["bg_panel"])
        sw = self.root.winfo_screenwidth()
        sh = self.root.winfo_screenheight()
        w, h = sw // 2, sh // 2
        x, y = (sw - w) // 2, (sh - h) // 2
        dlg.geometry(f"{w}x{h}+{x}+{y}")
        dlg.resizable(False, False)
        dlg.transient(self.root)
        dlg.wait_visibility(dlg)
        dlg.grab_set()

        tk.Label(dlg, text="Выход из приложения",
                 font=("Segoe UI", 20, "bold"),
                 fg=C["fg_main"], bg=C["bg_panel"]).pack(pady=(h // 6, 8))
        tk.Label(dlg, text="Введите пароль для выхода:",
                 font=("Segoe UI", 14),
                 fg=C["fg_muted"], bg=C["bg_panel"]).pack()

        pw_var = tk.StringVar()
        pw_entry = ttk.Entry(dlg, textvariable=pw_var, show="*",
                             width=w // 14, font=("Segoe UI", 14))
        pw_entry.pack(pady=16, ipadx=8, ipady=6)
        pw_entry.focus_set()

        err_var = tk.StringVar()
        tk.Label(dlg, textvariable=err_var, font=("Segoe UI", 12),
                 fg="#f87171", bg=C["bg_panel"]).pack()

        def confirm():
            pw_in = pw_var.get().strip()
            expected = _get_exit_password()
            if expected is None:
                err_var.set(CONFIG_ERROR)
                return
            if pw_in == expected:
                # Без этой строки выход не оставляет в журнале ни следа, и
                # потом не отличить «кто-то вышел по паролю» от «станция не
                # запустилась»: systemd чистый выход намеренно не перезапускает.
                print(f"Выход по паролю — "
                      f"станция остановлена оператором", flush=True)
                dlg.destroy()
                self.stop_event.set()
                with self._web_lifecycle:
                    self._web.stop()
                self.root.destroy()
            else:
                err_var.set("Неверный пароль")

        ttk.Button(dlg, text="Выйти", style="Danger.TButton", command=confirm).pack(pady=20)
        pw_entry.bind("<Return>", lambda e: confirm())
        dlg.bind("<Return>", lambda e: confirm())
        dlg.bind("<Escape>", lambda e: dlg.destroy())
        dlg.protocol("WM_DELETE_WINDOW", dlg.destroy)

    def _get_db(self):
        # Короткое ожидание: вызовы идут на потоке Tk, см. GUI_DB_TIMEOUT.
        return usb_monitor._connect(DB_PATH, timeout=usb_monitor.GUI_DB_TIMEOUT)

    def _device_label(self, dev_id):
        # Подпись вызывается до собственных try в обработчиках кнопок,
        # поэтому ошибка базы здесь не должна ронять обработчик целиком.
        row = None
        try:
            conn = self._get_db()
            try:
                row = conn.execute("SELECT name FROM devices WHERE id = ?", (int(dev_id),)).fetchone()
            finally:
                conn.close()
        except sqlite3.Error as e:
            print(f"Не прочитано имя устройства {dev_id}: {e}", flush=True)
        name = (row[0] if row else "") or ""
        return _short_device_label(dev_id, name)

    def _refresh_search_filters(self):
        conn = self._get_db()
        try:
            devices = conn.execute("SELECT id, name FROM devices ORDER BY id").fetchall()
            people = conn.execute("SELECT DISTINCT person FROM devices WHERE person != '' ORDER BY person").fetchall()
            self._device_filter_ids = {}
            for dev_id, name in devices:
                short = _short_device_label(dev_id, name)
                if short in self._device_filter_ids:
                    short = _friendly_device_label(dev_id, name)
                self._device_filter_ids[short] = dev_id
            dev_list = [""] + list(self._device_filter_ids.keys())
            per_list = [""] + [r[0] for r in people]
            self.search_device["values"] = dev_list
            self.search_person["values"] = per_list
        finally:
            conn.close()

    def _do_search(self):
        for row in self.search_tree.get_children():
            self.search_tree.delete(row)
        self._search_results = []
        self._export_btn.configure(state="disabled", text="Выгрузить (0)")
        self._search_status_var.set("Поиск...")

        self._search_gen += 1
        gen = self._search_gen
        dev_sel = self.search_device.get()
        params_snapshot = {
            "dt_from": self._get_dt_from(),
            "dt_to": self._get_dt_to(),
            "dev_id": self._device_filter_ids.get(dev_sel) if dev_sel else None,
            "person": self.search_person.get(),
            "filetype": self.search_filetype.get(),
            "filename": self.search_filename_var.get().strip().lower(),
        }
        threading.Thread(target=self._search_worker, args=(params_snapshot, gen), daemon=True).start()

    def _search_worker(self, p, gen):
        results = []
        if gen != self._search_gen:
            return
        try:
            conn = self._get_db()
            try:
                # Период сверяется с датой файла, а не сеанса: dest_path — это
                # вся папка DeviceN, и файлы в ней накоплены за все сеансы.
                sql = """
                    SELECT DISTINCT d.id, d.person, d.name, b.dest_path
                    FROM backups b
                    JOIN devices d ON d.id = b.device_id
                    WHERE 1=1
                """
                params = []
                if p["dev_id"] is not None:
                    sql += " AND d.id = ?"
                    params.append(p["dev_id"])
                if p["person"]:
                    sql += " AND d.person = ?"
                    params.append(p["person"])
                sessions = conn.execute(sql, params).fetchall()
            finally:
                conn.close()

            ft = p["filetype"]
            fn_filter = p["filename"]

            seen_paths = set()
            seen_dirs = set()
            for dev_id, person, dev_name, dest_path in sessions:
                if gen != self._search_gen:
                    return
                if not dest_path:
                    continue
                directory = os.path.normcase(os.path.abspath(dest_path))
                if directory in seen_dirs:
                    continue
                seen_dirs.add(directory)
                if not os.path.isdir(dest_path):
                    continue
                for root, _dirs, files in os.walk(dest_path):
                    if gen != self._search_gen:
                        return
                    for fname in files:
                        if gen != self._search_gen:
                            return
                        ext = os.path.splitext(fname)[1].lower()
                        if ft == "Фото" and ext not in IMAGE_EXTS:
                            continue
                        if ft == "Видео" and ext not in VIDEO_EXTS:
                            continue
                        if ft == "Документы" and ext not in DOC_EXTS:
                            continue
                        if fn_filter and fn_filter not in fname.lower():
                            continue
                        fpath = os.path.join(root, fname)
                        if fpath in seen_paths:
                            continue
                        seen_paths.add(fpath)
                        try:
                            mtime = os.path.getmtime(fpath)
                            fsize = os.path.getsize(fpath)
                        except OSError:
                            continue
                        file_dt = datetime.fromtimestamp(mtime)
                        file_iso = file_dt.isoformat(timespec="seconds")
                        if p["dt_from"] and file_iso < p["dt_from"]:
                            continue
                        if p["dt_to"] and file_iso > p["dt_to"]:
                            continue
                        dt_str = file_dt.strftime("%d.%m.%Y %H:%M")
                        results.append({
                            "path": fpath,
                            "filename": fname,
                            "ext": ext,
                            "size": fsize,
                            "device": _short_device_label(dev_id, dev_name),
                            "person": person or "",
                            "datetime": dt_str,
                        })
                        if len(results) >= 500:
                            break
                    if len(results) >= 500:
                        break
                if len(results) >= 500:
                    break
        except (sqlite3.Error, OSError, ValueError) as e:
            print(f"Ошибка поиска: {e}", flush=True)

        try:
            self.root.after(0, self._apply_search_results, results, gen)
        except tk.TclError:
            pass

    def _apply_search_results(self, results, gen):
        if gen != self._search_gen:
            return
        for row in self.search_tree.get_children():
            self.search_tree.delete(row)
        self._search_results = results
        for i, r in enumerate(results):
            self.search_tree.insert("", "end", iid=str(i), values=(
                r["datetime"], r["device"], r["person"],
                r["filename"], r["ext"], self._fmt_size(r["size"]), r["path"],
            ))
        count = len(results)
        limit_note = " (лимит 500)" if count >= 500 else ""
        self._search_status_var.set(f"Найдено: {count} файлов{limit_note}. "
                                    "Выделите строки (Ctrl/Shift), чтобы выгрузить только их")
        self._update_export_btn()

    def _export_targets(self):
        """Выделенные строки, а без выделения — все найденные файлы."""
        selected = [self._search_results[int(i)] for i in self.search_tree.selection()]
        return selected or self._search_results

    def _update_export_btn(self):
        n = len(self._export_targets())
        self._export_btn.configure(state="normal" if n else "disabled", text=f"Выгрузить ({n})")

    def _open_externally(self, path):
        system = platform.system()
        if system in ("Windows", "Darwin"):
            try:
                if system == "Windows":
                    os.startfile(path)
                else:
                    subprocess.Popen(["open", path])
            except OSError as e:
                messagebox.showerror("Ошибка", f"Не удалось открыть файл:\n{e}")
            return

        # Linux/kiosk: xdg-open often has no MIME handler inside the container
        # and exits non-zero without any visible feedback, so try real players
        # first and verify the launched process didn't die immediately.
        ext = os.path.splitext(path)[1].lower()
        if ext in VIDEO_EXTS:
            candidates = [
                ["mpv", "--keep-open=yes"],
                ["ffplay", "-autoexit"],
                ["vlc"],
                ["totem"],
                ["xdg-open"],
            ]
        else:
            candidates = [["xdg-open"], ["eog"], ["feh"]]
        for cmd in candidates:
            exe = shutil.which(cmd[0])
            if not exe:
                continue
            try:
                proc = subprocess.Popen(
                    [exe, *cmd[1:], path],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                )
            except OSError:
                continue
            try:
                rc = proc.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                return  # still running after a second — assume it opened
            if rc == 0:
                return
        messagebox.showerror(
            "Ошибка",
            "Не найдено приложение, способное открыть файл:\n"
            f"{path}\n\n"
            "Установите видеоплеер (mpv/vlc) или настройте xdg-open.",
        )

    def _on_search_dblclick(self, _event):
        sel = self.search_tree.selection()
        if not sel:
            return
        vals = self.search_tree.item(sel[0], "values")
        path = vals[6] if len(vals) > 6 else ""
        if not path or not os.path.isfile(path):
            messagebox.showwarning("Файл не найден", f"Файл не существует:\n{path}")
            return
        ext = os.path.splitext(path)[1].lower()
        if ext in IMAGE_EXTS:
            self._show_image_viewer(path)
        else:
            self._open_externally(path)

    def _show_image_viewer(self, path):
        win = tk.Toplevel(self.root)
        win.title(os.path.basename(path))
        win.configure(bg=self.C["bg_app"])
        sw, sh = self.root.winfo_screenwidth(), self.root.winfo_screenheight()
        w, h = int(sw * 0.8), int(sh * 0.8)
        win.geometry(f"{w}x{h}+{(sw-w)//2}+{(sh-h)//2}")
        # In kiosk mode the WM may not draw window decorations, so the viewer
        # needs its own way to close.
        win.bind("<Escape>", lambda _e: win.destroy())

        photo = None
        if _HAVE_PIL:
            try:
                img = Image.open(path)
                img.thumbnail((w - 20, h - 90))
                photo = _ImageTk.PhotoImage(img)
            except (OSError, ValueError, tk.TclError):
                photo = None
        if photo is None:
            try:
                photo = tk.PhotoImage(file=path)
            except tk.TclError:
                win.destroy()
                self._open_externally(path)
                return

        lbl = tk.Label(win, image=photo, bg=self.C["bg_app"])
        lbl.image = photo
        lbl.pack(expand=True)
        bottom = tk.Frame(win, bg=self.C["bg_app"])
        bottom.pack(fill="x", pady=4)
        tk.Label(bottom, text=path, fg=self.C["fg_muted"], bg=self.C["bg_app"],
                 font=("Segoe UI", 9)).pack(side="left", padx=8)
        ttk.Button(bottom, text="Закрыть", command=win.destroy).pack(side="right", padx=8)

    def _export_found_files(self):
        targets = self._export_targets()
        if not targets:
            return
        dest = filedialog.askdirectory(
            title="Выберите папку для выгрузки файлов",
            parent=self.root,
        )
        if not dest:
            return
        if not _archive_path_allowed(dest):
            messagebox.showerror("Выгрузка запрещена",
                                 "Выберите папку на отдельном подключённом диске. "
                                 "Запись архива на системный диск запрещена.", parent=self.root)
            return
        count = len(targets)
        if not messagebox.askyesno(
            "Подтверждение",
            f"Выгрузить {count} файлов в:\n{dest}?",
            parent=self.root,
        ):
            return
        self._export_btn.configure(state="disabled", text="Выгрузка...")
        threading.Thread(target=self._export_worker,
                         args=(list(targets), dest), daemon=True).start()

    def _export_worker(self, results, dest):
        ok = 0
        errors = []
        for r in results:
            try:
                dst = os.path.join(dest, r["filename"])
                if os.path.exists(dst):
                    base, ext = os.path.splitext(r["filename"])
                    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
                    dst = os.path.join(dest, f"{base}_{ts}{ext}")
                _copy_archive_file(r["path"], dst, preserve_mode=False)
                ok += 1
            except (OSError, KeyError, ValueError) as e:
                errors.append(f"{r['filename']}: {e}")
        if errors:
            print(f"Экспорт в {dest}: выгружено {ok}, не выгружено {len(errors)}:\n  "
                  + "\n  ".join(errors), flush=True)
        try:
            self.root.after(0, self._export_done, ok, errors)
        except tk.TclError:
            pass

    def _export_done(self, ok, errors):
        self._update_export_btn()
        if errors:
            shown = "\n".join(errors[:5])
            more = f"\n...и ещё {len(errors)-5}" if len(errors) > 5 else ""
            messagebox.showwarning("Выгрузка завершена",
                                   f"Скопировано: {ok}\nОшибок: {len(errors)}\n\n{shown}{more}")
        else:
            messagebox.showinfo("Выгрузка завершена", f"Скопировано файлов: {ok}")

    def _reset_search(self):
        self._reset_search_dates()
        self.search_device.set("")
        self.search_person.set("")
        self.search_filetype.set("Все")
        self.search_filename_var.set("")
        self._refresh_search_filters()
        self._do_search()

    def _refresh_devices(self):
        for row in self.dev_tree.get_children():
            self.dev_tree.delete(row)
        conn = self._get_db()
        try:
            for row in conn.execute("SELECT id, serial, label, name, person, first_seen, last_seen FROM devices ORDER BY id"):
                self.dev_tree.insert("", "end", values=(
                    row[0], row[1], row[2], row[3], row[4], row[5][:19], row[6][:19],
                ))
        finally:
            conn.close()

    def _on_device_select(self, _e):
        sel = self.dev_tree.selection()
        if sel:
            vals = self.dev_tree.item(sel[0], "values")
            self.edit_dev_id.delete(0, "end")
            self.edit_dev_id.insert(0, vals[0])
            self.edit_name.delete(0, "end")
            self.edit_name.insert(0, vals[3])
            self.edit_person.delete(0, "end")
            self.edit_person.insert(0, vals[4])

    def _rename_device(self):
        dev_id = self.edit_dev_id.get().strip()
        name = self.edit_name.get().strip()
        if not dev_id:
            messagebox.showwarning("Ошибка", "Выберите устройство из списка")
            return
        conn = self._get_db()
        try:
            conn.execute("UPDATE devices SET name = ? WHERE id = ?", (name, int(dev_id)))
            conn.commit()
            print(f"Устройство {dev_id}: имя «{name}»", flush=True)
            messagebox.showinfo("Готово", f"Устройство {dev_id} переименовано в {name or '(без имени)'}")
            for did, data in self.workers_data.items():
                if did == int(dev_id):
                    data["device"] = name or str(dev_id)
            self._refresh_workers()
            self._refresh_devices()
            self._refresh_search_filters()
        except (sqlite3.Error, ValueError) as e:
            print(f"Не удалось переименовать устройство {dev_id}: {e}", flush=True)
            messagebox.showerror("Ошибка", str(e))
        finally:
            conn.close()

    def _assign_person(self):
        dev_id = self.edit_dev_id.get().strip()
        person = self.edit_person.get().strip()
        if not dev_id:
            messagebox.showwarning("Ошибка", "Выберите устройство из списка")
            return
        label = self._device_label(dev_id)
        conn = self._get_db()
        try:
            conn.execute("""UPDATE devices SET person = ?,
                            employee_id = CASE WHEN person = ? THEN employee_id END
                            WHERE id = ?""", (person, person, int(dev_id)))
            conn.commit()
            print(f"Устройство {dev_id}: закреплено за «{person}»", flush=True)
            messagebox.showinfo("Готово", f"{label} назначен на {person or '(не указан)'}")
            self._refresh_devices()
            self._refresh_search_filters()
        except (sqlite3.Error, ValueError) as e:
            print(f"Не удалось закрепить устройство {dev_id}: {e}", flush=True)
            messagebox.showerror("Ошибка", str(e))
        finally:
            conn.close()

    def _clean_device_videos(self):
        dev_id = self.edit_dev_id.get().strip()
        if not dev_id:
            messagebox.showwarning("Ошибка", "Выберите устройство из списка")
            return
        if usb_monitor._positive_id(dev_id) is None:
            messagebox.showwarning("Ошибка", "Некорректный номер устройства")
            return

        label = self._device_label(dev_id)
        dev_dir = os.path.join(get_dest_base(), f"Device{dev_id}")
        if not os.path.isdir(dev_dir):
            messagebox.showinfo("Нет данных", f"Папка устройства {label} не найдена")
            return

        videos = []
        total_size = 0
        for root, _dirs, files in os.walk(dev_dir):
            for name in files:
                if os.path.splitext(name)[1].lower() in VIDEO_EXTS:
                    fp = os.path.join(root, name)
                    try:
                        total_size += os.path.getsize(fp)
                    except OSError:
                        pass
                    videos.append(fp)

        if not videos:
            messagebox.showinfo("Нет видео", f"В {label} нет видеофайлов")
            return

        size_mb = total_size / (1024 * 1024)
        if not messagebox.askyesno(
            "Подтверждение",
            f"Удалить {len(videos)} видеофайлов "
            f"({size_mb:.1f} МБ) из папки {label}?\n\n"
            f"Это действие необратимо."
        ):
            return

        try:
            deleted, _freed = cleanup_old_backup_videos(older_than_days=None, device_id=dev_id)
        except (OSError, ValueError) as error:
            print(f"Удаление видео устройства {dev_id} не выполнено: {error}", flush=True)
            messagebox.showerror("Очистка не выполнена", str(error), parent=self.root)
            return
        messagebox.showinfo("Готово", f"Удалено видеофайлов: {deleted} из {len(videos)}")

    def _start_monitor(self):
        self.stop_event.clear()
        self.mon_status.set("Мониторинг: запуск...")

        def _run():
            try:
                self.progress_queue.put(("_status_", "", "info", 0, 0, "Мониторинг USB запущен"))
                monitor_usb(2, self.stop_event, self.progress_queue)
            # Последний рубеж потока мониторинга: любая ошибка должна дойти до журнала и окна.
            except Exception as e:
                print(f"Мониторинг USB остановился с ошибкой\n{traceback.format_exc()}", flush=True)
                self.progress_queue.put(("_status_", "", "error", 0, 0, f"Ошибка: {e}"))

        self.monitor_thread = threading.Thread(target=_run, daemon=True)
        self.monitor_thread.start()

    def _poll_queue(self):
        try:
            while True:
                raw = self.progress_queue.get_nowait()
                device_id, display_id, state, current, total, msg = raw[:6]
                devname = raw[6] if len(raw) > 6 else ""

                if device_id == "_removed_":
                    # Плитку сразу не убираем. При сбросе хаба карта уходит и
                    # через пару секунд возвращается под другим именем: если
                    # гасить экран на каждое такое исчезновение, оператор видит
                    # мигание всей стойки и не понимает, что происходит.
                    # Плитка держится за номер регистратора и переживает
                    # переподключение; не вернулась за DETACH_GRACE — гаснет.
                    if display_id.startswith("usb:"):
                        # Отпущенный регистратор вынули руками: ждать нечего.
                        for did in [d for d, row in self.workers_data.items() if row.get("devname") == display_id]:
                            self.workers_data.pop(did)
                        self._refresh_workers()
                        continue
                    marked = []
                    for did, data in self.workers_data.items():
                        if data.get("devname") == display_id and not data.get("detached_at"):
                            previous = dict(data)
                            data["state_raw"] = "detached"
                            if not _go_quiet(data, previous):
                                data["state"] = "Переподключение"
                                data["message"] = "Устройство переподключается..."
                            data["detached_at"] = time.time()
                            data["detached_glitch"] = bool(getattr(self, "_bus_glitch", False))
                            marked.append(did)
                    if marked:
                        print(f"  Плитка ждёт возвращения: {display_id} -> {marked}",
                              flush=True)
                    self._refresh_workers()
                    continue

                if device_id == "_bus_":
                    # Пока шина не вернулась, плитки не гаснут: карты придут
                    # обратно под другими именами, и гасить их значит показать
                    # оператору мигание всей стойки вместо работы. Когда шина
                    # вернулась, отсчёт начинается заново — с этого момента,
                    # а не с пропажи имени устройства.
                    self._bus_glitch = (display_id == "glitch")
                    if not self._bus_glitch:
                        back = time.time()
                        for data in self.workers_data.values():
                            if data.get("detached_at") and data.get("detached_glitch"):
                                data["detached_at"] = back
                    print(f"  Плитки: шина {'сбоит' if self._bus_glitch else 'в порядке'}",
                          flush=True)
                    continue

                if device_id == "_status_":
                    self.mon_status.set(msg)
                    self._refresh_workers()
                    continue

                if total and total > 0:
                    pct = int(current / total * 100)
                else:
                    pct = 0

                if state == "error" and device_id == f"identity:{devname}":
                    # Сбой после определения номера приходит без номера: красим
                    # уже существующую плитку этого устройства, а не заводим вторую.
                    for key, row in self.workers_data.items():
                        if isinstance(key, int) and row.get("devname") == devname:
                            device_id, display_id = key, row.get("device", display_id)
                            break

                if isinstance(device_id, int):
                    pending_id = f"identity:{devname}"
                    self.workers_data.pop(pending_id, None)
                    if pending_id in self.port_assignment:
                        freed = self.port_assignment.pop(pending_id)
                        # Если плитка этого устройства уже где-то есть, оставляем
                        # её на месте: иначе гнездо переезжает, а в старом
                        # остаётся вторая плитка с тем же номером — мёртвая.
                        if device_id not in self.port_assignment:
                            self.port_assignment[device_id] = freed

                previous = self.workers_data.get(device_id, {})
                port = (previous.get("port") if previous.get("devname") == devname else None)                     or _usb_port(devname) or previous.get("port")
                self.workers_data[device_id] = {
                    "port": port,
                    "device": display_id,
                    "state": {"identifying": "Определение ID", "scanning": "Сканирование", "copying": "Копирование", "done": "Готово", "error": "Ошибка",
                              "detached": "Переподключение", "stopped": "Остановлено"}.get(state, state),
                    "state_raw": state,
                    "progress": f"{pct}% ({self._fmt_size(current)} / {self._fmt_size(total)})" if total else msg,
                    "percent": pct,
                    "files": str(current) if state == "copying" else "",
                    "size": self._fmt_size(total),
                    "message": msg,
                    "devname": devname,
                }
                if state == "detached":
                    # Отсчёт ожидания начинается с первой такой строки: если
                    # отключение устройства так и не придёт, плитка всё равно
                    # погаснет сама и не повиснет серой навсегда.
                    row = self.workers_data[device_id]
                    _go_quiet(row, previous)
                    row["detached_at"] = previous.get("detached_at") or time.time()
                    row["detached_glitch"] = previous.get(
                        "detached_glitch", bool(getattr(self, "_bus_glitch", False)))
                self._refresh_workers()
        except queue.Empty:
            pass

        # Устройства, которые так и не вернулись за отведённое время, гаснут.
        # Вернувшиеся сюда не попадают: их сообщения перезаписывают строку
        # целиком, вместе с отметкой об отключении.
        if _reveal_detached(self.workers_data, time.time()):
            self._refresh_workers()
        gone = [] if getattr(self, "_bus_glitch", False) else _detached_too_long(
            self.workers_data, time.time())
        for did in gone:
            self.workers_data.pop(did, None)
        if gone:
            print(f"  Не вернулись, плитки погашены: {gone}", flush=True)
            self._refresh_workers()

        # Выполняется на каждом тике (раз в 200мс) независимо от того, было ли
        # что-то в очереди — один большой файл может копироваться минутами без
        # единого сообщения в очереди, и маркер не должен за это время устареть.
        if _is_busy(self.workers_data):
            touch_copying_marker()

        try:
            self.root.after(POLL_MS, self._poll_queue)
        except tk.TclError:
            pass

    def _refresh_workers(self):
        rows = _tile_rows(self.workers_data)
        tracked = set(rows)
        for index, port in enumerate(self.ports):
            did = port["device_id"]
            # Гаснет и плитка отключённого, и плитка, чей регистратор переезжает в другое гнездо.
            if did is not None and (did not in tracked or self.port_assignment.get(did) != index):
                port["device_id"] = None
                if did not in tracked:
                    self.port_assignment.pop(did, None)
                port["preview"].configure(text="Простой", bg=self.C["accent"])
                port["status"].configure(text="Нет передачи данных")

        for dev_id, data in rows.items():
            state = data["state"]
            if dev_id in self.port_assignment:
                pi = self.port_assignment[dev_id]
            else:
                pi = _pick_bay(data.get("port"), getattr(self, "_bay_ports", {}),
                               set(self.port_assignment.values()), len(self.ports))
                if pi is None:
                    continue
                self.port_assignment[dev_id] = pi
            port = self.ports[pi]
            port["device_id"] = dev_id

            if state == "Переподключение":
                bg = self.C["bg_surface"]
                preview_text = data["device"]
                status_text = data.get("message", "Переподключение...")
            elif state == "Сканирование":
                bg = self.C["accent"]
                preview_text = data["device"]
                status_text = f"Сканирование... {data.get('message', '')}"
            elif state == "Копирование":
                bg = self.C["accent_warn"]
                preview_text = data["device"]
                status_text = data.get("progress", "Копирование...")
            elif state == "Остановлено":
                bg = self.C["bg_surface"]
                preview_text = data["device"]
                status_text = f"Копирование остановлено • {data.get('progress', '')}"
            elif state == "Готово":
                bg = self.C["accent_ok"]
                preview_text = data["device"]
                status_text = data.get("message", "Готово")
            elif state == "Ошибка":
                bg = "#dc2626"
                preview_text = data["device"]
                status_text = data.get("message", "Ошибка")
            else:
                bg = self.C["bg_surface"]
                preview_text = data["device"]
                status_text = data.get("message", state)

            port["preview"].configure(text=preview_text, bg=bg)
            port["status"].configure(text=status_text)

        self._overflow_status.set(
            f"Подключено {len(tracked)} регистраторов, показано {len(self.ports)}. "
            "Увеличьте количество гнёзд в настройках."
            if len(tracked) > len(self.ports) else "")
        web_bays.publish(_bay_states(self.ports, self.workers_data))

    # --- Веб-панель ----------------------------------------------------------

    def _prepare_web(self):
        if self.stop_event.is_set():
            return
        try:
            with closing(web_db.connect()) as conn:
                web_db.migrate(conn)
                exit_password = _get_exit_password()
                if exit_password:
                    web_auth.ensure_admin(conn, exit_password)
        except usb_monitor.StationBusy:
            self._web_status.set("Веб-панель ждёт окончания установки")
            self.root.after(1000, self._prepare_web)
            return
        except (OSError, sqlite3.Error) as error:
            text = f"Веб-панель не запущена. База недоступна: {error}"
            print(text, flush=True)
            self._web_status.set(text)
            return
        self._web_db_ready = True
        self._refresh_web_users()
        self._start_web()

    def _start_web(self):
        """Запустить или перезапустить панель по config.json (в фоне: сертификат создаётся небыстро)."""
        if not self._web_db_ready:
            return

        def run():
            with self._web_lifecycle:
                if self._reset_in_progress or self.stop_event.is_set():
                    return
                text = self._apply_web_server_settings()
            try:
                self.root.after(0, self._web_status.set, text)
            except (tk.TclError, RuntimeError):
                pass
        threading.Thread(target=run, daemon=True).start()

    def _apply_web_server_settings(self):
        cfg = web_settings.current()
        if not cfg["web_enabled"]:
            self._web.stop()
            return CONFIG_ERROR if cfg.get("_config_unreadable") else "Веб-панель выключена"
        try:
            cert, key = ((cfg["web_cert"], cfg["web_key"]) if cfg["web_cert"] or cfg["web_key"]
                         else web_tls.ensure_self_signed(WEB_CERT_DIR))
            self._web.restart(cfg["web_port"], cert, key, host="")
            return self._web_running_text()
        except Exception as error:  # noqa: BLE001
            print(f"Веб-панель не запущена: {error}", flush=True)
            return (f"Веб-панель не запущена: {error}"
                    + (f". Работает прежний порт {self._web.port}" if self._web.port else ""))

    def _web_running_text(self):
        text = "Веб-панель работает: " + (", ".join(self._web.addresses()) or f"порт {self._web.port}")
        if not web_settings.current()["web_external"]:
            text += ". Для входа из интернета впишите внешний адрес и пробросьте порт на роутере"
        if not self._web_users:
            text += ". Пользователей ещё нет: добавьте первого ниже"
        return text

    def _web_external_changed(self):
        # Внешний адрес только показывается: перезапускать панель ради него не нужно.
        self._load_web_form()
        if self._web.port:
            self._web_status.set(self._web_running_text())

    def _on_web_settings(self, changed):
        """Применить настройки, изменённые из веб-панели, без перезапуска станции."""
        cfg = _load_config()
        if "bay_count" in changed:
            self._bay_count = _get_bay_count(cfg)
            self._bay_count_var.set(str(self._bay_count))
            self._build_ports()
        if "lock_timeout_minutes" in changed:
            self._lock_timeout = int(cfg.get("lock_timeout_minutes", 10)) * 60
            self._timeout_var.set(str(int(self._lock_timeout / 60)))
            self._refresh_timeout_status()
        if changed & {"auto_cleanup_enabled", "auto_cleanup_days"}:
            self._cleanup_enabled = bool(cfg.get("auto_cleanup_enabled", False))
            self._cleanup_days = int(cfg.get("auto_cleanup_days", 30))
            self._cleanup_enabled_var.set(self._cleanup_enabled)
            self._cleanup_days_var.set(str(self._cleanup_days))
        if "cyclic_enabled" in changed:
            self._cyclic_var.set(bool(cfg.get("cyclic_enabled", False)))
        if changed & WEB_KEYS:
            self._load_web_form()
            self._start_web()
        elif "web_external" in changed:
            self._web_external_changed()

    def _web_call(self, func, *args, ok=None):
        """Выполнить действие сервиса панели от имени станции и показать результат."""
        if not self._web_db_ready:
            messagebox.showwarning("Веб-панель", self._web_status.get())
            return None
        try:
            conn = web_db.connect()
            try:
                result = func(conn, STATION_USER, *args)
            finally:
                conn.close()
        except (WebInvalid, WebDenied) as error:
            messagebox.showwarning("Веб-панель", str(error))
            return None
        except sqlite3.Error as error:
            messagebox.showerror("Веб-панель", f"База недоступна: {error}")
            return None
        if ok:
            messagebox.showinfo("Веб-панель", ok)
        return True if result is None else result

    def _build_web_tab(self, nb):
        C = self.C
        tab = ttk.Frame(nb)
        self._web_tab = tab
        nb.add(tab, text="Веб-панель")
        top = ttk.LabelFrame(tab, text="Доступ из браузера", padding=10)
        top.pack(fill="x", padx=10, pady=(8, 4))
        ttk.Label(top, textvariable=self._web_status, foreground=C["brand"], wraplength=900,
                  style="Panel.TLabel").pack(anchor="w")
        row = ttk.Frame(top, style="Panel.TFrame")
        row.pack(anchor="w", pady=(6, 0))
        self._web_enabled_var = tk.BooleanVar()
        ttk.Checkbutton(row, text="Включена", variable=self._web_enabled_var).pack(side="left")
        ttk.Label(row, text="  Порт:", style="Panel.TLabel").pack(side="left")
        self._web_port_var = tk.StringVar()
        ttk.Entry(row, textvariable=self._web_port_var, width=6).pack(side="left", padx=4)
        ttk.Label(row, text="  Внешний адрес (белый IP или имя):", style="Panel.TLabel").pack(side="left")
        self._web_external_var = tk.StringVar()
        ttk.Entry(row, textvariable=self._web_external_var, width=22).pack(side="left", padx=4)
        ttk.Button(row, text="Применить", command=self._save_web_settings).pack(side="left", padx=4)
        cert_row = ttk.Frame(top, style="Panel.TFrame")
        cert_row.pack(anchor="w", pady=(6, 0))
        self._web_cert_var = tk.StringVar()
        ttk.Label(cert_row, textvariable=self._web_cert_var, style="Panel.TLabel").pack(side="left")
        ttk.Button(cert_row, text="Свой сертификат", command=self._choose_web_cert).pack(side="left", padx=6)
        ttk.Button(cert_row, text="Самоподписанный", command=self._use_self_signed).pack(side="left")

        users_box = ttk.LabelFrame(tab, text="Пользователи панели", padding=10)
        users_box.pack(fill="both", expand=True, padx=10, pady=4)
        buttons = ttk.Frame(users_box, style="Panel.TFrame")
        buttons.pack(side="bottom", fill="x", pady=(6, 0))
        for text, command in (("Добавить", lambda: self._web_user_dialog(None)),
                              ("Изменить", self._edit_selected_web_user),
                              ("Сбросить пароль", self._reset_web_password),
                              ("Журнал действий", self._show_web_audit)):
            ttk.Button(buttons, text=text, command=command).pack(side="left", padx=(0, 6))
        cols = ("login", "name", "perms", "state")
        self._web_users_tree = ttk.Treeview(users_box, columns=cols, show="headings", height=5)
        for col, title, width in (("login", "Логин", 120), ("name", "ФИО", 180),
                                  ("perms", "Права", 420), ("state", "Состояние", 130)):
            self._web_users_tree.heading(col, text=title)
            self._web_users_tree.column(col, width=width)
        self._web_users_tree.pack(fill="both", expand=True)
        self._web_users_tree.bind("<Double-1>", lambda _e: self._edit_selected_web_user())
        self._web_users = {}
        self._load_web_form()

    def _load_web_form(self):
        cfg = web_settings.current()
        self._web_enabled_var.set(cfg["web_enabled"])
        self._web_port_var.set(str(cfg["web_port"]))
        self._web_external_var.set(cfg["web_external"])
        self._web_cert_var.set(f"Сертификат: {cfg['web_cert']}" if cfg["web_cert"]
                               else "Сертификат: самоподписанный (браузер один раз предупредит)")

    def _apply_web_changes(self, changes):
        changed = self._web_call(web_settings.write, "local", changes)
        if changed:
            self._load_web_form()
            if changed is not True and changed & WEB_KEYS:
                self._web_status.set("Веб-панель: перезапуск...")
                self._start_web()
            elif changed is not True and "web_external" in changed:
                self._web_external_changed()

    def _save_web_settings(self):
        try:
            port = int(self._web_port_var.get().strip())
        except ValueError:
            messagebox.showwarning("Веб-панель", "Порт — число от 1 до 65535")
            return
        external = re.sub(r"^https?://", "", self._web_external_var.get().strip()).rstrip("/")
        self._apply_web_changes({"web_enabled": bool(self._web_enabled_var.get()), "web_port": port,
                                 "web_external": external})

    def _choose_web_cert(self):
        cert = filedialog.askopenfilename(title="Файл сертификата (PEM)", parent=self.root)
        if not cert:
            return
        key = filedialog.askopenfilename(title="Файл закрытого ключа (PEM)", parent=self.root)
        if not key:
            return
        try:
            web_tls.make_context(cert, key)
        except (OSError, ssl.SSLError) as error:
            messagebox.showwarning("Веб-панель", f"Сертификат не подходит: {error}")
            return
        self._apply_web_changes({"web_cert": cert, "web_key": key})

    def _use_self_signed(self):
        self._apply_web_changes({"web_cert": "", "web_key": ""})

    def _refresh_web_users(self):
        if not self._web_db_ready:
            return
        users = self._web_call(web_users.list_users) or []
        tree = self._web_users_tree
        tree.delete(*tree.get_children())
        self._web_users = {}
        for user in users if users is not True else []:
            state = ("Отключён" if not user.active else "Ждёт смены пароля" if user.must_change else "Активен")
            iid = tree.insert("", "end", values=(user.login, user.full_name,
                                                 ", ".join(PERMISSIONS[p] for p in sorted(user.permissions)
                                                           if p in PERMISSIONS), state))
            self._web_users[iid] = user

    def _edit_selected_web_user(self):
        selected = self._web_users_tree.selection()
        if not selected:
            messagebox.showinfo("Веб-панель", "Выберите пользователя в списке")
            return
        user_id = self._web_users[selected[0]].id
        self._refresh_web_users()
        user = next((u for u in self._web_users.values() if u.id == user_id), None)
        if user is not None:
            self._web_user_dialog(user)

    def _web_user_dialog(self, user):
        C = self.C
        dlg = tk.Toplevel(self.root)
        dlg.title("Пользователь панели")
        dlg.configure(bg=C["bg_panel"])
        dlg.transient(self.root)
        dlg.wait_visibility(dlg)
        dlg.grab_set()
        body = ttk.Frame(dlg, style="Panel.TFrame", padding=14)
        body.pack(fill="both", expand=True)
        login_var = tk.StringVar(value=user.login if user else "")
        name_var = tk.StringVar(value=user.full_name if user else "")
        pass_var = tk.StringVar()
        fields = [("Логин", login_var, {}), ("ФИО", name_var, {})]
        if user is None:
            fields.append(("Начальный пароль (от 8 символов)", pass_var, {"show": "*"}))
        for row, (label, var, extra) in enumerate(fields):
            ttk.Label(body, text=label, style="Panel.TLabel").grid(row=row, column=0, sticky="w", pady=3)
            entry = ttk.Entry(body, textvariable=var, width=30, **extra)
            entry.grid(row=row, column=1, sticky="we", pady=3)
            if user is not None and var is login_var:
                entry.state(["disabled"])
        perms = {}
        box = ttk.LabelFrame(body, text="Права", padding=8)
        box.grid(row=len(fields), column=0, columnspan=2, sticky="we", pady=6)
        for n, (code, title) in enumerate(PERMISSIONS.items()):
            perms[code] = tk.BooleanVar(value=(code in user.permissions) if user else code == "view")
            ttk.Checkbutton(box, text=title, variable=perms[code]).grid(row=n // 2, column=n % 2, sticky="w", padx=4)
        if user is not None:
            active_var = tk.BooleanVar(value=user.active)
            ttk.Checkbutton(body, text="Учётная запись активна", variable=active_var).grid(
                row=len(fields) + 1, column=0, columnspan=2, sticky="w")

        def save():
            chosen = [code for code, var in perms.items() if var.get()]
            if user is None:
                done = self._web_call(web_users.create_user, "local", login_var.get().strip(), name_var.get().strip(),
                                      pass_var.get(), chosen)
            else:
                done = self._web_call(web_users.update_user, "local", user.id, name_var.get().strip(), chosen,
                                      bool(active_var.get()), user.public())
            if done:
                dlg.destroy()
                self._refresh_web_users()

        btns = ttk.Frame(body, style="Panel.TFrame")
        btns.grid(row=len(fields) + 2, column=0, columnspan=2, sticky="e", pady=(10, 0))
        ttk.Button(btns, text="Сохранить", command=save).pack(side="left", padx=4)
        ttk.Button(btns, text="Отмена", command=dlg.destroy).pack(side="left")
        dlg.bind("<Escape>", lambda _e: dlg.destroy())

    def _reset_web_password(self):
        selected = self._web_users_tree.selection()
        if not selected:
            messagebox.showinfo("Веб-панель", "Выберите пользователя в списке")
            return
        user = self._web_users[selected[0]]
        password = simpledialog.askstring(
            "Сброс пароля", f"Новый пароль для {user.login} (от 8 символов).\n"
            "При входе пользователь должен будет сменить его.", show="*", parent=self.root)
        if password is not None and self._web_call(web_users.reset_password, "local", user.id, password,
                                                    ok="Пароль сброшен"):
            self._refresh_web_users()

    def _show_web_audit(self):
        C = self.C
        win = tk.Toplevel(self.root)
        win.title("Журнал действий веб-панели")
        win.configure(bg=C["bg_app"])
        win.transient(self.root)
        sw, sh = self.root.winfo_screenwidth(), self.root.winfo_screenheight()
        win.geometry(f"{sw - 80}x{sh - 120}+40+60")
        bar = ttk.Frame(win, padding=8)
        bar.pack(fill="x")
        login_var, since_var, until_var = tk.StringVar(), tk.StringVar(), tk.StringVar()
        for label, var in (("Пользователь", login_var), ("С (ГГГГ-ММ-ДД)", since_var), ("По", until_var)):
            ttk.Label(bar, text=label).pack(side="left", padx=(8, 4))
            ttk.Entry(bar, textvariable=var, width=12).pack(side="left")
        cols = ("at", "login", "ip", "action", "target", "details")
        tree = ttk.Treeview(win, columns=cols, show="headings")
        for col, title, width in (("at", "Время", 150), ("login", "Пользователь", 110), ("ip", "Адрес", 110),
                                  ("action", "Действие", 150), ("target", "Объект", 260), ("details", "Подробности", 300)):
            tree.heading(col, text=title)
            tree.column(col, width=width)
        tree.pack(fill="both", expand=True, padx=8)

        def load():
            since, until = since_var.get().strip(), until_var.get().strip()
            entries = self._web_call(web_audit.find, login_var.get().strip(),
                                     since and f"{since}T00:00:00", until and f"{until}T23:59:59")
            tree.delete(*tree.get_children())
            for e in entries if isinstance(entries, list) else []:
                tree.insert("", "end", values=(e.at.replace("T", " "), e.login, e.ip, e.action, e.target, e.details))

        ttk.Button(bar, text="Показать", command=load).pack(side="left", padx=8)
        ttk.Button(bar, text="Закрыть", command=win.destroy).pack(side="right")
        win.bind("<Escape>", lambda _e: win.destroy())
        load()

    def _fmt_size(self, b):
        for unit in ("B", "KB", "MB", "GB", "TB"):
            if b < 1024:
                return f"{b:.1f} {unit}"
            b /= 1024
        return f"{b:.1f} PB"

    def run(self):
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self.root.mainloop()


def launch():
    # Служба запускает GUI напрямую, минуя main.py.
    update_log_location(start=True)
    threading.Thread(target=usb_monitor.append_system_diagnostics, daemon=True).start()
    App().run()


if __name__ == "__main__":
    launch()
