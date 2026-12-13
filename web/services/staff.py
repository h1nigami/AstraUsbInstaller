from web.repositories import audit, staff as repo
from web.services import Invalid, auth


def _fields(full_name, tab_no, department):
    full_name = str(full_name or "").strip()
    if not full_name:
        raise Invalid("Укажите ФИО")
    return full_name, str(tab_no or "").strip(), str(department or "").strip()


def list_staff(conn, actor):
    auth.require(actor, "staff")
    return repo.list_all(conn)


def departments(conn, actor):
    auth.require(actor, "staff")
    return repo.departments(conn)


def create(conn, actor, ip, full_name, tab_no, department):
    auth.require(actor, "staff")
    fields = _fields(full_name, tab_no, department)
    employee_id = repo.create(conn, *fields)
    audit.add(conn, actor.login, ip, "staff_create", fields[0], f"таб. {fields[1]}; {fields[2]}")
    return employee_id


def update(conn, actor, ip, employee_id, full_name, tab_no, department):
    auth.require(actor, "staff")
    if repo.get(conn, employee_id) is None:
        raise Invalid("Сотрудник не найден")
    fields = _fields(full_name, tab_no, department)
    repo.update(conn, employee_id, *fields)
    audit.add(conn, actor.login, ip, "staff_update", fields[0], f"таб. {fields[1]}; {fields[2]}")


def delete(conn, actor, ip, employee_id):
    auth.require(actor, "staff")
    employee = repo.get(conn, employee_id)
    if employee is None:
        raise Invalid("Сотрудник не найден")
    repo.delete(conn, employee_id)
    audit.add(conn, actor.login, ip, "staff_delete", employee.full_name)
