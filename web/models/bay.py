from dataclasses import dataclass
from typing import Optional

STATES = ("idle", "identifying", "scanning", "copying", "done", "error", "detached", "stopped")


@dataclass
class BayState:
    no: int
    device_id: Optional[int]
    label: str
    person: str
    state: str
    percent: int
    message: str
    devname: str
