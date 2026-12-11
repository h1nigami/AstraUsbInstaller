class Denied(Exception):
    """Нет права на действие (HTTP 403)."""


class Invalid(ValueError):
    """Неверные данные или отказ во входе; текст показывается человеку (HTTP 400)."""
