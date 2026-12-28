"""Настройки станции, доступные из панели. Диск архива меняется только на станции."""

import os
import re
import socket

import usb_monitor
from web.repositories import audit
from web.services import Invalid, auth

DEFAULTS = {
    "bay_count": 10, "lock_timeout_minutes": 10, "auto_cleanup_enabled": False,
    "auto_cleanup_days": 30, "cyclic_enabled": False,
    "web_enabled": True, "web_port": 443, "web_cert": "", "web_key": "",
    "web_external": "",
}
# Белый IP или имя, по которому панель открывают из интернета; станция его сама не знает.
_EXTERNAL = re.compile(r"[A-Za-z0-9.-]{1,253}(:([1-9][0-9]{0,4}))?")


def _int(low, high):
    return lambda v: type(v) is int and low <= v <= high


_VALID = {
    "bay_count": _int(1, usb_monitor.MAX_BAY_COUNT),
    "lock_timeout_minutes": _int(0, 1440),
    "auto_cleanup_enabled": lambda v: type(v) is bool,
    "auto_cleanup_days": _int(1, 3650),
    "cyclic_enabled": lambda v: type(v) is bool,
    "web_enabled": lambda v: type(v) is bool,
    "web_port": _int(1, 65535),
    "web_cert": lambda v: isinstance(v, str),
    "web_key": lambda v: isinstance(v, str),
    "web_external": lambda v: isinstance(v, str) and (v == "" or bool(_EXTERNAL.fullmatch(v))
                                                       and int(v.partition(":")[2] or 1) <= 65535),
}


def panel_urls(ips, port, external=""):
    """Ссылки на панель: внешний адрес первым, затем адреса в сети станции."""
    if not port:
        return []
    suffix = "" if port == 443 else f":{port}"
    urls = [f"https://{external}{'' if ':' in external else suffix}"] if external else []
    return urls + [f"https://{ip}{suffix}" for ip in ips]


def _check_port_free(port):
    """Занятый порт не сохраняем: иначе после перезагрузки панель не поднимется."""
    probe = socket.socket()
    try:
        if os.name != "nt":
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        probe.bind(("", port))
    except OSError as error:
        raise Invalid(f"Порт {port} занят или недоступен: {error.strerror or error}") from None
    finally:
        probe.close()


def current():
    cfg = usb_monitor._load_config()
    values = {key: cfg.get(key, default) for key, default in DEFAULTS.items()}
    if cfg.get("_config_unreadable") or any(not _VALID[key](value) for key, value in values.items()
                                            if key.startswith("web_")):
        values["web_enabled"] = False
        values["_config_unreadable"] = True
    return values


def read(actor):
    auth.require(actor, "settings")
    data = current()
    version = usb_monitor.read_version()
    data["version"] = version[0] if version else ""
    data["backup_dest"] = usb_monitor.get_dest_base()
    return data


def write(conn, actor, ip, changes):
    """Сохранить настройки; вернуть множество действительно изменённых ключей."""
    auth.require(actor, "settings")
    if not isinstance(changes, dict):
        raise Invalid("Ожидались настройки")
    for key, value in changes.items():
        if key not in _VALID:
            raise Invalid(f"Настройку «{key}» нельзя менять из панели")
        if not _VALID[key](value):
            raise Invalid(f"Неверное значение «{key}»")
    old = current()
    changed = {key for key, value in changes.items() if old.get(key) != value}
    if "web_port" in changed:
        _check_port_free(changes["web_port"])
    if changed:
        if not usb_monitor.update_config({key: changes[key] for key in changed}):
            raise Invalid("Не удалось сохранить настройки")
        audit.add(conn, actor.login, ip, "settings", ", ".join(sorted(changed)),
                  "; ".join(f"{key}={changes[key]}" for key in sorted(changed)))
    return changed
