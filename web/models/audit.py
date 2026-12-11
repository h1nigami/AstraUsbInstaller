from dataclasses import dataclass


@dataclass
class AuditEntry:
    id: int
    at: str
    login: str
    ip: str
    action: str
    target: str
    details: str
