import usb_monitor
from web.repositories import audit, devices as repo, staff
from web.services import Invalid, auth


def _device(conn, device_id):
    for device in repo.list_all(conn):
        if device.id == device_id:
            return device
    raise Invalid("Регистратор не найден")


def list_devices(conn, actor):
    auth.require(actor, "devices")
    return repo.list_all(conn)


def assignment_options(conn, actor):
    auth.require(actor, "devices")
    return [{"id": e.id, "full_name": e.full_name, "department": e.department} for e in staff.list_all(conn)]


def rename(conn, actor, ip, device_id, name):
    auth.require(actor, "devices")
    _device(conn, device_id)
    name = str(name or "").strip()[:64]
    repo.rename(conn, device_id, name)
    audit.add(conn, actor.login, ip, "device_rename", f"Device{device_id}", name)


def assign(conn, actor, ip, device_id, employee_id):
    auth.require(actor, "devices")
    _device(conn, device_id)
    employee = staff.get(conn, employee_id) if employee_id is not None else None
    if employee_id is not None and employee is None:
        raise Invalid("Сотрудник не найден")
    repo.assign(conn, device_id, employee_id)
    audit.add(conn, actor.login, ip, "device_assign", f"Device{device_id}",
              employee.full_name if employee else "без сотрудника")


def clean_videos(conn, actor, ip, device_id, *, expected_archive=None):
    """Стереть все видео регистратора, кроме отмеченных «не стирать»."""
    auth.require(actor, "devices")
    auth.require(actor, "delete")
    _device(conn, device_id)
    try:
        deleted, freed = usb_monitor.cleanup_old_backup_videos(older_than_days=None, device_id=device_id,
                                                              expected_archive=expected_archive)
    except usb_monitor.StationBusy:
        raise Invalid("Станция сейчас копирует, повторите позже") from None
    except OSError as error:
        raise Invalid(f"Не удалось очистить: {error}") from None
    audit.add(conn, actor.login, ip, "device_clean", f"Device{device_id}",
              f"удалено {deleted}, освобождено {usb_monitor._format_size(freed)}")
    return deleted, freed
