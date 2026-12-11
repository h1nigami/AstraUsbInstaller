from web.models.employee import Employee


def list_all(conn):
    return [Employee(*r) for r in conn.execute(
        "SELECT id, full_name, tab_no, department FROM employees ORDER BY full_name")]


def get(conn, employee_id):
    row = conn.execute("SELECT id, full_name, tab_no, department FROM employees WHERE id = ?",
                       (employee_id,)).fetchone()
    return Employee(*row) if row else None


def create(conn, full_name, tab_no, department):
    cur = conn.execute("INSERT INTO employees (full_name, tab_no, department) VALUES (?, ?, ?)",
                       (full_name, tab_no, department))
    conn.commit()
    return cur.lastrowid


def update(conn, employee_id, full_name, tab_no, department):
    conn.execute("UPDATE employees SET full_name = ?, tab_no = ?, department = ? WHERE id = ?",
                 (full_name, tab_no, department, employee_id))
    # Поиск станции идёт по devices.person — держим ФИО там в актуальном виде.
    conn.execute("UPDATE devices SET person = ? WHERE employee_id = ?", (full_name, employee_id))
    conn.commit()


def delete(conn, employee_id):
    conn.execute("UPDATE devices SET employee_id = NULL WHERE employee_id = ?", (employee_id,))
    conn.execute("DELETE FROM employees WHERE id = ?", (employee_id,))
    conn.commit()


def departments(conn):
    return [r[0] for r in conn.execute(
        "SELECT DISTINCT department FROM employees WHERE department != '' ORDER BY department")]
