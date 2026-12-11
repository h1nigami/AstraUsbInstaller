from dataclasses import dataclass

# Новое право — одна строка здесь: интерфейс и проверки берут перечень отсюда.
PERMISSIONS = {
    "view": "Смотреть гнёзда и архив",
    "download": "Скачивать записи",
    "comment": "Комментировать записи",
    "keep": "Ставить «не стирать»",
    "delete": "Стирать записи",
    "devices": "Устройства",
    "staff": "Сотрудники",
    "journal": "Журнал действий",
    "settings": "Настройки",
    "users": "Пользователи",
}


@dataclass
class User:
    id: int
    login: str
    full_name: str
    permissions: frozenset
    active: bool
    must_change: bool
    password_hash: str = ""
