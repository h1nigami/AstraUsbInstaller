from dataclasses import dataclass
from typing import Optional


@dataclass
class Device:
    id: int
    name: str
    serial: str
    person: str
    employee_id: Optional[int]
    last_seen: str
