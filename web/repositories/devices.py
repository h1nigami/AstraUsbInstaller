from web.models.device import Device


def list_all(conn):
    return [Device(*r) for r in conn.execute(
        "SELECT id, name, serial, person, employee_id, last_seen FROM devices ORDER BY id")]


def rename(conn, device_id, name):
    conn.execute("UPDATE devices SET name = ? WHERE id = ?", (name, device_id))
    conn.commit()


def assign(conn, device_id, employee_id):
    row = conn.execute("SELECT full_name FROM employees WHERE id = ?", (employee_id,)).fetchone() \
        if employee_id is not None else None
    conn.execute("UPDATE devices SET employee_id = ?, person = ? WHERE id = ?",
                 (employee_id if row else None, row[0] if row else "", device_id))
    conn.commit()
