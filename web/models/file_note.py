from dataclasses import dataclass


@dataclass
class FileNote:
    path: str
    comment: str
    keep: bool
    updated_by: str
    updated_at: str
