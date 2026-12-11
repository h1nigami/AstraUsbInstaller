from dataclasses import dataclass


@dataclass
class Employee:
    id: int
    full_name: str
    tab_no: str
    department: str
